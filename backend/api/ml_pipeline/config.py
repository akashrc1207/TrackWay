"""
Settings for the weekly self-retraining ETA pipeline
(champion-challenger continual learning).

Every value can be overridden in Django settings with a dict called
TRACKWAY_RETRAIN, for example:

    TRACKWAY_RETRAIN = {"MIN_RELATIVE_IMPROVEMENT": 0.03}
"""

import os
from dataclasses import dataclass, asdict

ML_MODELS_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "ml_models",
)

# The original V5 files that shipped with the app. They are never modified
# or deleted, so the app can always fall back to them.
BASE_MODEL_PATH = os.path.join(ML_MODELS_DIR, "eta_lstm_v5.keras")
BASE_SCALER_PATH = os.path.join(ML_MODELS_DIR, "feature_scaler_v5.joblib")
BUS_STOPS_PATH = os.path.join(ML_MODELS_DIR, "bus_stops.csv")

REGISTRY_DIR = os.path.join(ML_MODELS_DIR, "registry")

# Optional: the dataset the original V5 was trained on, exported from Colab
# as an .npz with arrays X (N, 13, 17, unscaled) and y (N,). If present it is
# mixed into every retraining run as a "replay buffer" so the model does not
# forget the original routes (catastrophic forgetting).
BASE_DATASET_PATH = os.path.join(ML_MODELS_DIR, "base_training_data.npz")


@dataclass
class RetrainConfig:
    # ---------------- data extraction ----------------
    # How much history (days) of GPS logs to use for training. 0 = all.
    TRAINING_WINDOW_DAYS: int = 0
    # The newest N days form the "new week" of data.
    NEW_DATA_DAYS: int = 7
    # Fraction of new-week journeys (the most recent ones) kept aside as the
    # holdout set that neither model is trained on.
    HOLDOUT_FRACTION: float = 0.3
    # Split a journey's GPS stream into segments on gaps longer than this.
    SEGMENT_GAP_SEC: float = 600.0
    MIN_SEGMENT_POINTS: int = 60
    MIN_SEGMENT_DURATION_SEC: float = 600.0
    MAX_ACCURACY_M: float = 50.0
    # Drop segments where the phone reported speed=0 for almost every point
    # even though the bus was clearly moving (broken speed sensor).
    DROP_BROKEN_SPEED_SEGMENTS: bool = True
    # Older app versions (before Sep 2026) often logged speed=0. Instead of
    # dropping those trips, rebuild speed from consecutive GPS positions.
    # When True, DROP_BROKEN_SPEED_SEGMENTS only applies if this is False.
    DERIVE_MISSING_SPEED: bool = True
    # Reject legs whose GPS 'teleports' (consecutive fixes implying > 130 km/h)
    # more often than this fraction of steps: replayed/simulated or corrupt data.
    MAX_TELEPORT_FRACTION: float = 0.01
    # Take one training sample every N seconds of a journey.
    SAMPLE_EVERY_SEC: float = 10.0
    # Accuracy value fed to the model. The live server currently always feeds
    # 3.0 m (see eta_service.predict_eta_with_ml), so training uses the same
    # value to avoid training/serving skew. Set to None to use logged accuracy.
    SERVING_ACCURACY_M: float = 3.0
    MAX_LABEL_ETA_SEC: float = 3600.0
    # If the bus never enters the 100 m arrival radius (GPS gap), accept the
    # closest approach as the arrival when it is within this distance.
    ARRIVAL_FALLBACK_RADIUS_M: float = 150.0
    # Buses whose number starts with this prefix are simulated demo buses and
    # are excluded unless --include-simulated is used.
    SIMULATED_BUS_PREFIX: str = "SIM-"

    # ---------------- gates: is there enough data? ----------------
    MIN_NEW_JOURNEYS: int = 3
    MIN_TRAIN_SAMPLES: int = 500
    MIN_HOLDOUT_JOURNEYS: int = 2
    MIN_HOLDOUT_SAMPLES: int = 150

    # ---------------- training ----------------
    VALIDATION_FRACTION: float = 0.15
    FINETUNE_LR: float = 1e-4
    FINETUNE_EPOCHS: int = 30
    SCRATCH_LR: float = 1e-3
    SCRATCH_EPOCHS: int = 100
    BATCH_SIZE: int = 64
    EARLY_STOP_PATIENCE: int = 8
    RANDOM_SEED: int = 42
    TF_THREADS: int = 2  # keep the web server responsive while training

    # ---------------- promotion rule ----------------
    # Challenger MAE must be at least this much better (relative).
    MIN_RELATIVE_IMPROVEMENT: float = 0.02
    # Journey-level block bootstrap: required probability that the
    # challenger is truly better than the champion.
    MIN_BOOTSTRAP_WIN_PROB: float = 0.90
    BOOTSTRAP_ROUNDS: int = 2000
    # Guardrails: challenger must not be much worse on the tail or for any
    # direction, even if average MAE improves.
    MAX_P90_DEGRADATION: float = 0.05
    MAX_DIRECTION_DEGRADATION: float = 0.10
    # A model whose predictions barely vary has collapsed.
    MIN_PREDICTION_STD_SEC: float = 5.0

    # ---------------- housekeeping ----------------
    KEEP_REJECTED_VERSIONS: int = 3

    # ---------------- honest ETA ranges (conformal prediction) ----------------
    # Target share of real arrivals that must fall inside the shown range.
    ETA_RANGE_COVERAGE: float = 0.90

    def to_dict(self):
        return asdict(self)


def load_config(**overrides) -> RetrainConfig:
    cfg = RetrainConfig()
    try:
        from django.conf import settings

        user = getattr(settings, "TRACKWAY_RETRAIN", {}) or {}
    except Exception:
        user = {}
    for source in (user, overrides):
        for key, value in source.items():
            if value is None:
                continue
            if not hasattr(cfg, key):
                raise ValueError(f"Unknown retraining setting: {key}")
            setattr(cfg, key, value)
    return cfg
