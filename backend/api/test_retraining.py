"""
Tests for the weekly self-retraining pipeline.

They use a small scikit-learn stand-in instead of TensorFlow, so they are
fast and check the pipeline logic (labelling, splitting, statistics,
registry, promotion, rollback), not the LSTM itself.

    python manage.py test api.test_retraining
"""

import os
import shutil
import tempfile
import unittest

from django.test import SimpleTestCase

from api.ml_pipeline.registry import BASE_VERSION, ModelRegistry

try:  # the ML stack is optional on a dev PC; tests skip cleanly without it
    import joblib
    import numpy as np
    import pandas as pd
    import sklearn  # noqa: F401

    from api.ml_pipeline.calibration import (
        fit_calibration, interval_seconds, load_calibration, observed_coverage,
    )
    from api.ml_pipeline.config import RetrainConfig
    from api.ml_pipeline.dataset import (
        LiveETAPredictorV5, _CaptureModel, _IdentityScaler, _observe_only,
        build_dataset, load_stops,
    )
    from api.ml_pipeline.evaluation import block_bootstrap, decide_promotion, regression_metrics
    from api.ml_pipeline.pipeline import run_retraining
    from api.ml_pipeline.simulator import RouteSimulator, Scenario
    from api.ml_pipeline.trainer import fit_scaler, scale_sequences

    HAVE_ML = True
    STOPS = load_stops()
except ImportError:  # pragma: no cover
    HAVE_ML = False
    STOPS = None

needs_ml = unittest.skipUnless(HAVE_ML, "numpy/pandas/scikit-learn not installed")
_SIM = None


def sim():
    global _SIM
    if _SIM is None:
        _SIM = RouteSimulator(STOPS)
    return _SIM


def short_trip(start, direction, scenario, rng, minutes=20):
    df = sim().simulate_trip(pd.Timestamp(start, tz="UTC"), direction, scenario, rng)
    return df[df["time"] <= df["time"].iloc[0] + pd.Timedelta(minutes=minutes)]


def _feats(X):
    return np.concatenate([X[:, -1, :], X.mean(axis=1)], axis=1)


class FakeBackend:
    """Same interface as trainer.KerasBackend, using Ridge regression."""

    def __init__(self, cfg=None):
        self.cfg = cfg

    def load(self, mp, sp):
        return joblib.load(mp), joblib.load(sp)

    def save(self, m, s, d):
        os.makedirs(d, exist_ok=True)
        joblib.dump(m, os.path.join(d, "model.keras"))
        joblib.dump(s, os.path.join(d, "scaler.joblib"))

    def predict(self, m, s, X):
        if len(X) == 0:
            return np.zeros(0)
        return np.maximum(m.predict(_feats(scale_sequences(X, s))), 0)

    def train_warm_start(self, mp, s, Xtr, ytr, Xva, yva):
        from sklearn.linear_model import Ridge
        return Ridge(alpha=10).fit(_feats(scale_sequences(Xtr, s)), ytr), s, {}

    def train_from_scratch(self, mp, Xtr, ytr, Xva, yva):
        from sklearn.linear_model import Ridge
        s = fit_scaler(Xtr)
        return Ridge(alpha=1).fit(_feats(scale_sequences(Xtr, s)), ytr), s, {}


@needs_ml
class ReplayConsistencyTests(SimpleTestCase):
    def test_fast_replay_matches_live_predictor(self):
        """Skipping feature builds between samples must not change features."""
        rng = np.random.default_rng(0)
        trip = short_trip("2026-09-01 02:00", "forward", Scenario(), rng, minutes=6)
        trip["speed_mps"] = trip["speed_kmh"] / 3.6

        full = LiveETAPredictorV5(_CaptureModel(), _IdentityScaler(), STOPS, "forward")
        fast = LiveETAPredictorV5(_CaptureModel(), _IdentityScaler(), STOPS, "forward")
        compared = 0
        for i, r in enumerate(trip.itertuples()):
            a = full.update(r.time, r.latitude, r.longitude, r.speed_mps, 3.0)
            if i % 7 == 0:
                b = fast.update(r.time, r.latitude, r.longitude, r.speed_mps, 3.0)
                if a["status"] == "prediction":
                    self.assertEqual(b["status"], "prediction")
                    np.testing.assert_allclose(full.model.last, fast.model.last, rtol=1e-6)
                    compared += 1
            else:
                _observe_only(fast, r.time, r.latitude, r.longitude, r.speed_mps, 3.0)
        self.assertGreater(compared, 5)

    def test_labels_are_positive_and_decrease_towards_stop(self):
        rng = np.random.default_rng(1)
        trip = short_trip("2026-09-01 02:00", "forward", Scenario(), rng, minutes=15)
        trip["journey_id"], trip["bus_id"] = 1, 1
        ds = build_dataset(trip, STOPS, RetrainConfig(MIN_SEGMENT_DURATION_SEC=300))
        self.assertGreater(len(ds), 20)
        self.assertEqual(ds.X.shape[1:], (13, 17))
        self.assertTrue((ds.y >= 0).all())
        first_stop = ds.meta["next_stop_number"] == ds.meta["next_stop_number"].iloc[0]
        ys = ds.y[first_stop.to_numpy()]
        self.assertTrue((np.diff(ys) < 0).all())

    def test_frozen_timestamps_are_rejected(self):
        df = pd.DataFrame({
            "journey_id": 8, "bus_id": 1,
            "time": pd.Timestamp("2026-08-11 09:28", tz="UTC"),
            "latitude": np.linspace(12.03, 12.09, 300), "longitude": 75.36,
            "speed_kmh": 35.0, "accuracy": 5.0,
        })
        ds = build_dataset(df, STOPS, RetrainConfig())
        self.assertEqual(len(ds), 0)


