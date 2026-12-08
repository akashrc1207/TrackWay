"""
Turns raw GPSLog rows into a labelled training set for the V5 LSTM.

Two ideas matter here (both worth describing in the paper):

1. Automatic ground-truth labelling. Nobody has to label ETAs by hand. For
   every sample we look forward in the same trip and find when the bus
   actually reached its next stop; the true ETA is that time minus the
   sample time.

2. The same feature code for training and serving. Features are not computed
   by a separate training-only script. Each trip is replayed through the
   exact LiveETAPredictorV5 class the server uses at runtime, and the
   13x17 sequence it would feed the model is captured. Training and serving
   therefore can't drift apart (no training/serving skew).
"""

import hashlib
import logging
import math
import os
import sys
from dataclasses import dataclass, field
from typing import List, Optional

import numpy as np
import pandas as pd

from .config import BUS_STOPS_PATH, ML_MODELS_DIR, RetrainConfig

logger = logging.getLogger("trackway.retrain")

if ML_MODELS_DIR not in sys.path:
    sys.path.append(ML_MODELS_DIR)

from live_eta_predictor_v5 import (  # noqa: E402
    LIVE_FEATURES_V5,
    LiveETAPredictorV5,
    haversine_live_v5,
)

TIMESTEPS = 13
NUM_FEATURES = len(LIVE_FEATURES_V5)  # 17
FIRST_STOP = 1
LAST_STOP = 38
TERMINAL_RADIUS_M = 150.0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def load_stops(path: str = BUS_STOPS_PATH) -> pd.DataFrame:
    return pd.read_csv(path).sort_values("stop_number").reset_index(drop=True)


def _haversine_vec(lat, lon, lat0, lon0):
    """Vectorised great-circle distance (metres) from arrays to one point."""
    r = 6371000.0
    lat = np.radians(np.asarray(lat, dtype=float))
    lon = np.radians(np.asarray(lon, dtype=float))
    lat0 = math.radians(float(lat0))
    lon0 = math.radians(float(lon0))
    a = (
        np.sin((lat - lat0) / 2.0) ** 2
        + np.cos(lat) * math.cos(lat0) * np.sin((lon - lon0) / 2.0) ** 2
    )
    return 2.0 * r * np.arctan2(np.sqrt(a), np.sqrt(1.0 - a))


class _IdentityScaler:
    """Lets the predictor hand us the raw (unscaled) feature sequence."""

    def transform(self, x):
        return np.asarray(x, dtype=np.float32)


class _CaptureModel:
    """Stands in for the Keras model and records the input sequence."""

    def __init__(self):
        self.last = None

    def predict(self, x, verbose=0):
        self.last = np.array(x[0], dtype=np.float32, copy=True)
        return np.zeros((1, 1), dtype=np.float32)


def _observe_only(predictor: LiveETAPredictorV5, timestamp, lat, lon, speed_mps, acc):
    """
    The first half of LiveETAPredictorV5.update(): add the point to history
    and advance the next-stop tracker, but skip the 13 feature builds.
    Used between sampling instants to keep the replay fast. A unit test
    checks that this gives exactly the same features as calling update()
    on every point.
    """
    timestamp = pd.to_datetime(timestamp, utc=True)
    new_row = pd.DataFrame([{
        "time": timestamp,
        "latitude": float(lat),
        "longitude": float(lon),
        "speed_mps": float(speed_mps),
        "accuracy_m": float(acc),
    }])
    if len(predictor.history) == 0:
        predictor.history = new_row.copy()
    else:
        predictor.history = pd.concat([predictor.history, new_row], ignore_index=True)
    predictor.history = (
        predictor.history.sort_values("time")
        .drop_duplicates(subset=["time"], keep="last")
        .reset_index(drop=True)
    )
    cutoff = timestamp - pd.Timedelta(seconds=predictor.history_keep_sec)
    predictor.history = predictor.history[predictor.history["time"] >= cutoff].reset_index(drop=True)
    predictor.determine_next_stop(lat, lon)


# ---------------------------------------------------------------------------
# 1. segmentation: GPS stream -> clean one-direction trips ("legs")
# ---------------------------------------------------------------------------

@dataclass
class Leg:
    leg_id: str
    journey_id: Optional[int]
    bus_id: int
    direction: str  # "forward" | "return"
    points: pd.DataFrame  # time, latitude, longitude, speed_mps, accuracy_m
    start_time: pd.Timestamp = None
    rejected_reason: Optional[str] = None


