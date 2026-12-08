"""
Model registry for versioned models on disk, with an atomic "active" pointer.

ml_models/
  eta_lstm_v5.keras, feature_scaler_v5.joblib   <- original model, never touched
  registry/
    active.json            <- which version the server serves right now
    promotions.jsonl       <- every promotion / rollback (audit trail)
    runs.jsonl             <- every weekly run report (results for the paper)
    versions/<version_id>/ model.keras, scaler.joblib, card.json
    feature_cache/         <- replayed trips (speed-up only, safe to delete)

The server reads active.json. If that file is missing, broken or points at
files that don't exist, the server falls back to the original V5 model, so
the retraining system can never take the live app down.
"""

import json
import os
import shutil
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from .config import BASE_MODEL_PATH, BASE_SCALER_PATH, ML_MODELS_DIR, REGISTRY_DIR

BASE_VERSION = "v5-base"
ACTIVE_FILE = "active.json"


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_json(path: str, data) -> None:
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)  # atomic on both Linux and Windows


def _append_jsonl(path: str, data) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(data, default=str) + "\n")


def _read_jsonl(path: str) -> List[Dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    return out


class ModelRegistry:
    def __init__(self, root: str = REGISTRY_DIR, models_dir: str = ML_MODELS_DIR,
                 base_model: str = BASE_MODEL_PATH, base_scaler: str = BASE_SCALER_PATH):
        self.root = root
        self.models_dir = models_dir
        self.base_model = base_model
        self.base_scaler = base_scaler
        self.versions_dir = os.path.join(root, "versions")
        self.active_path = os.path.join(root, ACTIVE_FILE)
        self.promotions_log = os.path.join(root, "promotions.jsonl")
        self.runs_log = os.path.join(root, "runs.jsonl")
        self.cache_dir = os.path.join(root, "feature_cache")

    def ensure(self):
        os.makedirs(self.versions_dir, exist_ok=True)

    # ------------------------------------------------------------ paths
    def _rel(self, path):
        return os.path.relpath(path, self.models_dir).replace("\\", "/")

    def _abs(self, rel):
        return os.path.normpath(os.path.join(self.models_dir, rel))

    def version_dir(self, version_id: str) -> str:
        return os.path.join(self.versions_dir, version_id)

    def version_paths(self, version_id: str) -> Dict[str, str]:
        if version_id == BASE_VERSION:
            return {"model_path": self.base_model, "scaler_path": self.base_scaler}
        d = self.version_dir(version_id)
        return {"model_path": os.path.join(d, "model.keras"),
                "scaler_path": os.path.join(d, "scaler.joblib")}

    # ------------------------------------------------------------ active
    def base_active(self) -> Dict:
        return {"version": BASE_VERSION, "model_path": self.base_model,
                "scaler_path": self.base_scaler, "fallback": True}

    def get_active(self) -> Dict:
        """Never raises. Falls back to the original V5 model."""
        try:
            with open(self.active_path, encoding="utf-8") as f:
                data = json.load(f)
            model_path = self._abs(data["model_path"])
            scaler_path = self._abs(data["scaler_path"])
            if os.path.exists(model_path) and os.path.exists(scaler_path):
                data["model_path"] = model_path
                data["scaler_path"] = scaler_path
                data["fallback"] = False
                return data
        except Exception:
            pass
        return self.base_active()

    def active_mtime(self) -> Optional[float]:
        try:
            return os.path.getmtime(self.active_path)
        except OSError:
            return None

    def set_active(self, version_id: str, reason: str, metrics: Optional[Dict] = None,
                   action: str = "promote") -> Dict:
        self.ensure()
        paths = self.version_paths(version_id)
        for p in paths.values():
            if not os.path.exists(p):
                raise FileNotFoundError(p)
        previous = self.get_active()["version"]
        record = {
            "version": version_id,
            "model_path": self._rel(paths["model_path"]),
            "scaler_path": self._rel(paths["scaler_path"]),
            "activated_at": _now_iso(),
            "previous_version": previous,
            "reason": reason,
            "holdout_metrics": metrics,
        }
        _atomic_write_json(self.active_path, record)
        _append_jsonl(self.promotions_log, {"action": action, "from": previous, "to": version_id,
                                            "at": record["activated_at"], "reason": reason})
        self._set_status(previous, "retired")
        self._set_status(version_id, "active")
        return record

    def rollback(self, to_version: Optional[str] = None) -> Dict:
        current = self.get_active()["version"]
        if to_version is None:
            to_version = self.get_active().get("previous_version") or BASE_VERSION
            if to_version == current:
                to_version = BASE_VERSION
        return self.set_active(to_version, reason=f"manual rollback from {current}", action="rollback")

    # ------------------------------------------------------------ versions
    def new_version_id(self) -> str:
        base = "v5-r" + datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        vid, i = base, 1
        while os.path.exists(self.version_dir(vid)):
            i += 1
            vid = f"{base}-{i}"
        return vid

    def write_card(self, version_id: str, card: Dict) -> None:
        d = self.version_dir(version_id)
        os.makedirs(d, exist_ok=True)
        _atomic_write_json(os.path.join(d, "card.json"), card)

    def read_card(self, version_id: str) -> Dict:
        if version_id == BASE_VERSION:
            return {"version": BASE_VERSION, "status": "base",
                    "note": "original V5 model trained in Colab"}
        try:
            with open(os.path.join(self.version_dir(version_id), "card.json"), encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {"version": version_id, "status": "unknown"}

    def _set_status(self, version_id: str, status: str):
        if version_id == BASE_VERSION or not os.path.isdir(self.version_dir(version_id)):
            return
        card = self.read_card(version_id)
        card["status"] = status
        card[f"{status}_at"] = _now_iso()
        self.write_card(version_id, card)

    def list_versions(self) -> List[Dict]:
        out = [self.read_card(BASE_VERSION)]
        if os.path.isdir(self.versions_dir):
            for vid in sorted(os.listdir(self.versions_dir)):
                if os.path.isdir(self.version_dir(vid)):
                    out.append(self.read_card(vid))
        return out

    def cleanup_rejected(self, keep: int = 3) -> List[str]:
        """Delete the files of old rejected challengers (their card stays in runs.jsonl)."""
        rejected = [c for c in self.list_versions() if c.get("status") == "rejected"]
        removed = []
        for card in rejected[:-keep] if keep else rejected:
            shutil.rmtree(self.version_dir(card["version"]), ignore_errors=True)
            removed.append(card["version"])
        return removed

    # ------------------------------------------------------------ run log
    def log_run(self, report: Dict) -> None:
        self.ensure()
        _append_jsonl(self.runs_log, report)

    def runs(self) -> List[Dict]:
        return _read_jsonl(self.runs_log)

    def promotions(self) -> List[Dict]:
        return _read_jsonl(self.promotions_log)

    # ------------------------------------------------------------ lock
    def lock(self, stale_after_sec: int = 6 * 3600):
        return _RunLock(os.path.join(self.root, "retrain.lock"), stale_after_sec)


class _RunLock:
    """Stops two retraining runs overlapping (works on Linux and Windows)."""

    def __init__(self, path, stale_after_sec):
        self.path = path
        self.stale = stale_after_sec
        self.fd = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if os.path.exists(self.path) and time.time() - os.path.getmtime(self.path) > self.stale:
            os.remove(self.path)
        try:
            self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise RuntimeError(
                f"Another retraining run is in progress (lock file {self.path}). "
                "If you're sure none is running, delete that file."
            )
        os.write(self.fd, f"{os.getpid()} {_now_iso()}".encode())
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        try:
            os.remove(self.path)
        except OSError:
            pass
        return False