@needs_ml
class EvaluationTests(SimpleTestCase):
    def setUp(self):
        self.cfg = RetrainConfig()

    def _case(self, champ_err, chal_err, trips=10, per=30, seed=0):
        rng = np.random.default_rng(seed)
        y = rng.uniform(50, 600, trips * per)
        groups = np.repeat(np.arange(trips), per)
        a = y + rng.normal(0, champ_err, len(y))
        b = y + rng.normal(0, chal_err, len(y))
        meta = pd.DataFrame({"direction": np.where(groups % 2, "forward", "return")})
        ma, mb = regression_metrics(y, a, meta), regression_metrics(y, b, meta)
        boot = block_bootstrap(np.abs(y - a), np.abs(y - b), groups, rounds=500)
        return decide_promotion(ma, mb, boot, self.cfg)

    def test_clearly_better_challenger_is_promoted(self):
        self.assertTrue(self._case(80, 40)["promote"])

    def test_equal_models_keep_champion(self):
        self.assertFalse(self._case(60, 60)["promote"])

    def test_worse_challenger_is_rejected(self):
        self.assertFalse(self._case(40, 80)["promote"])

    def test_collapsed_model_is_rejected(self):
        y = np.linspace(10, 500, 200)
        meta = pd.DataFrame({"direction": ["forward"] * 200})
        ma = regression_metrics(y, y + 100, meta)
        mb = regression_metrics(y, np.full(200, 250.0), meta)
        boot = {"win_probability": 1.0, "rounds": 1}
        d = decide_promotion(ma, mb, boot, self.cfg)
        self.assertFalse(d["promote"])
        self.assertFalse(d["checks"][0]["passed"])


@needs_ml
class CalibrationTests(SimpleTestCase):
    """Honest ETA ranges (split conformal prediction)."""

    def _data(self, n, seed):
        rng = np.random.default_rng(seed)
        pred = rng.uniform(30, 1200, n)
        true = pred + rng.normal(0, 0.15 * pred + 20, n)
        return np.maximum(true, 0), pred

    def test_ranges_cover_about_90_percent_of_new_data(self):
        y_cal, p_cal = self._data(2000, 1)
        calib = fit_calibration(y_cal, p_cal, coverage=0.9, model_version="m")
        y_new, p_new = self._data(4000, 2)
        cov = observed_coverage(calib, y_new, p_new)
        self.assertGreater(cov, 0.87)
        self.assertLess(cov, 0.94)

    def test_range_contains_prediction_and_grows_with_eta(self):
        y, p = self._data(1000, 3)
        calib = fit_calibration(y, p)
        lo1, hi1 = interval_seconds(calib, 120)
        lo2, hi2 = interval_seconds(calib, 900)
        self.assertTrue(lo1 <= 120 <= hi1)
        self.assertTrue(lo2 <= 900 <= hi2)
        self.assertGreater(hi2 - lo2, hi1 - lo1)
        self.assertGreaterEqual(lo1, 0.0)

    def test_small_buckets_fall_back_to_global_quantile(self):
        y, p = self._data(50, 4)
        calib = fit_calibration(y, p)
        self.assertTrue(any(b["pooled"] for b in calib["buckets"]))
        self.assertIsNotNone(interval_seconds(calib, 5000))

    def test_range_text(self):
        from api.services.eta_interval import format_range
        self.assertEqual(format_range(4.2, 7.1), "4\u20138 min")
        self.assertEqual(format_range(0.0, 0.6), "< 1 min")
        self.assertEqual(format_range(3.0, 3.0), "3 min")


