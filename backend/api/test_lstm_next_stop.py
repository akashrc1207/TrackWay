"""
Tests for the V5 LSTM next-stop fixes (2026-10-30):

* the predictor no longer gets stuck on a stop the bus never passes within
  100 m of (Andikalam, stops 33-36 in the real trips),
* the server tells the predictor which stop is next and rebuilds its 60 s
  window from stored GPS logs,
* the LSTM runs once per /eta request, and stops further along get the LSTM
  next-stop ETA plus the scheduled running time of the road in between.
"""
import os
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pandas as pd
from django.test import SimpleTestCase
from django.utils import timezone

ML_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ml_models")
if ML_DIR not in sys.path:
    sys.path.append(ML_DIR)

from live_eta_predictor_v5 import LiveETAPredictorV5, haversine_live_v5  # noqa: E402
from .services import eta_service  # noqa: E402

STOPS = pd.read_csv(os.path.join(ML_DIR, "bus_stops.csv"))


class _FakeModel:
    def __init__(self, seconds=120.0):
        self.seconds = seconds
        self.calls = 0

    def predict(self, x, verbose=0):
        self.calls += 1
        assert x.shape == (1, 13, 17)
        return np.array([[self.seconds]], dtype=np.float32)


class _IdentityScaler:
    def transform(self, x):
        return x


def _stop(n):
    return STOPS[STOPS.stop_number == n].iloc[0]


def _offset(lat, lon, north_m=0.0, east_m=0.0):
    dlat = north_m / 111_320.0
    dlon = east_m / (111_320.0 * np.cos(np.radians(lat)))
    return lat + dlat, lon + dlon


def _interp(a, b, f):
    return a["latitude"] + (b["latitude"] - a["latitude"]) * f, a["longitude"] + (b["longitude"] - a["longitude"]) * f


class PredictorNextStopTest(SimpleTestCase):

    def _pred(self, direction="forward"):
        return LiveETAPredictorV5(_FakeModel(), _IdentityScaler(), STOPS, direction=direction)

    def test_arrival_radius_still_advances(self):
        p = self._pred()
        s2 = _stop(2)
        p.determine_next_stop(s2["latitude"], s2["longitude"])
        self.assertEqual(p.current_next_stop_number, 3)

    def test_passing_within_150m_without_entering_100m_advances(self):
        p = self._pred()
        p.set_next_stop(3)
        s3, s4 = _stop(3), _stop(4)
        # closest approach 130 m beside the stop, then drive on toward stop 4
        lat, lon = _offset(s3["latitude"], s3["longitude"], east_m=-130)
        p.determine_next_stop(lat, lon)
        self.assertEqual(p.current_next_stop_number, 3)
        lat, lon = _interp(s3, s4, 0.4)
        p.determine_next_stop(lat, lon)
        self.assertEqual(p.current_next_stop_number, 4)

    def test_far_off_road_stop_is_overtaken(self):
        # a stop 1.5 km off the bus's road: never within 150 m
        p = self._pred()
        p.set_next_stop(34)
        s33, s35 = _stop(33), _stop(35)
        for f in (0.1, 0.3, 0.5, 0.7, 0.9):
            lat, lon = _interp(s33, s35, f)
            p.determine_next_stop(lat, lon)
        self.assertGreaterEqual(p.current_next_stop_number, 35)

    def test_reaching_a_stop_several_ahead_jumps_to_it(self):
        p = self._pred()
        p.set_next_stop(33)
        s37 = _stop(37)
        p.determine_next_stop(s37["latitude"], s37["longitude"])
        self.assertEqual(p.current_next_stop_number, 38)

    def test_return_direction_counts_down(self):
        p = self._pred("return")
        s37 = _stop(37)
        p.determine_next_stop(s37["latitude"], s37["longitude"])
        self.assertEqual(p.current_next_stop_number, 36)

    def test_approaching_a_stop_does_not_advance(self):
        p = self._pred()
        p.set_next_stop(10)
        s9, s10 = _stop(9), _stop(10)
        for f in (0.1, 0.3, 0.5, 0.7):
            lat, lon = _interp(s9, s10, f)
            p.determine_next_stop(lat, lon)
        self.assertEqual(p.current_next_stop_number, 10)

    def test_override_and_predict_latest_from_loaded_history(self):
        model = _FakeModel(seconds=90.0)
        p = LiveETAPredictorV5(model, _IdentityScaler(), STOPS, direction="forward")
        s5, s6 = _stop(5), _stop(6)
        t0 = pd.Timestamp("2026-10-30T05:00:00Z")
        rows = []
        for i in range(70):  # 138 s at 2 s spacing
            lat, lon = _interp(s5, s6, 0.05 + 0.006 * i)
            rows.append({"time": t0 + pd.Timedelta(seconds=2 * i), "latitude": lat,
                         "longitude": lon, "speed_mps": 8.0, "accuracy_m": 4.0})
        p.load_history(rows)
        res = p.predict_latest(next_stop_number=6)
        self.assertEqual(res["status"], "prediction")
        self.assertEqual(res["next_stop_number"], 6)
        self.assertAlmostEqual(res["eta_seconds"], 90.0, places=3)
        self.assertEqual(model.calls, 1)


