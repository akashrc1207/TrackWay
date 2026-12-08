from django.test import TestCase
from django.urls import reverse
from rest_framework.test import APIClient
from rest_framework import status

from .models import Route, Bus, BusStop, GPSLog
from .services.eta_service import calculate_eta, predict_eta_with_ml, haversine_distance


class ETAServiceTest(TestCase):

    def test_haversine_distance(self):
        # Distance between Thaliparamba (12.0370, 75.3600) and Cherupuzha (12.2746, 75.3637)
        dist = haversine_distance(12.0369964, 75.3600476, 12.2746351, 75.3637389)
        self.assertGreater(dist, 20.0)
        self.assertLess(dist, 40.0)

    def test_ml_eta_prediction(self):
        # Current location at Thaliparamba, target at Cherupuzha (stop order 38) - Forward
        pred_eta_fwd, engine_fwd = predict_eta_with_ml(
            current_lat=12.0369964,
            current_lng=75.3600476,
            current_speed_kmh=35.0,
            target_lat=12.2746351,
            target_lng=75.3637389,
            target_stop_order=38,
            direction_flag=0
        )
        self.assertIsNotNone(pred_eta_fwd)
        self.assertGreater(pred_eta_fwd, 30.0)

    def test_return_journey_eta_prediction(self):
        # Current location at Cherupuzha, target at Thaliparamba (stop order 1) - Return
        pred_eta_ret, engine_ret = predict_eta_with_ml(
            current_lat=12.2746351,
            current_lng=75.3637389,
            current_speed_kmh=35.0,
            target_lat=12.0369964,
            target_lng=75.3600476,
            target_stop_order=1,
            direction_flag=1
        )
        self.assertIsNotNone(pred_eta_ret)
        self.assertGreater(pred_eta_ret, 30.0)

    def test_calculate_eta_service(self):
        res = calculate_eta(
            current_lat=12.0369964,
            current_lng=75.3600476,
            current_speed_kmh=30.0,
            target_lat=12.1680284,
            target_lng=75.4628332, # Karuvanchal (midpoint stop)
            target_stop_order=17
        )
        self.assertIn("eta_minutes", res)
        self.assertTrue(res["is_ml"])
        self.assertTrue(any(name in res["prediction_engine"] for name in ["ExtraTrees", "Keras LSTM", "Physics"]))
        self.assertGreater(res["eta_minutes"], 0)


class BusETAApiTest(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        from .models import Driver, Journey
        self.client = APIClient()
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.0
        )
        self.bus = Bus.objects.create(
            bus_number="KL-59-A-1234",
            capacity=50,
            route=self.route,
            status="Active"
        )
        self.stop1 = BusStop.objects.create(
            stop_name="Thaliparamba",
            latitude=12.0369964,
            longitude=75.3600476,
            route=self.route,
            stop_order=1
        )
        self.stop2 = BusStop.objects.create(
            stop_name="Karuvanchal",
            latitude=12.1680284,
            longitude=75.4628332,
            route=self.route,
            stop_order=17
        )
        self.user = User.objects.create_user(username="driver_eta", password="pass")
        self.driver = Driver.objects.create(user=self.user, phone="+919999999999", assigned_bus=self.bus)
        self.journey = Journey.objects.create(bus=self.bus, driver=self.driver, is_active=True)
        self.gps = GPSLog.objects.create(
            bus=self.bus,
            journey=self.journey,
            latitude=12.037135,
            longitude=75.360110,
            speed=25.5
        )

    def test_get_bus_eta_endpoint(self):
        url = reverse("bus-eta", kwargs={"bus_id": self.bus.id})
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["bus_number"], "KL-59-A-1234")
        self.assertEqual(len(data["stops_eta"]), 2)
        self.assertTrue(data["stops_eta"][0]["is_ml"])

    def test_metrics_summary_endpoint(self):
        url = reverse("metrics-summary")
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()
        self.assertEqual(data["status"], "healthy")
        self.assertIn("telemetry", data)
        self.assertIn("gps_packets", data["telemetry"])
        self.assertIn("eta_engine", data["telemetry"])


