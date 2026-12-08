"""
Realistic bus-trip simulator for demos and testing.

It drives a virtual bus along the real road polyline
(ml_models/road_polyline.json), stopping at the real 38 stops, with
traffic, dwell times and GPS noise. A "roadwork" slow zone lets you
simulate a change in conditions (concept drift): old weeks have none and the
new week has one, so you can show the pipeline noticing and adapting.

Simulated data is written to buses whose number starts with "SIM-", and the
retraining pipeline ignores those buses unless --include-simulated is given,
so demo data can't leak into real training.
"""

import json
import math
import os
from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
import pandas as pd

from .config import ML_MODELS_DIR

POLYLINE_PATH = os.path.join(ML_MODELS_DIR, "road_polyline.json")


def _hav(lat1, lon1, lat2, lon2):
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


@dataclass
class Scenario:
    cruise_kmh: float = 38.0
    # (start_km, end_km, speed_factor) along the forward route
    slow_zone: Optional[Tuple[float, float, float]] = None
    dwell_mean_sec: float = 25.0
    gps_interval_sec: float = 2.0
    gps_noise_m: float = 4.0


class RouteSimulator:
    def __init__(self, stops: pd.DataFrame, polyline_path: str = POLYLINE_PATH):
        with open(polyline_path) as f:
            pts = json.load(f)
        self.lat = np.array([p["latitude"] for p in pts])
        self.lon = np.array([p["longitude"] for p in pts])
        seg = [0.0] + [
            _hav(self.lat[i - 1], self.lon[i - 1], self.lat[i], self.lon[i])
            for i in range(1, len(pts))
        ]
        self.cum = np.cumsum(seg)
        self.length = float(self.cum[-1])
        # position of each stop along the polyline (metres)
        self.stop_pos = []
        for s in stops.sort_values("stop_number").itertuples():
            d = [_hav(s.latitude, s.longitude, a, b) for a, b in zip(self.lat, self.lon)]
            self.stop_pos.append(float(self.cum[int(np.argmin(d))]))
        self.stop_pos = np.maximum.accumulate(np.array(self.stop_pos))

    def _point_at(self, s):
        s = min(max(s, 0.0), self.length)
        i = int(np.searchsorted(self.cum, s))
        i = min(max(i, 1), len(self.cum) - 1)
        span = self.cum[i] - self.cum[i - 1]
        f = 0.0 if span <= 0 else (s - self.cum[i - 1]) / span
        return (
            self.lat[i - 1] + f * (self.lat[i] - self.lat[i - 1]),
            self.lon[i - 1] + f * (self.lon[i] - self.lon[i - 1]),
        )

    def simulate_trip(self, start_time: pd.Timestamp, direction: str, scenario: Scenario,
                      rng: np.random.Generator) -> pd.DataFrame:
        """Returns rows: time, latitude, longitude, speed_kmh, accuracy."""
        forward = direction == "forward"
        stops = self.stop_pos if forward else (self.length - self.stop_pos[::-1])
        rows = []
        t = pd.Timestamp(start_time)
        s = 0.0  # distance travelled in this trip's direction
        v = 0.0
        next_stop_i = 1
        dwell_left = rng.uniform(10, 30)  # initial wait at terminal
        mood = rng.uniform(0.85, 1.15)  # per-trip traffic level
        dt = scenario.gps_interval_sec
        while True:
            fwd_pos = s if forward else self.length - s
            if dwell_left > 0:
                v = 0.0
                dwell_left -= dt
            else:
                target = scenario.cruise_kmh / 3.6 * mood
                if scenario.slow_zone:
                    a, b, factor = scenario.slow_zone
                    if a * 1000 <= fwd_pos <= b * 1000:
                        target *= factor
                # slow down approaching a stop
                if next_stop_i < len(stops):
                    gap = stops[next_stop_i] - s
                    if gap < 120:
                        target = min(target, max(2.0, gap / 12.0))
                target *= rng.uniform(0.8, 1.15)
                v += np.clip(target - v, -2.0 * dt, 1.2 * dt)
                v = max(0.0, v)
                s += v * dt
                if next_stop_i < len(stops) and s >= stops[next_stop_i] - 5:
                    s = stops[next_stop_i]
                    last = next_stop_i == len(stops) - 1
                    next_stop_i += 1
                    if last:
                        break
                    dwell_left = max(5.0, rng.exponential(scenario.dwell_mean_sec))
            lat, lon = self._point_at(fwd_pos if dwell_left > 0 else (s if forward else self.length - s))
            noise = scenario.gps_noise_m / 111000.0
            rows.append({
                "time": t,
                "latitude": lat + rng.normal(0, noise),
                "longitude": lon + rng.normal(0, noise),
                "speed_kmh": v * 3.6,
                "accuracy": float(np.clip(rng.normal(6, 2), 3, 20)),
            })
            t += pd.Timedelta(seconds=dt * rng.uniform(0.9, 1.1))
        # final point at the terminal
        lat, lon = self._point_at(self.length if forward else 0.0)
        rows.append({"time": t, "latitude": lat, "longitude": lon, "speed_kmh": 0.0, "accuracy": 5.0})
        return pd.DataFrame(rows)
