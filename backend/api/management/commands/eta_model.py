"""
Inspect and manage ETA model versions.

    python manage.py eta_model status              # active model + recent runs
    python manage.py eta_model versions            # all versions
    python manage.py eta_model rollback            # go back to the previous model
    python manage.py eta_model rollback --to v5-base
    python manage.py eta_model promote <version>   # manual promotion
    python manage.py eta_model export results.csv  # weekly results table (for the paper)
    python manage.py eta_model selftest            # check TensorFlow training works (changes nothing)
"""

import csv

from django.core.management.base import BaseCommand, CommandError

from api.ml_pipeline.registry import ModelRegistry


def _fmt(v, suffix="s"):
    return "-" if v is None else f"{v:.1f}{suffix}"


class Command(BaseCommand):
    help = "Show, roll back or promote ETA model versions."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["status", "versions", "rollback", "promote", "export", "selftest"])
        parser.add_argument("target", nargs="?", help="version id (promote) or output file (export)")
        parser.add_argument("--to", dest="to_version", default=None, help="rollback target version")
        parser.add_argument("--last", type=int, default=8, help="runs to show in status")

    def handle(self, *args, **o):
        reg = ModelRegistry()
        action = o["action"]

        if action == "status":
            a = reg.get_active()
            self.stdout.write(self.style.SUCCESS(f"Active model: {a['version']}"
                                                 + ("  (original V5)" if a.get("fallback") else "")))
            if a.get("activated_at"):
                self.stdout.write(f"  activated {a['activated_at']}  (previous: {a.get('previous_version')})")
            runs = reg.runs()[-o["last"]:]
            if not runs:
                self.stdout.write("No retraining runs yet.")
            for r in runs:
                h = r.get("holdout") or {}
                ch = (h.get("champion") or {}).get("mae_sec")
                cl = (h.get("challenger") or {}).get("mae_sec")
                self.stdout.write(
                    f"  {r.get('run_at')}  {r.get('status'):<15} champion {r.get('champion_version')} "
                    f"MAE {_fmt(ch)}  vs challenger {_fmt(cl)}"
                    + (f"  - {r['reason']}" if r.get("reason") else "")
                )

        elif action == "versions":
            active = reg.get_active()["version"]
            for c in reg.list_versions():
                mark = "*" if c["version"] == active else " "
                mae = ((c.get("holdout") or {}).get("challenger") or {}).get("mae_sec")
                self.stdout.write(f"{mark} {c['version']:<24} {c.get('status', ''):<10} "
                                  f"{c.get('strategy', ''):<13} holdout MAE {_fmt(mae)}")

        elif action == "rollback":
            rec = reg.rollback(o["to_version"])
            self.stdout.write(self.style.SUCCESS(f"Active model is now {rec['version']} "
                                                 "(the server switches within a minute)."))

        elif action == "promote":
            if not o["target"]:
                raise CommandError("Give the version id to promote.")
            rec = reg.set_active(o["target"], reason="manual promotion")
            self.stdout.write(self.style.SUCCESS(f"Active model is now {rec['version']}."))

        elif action == "export":
            path = o["target"] or "retraining_results.csv"
            cols = ["run_at", "status", "champion_version", "challenger_version", "challenger_strategy",
                    "new_trips", "train_samples", "holdout_samples", "holdout_trips",
                    "champion_mae", "challenger_mae", "champion_p90", "challenger_p90",
                    "improvement_pct", "bootstrap_win_prob", "ci95_low", "ci95_high", "wilcoxon_p",
                    "range_coverage_target", "range_observed_coverage", "reason"]
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(cols)
                for r in reg.runs():
                    h = r.get("holdout") or {}
                    a, b = h.get("champion") or {}, h.get("challenger") or {}
                    boot = h.get("bootstrap") or {}
                    d = r.get("decision") or {}
                    s = r.get("split") or {}
                    ci = boot.get("mae_diff_ci95_sec") or [None, None]
                    w.writerow([
                        r.get("run_at"), r.get("status"), r.get("champion_version"),
                        r.get("challenger_version"), r.get("challenger_strategy"),
                        s.get("new_trips_this_week"), s.get("train_samples"), s.get("holdout_samples"),
                        s.get("holdout_trips"), a.get("mae_sec"), b.get("mae_sec"),
                        a.get("p90_ae_sec"), b.get("p90_ae_sec"),
                        None if d.get("relative_improvement") is None else round(d["relative_improvement"] * 100, 2),
                        boot.get("win_probability"), ci[0], ci[1], d.get("wilcoxon_p"),
                        (r.get("calibration") or {}).get("coverage_target"),
                        (r.get("calibration") or {}).get("observed_coverage_last_week"),
                        r.get("reason"),
                    ])
            self.stdout.write(self.style.SUCCESS(f"Wrote {path}"))

        elif action == "selftest":
            self._selftest(reg)

    def _selftest(self, reg):
        """Runs every TensorFlow step of the weekly job on one simulated trip:
        load the active model, predict, warm-start and from-scratch training
        (1 epoch each), save, reload and compare. Changes nothing."""
        import shutil
        import tempfile

        import numpy as np
        import pandas as pd

        from api.ml_pipeline.config import load_config
        from api.ml_pipeline.dataset import build_dataset, load_stops
        from api.ml_pipeline.simulator import RouteSimulator, Scenario
        from api.ml_pipeline.trainer import KerasBackend

        cfg = load_config(FINETUNE_EPOCHS=1, SCRATCH_EPOCHS=1, EARLY_STOP_PATIENCE=1,
                          MIN_SEGMENT_DURATION_SEC=300)
        stops = load_stops()
        rng = np.random.default_rng(0)
        trip = RouteSimulator(stops).simulate_trip(pd.Timestamp("2026-01-05 02:00", tz="UTC"),
                                                   "forward", Scenario(), rng)
        trip = trip[trip["time"] <= trip["time"].iloc[0] + pd.Timedelta(minutes=20)]
        trip["journey_id"], trip["bus_id"] = 1, 1
        ds = build_dataset(trip, stops, cfg)
        if len(ds) < 20:
            raise CommandError(f"Only {len(ds)} samples built from the simulated trip")
        self.stdout.write(f"1/5 built {len(ds)} samples of shape {ds.X.shape[1:]}")

        backend = KerasBackend(cfg)
        active = reg.get_active()
        model, scaler = backend.load(active["model_path"], active["scaler_path"])
        pred = backend.predict(model, scaler, ds.X)
        self.stdout.write(f"2/5 active model {active['version']}: MAE on simulated trip "
                          f"{np.abs(pred - ds.y).mean():.1f}s")

        half = len(ds) // 2
        m1, s1, _ = backend.train_warm_start(active["model_path"], scaler,
                                             ds.X[:half], ds.y[:half], ds.X[half:], ds.y[half:])
        self.stdout.write("3/5 warm-start training OK")
        m2, s2, _ = backend.train_from_scratch(active["model_path"],
                                               ds.X[:half], ds.y[:half], ds.X[half:], ds.y[half:])
        self.stdout.write("4/5 from-scratch training OK")

        tmp = tempfile.mkdtemp(prefix="trackway_selftest_")
        try:
            backend.save(m2, s2, tmp)
            import os
            m3, s3 = backend.load(os.path.join(tmp, "model.keras"), os.path.join(tmp, "scaler.joblib"))
            a = backend.predict(m2, s2, ds.X)
            b = backend.predict(m3, s3, ds.X)
            if not np.allclose(a, b, atol=0.5):
                raise CommandError("Saved model does not reproduce its predictions")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.stdout.write(self.style.SUCCESS("5/5 save/reload OK - TensorFlow retraining path works."))
