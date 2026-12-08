"""
Serves the honest ETA range ("5-8 min") next to each point ETA.

Reads ml_models/registry/calibration.json written by the weekly retraining
job (see api/ml_pipeline/calibration.py). The range is only shown when the
calibration belongs to the model that is serving right now. Otherwise (no
weekly run yet, or after a rollback) the app keeps showing the plain ETA
exactly as before, except that a clearly-flagged provisional range
(eta_range_provisional = True) is shown until the first calibration.
"""

import logging
import math
import os
import time
from typing import Dict, Optional

logger = logging.getLogger(__name__)

_CACHE = {"calib": None, "mtime": None, "checked": 0.0}
_CHECK_EVERY_SEC = 60.0

def _range_in_text() -> bool:
    """Set TRACKWAY_ETA_RANGE_IN_TEXT = False in settings to keep eta_text a
    single number even when ranges are available."""
    try:
        from django.conf import settings
        return bool(getattr(settings, "TRACKWAY_ETA_RANGE_IN_TEXT", True))
    except Exception:
        return True


def _registry_dir() -> str:
    from api.ml_pipeline.config import REGISTRY_DIR
    return REGISTRY_DIR


def _current_calibration() -> Optional[Dict]:
    now = time.monotonic()
    if now - _CACHE["checked"] < _CHECK_EVERY_SEC:
        return _CACHE["calib"]
    _CACHE["checked"] = now
    try:
        from api.ml_pipeline.calibration import CALIBRATION_FILE, load_calibration
        path = os.path.join(_registry_dir(), CALIBRATION_FILE)
        mtime = os.path.getmtime(path) if os.path.exists(path) else None
        if mtime != _CACHE["mtime"]:
            _CACHE["mtime"] = mtime
            _CACHE["calib"] = load_calibration(_registry_dir()) if mtime else None
    except Exception as e:
        logger.error(f"ETA calibration unavailable: {e}")
        _CACHE["calib"] = None
    return _CACHE["calib"]


def _serving_version() -> Optional[str]:
    try:
        from .eta_service import get_active_model_version
        return get_active_model_version()
    except Exception:
        return None


def _provisional_enabled() -> bool:
    """Set TRACKWAY_ETA_PROVISIONAL_RANGE = False in settings to show no range
    at all until the first weekly calibration has run."""
    try:
        from django.conf import settings
        return bool(getattr(settings, "TRACKWAY_ETA_PROVISIONAL_RANGE", True))
    except Exception:
        return True


# Provisional range, used ONLY until the weekly job has calibrated the serving
# model. Same shape as the conformal range (half-width = q * (eta + 60 s),
# bucketed by predicted ETA), with q set from the July test-trip replay of V5
# (MAE ~35 s within 500 m of a stop, ~70-100 s further out; P90 ~185 s overall).
# These are rough starting values, not a coverage guarantee, so the response
# marks them eta_range_calibrated = False and the app shows no "90% sure".
PROVISIONAL_OFFSET_SEC = 60.0
PROVISIONAL_BUCKETS = [  # (upper edge of predicted ETA in seconds, q)
    (180.0, 0.50),
    (480.0, 0.40),
    (900.0, 0.30),
    (math.inf, 0.25),
]


def provisional_interval_seconds(pred_sec: float):
    pred_sec = max(0.0, float(pred_sec))
    q = PROVISIONAL_BUCKETS[-1][1]
    for edge, bq in PROVISIONAL_BUCKETS:
        if pred_sec < edge:
            q = bq
            break
    half = q * (pred_sec + PROVISIONAL_OFFSET_SEC)
    return max(0.0, pred_sec - half), pred_sec + half


def _provisional_range(eta_minutes: float) -> Dict:
    low_s, high_s = provisional_interval_seconds(float(eta_minutes) * 60.0)
    low, high = low_s / 60.0, high_s / 60.0
    return {
        "eta_low_minutes": round(low, 1),
        "eta_high_minutes": round(high, 1),
        "eta_range_text": format_range(low, high),
        "eta_range_calibrated": False,
        "eta_range_provisional": True,
        "eta_range_coverage": None,
    }


def format_range(low_min: float, high_min: float) -> str:
    lo = max(0, int(math.floor(low_min)))
    hi = max(1, int(math.ceil(high_min)))
    if hi <= 1:
        return "< 1 min"
    if lo >= hi:
        return f"{hi} min"
    return f"{lo}–{hi} min"


def eta_range(eta_minutes: float) -> Dict:
    """Range fields to merge into a stop's ETA dict. Never raises."""
    empty = {"eta_low_minutes": None, "eta_high_minutes": None,
             "eta_range_text": None, "eta_range_calibrated": False,
             "eta_range_provisional": False, "eta_range_coverage": None}
    try:
        fallback = _provisional_range(eta_minutes) if _provisional_enabled() else empty
        calib = _current_calibration()
        if not calib:
            return fallback
        serving = _serving_version()
        if serving is None or calib.get("model_version") != serving:
            return fallback  # calibration belongs to a different (or no) model
        from api.ml_pipeline.calibration import interval_seconds
        iv = interval_seconds(calib, float(eta_minutes) * 60.0)
        if iv is None:
            return fallback
        low, high = iv[0] / 60.0, iv[1] / 60.0
        return {
            "eta_low_minutes": round(low, 1),
            "eta_high_minutes": round(high, 1),
            "eta_range_text": format_range(low, high),
            "eta_range_calibrated": True,
            "eta_range_provisional": False,
            "eta_range_coverage": calib.get("coverage_target"),
        }
    except Exception as e:
        logger.error(f"ETA range error: {e}")
        return empty


def apply_range(stop: Dict) -> Dict:
    """Adds range fields to an 'upcoming' stop dict; puts the range into
    eta_text when calibrated (the app displays eta_text as-is)."""
    rng = eta_range(stop.get("eta_minutes") or 0.0)
    stop.update(rng)
    stop["eta_point_text"] = stop.get("eta_text")
    if (rng["eta_range_calibrated"] or rng.get("eta_range_provisional")) and _range_in_text():
        stop["eta_text"] = rng["eta_range_text"]
    return stop
