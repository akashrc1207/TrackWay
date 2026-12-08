"""
Weekly self-retraining of the V5 ETA model (champion vs challenger).

    python manage.py retrain_eta_model              # normal weekly run
    python manage.py retrain_eta_model --dry-run    # train + compare, change nothing
    python manage.py retrain_eta_model --include-simulated   # demo with SIM- buses

Scheduled by cron every Sunday 02:00 IST (see scripts/weekly_retrain.sh).
"""

import json

from django.core.management.base import BaseCommand

from api.ml_pipeline.config import load_config
from api.ml_pipeline.pipeline import run_retraining


class Command(BaseCommand):
    help = "Retrain the ETA model on recent GPS data and promote it only if it beats the active model."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Train and compare, but never change the active model.")
        parser.add_argument("--include-simulated", action="store_true",
                            help="Also use simulated buses (bus number starting with SIM-).")
        parser.add_argument("--no-cache", action="store_true",
                            help="Re-replay every trip instead of using the feature cache.")
        parser.add_argument("--as-of", default=None,
                            help="Pretend 'now' is this ISO time (for experiments).")
        parser.add_argument("--min-new-trips", type=int, default=None)
        parser.add_argument("--json", action="store_true", help="Print the full run report as JSON.")

    def handle(self, *args, **opts):
        cfg = load_config(MIN_NEW_JOURNEYS=opts["min_new_trips"])
        report = run_retraining(
            cfg=cfg,
            dry_run=opts["dry_run"],
            include_simulated=opts["include_simulated"],
            use_cache=not opts["no_cache"],
            now=opts["as_of"],
            progress=lambda m: self.stdout.write(m),
        )
        if opts["json"]:
            self.stdout.write(json.dumps(report, indent=2, default=str))
        status = report["status"]
        style = {"promoted": self.style.SUCCESS, "failed": self.style.ERROR}.get(status, self.style.WARNING)
        self.stdout.write(style(f"Result: {status} ({report['duration_sec']}s)"))
        if status == "failed":
            raise SystemExit(1)
