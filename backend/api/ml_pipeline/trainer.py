"""
Keras training backend: builds the two challengers.

  A) warm-start: continue training the current champion on old + new data
     with a small learning rate (keeps the champion's scaler).
  B) from-scratch: same V5 architecture, fresh weights and a freshly fitted
     scaler.

Whichever does better on the validation trips becomes the challenger. The
holdout trips are never used for this choice, so the final comparison
against the champion stays unbiased.
"""

import logging
import os
from typing import Tuple

import numpy as np

logger = logging.getLogger("trackway.retrain")

# Same indices as live_eta_predictor_v5.CONTINUOUS_INDICES_V5
CONTINUOUS_INDICES = [0, 1, 2, 3, 4, 5, 16]


def scale_sequences(X: np.ndarray, scaler) -> np.ndarray:
    """Vectorised version of LiveETAPredictorV5._scale_sequence."""
    X = np.asarray(X, dtype=np.float32).copy()
    if len(X) == 0:
        return X
    n, t, f = X.shape
    cont = X[:, :, CONTINUOUS_INDICES].reshape(-1, len(CONTINUOUS_INDICES))
    X[:, :, CONTINUOUS_INDICES] = scaler.transform(cont).reshape(n, t, len(CONTINUOUS_INDICES))
    return X


def fit_scaler(X: np.ndarray):
    from sklearn.preprocessing import StandardScaler

    scaler = StandardScaler()
    scaler.fit(X[:, :, CONTINUOUS_INDICES].reshape(-1, len(CONTINUOUS_INDICES)))
    return scaler


class KerasBackend:
    name = "keras"

    def __init__(self, cfg):
        self.cfg = cfg
        os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
        import tensorflow as tf

        self.tf = tf
        try:
            tf.config.threading.set_intra_op_parallelism_threads(cfg.TF_THREADS)
            tf.config.threading.set_inter_op_parallelism_threads(cfg.TF_THREADS)
        except RuntimeError:
            pass  # already initialised (e.g. inside the web process)

    # ------------------------------------------------------------ io
    def load(self, model_path: str, scaler_path: str):
        import joblib

        return self.tf.keras.models.load_model(model_path), joblib.load(scaler_path)

    def save(self, model, scaler, directory: str) -> Tuple[str, str]:
        import joblib

        os.makedirs(directory, exist_ok=True)
        model_path = os.path.join(directory, "model.keras")
        scaler_path = os.path.join(directory, "scaler.joblib")
        model.save(model_path)
        joblib.dump(scaler, scaler_path)
        return model_path, scaler_path

    def predict(self, model, scaler, X: np.ndarray) -> np.ndarray:
        if len(X) == 0:
            return np.zeros(0, dtype=np.float32)
        out = model.predict(scale_sequences(X, scaler), batch_size=512, verbose=0).reshape(-1)
        return np.maximum(out, 0.0)

    # ------------------------------------------------------------ training
    def _callbacks(self):
        tf = self.tf
        return [
            tf.keras.callbacks.EarlyStopping(monitor="val_loss", patience=self.cfg.EARLY_STOP_PATIENCE,
                                             restore_best_weights=True),
            tf.keras.callbacks.ReduceLROnPlateau(monitor="val_loss", factor=0.5,
                                                 patience=max(2, self.cfg.EARLY_STOP_PATIENCE // 2),
                                                 min_lr=1e-6),
        ]

    def _fit(self, model, lr, epochs, Xtr, ytr, Xva, yva):
        tf = self.tf
        model.compile(
            optimizer=tf.keras.optimizers.Adam(learning_rate=lr),
            loss=tf.keras.losses.Huber(),
            metrics=[tf.keras.metrics.MeanAbsoluteError(name="mae")],
        )
        hist = model.fit(Xtr, ytr, validation_data=(Xva, yva), epochs=epochs,
                         batch_size=self.cfg.BATCH_SIZE, callbacks=self._callbacks(),
                         shuffle=True, verbose=0)
        return {"epochs_run": len(hist.history.get("loss", [])),
                "best_val_loss": float(min(hist.history.get("val_loss", [np.nan])))}

    def train_warm_start(self, champion_model_path, champion_scaler, Xtr, ytr, Xva, yva):
        self.tf.keras.utils.set_random_seed(self.cfg.RANDOM_SEED)
        model = self.tf.keras.models.load_model(champion_model_path)
        info = self._fit(model, self.cfg.FINETUNE_LR, self.cfg.FINETUNE_EPOCHS,
                         scale_sequences(Xtr, champion_scaler), ytr,
                         scale_sequences(Xva, champion_scaler), yva)
        return model, champion_scaler, info

    def train_from_scratch(self, champion_model_path, Xtr, ytr, Xva, yva):
        self.tf.keras.utils.set_random_seed(self.cfg.RANDOM_SEED)
        template = self.tf.keras.models.load_model(champion_model_path)
        model = self.tf.keras.models.clone_model(template)  # same architecture, new weights
        scaler = fit_scaler(Xtr)
        info = self._fit(model, self.cfg.SCRATCH_LR, self.cfg.SCRATCH_EPOCHS,
                         scale_sequences(Xtr, scaler), ytr, scale_sequences(Xva, scaler), yva)
        return model, scaler, info