class DynamicBusSelectionTest(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        self.client = APIClient()
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.0
        )
        self.stop1 = BusStop.objects.create(route=self.route, stop_order=1, stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476)
        self.stop38 = BusStop.objects.create(route=self.route, stop_order=38, stop_name="Cherupuzha", latitude=12.2746351, longitude=75.3637389)

        self.bus1 = Bus.objects.create(
            bus_name="Nayana",
            bus_number="KL-59-N-4005",
            capacity=50,
            route=self.route
        )
        self.bus2 = Bus.objects.create(
            bus_name="Holy Angel",
            bus_number="KL-59-M-6555",
            capacity=55,
            route=self.route
        )
        self.user1 = User.objects.create_user(username="driver1", password="password123")
        self.user2 = User.objects.create_user(username="driver2", password="password123")

    def test_available_buses_endpoint(self):
        url = reverse("available-buses")
        res = self.client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(res.json()), 2)

    def test_bus_locking_and_release(self):
        self.client.force_authenticate(user=self.user1)

        # 1. Driver 1 starts journey on Bus 1
        start_url = reverse("start-journey")
        res = self.client.post(start_url, {"bus_id": self.bus1.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        # 2. Available buses should now exclude Bus 1
        avail_url = reverse("available-buses")
        res_avail = self.client.get(avail_url)
        avail_ids = [b["id"] for b in res_avail.json()]
        self.assertNotIn(self.bus1.id, avail_ids)
        self.assertIn(self.bus2.id, avail_ids)

        # 3. Driver 2 attempts to lock Bus 1 (should fail with 400 Bad Request)
        client2 = APIClient()
        client2.force_authenticate(user=self.user2)
        res_dup = client2.post(start_url, {"bus_id": self.bus1.id}, format="json")
        self.assertEqual(res_dup.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("error", res_dup.json())

        # 4. Driver 1 stops journey -> releases Bus 1
        stop_url = reverse("stop-journey")
        res_stop = self.client.post(stop_url)
        self.assertEqual(res_stop.status_code, status.HTTP_200_OK)

        # 5. Bus 1 is now available again
        res_avail_after = self.client.get(avail_url)
        avail_ids_after = [b["id"] for b in res_avail_after.json()]
        self.assertIn(self.bus1.id, avail_ids_after)

    def test_missing_bus_id_validation(self):
        self.client.force_authenticate(user=self.user1)
        start_url = reverse("start-journey")
        res = self.client.post(start_url, {}, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(res.json().get("error"), "bus_id is required to start a journey.")

class ConcurrentMultiBusTest(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        from api.models import Driver
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.1
        )
        self.stop1 = BusStop.objects.create(route=self.route, stop_order=1, stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476)
        self.stop38 = BusStop.objects.create(route=self.route, stop_order=38, stop_name="Cherupuzha", latitude=12.2746351, longitude=75.3637389)

        self.busA = Bus.objects.create(bus_name="Nayana", bus_number="KL-59-N-4005", capacity=52, route=self.route)
        self.busB = Bus.objects.create(bus_name="Holy Angel", bus_number="KL-59-M-6555", capacity=48, route=self.route)
        self.busC = Bus.objects.create(bus_name="Big Show", bus_number="KL-59-Z-8499", capacity=55, route=self.route)

        self.user1 = User.objects.create_user(username="driver1", password="driver123")
        self.user2 = User.objects.create_user(username="driver2", password="driver123")
        self.user3 = User.objects.create_user(username="driver3", password="driver123")

        self.driver1 = Driver.objects.create(user=self.user1, phone="+919876543210")
        self.driver2 = Driver.objects.create(user=self.user2, phone="+919876543211")
        self.driver3 = Driver.objects.create(user=self.user3, phone="+919876543212")

    def test_three_buses_concurrent_operation(self):
        start_url = reverse("start-journey")
        update_gps_url = reverse("gps-update")

        client1 = APIClient()
        client1.force_authenticate(user=self.user1)
        res1 = client1.post(start_url, {"bus_id": self.busA.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)

        client2 = APIClient()
        client2.force_authenticate(user=self.user2)
        res2 = client2.post(start_url, {"bus_id": self.busB.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res2.status_code, status.HTTP_201_CREATED)

        client3 = APIClient()
        client3.force_authenticate(user=self.user3)
        res3 = client3.post(start_url, {"bus_id": self.busC.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res3.status_code, status.HTTP_201_CREATED)

        # Upload distinct GPS coordinates for each bus
        gps1 = client1.post(update_gps_url, {"latitude": 12.0400, "longitude": 75.3650, "speed": 40.0, "accuracy": 5.0}, format="json")
        self.assertEqual(gps1.status_code, status.HTTP_201_CREATED)

        gps2 = client2.post(update_gps_url, {"latitude": 12.1000, "longitude": 75.4000, "speed": 45.0, "accuracy": 5.0}, format="json")
        self.assertEqual(gps2.status_code, status.HTTP_201_CREATED)

        gps3 = client3.post(update_gps_url, {"latitude": 12.1500, "longitude": 75.4400, "speed": 50.0, "accuracy": 5.0}, format="json")
        self.assertEqual(gps3.status_code, status.HTTP_201_CREATED)

        # Verify GPS logs are strictly isolated per bus
        self.assertEqual(GPSLog.objects.filter(bus=self.busA).last().latitude, 12.0400)
        self.assertEqual(GPSLog.objects.filter(bus=self.busB).last().latitude, 12.1000)
        self.assertEqual(GPSLog.objects.filter(bus=self.busC).last().latitude, 12.1500)

        # Verify passenger latest GPS endpoint yields exact bus data
        client_p = APIClient()
        latest_a = client_p.get(reverse("latest-gps", kwargs={"bus_id": self.busA.id})).json()
        latest_b = client_p.get(reverse("latest-gps", kwargs={"bus_id": self.busB.id})).json()
        latest_c = client_p.get(reverse("latest-gps", kwargs={"bus_id": self.busC.id})).json()

        self.assertEqual(latest_a["latitude"], 12.0400)
        self.assertEqual(latest_b["latitude"], 12.1000)
        self.assertEqual(latest_c["latitude"], 12.1500)

    def test_active_journey_endpoint_and_isolation(self):
        active_url = reverse("active-journey")
        start_url = reverse("start-journey")

        client1 = APIClient()
        client1.force_authenticate(user=self.user1)

        client2 = APIClient()
        client2.force_authenticate(user=self.user2)

        # Initially, neither driver has an active journey
        res1_before = client1.get(active_url).json()
        self.assertFalse(res1_before["has_active_journey"])

        res2_before = client2.get(active_url).json()
        self.assertFalse(res2_before["has_active_journey"])

        # Driver 1 starts Bus A
        res_start1 = client1.post(start_url, {"bus_id": self.busA.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res_start1.status_code, status.HTTP_201_CREATED)

        # Driver 1 active journey endpoint returns Bus A
        res1_after = client1.get(active_url).json()
        self.assertTrue(res1_after["has_active_journey"])
        self.assertEqual(res1_after["bus_id"], self.busA.id)
        self.assertEqual(res1_after["bus_name"], "Nayana")
        self.assertEqual(res1_after["driver_username"], "driver1")

        # Driver 2 active journey endpoint still returns False (Strict Isolation!)
        res2_after = client2.get(active_url).json()
        self.assertFalse(res2_after["has_active_journey"])

        # Driver 2 starts Bus B
        res_start2 = client2.post(start_url, {"bus_id": self.busB.id, "latitude": 12.0369964, "longitude": 75.3600476}, format="json")
        self.assertEqual(res_start2.status_code, status.HTTP_201_CREATED)

        # Driver 2 active journey endpoint now returns Bus B
        res2_final = client2.get(active_url).json()
        self.assertTrue(res2_final["has_active_journey"])
        self.assertEqual(res2_final["bus_id"], self.busB.id)
        self.assertEqual(res2_final["bus_name"], "Holy Angel")
        self.assertEqual(res2_final["driver_username"], "driver2")


class InactiveBusStateTest(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        from .models import Driver, Journey
        self.client = APIClient()
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.0
        )
        self.stop1 = BusStop.objects.create(route=self.route, stop_order=1, stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476)
        self.stop38 = BusStop.objects.create(route=self.route, stop_order=38, stop_name="Cherupuzha", latitude=12.2746351, longitude=75.3637389)

        self.bus1 = Bus.objects.create(bus_name="Bus 1", bus_number="KL-59-A-1001", route=self.route)
        self.bus2 = Bus.objects.create(bus_name="Bus 2", bus_number="KL-59-B-2002", route=self.route)

        self.user1 = User.objects.create_user(username="drv1", password="password")
        self.driver1 = Driver.objects.create(user=self.user1, phone="+919111111111")

        # Create past completed journey and GPS log for Bus 1
        past_j = Journey.objects.create(bus=self.bus1, driver=self.driver1, is_active=False)
        GPSLog.objects.create(bus=self.bus1, journey=past_j, latitude=12.04, longitude=75.37, speed=30.0)

    def test_inactive_bus_latest_gps_returns_inactive(self):
        res = self.client.get(reverse("latest-gps", kwargs={"bus_id": self.bus1.id}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()
        self.assertFalse(data["active_journey"])
        self.assertIsNone(data["journey_id"])
        self.assertEqual(data["status"], "inactive")

    def test_inactive_bus_eta_returns_empty_polylines_and_inactive(self):
        res = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus1.id}))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()
        self.assertFalse(data["active_journey"])
        self.assertEqual(data["status"], "inactive")
        self.assertEqual(data["stops_eta"], [])
        self.assertEqual(data["travelled_polyline"], [])
        self.assertEqual(data["remaining_polyline"], [])
        self.assertIsNone(data["next_stop"])

    def test_journey_lifecycle_and_transition(self):
        driver_client = APIClient()
        driver_client.force_authenticate(user=self.user1)

        # 1. Start journey
        res_start = driver_client.post(
            reverse("start-journey"),
            {"bus_id": self.bus1.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )
        self.assertEqual(res_start.status_code, status.HTTP_201_CREATED)
        j1_id = res_start.json()["id"]

        # 2. Verify active state
        res_eta_active = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus1.id})).json()
        self.assertTrue(res_eta_active["active_journey"])
        self.assertEqual(res_eta_active["journey_id"], j1_id)

        # 3. Stop journey
        res_stop = driver_client.post(reverse("stop-journey"))
        self.assertEqual(res_stop.status_code, status.HTTP_200_OK)

        # 4. Verify immediate return to inactive
        res_eta_stopped = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus1.id})).json()
        self.assertFalse(res_eta_stopped["active_journey"])
        self.assertEqual(res_eta_stopped["status"], "inactive")

        # 5. Start a second journey
        res_start2 = driver_client.post(
            reverse("start-journey"),
            {"bus_id": self.bus1.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )
        self.assertEqual(res_start2.status_code, status.HTTP_201_CREATED)
        j2_id = res_start2.json()["id"]
        self.assertNotEqual(j1_id, j2_id)

    def test_multi_bus_isolation_active_inactive(self):
        driver_client = APIClient()
        driver_client.force_authenticate(user=self.user1)

        # Start journey on Bus 2 (Bus 1 remains inactive)
        driver_client.post(
            reverse("start-journey"),
            {"bus_id": self.bus2.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )

        res_bus1 = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus1.id})).json()
        res_bus2 = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus2.id})).json()

        self.assertFalse(res_bus1["active_journey"])
        self.assertEqual(res_bus1["status"], "inactive")

        self.assertTrue(res_bus2["active_journey"])
        self.assertIsNotNone(res_bus2["journey_id"])