class ServerLstmEtaTest(SimpleTestCase):

    def setUp(self):
        eta_service._V5_PRIMED.clear()
        self.model = _FakeModel(seconds=120.0)  # 2 min to the next stop
        self.predictor = LiveETAPredictorV5(self.model, _IdentityScaler(), STOPS, direction="forward")
        patcher = mock.patch.object(eta_service, "get_v5_predictor", return_value=self.predictor)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _logs(self, a=5, b=6, n=70):
        s5, s6 = _stop(a), _stop(b)
        t0 = timezone.now() - timedelta(seconds=2 * n)
        logs = []
        for i in range(n):
            lat, lon = _interp(s5, s6, 0.05 + 0.006 * i)
            logs.append(SimpleNamespace(latitude=lat, longitude=lon, speed=30.0,
                                        accuracy=5.0, timestamp=t0 + timedelta(seconds=2 * i)))
        return logs

    def test_prime_runs_lstm_once_and_is_reused_for_all_stops(self):
        logs = self._logs()
        entry = eta_service.prime_v5_predictor(9, 0, 6, logs)
        self.assertAlmostEqual(entry["eta_min"], 2.0, places=3)
        last = logs[-1]
        results = {}
        for target in range(6, 20):
            s = _stop(target)
            results[target] = eta_service.predict_eta_with_ml(
                last.latitude, last.longitude, 30.0, s["latitude"], s["longitude"],
                target_stop_order=target, direction_flag=0, bus_id=9, next_stop_order=6,
            )
        self.assertEqual(self.model.calls, 1)
        eta6, engine6 = results[6]
        self.assertEqual(engine6, "V5 Akash Keras LSTM Model")
        self.assertAlmostEqual(eta6, 2.0, delta=0.11)
        # ETAs increase along the route and include the segment running time
        etas = [results[t][0] for t in range(6, 20)]
        self.assertEqual(etas, sorted(etas))
        expected_19 = 2.0 + eta_service._segment_minutes(6, 19)
        self.assertAlmostEqual(results[19][0], expected_19, delta=1.0)

    def test_stop_behind_the_next_stop_does_not_use_lstm(self):
        logs = self._logs()
        eta_service.prime_v5_predictor(9, 0, 6, logs)
        last = logs[-1]
        s5 = _stop(5)
        _, engine = eta_service.predict_eta_with_ml(
            last.latitude, last.longitude, 30.0, s5["latitude"], s5["longitude"],
            target_stop_order=5, direction_flag=0, bus_id=9, next_stop_order=6,
        )
        self.assertNotEqual(engine, "V5 Akash Keras LSTM Model")

    def test_not_enough_history_falls_back_without_error(self):
        logs = self._logs(n=5)  # 10 s only
        entry = eta_service.prime_v5_predictor(9, 0, 6, logs)
        self.assertIsNone(entry["eta_min"])
        s6 = _stop(6)
        eta, engine = eta_service.predict_eta_with_ml(
            logs[-1].latitude, logs[-1].longitude, 30.0, s6["latitude"], s6["longitude"],
            target_stop_order=6, direction_flag=0, bus_id=9, next_stop_order=6,
        )
        self.assertNotEqual(engine, "V5 Akash Keras LSTM Model")
        self.assertGreater(eta, 0)


class StopLifecycleMonotonicTest(SimpleTestCase):
    """Departed stops never flip back to Next (Alakode New Bazar / Alakode)."""

    def test_departed_is_monotonic_along_the_road(self):
        from django.core.cache import cache
        from .services.journey_state_engine import (
            SynchronizedJourneyEngine, load_road_polyline, map_stops_to_polyline_segments,
        )
        cache.clear()
        poly = load_road_polyline()
        seg_of = map_stops_to_polyline_segments(poly)
        stops = [SimpleNamespace(id=int(r.stop_number), stop_name=r.stop_name, stop_order=int(r.stop_number),
                                 latitude=float(r.latitude), longitude=float(r.longitude))
                 for r in STOPS.itertuples()]
        t0 = timezone.now() - timedelta(minutes=10)
        departed_before = set()
        with mock.patch.object(eta_service, "get_v5_predictor", return_value=None):
            for k, seg in enumerate(range(2200, 2480, 4)):
                p = poly[seg]
                # small sideways jitter, like a real phone in town traffic
                lat, lon = _offset(p["latitude"], p["longitude"], east_m=8 * (-1) ** k)
                st = SynchronizedJourneyEngine.compute_synchronized_state(
                    bus_id=77, bus_name="b", bus_number="n", route_id=1, route_name="r",
                    current_lat=lat, current_lng=lon, speed_kmh=25.0,
                    timestamp=t0 + timedelta(seconds=2 * k), raw_direction=0,
                    stops=stops, recent_logs=[], journey_id=9077,
                )
                departed = {s["stop_order"] for s in st["stops_eta"] if s["status"] == "departed"}
                self.assertTrue(departed_before <= departed, f"stop un-departed at seg {seg}")
                departed_before = departed
                matched = st["current_segment_index"]
                for order in (19, 20, 21):
                    if order in departed:
                        self.assertGreater(matched, seg_of[order])
        self.assertTrue({19, 20, 21}.issubset(departed_before))