@dataclass
class DataReport:
    raw_points: int = 0
    legs_total: int = 0
    legs_used: int = 0
    rejected: dict = field(default_factory=dict)
    samples: int = 0
    samples_dropped_no_arrival: int = 0
    median_gps_interval_sec: Optional[float] = None

    def reject(self, reason):
        self.rejected[reason] = self.rejected.get(reason, 0) + 1


def _infer_direction(points: pd.DataFrame, stops: pd.DataFrame) -> Optional[str]:
    lat = points["latitude"].to_numpy()
    lon = points["longitude"].to_numpy()
    d = np.stack([
        _haversine_vec(lat, lon, s.latitude, s.longitude) for s in stops.itertuples()
    ])  # (stops, points)
    nearest = stops["stop_number"].to_numpy()[d.argmin(axis=0)]
    k = max(1, len(nearest) // 10)
    start = np.median(nearest[:k])
    end = np.median(nearest[-k:])
    if end - start >= 2:
        return "forward"
    if start - end >= 2:
        return "return"
    return None


def split_into_legs(logs: pd.DataFrame, stops: pd.DataFrame, cfg: RetrainConfig,
                    report: DataReport) -> List[Leg]:
    """
    logs columns: journey_id, bus_id, time (tz-aware UTC), latitude, longitude,
    speed_kmh, accuracy.
    """
    legs: List[Leg] = []
    if logs.empty:
        return legs

    t1 = stops.iloc[0]
    t38 = stops.iloc[-1]
    intervals = []

    group_key = logs["journey_id"].fillna(-1).astype(int).astype(str) + "_" + logs["bus_id"].astype(str)
    for key, g in logs.groupby(group_key, sort=False):
        g = g.sort_values("time").drop_duplicates(subset=["time"], keep="last")
        g = g[(g["accuracy"].isna()) | (g["accuracy"] <= cfg.MAX_ACCURACY_M)]
        if len(g) < 2:
            report.reject("too_few_points")
            continue
        dt = g["time"].diff().dt.total_seconds().fillna(0).to_numpy()
        intervals.extend(dt[1:].tolist())

        # break on long gaps
        seg_no = np.cumsum(dt > cfg.SEGMENT_GAP_SEC)
        for s in np.unique(seg_no):
            seg = g[seg_no == s]
            if len(seg) < 2:
                continue
            # break at terminals so a round trip becomes two legs
            lat = seg["latitude"].to_numpy()
            lon = seg["longitude"].to_numpy()
            at_term = (
                (_haversine_vec(lat, lon, t1.latitude, t1.longitude) <= TERMINAL_RADIUS_M)
                | (_haversine_vec(lat, lon, t38.latitude, t38.longitude) <= TERMINAL_RADIUS_M)
            )
            # a leg = maximal run of points between terminal visits,
            # keeping the last terminal point on both sides
            leg_id_arr = np.zeros(len(seg), dtype=int)
            cur = 0
            was_away = False
            for i, term in enumerate(at_term):
                if term and was_away:
                    leg_id_arr[i] = cur  # arrival point belongs to this leg
                    cur += 1
                    was_away = False
                    continue
                if not term:
                    was_away = True
                leg_id_arr[i] = cur
            for lid in np.unique(leg_id_arr):
                pts = seg[leg_id_arr == lid]
                # include the departure point at the terminal for the next leg
                if at_term[leg_id_arr == lid].all():
                    continue  # bus just waiting at a terminal, not a trip
                if lid > 0:
                    prev_idx = np.where(leg_id_arr == lid - 1)[0][-1]
                    pts = pd.concat([seg.iloc[[prev_idx]], pts])
                legs.append(_make_leg(key, s, lid, pts, stops, cfg, report))

    report.legs_total = len(legs)
    if intervals:
        report.median_gps_interval_sec = float(np.median(intervals))
    return [leg for leg in legs if leg.rejected_reason is None]


def derive_speed_mps(times: pd.Series, lat, lon, window_sec: float = 20.0) -> np.ndarray:
    """Speed rebuilt from positions: distance / time over a ~window_sec
    look-back, so single-fix GPS jitter doesn't create fake speed spikes."""
    t = pd.to_datetime(times, utc=True).astype("int64").to_numpy() / 1e9
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    n = len(t)
    out = np.zeros(n)
    j = 0
    for i in range(1, n):
        while j < i - 1 and t[i] - t[j + 1] >= window_sec:
            j += 1
        dt = t[i] - t[j]
        if dt <= 0:
            out[i] = out[i - 1]
            continue
        d = 0.0
        for k in range(j + 1, i + 1):
            d += haversine_live_v5(lat[k - 1], lon[k - 1], lat[k], lon[k])
        out[i] = d / dt
    out[0] = out[1] if n > 1 else 0.0
    # physically plausible bus speeds only (0..130 km/h)
    return np.clip(out, 0.0, 130.0 / 3.6)


def choose_time_column(df: pd.DataFrame) -> pd.Series:
    """
    Per journey, use the phone's capture time when it is meaningful, else the
    server receive time. Rows logged before migration 0006 all share one
    back-filled captured_at value, which would collapse a whole trip into a
    single point.
    """
    cap = df["captured_at"]
    srv = df["timestamp"]
    key = df["journey_id"].fillna(-1).astype(int).astype(str) + "_" + df["bus_id"].astype(str)
    distinct = cap.groupby(key).transform("nunique")
    size = cap.groupby(key).transform("size")
    use_cap = cap.notna() & (distinct >= 0.5 * size)
    return cap.where(use_cap, srv)


def _make_leg(key, seg_no, lid, pts, stops, cfg, report) -> Leg:
    journey_id, bus_id = key.split("_")
    journey_id = None if journey_id == "-1" else int(journey_id)
    pts = pts.sort_values("time").reset_index(drop=True)
    leg = Leg(
        leg_id=f"{key}_{seg_no}_{lid}",
        journey_id=journey_id,
        bus_id=int(bus_id),
        direction="",
        points=pd.DataFrame(),
        start_time=pts["time"].iloc[0],
    )
    duration = (pts["time"].iloc[-1] - pts["time"].iloc[0]).total_seconds()
    if len(pts) < cfg.MIN_SEGMENT_POINTS:
        leg.rejected_reason = "too_few_points"
    elif duration < cfg.MIN_SEGMENT_DURATION_SEC:
        leg.rejected_reason = "too_short"
    else:
        direction = _infer_direction(pts, stops)
        if direction is None:
            leg.rejected_reason = "no_clear_direction"
        else:
            leg.direction = direction

    if leg.rejected_reason is None:
        lat_q = pts["latitude"].to_numpy()
        lon_q = pts["longitude"].to_numpy()
        step_q = np.array([
            haversine_live_v5(lat_q[i - 1], lon_q[i - 1], lat_q[i], lon_q[i]) for i in range(1, len(pts))
        ])
        dt_q = np.maximum(pts["time"].diff().dt.total_seconds().to_numpy()[1:], 1.0)
        teleports = (step_q / dt_q * 3.6 > 130.0) & (step_q > 200.0)
        if teleports.mean() > getattr(cfg, "MAX_TELEPORT_FRACTION", 0.01) or (teleports & (step_q > 3000.0)).any():
            leg.rejected_reason = "gps_teleports"

    speed_mps = pts["speed_kmh"].fillna(0).clip(lower=0).to_numpy() / 3.6
    if leg.rejected_reason is None and cfg.DROP_BROKEN_SPEED_SEGMENTS:
        lat = pts["latitude"].to_numpy()
        lon = pts["longitude"].to_numpy()
        step = np.array([
            haversine_live_v5(lat[i - 1], lon[i - 1], lat[i], lon[i]) for i in range(1, len(pts))
        ])
        dts = pts["time"].diff().dt.total_seconds().to_numpy()[1:]
        moving = step / np.maximum(dts, 1e-3) > 3.0
        if moving.sum() >= 10 and (speed_mps[1:][moving] <= 0.01).mean() > 0.9:
            if getattr(cfg, "DERIVE_MISSING_SPEED", False):
                speed_mps = derive_speed_mps(pts["time"], lat, lon)
                report.reject("speed_derived_from_positions")  # counted, not dropped
            else:
                leg.rejected_reason = "speed_sensor_missing"

    if leg.rejected_reason:
        report.reject(leg.rejected_reason)
        return leg

    if cfg.SERVING_ACCURACY_M is not None:
        acc = np.full(len(pts), float(cfg.SERVING_ACCURACY_M))
    else:
        acc = pts["accuracy"].fillna(10.0).to_numpy()
    leg.points = pd.DataFrame({
        "time": pts["time"].to_numpy(),
        "latitude": pts["latitude"].to_numpy(dtype=float),
        "longitude": pts["longitude"].to_numpy(dtype=float),
        "speed_mps": speed_mps,
        "accuracy_m": acc,
    })
    leg.points["time"] = pd.to_datetime(leg.points["time"], utc=True)
    return leg


# ---------------------------------------------------------------------------
# 2. labelling: when did the bus really reach each stop?
# ---------------------------------------------------------------------------

def _arrival_lookup(points: pd.DataFrame, stops: pd.DataFrame, arrival_radius_m: float,
                    fallback_radius_m: float):
    """Returns f(stop_number, from_index) -> arrival Timestamp or None."""
    lat = points["latitude"].to_numpy()
    lon = points["longitude"].to_numpy()
    times = points["time"]
    dist = {
        int(s.stop_number): _haversine_vec(lat, lon, s.latitude, s.longitude)
        for s in stops.itertuples()
    }

    def lookup(stop_number: int, i: int):
        d = dist.get(int(stop_number))
        if d is None:
            return None
        ahead = d[i:]
        inside = np.nonzero(ahead <= arrival_radius_m)[0]
        if len(inside):
            return times.iloc[i + inside[0]]
        # GPS gap near the stop: use the closest approach if the bus really
        # was approaching and then got close enough.
        j = int(ahead.argmin())
        if j > 0 and ahead[j] <= fallback_radius_m and ahead[0] > ahead[j] + 50.0:
            return times.iloc[i + j]
        return None

    return lookup


# ---------------------------------------------------------------------------
# 3. replay: raw GPS -> (13 x 17 sequence, true ETA) pairs
# ---------------------------------------------------------------------------

def replay_leg(leg: Leg, stops: pd.DataFrame, cfg: RetrainConfig, report: DataReport,
               sample_every_sec: Optional[float] = None):
    every = cfg.SAMPLE_EVERY_SEC if sample_every_sec is None else sample_every_sec
    capture = _CaptureModel()
    predictor = LiveETAPredictorV5(
        model=capture, scaler=_IdentityScaler(), stops=stops, direction=leg.direction
    )
    arrival = _arrival_lookup(
        leg.points, stops, predictor.arrival_radius_m, cfg.ARRIVAL_FALLBACK_RADIUS_M
    )

    X, y, meta = [], [], []
    last_sample = None
    pts = leg.points
    for i, row in enumerate(pts.itertuples(index=False)):
        due = last_sample is None or (row.time - last_sample).total_seconds() >= every
        if not due:
            _observe_only(predictor, row.time, row.latitude, row.longitude,
                          row.speed_mps, row.accuracy_m)
            continue
        res = predictor.update(
            timestamp=row.time, latitude=row.latitude, longitude=row.longitude,
            speed_mps=row.speed_mps, accuracy_m=row.accuracy_m,
        )
        if res.get("status") != "prediction":
            continue
        last_sample = row.time
        stop_no = res["next_stop_number"]
        arr = arrival(stop_no, i)
        if arr is None:
            report.samples_dropped_no_arrival += 1
            continue
        eta = (arr - row.time).total_seconds()
        if eta < 0 or eta > cfg.MAX_LABEL_ETA_SEC:
            report.samples_dropped_no_arrival += 1
            continue
        seq = capture.last
        if seq is None or seq.shape != (TIMESTEPS, NUM_FEATURES) or not np.isfinite(seq).all():
            continue
        X.append(seq)
        y.append(eta)
        meta.append({
            "leg_id": leg.leg_id,
            "journey_id": leg.journey_id,
            "bus_id": leg.bus_id,
            "direction": leg.direction,
            "leg_start": leg.start_time,
            "sample_time": row.time,
            "next_stop_number": stop_no,
        })
    return X, y, meta


@dataclass
class Dataset:
    X: np.ndarray
    y: np.ndarray
    meta: pd.DataFrame
    report: DataReport

    def subset(self, mask):
        mask = np.asarray(mask, dtype=bool)
        return Dataset(self.X[mask], self.y[mask], self.meta[mask].reset_index(drop=True), self.report)

    def __len__(self):
        return len(self.y)


def _predictor_code_hash() -> str:
    path = os.path.join(ML_MODELS_DIR, "live_eta_predictor_v5.py")
    with open(path, "rb") as f:
        return hashlib.sha1(f.read()).hexdigest()[:12]


def _leg_cache_key(leg: Leg, stops: pd.DataFrame, cfg: RetrainConfig, code_hash: str) -> str:
    h = hashlib.sha1()
    h.update(leg.leg_id.encode())
    h.update(leg.direction.encode())
    h.update(str(len(leg.points)).encode())
    h.update(str(leg.points["time"].iloc[0].value).encode())
    h.update(str(leg.points["time"].iloc[-1].value).encode())
    h.update(np.ascontiguousarray(leg.points[["latitude", "longitude", "speed_mps"]].to_numpy()).tobytes())
    h.update(np.ascontiguousarray(stops[["latitude", "longitude"]].to_numpy()).tobytes())
    h.update(repr((cfg.SAMPLE_EVERY_SEC, cfg.SERVING_ACCURACY_M, cfg.MAX_LABEL_ETA_SEC,
                   cfg.ARRIVAL_FALLBACK_RADIUS_M, code_hash)).encode())
    return h.hexdigest()


def _replay_cached(leg, stops, cfg, report, cache_dir, code_hash):
    """Replaying is the slow part (~20 s per trip), so each trip is only
    replayed once and the result is cached on disk."""
    path = None
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        path = os.path.join(cache_dir, _leg_cache_key(leg, stops, cfg, code_hash) + ".pkl")
        if os.path.exists(path):
            try:
                cached = pd.read_pickle(path)
                report.samples_dropped_no_arrival += cached["dropped"]
                return cached["X"], cached["y"], cached["meta"]
            except Exception:
                pass
    before = report.samples_dropped_no_arrival
    lx, ly, lm = replay_leg(leg, stops, cfg, report)
    if path:
        try:
            tmp = path + ".tmp"
            pd.to_pickle({"X": lx, "y": ly, "meta": lm,
                          "dropped": report.samples_dropped_no_arrival - before}, tmp)
            os.replace(tmp, path)
        except Exception as exc:  # cache is an optimisation only
            logger.warning("Could not write feature cache: %s", exc)
    return lx, ly, lm


def build_dataset(logs: pd.DataFrame, stops: pd.DataFrame, cfg: RetrainConfig,
                  cache_dir: Optional[str] = None) -> Dataset:
    report = DataReport(raw_points=len(logs))
    legs = split_into_legs(logs, stops, cfg, report)
    code_hash = _predictor_code_hash()
    X, y, meta = [], [], []
    for leg in legs:
        lx, ly, lm = _replay_cached(leg, stops, cfg, report, cache_dir, code_hash)
        if not lx:
            report.reject("no_labelled_samples")
            continue
        report.legs_used += 1
        X.extend(lx)
        y.extend(ly)
        meta.extend(lm)
    report.samples = len(y)
    X = np.asarray(X, dtype=np.float32).reshape(-1, TIMESTEPS, NUM_FEATURES)
    return Dataset(X, np.asarray(y, dtype=np.float32), pd.DataFrame(meta), report)


# ---------------------------------------------------------------------------
# 4. database access (kept separate so the logic above is testable w/o Django)
# ---------------------------------------------------------------------------

def load_logs_from_db(since=None, include_simulated=False, cfg: RetrainConfig = None) -> pd.DataFrame:
    from api.models import GPSLog  # imported lazily

    qs = GPSLog.objects.all()
    if since is not None:
        # server receive time: always real, unlike old back-filled captured_at
        qs = qs.filter(timestamp__gte=since)
    if not include_simulated and cfg is not None:
        qs = qs.exclude(bus__bus_number__startswith=cfg.SIMULATED_BUS_PREFIX)
    rows = list(qs.values_list(
        "journey_id", "bus_id", "captured_at", "timestamp", "latitude", "longitude", "speed", "accuracy"
    ).iterator(chunk_size=5000))
    df = pd.DataFrame(rows, columns=[
        "journey_id", "bus_id", "captured_at", "timestamp", "latitude", "longitude", "speed_kmh", "accuracy"
    ])
    if df.empty:
        return pd.DataFrame(columns=[
            "journey_id", "bus_id", "time", "latitude", "longitude", "speed_kmh", "accuracy"
        ])
    df["time"] = pd.to_datetime(choose_time_column(df), utc=True)
    return df[["journey_id", "bus_id", "time", "latitude", "longitude", "speed_kmh", "accuracy"]]


def load_base_dataset(path: str):
    """Optional replay buffer with the original V5 training data."""
    if not path or not os.path.exists(path):
        return None
    data = np.load(path)
    X = data["X"].astype(np.float32)
    y = data["y"].astype(np.float32)
    if X.ndim != 3 or X.shape[1:] != (TIMESTEPS, NUM_FEATURES):
        logger.warning("Ignoring base dataset with unexpected shape %s", X.shape)
        return None
    return X, y