class RegistryTests(SimpleTestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        for name in ("base.keras", "base.joblib"):
            open(os.path.join(self.dir, name), "w").close()
        self.reg = ModelRegistry(root=os.path.join(self.dir, "registry"), models_dir=self.dir,
                                 base_model=os.path.join(self.dir, "base.keras"),
                                 base_scaler=os.path.join(self.dir, "base.joblib"))
        self.reg.ensure()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def _version(self):
        vid = self.reg.new_version_id()
        d = self.reg.version_dir(vid)
        os.makedirs(d)
        for n in ("model.keras", "scaler.joblib"):
            open(os.path.join(d, n), "w").close()
        self.reg.write_card(vid, {"version": vid, "status": "candidate"})
        return vid

    def test_defaults_to_base_model(self):
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)

    def test_corrupt_pointer_falls_back_to_base(self):
        with open(self.reg.active_path, "w") as f:
            f.write("{not json")
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)

    def test_missing_files_fall_back_to_base(self):
        vid = self._version()
        self.reg.set_active(vid, "test")
        shutil.rmtree(self.reg.version_dir(vid))
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)

    def test_promote_and_rollback(self):
        vid = self._version()
        self.reg.set_active(vid, "test")
        self.assertEqual(self.reg.get_active()["version"], vid)
        self.assertEqual(self.reg.read_card(vid)["status"], "active")
        self.reg.rollback()
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)
        self.assertEqual(len(self.reg.promotions()), 2)

    def test_lock_prevents_overlapping_runs(self):
        with self.reg.lock():
            with self.assertRaises(RuntimeError):
                with self.reg.lock():
                    pass


@needs_ml
class PipelineTests(SimpleTestCase):
    """End to end: old weeks normal traffic, new week has roadwork (drift)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        rng = np.random.default_rng(3)
        normal = Scenario()
        # congestion in the new week on the whole route (both directions)
        drift = Scenario(cruise_kmh=24.0, dwell_mean_sec=45)
        frames, jid = [], 0

        def add(day, scen):
            nonlocal jid
            for k, d in enumerate(("forward", "return")):
                t = short_trip(f"{day} {2 + 3 * k:02d}:00", d, scen, rng, minutes=25)
                t["journey_id"], t["bus_id"] = jid, 1
                frames.append(t)
                jid += 1

        for day in ("2026-09-01", "2026-09-02", "2026-09-03"):
            add(day, normal)
        cls.old = pd.concat(frames)
        frames.clear()
        for day in ("2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"):
            add(day, drift)
        cls.new = pd.concat(frames)
        cls.now = pd.Timestamp("2026-09-19 12:00", tz="UTC")

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = RetrainConfig(MIN_TRAIN_SAMPLES=100, MIN_HOLDOUT_SAMPLES=50,
                                 MIN_SEGMENT_DURATION_SEC=300, BOOTSTRAP_ROUNDS=500)
        # champion = trained on the old weeks only
        ds = build_dataset(self.old, STOPS, self.cfg)
        s = fit_scaler(ds.X)
        from sklearn.linear_model import Ridge
        m = Ridge(alpha=1).fit(_feats(scale_sequences(ds.X, s)), ds.y)
        joblib.dump(m, os.path.join(self.dir, "base.keras"))
        joblib.dump(s, os.path.join(self.dir, "base.joblib"))
        self.reg = ModelRegistry(root=os.path.join(self.dir, "registry"), models_dir=self.dir,
                                 base_model=os.path.join(self.dir, "base.keras"),
                                 base_scaler=os.path.join(self.dir, "base.joblib"))

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def run_once(self, logs, **kw):
        return run_retraining(self.cfg, FakeBackend(self.cfg), self.reg, logs=logs, now=self.now,
                              progress=lambda m: None, **kw)

    def test_skips_without_new_data(self):
        r = self.run_once(self.old)
        self.assertEqual(r["status"], "skipped")
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)

    def test_dry_run_changes_nothing(self):
        r = self.run_once(pd.concat([self.old, self.new]), dry_run=True)
        self.assertIn(r["status"], ("dry_run_promote", "dry_run_keep"))
        self.assertEqual(self.reg.get_active()["version"], BASE_VERSION)

    def test_drift_week_promotes_challenger(self):
        r = self.run_once(pd.concat([self.old, self.new]))
        self.assertEqual(r["status"], "promoted", r.get("decision"))
        self.assertEqual(self.reg.get_active()["version"], r["challenger_version"])
        self.assertLess(r["holdout"]["challenger"]["mae_sec"], r["holdout"]["champion"]["mae_sec"])
        # holdout trips must be newer than anything trained on
        card = self.reg.read_card(r["challenger_version"])
        self.assertIsNotNone(card["train_data_end"])
        # ETA ranges were calibrated for the newly promoted model
        calib = load_calibration(self.reg.root)
        self.assertEqual(calib["model_version"], r["challenger_version"])
        self.assertIsNotNone(calib["global_q"])