class LiveTrackingPipelineTest(TestCase):

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        from django.contrib.auth.models import User
        from api.models import Driver, Journey
        self.client = APIClient()
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.11
        )
        self.stop1 = BusStop.objects.create(route=self.route, stop_order=1, stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476)
        self.stop38 = BusStop.objects.create(route=self.route, stop_order=38, stop_name="Cherupuzha", latitude=12.2746351, longitude=75.3637389)

        self.bus1 = Bus.objects.create(bus_name="Test Bus 1", bus_number="KL-59-T-1111", route=self.route)
        self.bus2 = Bus.objects.create(bus_name="Test Bus 2", bus_number="KL-59-T-2222", route=self.route)

        self.user1 = User.objects.create_user(username="t_driver1", password="password")
        self.user2 = User.objects.create_user(username="t_driver2", password="password")

        self.driver1 = Driver.objects.create(user=self.user1, phone="+919000000001", assigned_bus=self.bus1)
        self.driver2 = Driver.objects.create(user=self.user2, phone="+919000000002", assigned_bus=self.bus2)

        self.journey1 = Journey.objects.create(bus=self.bus1, driver=self.driver1, is_active=True)
        self.journey2 = Journey.objects.create(bus=self.bus2, driver=self.driver2, is_active=True)

    def test_polyline_gap_less_than_or_equal_20m(self):
        from api.services.journey_state_engine import load_road_polyline
        polyline = load_road_polyline()
        self.assertGreater(len(polyline), 3000)

        for i in range(len(polyline) - 1):
            p1, p2 = polyline[i], polyline[i+1]
            dist_m = haversine_distance(p1["latitude"], p1["longitude"], p2["latitude"], p2["longitude"]) * 1000.0
            self.assertLessEqual(dist_m, 20.1, f"Polyline gap at index {i} is {dist_m:.2f}m > 20m")

    def test_hardware_heading_saved_and_returned(self):
        c = APIClient()
        c.force_authenticate(user=self.user1)

        # Driver posts GPS with hardware heading 145.5 degrees
        res = c.post(reverse("gps-update"), {
            "latitude": 12.0370,
            "longitude": 75.3601,
            "speed": 25.0,
            "heading": 145.5,
            "accuracy": 5.0
        }, format="json")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        # Passenger latest_gps endpoint returns hardware heading
        res_lat = self.client.get(reverse("latest-gps", kwargs={"bus_id": self.bus1.id})).json()
        self.assertEqual(res_lat["heading"], 145.5)

    def test_off_road_gps_does_not_teleport_visual_marker_to_raw(self):
        from api.services.journey_state_engine import load_road_polyline, snap_point_to_polyline
        polyline = load_road_polyline()

        # Input raw GPS 300m off-road into fields
        raw_lat, raw_lng = 12.0450, 75.3750
        s_lat, s_lng, idx, dist_m = snap_point_to_polyline(raw_lat, raw_lng, polyline, prev_seg_idx=100, direction_flag=0)

        # Visual snapped position MUST stay on polyline segment, not equal raw GPS
        self.assertNotEqual((s_lat, s_lng), (raw_lat, raw_lng))

    def test_isolated_map_matching_state(self):
        c1 = APIClient()
        c1.force_authenticate(user=self.user1)
        c2 = APIClient()
        c2.force_authenticate(user=self.user2)

        # Bus 1 moves along start of route
        c1.post(reverse("gps-update"), {"latitude": 12.0370, "longitude": 75.3601, "speed": 20.0}, format="json")
        # Bus 2 moves near midpoint of route
        c2.post(reverse("gps-update"), {"latitude": 12.1680, "longitude": 75.4628, "speed": 30.0}, format="json")

        lat1 = self.client.get(reverse("latest-gps", kwargs={"bus_id": self.bus1.id})).json()
        lat2 = self.client.get(reverse("latest-gps", kwargs={"bus_id": self.bus2.id})).json()

        self.assertLess(lat1["snapped_latitude"], 12.1000)
        self.assertGreater(lat2["snapped_latitude"], 12.1500)


