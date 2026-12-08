"""
Generate realistic simulated bus trips for demos and experiments.

    python manage.py simulate_gps_journeys --weeks 3 --trips-per-day 4 --drift
    python manage.py retrain_eta_model --include-simulated
    python manage.py simulate_gps_journeys --clear

Data goes to a separate bus "SIM-001", which normal retraining ignores.
--drift adds a roadwork slow zone and longer dwell times to the most recent
week only, so you can show the pipeline noticing the change and adapting.
"""

import numpy as np
import pandas as pd
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from api.ml_pipeline.config import load_config
from api.ml_pipeline.dataset import load_stops
from api.ml_pipeline.simulator import RouteSimulator, Scenario
from api.models import Bus, GPSLog, Route


class Command(BaseCommand):
    help = "Create simulated GPS trips on bus SIM-001 (for demos/experiments)."

    def add_arguments(self, parser):
        parser.add_argument("--weeks", type=int, default=3)
        parser.add_argument("--trips-per-day", type=int, default=4)
        parser.add_argument("--drift", action="store_true",
                            help="Roadwork slow zone (km 10-25) + crowding in the most recent week.")
        parser.add_argument("--seed", type=int, default=7)
        parser.add_argument("--clear", action="store_true", help="Delete all simulated data and exit.")

    def handle(self, *args, **o):
        cfg = load_config()
        bus_number = f"{cfg.SIMULATED_BUS_PREFIX}001"
        if o["clear"]:
            n, _ = GPSLog.objects.filter(bus__bus_number__startswith=cfg.SIMULATED_BUS_PREFIX).delete()
            Bus.objects.filter(bus_number__startswith=cfg.SIMULATED_BUS_PREFIX).delete()
            self.stdout.write(self.style.SUCCESS(f"Deleted {n} simulated rows."))
            return

        route = Route.objects.first()
        if route is None:
            raise CommandError("Create a Route first (e.g. python manage.py seed_data).")
        bus, _ = Bus.objects.get_or_create(
            bus_number=bus_number,
            defaults={"bus_name": "Simulated bus", "route": route, "status": "Inactive"},
        )

        rng = np.random.default_rng(o["seed"])
        sim = RouteSimulator(load_stops())
        now = pd.Timestamp(timezone.now())
        start_day = (now - pd.Timedelta(weeks=o["weeks"])).normalize()
        drift_from = now - pd.Timedelta(days=7)
        normal = Scenario()
        drift = Scenario(slow_zone=(10.0, 25.0, 0.45), dwell_mean_sec=40.0)

        total = 0
        day = start_day
        while day < now.normalize():
            t = day + pd.Timedelta(hours=0, minutes=30)  # 06:00 IST
            for k in range(o["trips_per_day"]):
                if t >= now:
                    break
                scen = drift if (o["drift"] and t >= drift_from) else normal
                direction = "forward" if k % 2 == 0 else "return"
                df = sim.simulate_trip(t, direction, scen, rng)
                df = df[df["time"] < now]
                rows = [
                    GPSLog(bus=bus, journey=None, latitude=r.latitude, longitude=r.longitude,
                           speed=r.speed_kmh, accuracy=r.accuracy,
                           captured_at=r.time.to_pydatetime(), received_at=r.time.to_pydatetime(),
                           timestamp=r.time.to_pydatetime())
                    for r in df.itertuples()
                ]
                with transaction.atomic():
                    GPSLog.objects.bulk_create(rows, batch_size=2000)
                total += len(rows)
                t = df["time"].iloc[-1] + pd.Timedelta(minutes=int(rng.integers(15, 40)))
            self.stdout.write(f"  {day.date()}: done ({total} points so far)")
            day += pd.Timedelta(days=1)
        self.stdout.write(self.style.SUCCESS(f"Created {total} simulated GPS points on {bus_number}."))
