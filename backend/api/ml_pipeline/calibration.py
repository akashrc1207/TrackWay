"""
Honest ETA ranges with split conformal prediction.

Instead of one number ("6 min") the app can show a range ("5-8 min") that
contains the real arrival time for about 90% of predictions. The range comes
from the model's own recent mistakes:

  1. Every week the retraining job scores the active model on unseen trips
     (the holdout), so we know its error on each prediction.
  2. For each prediction we compute a normalised error score
         s = |true - predicted| / (predicted + C)
     (C = 60 s keeps short ETAs from getting zero-width ranges).
  3. The conformal quantile q of those scores gives the range
         predicted +/- q * (predicted + C)
     which covers the true value with probability >= 90% on data like the
     holdout (split-conformal guarantee).
  4. Scores are bucketed by how far away the bus is (short / medium / long
     ETA), because error grows with distance (Mondrian conformal).
  5. Next week, before recalibrating, we check whether the promise held:
     the fraction of new arrivals that fell inside last week's ranges
     ("observed coverage").
"""

import json
import math
import os
from datetime import datetime, timezone
from typing import Dict, List, Optional

import numpy as np

CALIBRATION_FILE = "calibration.json"
OFFSET_SEC = 60.0
# upper edges of the predicted-ETA buckets, in seconds
BUCKET_EDGES_SEC = [180.0, 480.0, 900.0, math.inf]
MIN_BUCKET_SAMPLES = 30


def _scores(y_true, y_pred, offset=OFFSET_SEC):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.maximum(np.asarray(y_pred, dtype=float), 0.0)
    return np.abs(y_true - y_pred) / (y_pred + offset)


def conformal_quantile(scores, coverage: float) -> Optional[float]:
    """Finite-sample corrected quantile: the ceil((n+1)*coverage)-th smallest score."""
    scores = np.sort(np.asarray(scores, dtype=float))
    n = len(scores)
    if n == 0:
        return None
    k = int(math.ceil((n + 1) * coverage))
    return float(scores[min(k, n) - 1])


def fit_calibration(y_true, y_pred, coverage: float = 0.9, model_version: str = None,
                    offset: float = OFFSET_SEC) -> Dict:
    y_pred = np.asarray(y_pred, dtype=float)
    s = _scores(y_true, y_pred, offset)
    global_q = conformal_quantile(s, coverage)
    buckets = []
    lo = 0.0
    for hi in BUCKET_EDGES_SEC:
        mask = (y_pred >= lo) & (y_pred < hi)
        n = int(mask.sum())
        q = conformal_quantile(s[mask], coverage) if n >= MIN_BUCKET_SAMPLES else None
        buckets.append({
            "min_pred_sec": lo,
            "max_pred_sec": None if math.isinf(hi) else hi,
            "n": n,
            "q": q if q is not None else global_q,
            "pooled": q is None,
        })
        lo = hi
    return {
        "method": "split conformal, normalised score |y-yhat|/(yhat+C), bucketed by predicted ETA",
        "coverage_target": coverage,
        "offset_sec": offset,
        "global_q": global_q,
        "n": int(len(s)),
        "buckets": buckets,
        "model_version": model_version,
        "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def interval_seconds(calib: Dict, pred_sec: float):
    """(low, high) in seconds for one prediction."""
    pred_sec = max(0.0, float(pred_sec))
    q = calib.get("global_q")
    for b in calib.get("buckets", []):
        hi = b.get("max_pred_sec")
        if pred_sec >= b["min_pred_sec"] and (hi is None or pred_sec < hi):
            q = b["q"]
            break
    if q is None:
        return None
    half = q * (pred_sec + calib.get("offset_sec", OFFSET_SEC))
    return max(0.0, pred_sec - half), pred_sec + half


def observed_coverage(calib: Dict, y_true, y_pred) -> Optional[float]:
    """Fraction of true values inside the ranges `calib` would have shown."""
    if not calib or len(y_true) == 0:
        return None
    inside = 0
    for yt, yp in zip(y_true, y_pred):
        iv = interval_seconds(calib, yp)
        if iv is not None and iv[0] <= yt <= iv[1]:
            inside += 1
    return inside / len(y_true)


def load_calibration(registry_dir: str) -> Optional[Dict]:
    try:
        with open(os.path.join(registry_dir, CALIBRATION_FILE), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_calibration(registry_dir: str, calib: Dict) -> None:
    os.makedirs(registry_dir, exist_ok=True)
    path = os.path.join(registry_dir, CALIBRATION_FILE)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(calib, f, indent=2)
    os.replace(tmp, path)


def history_rows(runs: List[Dict]) -> List[Dict]:
    """Coverage promise vs. reality per weekly run (for the paper)."""
    rows = []
    for r in runs:
        c = r.get("calibration") or {}
        if c:
            rows.append({"run_at": r.get("run_at"), "target": c.get("coverage_target"),
                         "observed": c.get("observed_coverage_last_week")})
    return rows