from datetime import timedelta
from django.utils import timezone
from .models import Journey

class CriticalFieldFixesTest(TestCase):

    def setUp(self):
        from django.contrib.auth.models import User
        from api.models import Driver
        self.client = APIClient()
        self.route = Route.objects.create(
            route_name="Thaliparamba - Cherupuzha",
            start_location="Thaliparamba",
            end_location="Cherupuzha",
            total_distance=45.0
        )
        self.stop1 = BusStop.objects.create(route=self.route, stop_order=1, stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476)
        self.stop38 = BusStop.objects.create(route=self.route, stop_order=38, stop_name="Cherupuzha", latitude=12.2746351, longitude=75.3637389)

        self.bus = Bus.objects.create(bus_name="Field Bus", bus_number="KL-59-F-9999", route=self.route)
        self.user = User.objects.create_user(username="field_driver", password="password")
        self.driver = Driver.objects.create(user=self.user, phone="+919888888888", assigned_bus=self.bus)

    def test_network_outage_preserves_active_journey(self):
        # 1. Start journey
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)
        res_start = driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )
        self.assertEqual(res_start.status_code, status.HTTP_201_CREATED)
        j_id = res_start.json()["id"]

        # 2. Simulate 5 minutes of network outage where no new GPS logs reach backend
        # Endpoint latest_gps and bus-eta MUST still return active_journey=True with status="stale"
        latest_res = self.client.get(reverse("latest-gps", kwargs={"bus_id": self.bus.id})).json()
        self.assertTrue(latest_res["active_journey"])
        self.assertEqual(latest_res["journey_id"], j_id)
        self.assertEqual(latest_res["status"], "stale")

        eta_res = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus.id})).json()
        self.assertTrue(eta_res["active_journey"])
        self.assertEqual(eta_res["journey_id"], j_id)
        self.assertEqual(eta_res["status"], "stale")

    def test_offline_gps_batch_upload_preserves_captured_at(self):
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)
        res_start = driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )
        j_id = res_start.json()["id"]

        # Upload offline batch of 3 points collected 10 minutes ago
        past_time1 = timezone.now() - timedelta(minutes=10)
        past_time2 = timezone.now() - timedelta(minutes=9, seconds=58)
        past_time3 = timezone.now() - timedelta(minutes=9, seconds=56)

        batch_payload = {
            "records": [
                {
                    "device_record_id": "rec_001",
                    "latitude": 12.0400,
                    "longitude": 75.3650,
                    "speed": 30.0,
                    "heading": 90.0,
                    "accuracy": 4.0,
                    "captured_at": past_time1.isoformat(),
                },
                {
                    "device_record_id": "rec_002",
                    "latitude": 12.0410,
                    "longitude": 75.3660,
                    "speed": 32.0,
                    "heading": 92.0,
                    "accuracy": 4.5,
                    "captured_at": past_time2.isoformat(),
                },
                {
                    "device_record_id": "rec_003",
                    "latitude": 12.0420,
                    "longitude": 75.3670,
                    "speed": 34.0,
                    "heading": 95.0,
                    "accuracy": 4.2,
                    "captured_at": past_time3.isoformat(),
                },
            ]
        }

        upload_res = driver_c.post(reverse("gps-upload-batch"), batch_payload, format="json")
        self.assertEqual(upload_res.status_code, status.HTTP_201_CREATED)
        res_json = upload_res.json()
        self.assertEqual(res_json["accepted_count"], 3)
        self.assertEqual(len(res_json["accepted_ids"]), 3)

        # Verify DB logs preserve exact historical captured_at
        log1 = GPSLog.objects.get(device_record_id="rec_001")
        self.assertAlmostEqual(log1.captured_at.timestamp(), past_time1.timestamp(), delta=2.0)
        self.assertAlmostEqual(log1.timestamp.timestamp(), past_time1.timestamp(), delta=2.0)
        self.assertGreater(log1.received_at.timestamp(), past_time1.timestamp() + 500)

    def test_duplicate_gps_batch_idempotency(self):
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)
        driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )

        record = {
            "device_record_id": "rec_unique_100",
            "latitude": 12.0500,
            "longitude": 75.3700,
            "speed": 28.0,
            "accuracy": 5.0,
            "captured_at": timezone.now().isoformat(),
        }

        # 1. First upload -> accepted
        res1 = driver_c.post(reverse("gps-upload-batch"), {"records": [record]}, format="json")
        self.assertEqual(res1.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res1.json()["accepted_count"], 1)

        # 2. Resend same record -> recognized as duplicate, zero new DB rows created
        res2 = driver_c.post(reverse("gps-upload-batch"), {"records": [record]}, format="json")
        self.assertEqual(res2.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res2.json()["accepted_count"], 0)
        self.assertIn("rec_unique_100", res2.json()["duplicate_ids"])

        self.assertEqual(GPSLog.objects.filter(device_record_id="rec_unique_100").count(), 1)

    def test_journey_direction_immutability(self):
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)

        # Start journey at Thaliparamba -> direction FORWARD
        res_start = driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        ).json()

        j_id = res_start["id"]
        journey = Journey.objects.get(id=j_id)
        self.assertEqual(journey.direction, "FORWARD")

        # Send GPS updates along route
        driver_c.post(reverse("gps-update"), {"latitude": 12.1000, "longitude": 75.4000, "speed": 35.0}, format="json")
        driver_c.post(reverse("gps-update"), {"latitude": 12.2000, "longitude": 75.4500, "speed": 40.0}, format="json")

        # Verify passenger ETA endpoint still reflects locked direction FORWARD
        eta_res = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus.id})).json()
        self.assertEqual(eta_res["direction_flag"], 0)
        self.assertIn("Thaliparamba to Cherupuzha", eta_res["direction_name"])

        # Attempt sending GPS moving backwards towards start — Journey.direction MUST remain FORWARD
        driver_c.post(reverse("gps-update"), {"latitude": 12.0500, "longitude": 75.3700, "speed": 30.0}, format="json")
        journey.refresh_from_db()
        self.assertEqual(journey.direction, "FORWARD")

    def test_direction_lock_across_reconnect(self):
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)

        # Start reverse journey at Cherupuzha
        res_start = driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.2746351, "longitude": 75.3637389},
            format="json"
        ).json()
        self.assertEqual(res_start["direction"], "REVERSE")

        # Simulate network disconnect and reconnect
        # ETA endpoint must STILL read REVERSE from DB
        eta_res = self.client.get(reverse("bus-eta", kwargs={"bus_id": self.bus.id})).json()
        self.assertEqual(eta_res["direction_flag"], 1)
        self.assertIn("Cherupuzha to Thaliparamba", eta_res["direction_name"])

    def test_gps_accuracy_saved(self):
        driver_c = APIClient()
        driver_c.force_authenticate(user=self.user)
        driver_c.post(
            reverse("start-journey"),
            {"bus_id": self.bus.id, "latitude": 12.0369964, "longitude": 75.3600476},
            format="json"
        )

        res = driver_c.post(reverse("gps-update"), {
            "latitude": 12.0380,
            "longitude": 75.3610,
            "speed": 22.0,
            "accuracy": 3.7,
            "device_record_id": "acc_test_01"
        }, format="json")
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)

        log = GPSLog.objects.get(device_record_id="acc_test_01")
        self.assertEqual(log.accuracy, 3.7)






class SignalFreshnessAndRangeTest(TestCase):
    """2026-10-01: live tracking must not flip to 'lost' because of phone clock
    skew, and ETA ranges must show (flagged provisional) before calibration."""

    def setUp(self):
        from django.contrib.auth.models import User
        from django.core.cache import cache
        from .models import Driver, Journey
        cache.clear()
        self.route = Route.objects.create(route_name="Thaliparamba - Cherupuzha", start_location="Thaliparamba",
                                          end_location="Cherupuzha", total_distance=45.0)
        self.bus = Bus.objects.create(bus_number="KL-59-M-6555", capacity=50, route=self.route, status="Active")
        BusStop.objects.create(stop_name="Thaliparamba", latitude=12.0369964, longitude=75.3600476,
                               route=self.route, stop_order=1)
        BusStop.objects.create(stop_name="Karuvanchal", latitude=12.1680284, longitude=75.4628332,
                               route=self.route, stop_order=17)
        self.user = User.objects.create_user(username="drv_fresh", password="pass")
        self.driver = Driver.objects.create(user=self.user, phone="+919000000001", assigned_bus=self.bus)
        self.journey = Journey.objects.create(bus=self.bus, driver=self.driver, is_active=True)

    def test_phone_clock_behind_still_live(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        GPSLog.objects.create(bus=self.bus, journey=self.journey, latitude=12.0372, longitude=75.3601,
                              speed=20.0, captured_at=now - timedelta(seconds=50), received_at=now)
        data = APIClient().get(reverse("latest-gps", kwargs={"bus_id": self.bus.id})).json()
        self.assertEqual(data["signal_status"], "live")
        eta = APIClient().get(reverse("bus-eta", kwargs={"bus_id": self.bus.id})).json()
        self.assertEqual(eta["signal_status"], "live")
        self.assertTrue(eta["active_journey"])

    def test_old_backlog_point_is_not_live(self):
        from datetime import timedelta
        from django.utils import timezone
        now = timezone.now()
        GPSLog.objects.create(bus=self.bus, journey=self.journey, latitude=12.0372, longitude=75.3601,
                              speed=20.0, captured_at=now - timedelta(minutes=10), received_at=now)
        data = APIClient().get(reverse("latest-gps", kwargs={"bus_id": self.bus.id})).json()
        self.assertEqual(data["signal_status"], "lost")
        self.assertTrue(data["active_journey"])  # lost signal != journey ended

    def test_phone_clock_ahead_not_rejected(self):
        from datetime import timedelta
        from django.utils import timezone
        client = APIClient()
        client.force_authenticate(user=self.user)
        ahead = timezone.now() + timedelta(seconds=8)  # phone clock 8 s fast
        url = reverse("gps-update")
        r1 = client.post(url, {"latitude": 12.0370, "longitude": 75.3600, "speed": 20, "accuracy": 8,
                               "captured_at": ahead.isoformat()}, format="json")
        self.assertEqual(r1.status_code, 201)
        r2 = client.post(url, {"latitude": 12.03718, "longitude": 75.36003, "speed": 20, "accuracy": 8,
                               "captured_at": (ahead + timedelta(seconds=3)).isoformat()}, format="json")
        self.assertEqual(r2.status_code, 201, r2.content)

    def test_provisional_range_before_calibration(self):
        from unittest import mock
        from .services import eta_interval
        with mock.patch.object(eta_interval, "_current_calibration", return_value=None):
            rng = eta_interval.eta_range(8.0)
        self.assertFalse(rng["eta_range_calibrated"])
        self.assertTrue(rng["eta_range_provisional"])
        self.assertLess(rng["eta_low_minutes"], 8.0)
        self.assertGreater(rng["eta_high_minutes"], 8.0)
        self.assertIn("–", rng["eta_range_text"])

    def test_provisional_range_can_be_disabled(self):
        from unittest import mock
        from django.test import override_settings
        from .services import eta_interval
        with override_settings(TRACKWAY_ETA_PROVISIONAL_RANGE=False), \
                mock.patch.object(eta_interval, "_current_calibration", return_value=None):
            rng = eta_interval.eta_range(8.0)
        self.assertIsNone(rng["eta_range_text"])


class MapMatchFreezeTest(TestCase):
    """2026-10-02 (Nayana, journey 128): one fast fix near Chenayannur was
    rejected by the 130 km/h check and the server map-matcher stayed frozen
    there for the rest of the trip, because dt was measured from the last
    PROCESSED fix (always ~2 s) instead of the last ACCEPTED position."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    def _drive(self, journey_id, start_idx, end_idx, step, start_ts=None):
        from datetime import timedelta
        from django.utils import timezone
        from api.services.journey_state_engine import load_road_polyline, match_latest_position
        poly = load_road_polyline()
        ts = start_ts or timezone.now()
        seg = None
        for i in range(start_idx, end_idx, step):
            p = poly[i]
            _, _, seg, _ = match_latest_position(1, journey_id, 0, p["latitude"], p["longitude"], ts)
            ts += timedelta(seconds=2)
        return seg, ts

    def test_fast_bus_does_not_freeze_matcher(self):
        # ~5 polyline points (~70 m) every 2 s = ~125 km/h, then normal speed.
        seg, ts = self._drive(9001, 300, 420, 5)
        seg, ts = self._drive(9001, 420, 900, 2, start_ts=ts)
        self.assertGreaterEqual(seg, 880, "matcher must follow the bus after a fast stretch")

    def test_single_glitch_does_not_freeze_matcher(self):
        from datetime import timedelta
        from api.services.journey_state_engine import load_road_polyline, match_latest_position
        poly = load_road_polyline()
        seg, ts = self._drive(9002, 300, 400, 2)
        # One glitch 1.5 km ahead (rejected) ...
        g = poly[500]
        _, _, gseg, _ = match_latest_position(1, 9002, 0, g["latitude"], g["longitude"], ts)
        self.assertLess(gseg, 420)
        # ... and the bus carries on normally: it must keep being tracked.
        seg, ts = self._drive(9002, 400, 600, 2, start_ts=ts + timedelta(seconds=2))
        self.assertGreaterEqual(seg, 580)

    def test_repeated_rejections_reanchor(self):
        # State thinks the bus is at 300; the phone keeps reporting ~3 km ahead
        # on the road. After a few fixes the matcher must trust the GPS.
        from datetime import timedelta
        from api.services.journey_state_engine import load_road_polyline, match_latest_position
        poly = load_road_polyline()
        seg, ts = self._drive(9003, 280, 302, 2)
        far = None
        for k in range(8):
            p = poly[520 + k]
            _, _, far, _ = match_latest_position(1, 9003, 0, p["latitude"], p["longitude"], ts)
            ts += timedelta(milliseconds=500)
        self.assertGreaterEqual(far, 515)
