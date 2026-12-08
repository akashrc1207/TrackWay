from rest_framework.response import Response
from rest_framework import status
import logging
from django.shortcuts import get_object_or_404
from django.db.models import Q
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from django.contrib.auth import authenticate
from rest_framework.authtoken.models import Token

from .models import Route, Bus, Driver, BusStop, GPSLog, Journey
from .serializers import (
    RouteSerializer, BusSerializer, DriverSerializer, BusStopSerializer,
    GPSLogSerializer, JourneySerializer, RouteDetailSerializer
)
from .services.eta_service import infer_direction, haversine_distance
from .services.eta_engine import ETAEngine
from .services.bearing_calculator import calculate_bearing
from datetime import datetime, timedelta
from .services.journey_state_engine import load_road_polyline, snap_point_to_polyline, match_latest_position, road_bearing_at
from .services.tracking_config import (
    MAX_GPS_ACCURACY_METERS, MAX_SPEED_KMH, MAX_JUMP_METERS_3SEC,
    MAX_TERMINAL_RADIUS_METERS
)
from .services.telemetry import TelemetryTracker

logger = logging.getLogger("trackway.views")

@api_view(['GET'])
def route_list(request):
    routes = Route.objects.all()
    serializer = RouteSerializer(routes, many=True)
    return Response(serializer.data)

@api_view(["GET"])
def bus_list(request):
    buses = Bus.objects.all()
    serializer = BusSerializer(buses, many=True)
    return Response(serializer.data)

@api_view(["GET"])
def driver_list(request):
    drivers = Driver.objects.all()
    serializer = DriverSerializer(drivers, many=True)
    return Response(serializer.data)  

@api_view(["GET"])
def bus_stop_list(request):
    bus_stops = BusStop.objects.all()
    serializer = BusStopSerializer(bus_stops, many=True)
    return Response(serializer.data) 

@api_view(["GET"])
def gps_list(request):
    gps_logs = GPSLog.objects.all()
    serializer = GPSLogSerializer(gps_logs, many=True)
    return Response(serializer.data) 

@api_view(["GET"])
def latest_gps(request, bus_id):
    active_journey = Journey.objects.filter(bus_id=bus_id, is_active=True).order_by("-id").first()
    if not active_journey:
        logger.info(f"[ACTIVE_STATE_DEBUG] Backend: bus_id={bus_id} journey_id=None journey.is_active=False active_journey=False")
        return Response(
            {
                "bus_id": bus_id,
                "active_journey": False,
                "journey_id": None,
                "status": "inactive",
                "message": "Bus is currently inactive",
            },
            status=status.HTTP_200_OK
        )

    logger.info(f"[ACTIVE_STATE_DEBUG] Backend: bus_id={bus_id} journey_id={active_journey.id} journey.is_active=True active_journey=True")
    recent_logs = list(GPSLog.objects.filter(bus_id=bus_id, journey=active_journey).order_by("-id")[:2])
    if not recent_logs:
        return Response(
            {
                "bus_id": bus_id,
                "active_journey": True,
                "journey_id": active_journey.id,
                "direction": active_journey.direction,
                "direction_flag": 0 if active_journey.direction == "FORWARD" else 1,
                "status": "stale",
                "signal_status": "stale",
                "message": "No GPS data for active journey yet",
            },
            status=status.HTTP_200_OK
        )

    gps = recent_logs[0]
    bearing = 0.0
    if len(recent_logs) >= 2:
        prev_gps = recent_logs[1]
        bearing = calculate_bearing(
            prev_gps.latitude, prev_gps.longitude,
            gps.latitude, gps.longitude
        )

    signal_status = ETAEngine.get_signal_status(ETAEngine.freshness_timestamp(gps))
    serializer = GPSLogSerializer(gps)
    data = dict(serializer.data)
    data["active_journey"] = True
    data["journey_id"] = active_journey.id
    data["direction"] = active_journey.direction
    data["bearing"] = bearing
    data["signal_status"] = signal_status
    data["status"] = signal_status
    data["heading"] = gps.heading if gps.heading is not None else bearing

    # Single source of truth for direction: active_journey.direction
    direction_flag = 0 if active_journey.direction == "FORWARD" else 1
    logger.debug(f"[DIRECTION_GUARD] bus={bus_id} journey={active_journey.id} direction={active_journey.direction} flag={direction_flag}")

    # Shared, direction-constrained map matching (same state as the /eta endpoint)
    snapped_lat, snapped_lng, seg_idx, dist_m = match_latest_position(
        bus_id, active_journey.id, direction_flag, gps.latitude, gps.longitude, gps.timestamp
    )
    data["direction_flag"] = direction_flag
    data["segment_index"] = seg_idx
    # Direction of the road at the snapped position (what the marker arrow should show)
    data["road_bearing"] = road_bearing_at(load_road_polyline(), seg_idx, direction_flag)

    data["snapped_latitude"] = snapped_lat
    data["snapped_longitude"] = snapped_lng
    return Response(data)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def gps_update(request):
    try:
        driver = Driver.objects.get(user=request.user)
    except Driver.DoesNotExist:
        return Response(
            {"error": "Driver profile not found."},
            status=status.HTTP_404_NOT_FOUND
        )

    if driver.assigned_bus is None:
        return Response(
            {"error": "No bus assigned to this driver."},
            status=status.HTTP_400_BAD_REQUEST
        )

    lat = request.data.get("latitude")
    lng = request.data.get("longitude")
    speed = request.data.get("speed", 0.0)
    accuracy = request.data.get("accuracy", 10.0)
    heading = request.data.get("heading")
    dev_id = request.data.get("device_record_id")
    captured_at_str = request.data.get("captured_at") or request.data.get("timestamp")

    if lat is None or lng is None:
        return Response({"error": "Latitude and longitude are required"}, status=status.HTTP_400_BAD_REQUEST)

    lat = float(lat)
    lng = float(lng)
    speed = float(speed)
    accuracy = float(accuracy)
    heading_val = float(heading) if heading is not None else None

    active_journey = Journey.objects.filter(driver=driver, is_active=True).first()

    # Idempotency Duplicate Protection
    if dev_id and GPSLog.objects.filter(journey=active_journey, device_record_id=dev_id).exists():
        logger.info(f"[DUPLICATE_GUARD] Duplicate GPS update for Bus #{driver.assigned_bus.id}, device_record_id={dev_id}")
        return Response({"status": "duplicate", "device_record_id": dev_id, "message": "Record already received"}, status=status.HTTP_200_OK)

    TelemetryTracker.record_gps_received()

    # 1. Accuracy Check
    if accuracy > MAX_GPS_ACCURACY_METERS:
        logger.warning(f"Rejected GPS update for Bus #{driver.assigned_bus.id}: Accuracy {accuracy}m > {MAX_GPS_ACCURACY_METERS}m")
        TelemetryTracker.record_gps_rejected("accuracy_low")
        return Response({"error": f"GPS accuracy too low ({accuracy}m)"}, status=status.HTTP_400_BAD_REQUEST)

    captured_dt = timezone.now()
    if captured_at_str:
        try:
            from datetime import datetime
            captured_dt = datetime.fromisoformat(str(captured_at_str).replace('Z', '+00:00'))
            if not timezone.is_aware(captured_dt):
                captured_dt = timezone.make_aware(captured_dt)
        except Exception:
            captured_dt = timezone.now()

    # 2. Distance Jump & Speed Check against the previous point of THIS journey.
    # Time between the two points is measured on the phone's own clock
    # (captured_at vs captured_at). Comparing the phone's timestamp with the
    # server clock wrongly rejected good points whenever the phone clock was a
    # few seconds ahead, which left gaps in live tracking.
    prev_log = GPSLog.objects.filter(bus=driver.assigned_bus, journey=active_journey).order_by("-id").first()

    if prev_log:
        dist_km = haversine_distance(prev_log.latitude, prev_log.longitude, lat, lng)
        dist_meters = dist_km * 1000.0
        prev_ts = prev_log.captured_at or prev_log.timestamp
        dt_sec = (captured_dt - prev_ts).total_seconds() if prev_ts else None
        if dt_sec is None or dt_sec <= 0:
            # Out-of-order or equal timestamps: fall back to receive-time spacing.
            prev_rx = prev_log.received_at or prev_log.timestamp
            dt_sec = (timezone.now() - prev_rx).total_seconds()
        dt_sec = max(1.0, dt_sec)

        # If less than 2 minutes since last log and position changed within normal geographic range (<= 10km)
        if dt_sec <= 120.0 and dist_km <= 10.0:
            implied_speed_kmh = dist_km / (dt_sec / 3600.0)

            if implied_speed_kmh > MAX_SPEED_KMH:
                logger.warning(f"Rejected GPS update for Bus #{driver.assigned_bus.id}: Implied speed {implied_speed_kmh:.1f} km/h > {MAX_SPEED_KMH} km/h")
                TelemetryTracker.record_gps_rejected("implied_speed_impossible")
                return Response({"error": f"Implied speed physically impossible ({implied_speed_kmh:.1f} km/h)"}, status=status.HTTP_400_BAD_REQUEST)

            if dt_sec <= 3.5 and dist_meters > MAX_JUMP_METERS_3SEC:
                logger.warning(f"Rejected GPS update for Bus #{driver.assigned_bus.id}: Distance jump {dist_meters:.1f}m > {MAX_JUMP_METERS_3SEC}m in {dt_sec:.1f}s")
                TelemetryTracker.record_gps_rejected("jump_impossible")
                return Response({"error": f"Distance jump physically impossible ({dist_meters:.1f}m in {dt_sec:.1f}s)"}, status=status.HTTP_400_BAD_REQUEST)

    gps = GPSLog.objects.create(
        bus=driver.assigned_bus,
        journey=active_journey,
        latitude=lat,
        longitude=lng,
        speed=speed,
        heading=heading_val,
        accuracy=accuracy,
        device_record_id=dev_id,
        captured_at=captured_dt,
        timestamp=captured_dt,
    )

    logger.info(f"[GPS_SYNC] Accepted GPS update for Bus #{driver.assigned_bus.id}: ({lat}, {lng}), speed={speed}km/h, captured_at={captured_dt}")
    serializer = GPSLogSerializer(gps)
    return Response(serializer.data, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def gps_upload_batch(request):
    try:
        driver = Driver.objects.get(user=request.user)
    except Driver.DoesNotExist:
        return Response({"error": "Driver profile not found"}, status=status.HTTP_404_NOT_FOUND)

    if driver.assigned_bus is None:
        return Response({"error": "No bus assigned to driver"}, status=status.HTTP_400_BAD_REQUEST)

    active_journey = Journey.objects.filter(driver=driver, is_active=True).first()

    records = request.data.get("records", [])
    if not isinstance(records, list):
        return Response({"error": "records must be a list"}, status=status.HTTP_400_BAD_REQUEST)

    accepted_ids = []
    duplicate_ids = []
    rejected_ids = []
    created_logs = []

    for rec in records:
        dev_id = rec.get("device_record_id")
        lat = rec.get("latitude")
        lng = rec.get("longitude")
        speed = rec.get("speed", 0.0)
        heading = rec.get("heading")
        accuracy = rec.get("accuracy", 10.0)
        captured_at_str = rec.get("captured_at") or rec.get("timestamp")

        if lat is None or lng is None:
            if dev_id:
                rejected_ids.append(dev_id)
            continue

        if dev_id and GPSLog.objects.filter(journey=active_journey, device_record_id=dev_id).exists():
            logger.info(f"[DUPLICATE_GUARD] Batch record {dev_id} already exists. Skipping.")
            duplicate_ids.append(dev_id)
            continue

        captured_dt = timezone.now()
        if captured_at_str:
            try:
                from datetime import datetime
                captured_dt = datetime.fromisoformat(str(captured_at_str).replace('Z', '+00:00'))
                if not timezone.is_aware(captured_dt):
                    captured_dt = timezone.make_aware(captured_dt)
            except Exception:
                captured_dt = timezone.now()

        try:
            lat_f, lng_f = float(lat), float(lng)
            speed_f = float(speed) if speed is not None else 0.0
            heading_f = float(heading) if heading is not None else None
            accuracy_f = float(accuracy) if accuracy is not None else None
        except (TypeError, ValueError):
            logger.warning(f"[GPS_SYNC] Skipping malformed batch record {dev_id}")
            if dev_id:
                rejected_ids.append(dev_id)
            continue
        if (not (-90.0 <= lat_f <= 90.0 and -180.0 <= lng_f <= 180.0)
                or (accuracy_f is not None and accuracy_f > MAX_GPS_ACCURACY_METERS)):
            if dev_id:
                rejected_ids.append(dev_id)
            continue

        gps = GPSLog(
            bus=driver.assigned_bus,
            journey=active_journey,
            latitude=lat_f,
            longitude=lng_f,
            speed=speed_f,
            heading=heading_f,
            accuracy=accuracy_f,
            device_record_id=dev_id,
            captured_at=captured_dt,
            timestamp=captured_dt,
        )
        created_logs.append(gps)
        if dev_id:
            accepted_ids.append(dev_id)

    if created_logs:
        GPSLog.objects.bulk_create(created_logs)

    logger.info(f"[GPS_SYNC] Batch processed for Bus #{driver.assigned_bus.id}: accepted={len(accepted_ids)}, duplicates={len(duplicate_ids)}")
    return Response({
        "accepted_count": len(accepted_ids),
        "accepted_ids": accepted_ids,
        # Rejected records are listed as duplicates too, so the phone's offline
        # queue drops them instead of re-sending them forever.
        "duplicate_ids": duplicate_ids + rejected_ids,
        "rejected_ids": rejected_ids,
    }, status=status.HTTP_201_CREATED)    

@api_view(["GET"])
def route_details(request, route_id):
    route = get_object_or_404(Route, id=route_id)
    serializer = RouteDetailSerializer(route)
    data = dict(serializer.data)

    # Load dense road geometry polyline
    import os, json
    base_dir = os.path.dirname(os.path.abspath(__file__))
    polyline_file = os.path.join(base_dir, "ml_models", "road_polyline.json")
    if os.path.exists(polyline_file):
        with open(polyline_file, "r") as f:
            data["road_polyline"] = json.load(f)

    return Response(data)  

@api_view(["GET"])
def search_bus(request):
    query = request.GET.get("q", "")

    buses = Bus.objects.filter(
        Q(bus_number__icontains=query) |
        Q(bus_name__icontains=query) |
        Q(route__route_name__icontains=query) |
        Q(route__start_location__icontains=query) |
        Q(route__end_location__icontains=query)
    ).distinct()

    serializer = BusSerializer(buses, many=True)
    return Response(serializer.data) 

@api_view(["GET"])
def available_buses(request):
    """
    Returns all buses that are not currently assigned to an active journey.
    """
    active_bus_ids = Journey.objects.filter(is_active=True).values_list("bus_id", flat=True)
    available = Bus.objects.exclude(id__in=active_bus_ids)

    data = []
    for b in available:
        data.append({
            "id": b.id,
            "bus_name": b.bus_name,
            "bus_number": b.bus_number,
            "route": b.route.route_name if b.route else "Unassigned",
            "capacity": b.capacity,
            "status": b.status,
            "is_available": True,
        })
    return Response(data, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def start_journey(request):
    try:
        driver = Driver.objects.get(user=request.user)
    except Driver.DoesNotExist:
        driver = Driver.objects.create(
            user=request.user,
            phone=f"+91{request.user.id}{request.user.username[:6]}"
        )

    bus_id = request.data.get("bus_id")
    if not bus_id and driver.assigned_bus:
        bus_id = driver.assigned_bus.id

    if not bus_id:
        return Response(
            {"error": "bus_id is required to start a journey."},
            status=status.HTTP_400_BAD_REQUEST
        )

    try:
        bus = Bus.objects.get(id=bus_id)
    except Bus.DoesNotExist:
        return Response(
            {"error": f"Bus with ID {bus_id} does not exist."},
            status=status.HTTP_404_NOT_FOUND
        )

    # Automatically deactivate any lingering active journey for this driver or bus
    Journey.objects.filter(Q(bus=bus) | Q(driver=driver), is_active=True).update(is_active=False, end_time=timezone.now())

    # Extract coordinates from request body with fallback to recent GPS log (<= 30s)
    lat = request.data.get("latitude")
    lng = request.data.get("longitude")

    if lat is None or lng is None:
        recent_log = GPSLog.objects.filter(bus=bus).order_by("-id").first()
        if recent_log and (timezone.now() - recent_log.timestamp).total_seconds() <= 30.0:
            lat = recent_log.latitude
            lng = recent_log.longitude
        else:
            return Response(
                {"error": "GPS location is required to verify terminal presence before starting a trip."},
                status=status.HTTP_400_BAD_REQUEST
            )

    lat = float(lat)
    lng = float(lng)

    # Server-Side Security Enforcement: Independent Terminal Proximity Verification
    stops = list(BusStop.objects.filter(route=bus.route).order_by("stop_order"))
    if not stops:
        return Response(
            {"error": "No terminal stops configured for this route."},
            status=status.HTTP_400_BAD_REQUEST
        )

    first_stop = stops[0]
    last_stop = stops[-1]

    dist_start_m = haversine_distance(lat, lng, first_stop.latitude, first_stop.longitude) * 1000.0
    dist_end_m = haversine_distance(lat, lng, last_stop.latitude, last_stop.longitude) * 1000.0

    if dist_start_m > MAX_TERMINAL_RADIUS_METERS and dist_end_m > MAX_TERMINAL_RADIUS_METERS:
        logger.warning(
            f"Backend security rejected journey start for Bus #{bus.id}: ({lat}, {lng}) "
            f"is outside terminal radius (Start: {dist_start_m:.1f}m, End: {dist_end_m:.1f}m > {MAX_TERMINAL_RADIUS_METERS}m)"
        )
        return Response(
            {
                "error": "You must be at a route terminal to start a journey.",
                "distance_start_m": round(dist_start_m),
                "distance_end_m": round(dist_end_m),
                "required_radius_m": round(MAX_TERMINAL_RADIUS_METERS),
            },
            status=status.HTTP_400_BAD_REQUEST
        )

    direction = "FORWARD" if dist_start_m <= MAX_TERMINAL_RADIUS_METERS else "REVERSE"

    # Clear stale cached direction/segment state for new journey
    from django.core.cache import cache
    cache.delete(f"trackway:direction:bus_{bus.id}")
    cache.delete(f"trackway:terminus_dwell:bus_{bus.id}")
    for seq in range(1, 40):
        cache.delete(f"trackway:eta:bus_{bus.id}:stop_{seq}")

    # Close any lingering active journeys for this driver
    Journey.objects.filter(driver=driver, is_active=True).update(is_active=False, end_time=timezone.now())

    driver.assigned_bus = bus
    driver.save()

    journey = Journey.objects.create(
        bus=bus,
        driver=driver,
        is_active=True,
        direction=direction,
    )
    logger.info(f"[DIRECTION_GUARD] Created Journey #{journey.id} for Bus #{bus.id} with immutable direction={direction}")

    serializer = JourneySerializer(journey)
    data = dict(serializer.data)
    data["direction"] = direction
    data["start_terminal"] = first_stop.stop_name if direction == "FORWARD" else last_stop.stop_name
    return Response(data, status=status.HTTP_201_CREATED)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def stop_journey(request):
    try:
        driver = Driver.objects.get(user=request.user)
    except Driver.DoesNotExist:
        return Response(
            {"error": "Driver profile not found"},
            status=status.HTTP_404_NOT_FOUND
        )

    journey = Journey.objects.filter(
        driver=driver,
        is_active=True
    ).first()

    if journey:
        journey.is_active = False
        journey.end_time = timezone.now()
        journey.save()

    # Release bus lock
    driver.assigned_bus = None
    driver.save()

    if journey:
        serializer = JourneySerializer(journey)
        return Response(serializer.data, status=status.HTTP_200_OK)

    return Response(
        {"message": "No active journey found, bus released"},
        status=status.HTTP_200_OK
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def active_journey(request):
    """
    Returns the active journey belonging ONLY to the authenticated driver (request.user).
    Guarantees zero cross-contamination across drivers.
    """
    try:
        driver = Driver.objects.get(user=request.user)
    except Driver.DoesNotExist:
        return Response(
            {"has_active_journey": False, "error": "Driver profile not found"},
            status=status.HTTP_404_NOT_FOUND
        )

    journey = Journey.objects.filter(driver=driver, is_active=True).first()
    bus = driver.assigned_bus or (journey.bus if journey else None)

    if journey and bus:
        route = bus.route
        return Response({
            "has_active_journey": True,
            "journey_id": journey.id,
            "bus_id": bus.id,
            "bus_name": bus.bus_name,
            "bus_number": bus.bus_number,
            "route_id": route.id if route else None,
            "route_name": route.route_name if route else "Assigned Route",
            "start_time": journey.start_time.isoformat() if journey.start_time else None,
            "driver_id": driver.id,
            "driver_username": request.user.username,
            "is_broadcasting": True,
        }, status=status.HTTP_200_OK)

    return Response({
        "has_active_journey": False,
        "journey_id": None,
        "bus_id": None,
        "driver_id": driver.id,
        "driver_username": request.user.username,
        "is_broadcasting": False,
    }, status=status.HTTP_200_OK)


@api_view(["POST"])
def login_driver(request):
    username = request.data.get("username")
    password = request.data.get("password")

    if not username or not password:
        return Response(
            {"error": "Please provide both username and password"},
            status=status.HTTP_400_BAD_REQUEST
        )

    user = authenticate(username=username, password=password)

    if not user:
        return Response(
            {"error": "Invalid username or password"},
            status=status.HTTP_401_UNAUTHORIZED
        )

    try:
        driver = Driver.objects.get(user=user)
    except Driver.DoesNotExist:
        return Response(
            {"error": "User is not registered as a driver"},
            status=status.HTTP_403_FORBIDDEN
        )

    token, _ = Token.objects.get_or_create(user=user)

    active_j = Journey.objects.filter(driver=driver, is_active=True).first()
    bus = driver.assigned_bus or (active_j.bus if active_j else None)

    return Response({
        "token": token.key,
        "user_id": user.id,
        "username": user.username,
        "driver_id": driver.id,
        "has_active_journey": (active_j is not None and bus is not None),
        "bus_id": bus.id if bus else None,
        "bus_name": bus.bus_name if bus else "",
        "bus_number": bus.bus_number if bus else None,
        "route_id": bus.route.id if (bus and bus.route) else None,
        "route_name": bus.route.route_name if (bus and bus.route) else "",
        "active_journey_id": active_j.id if active_j else None,
        "start_time": active_j.start_time.isoformat() if (active_j and active_j.start_time) else None,
    })


from .services.journey_state_engine import SynchronizedJourneyEngine


def _lstm_history_logs(bus, journey, latest_log):
    """The journey's GPS fixes from the last ~2 minutes, oldest first.

    Feeds the V5 LSTM's 60 s feature window from stored logs, so the ETA
    is the same whichever gunicorn worker answers the poll.
    """
    try:
        from .services.eta_service import V5_HISTORY_WINDOW_SEC
        since = latest_log.timestamp - timedelta(seconds=V5_HISTORY_WINDOW_SEC)
        logs = list(
            GPSLog.objects.filter(bus=bus, journey=journey, timestamp__gte=since)
            .order_by("-timestamp", "-id")[:200]
        )
        logs.reverse()
        return logs
    except Exception as e:
        logger.error(f"LSTM history query failed: {e}")
        return []


@api_view(["GET"])
def get_bus_eta(request, bus_id):
    bus = get_object_or_404(Bus, id=bus_id)
    active_journey = Journey.objects.filter(bus=bus, is_active=True).order_by("-id").first()
    if not active_journey:
        logger.info(f"[ACTIVE_STATE_DEBUG] Backend get_bus_eta: bus_id={bus.id} journey_id=None journey.is_active=False active_journey=False")
        return Response(
            {
                "bus_id": bus.id,
                "bus_name": bus.bus_name,
                "bus_number": bus.bus_number,
                "route_id": bus.route.id if bus.route else None,
                "route_name": bus.route.route_name if bus.route else "",
                "active_journey": False,
                "journey_id": None,
                "status": "inactive",
                "signal_status": "inactive",
                "message": "This bus is currently not running any journey.",
                "stops_eta": [],
                "travelled_polyline": [],
                "remaining_polyline": [],
                "next_stop": None,
            },
            status=status.HTTP_200_OK
        )

    logger.info(f"[ACTIVE_STATE_DEBUG] Backend get_bus_eta: bus_id={bus.id} journey_id={active_journey.id} journey.is_active=True active_journey=True")
    latest_log = GPSLog.objects.filter(bus=bus, journey=active_journey).order_by("-id").first()
    recent_logs = list(GPSLog.objects.filter(bus=bus, journey=active_journey).order_by("-id")[:6])

    if not latest_log:
        dir_flag = 0 if active_journey.direction == "FORWARD" else 1
        dir_name = "Thaliparamba to Cherupuzha" if active_journey.direction == "FORWARD" else "Cherupuzha to Thaliparamba"
        
        stops = list(BusStop.objects.filter(route=bus.route).order_by("stop_order" if active_journey.direction == "FORWARD" else "-stop_order"))
        polyline = load_road_polyline()
        stops_data = [
            {
                "stop_id": s.id,
                "stop_name": s.stop_name,
                "stop_order": s.stop_order,
                "latitude": s.latitude,
                "longitude": s.longitude,
                "eta_minutes": idx * 3,
                "eta_text": "At Terminal" if idx == 0 else f"{idx * 3} min",
                "status": "arriving" if idx == 0 else "scheduled",
                "arrival_time": "",
            }
            for idx, s in enumerate(stops)
        ]
        
        return Response(
            {
                "bus_id": bus.id,
                "bus_name": bus.bus_name,
                "bus_number": bus.bus_number,
                "route_id": bus.route.id if bus.route else None,
                "route_name": bus.route.route_name if bus.route else "",
                "active_journey": True,
                "journey_id": active_journey.id,
                "direction": active_journey.direction,
                "direction_flag": dir_flag,
                "direction_name": dir_name,
                "status": "stale",
                "signal_status": "stale",
                "message": "Waiting for live GPS location signal",
                "stops_eta": stops_data,
                "travelled_polyline": [],
                "remaining_polyline": polyline,
                "next_stop": stops_data[0] if stops_data else None,
            },
            status=status.HTTP_200_OK
        )

    direction_flag = 0 if active_journey.direction == "FORWARD" else 1
    logger.debug(f"[DIRECTION_GUARD] bus={bus.id} journey={active_journey.id} locked direction={active_journey.direction} (flag={direction_flag})")
    stops = BusStop.objects.filter(route=bus.route)

    state = SynchronizedJourneyEngine.compute_synchronized_state(
        bus_id=bus.id,
        bus_name=bus.bus_name,
        bus_number=bus.bus_number,
        route_id=bus.route.id,
        route_name=bus.route.route_name,
        current_lat=latest_log.latitude,
        current_lng=latest_log.longitude,
        speed_kmh=latest_log.speed,
        timestamp=latest_log.timestamp,
        raw_direction=direction_flag,
        stops=stops,
        recent_logs=recent_logs,
        journey_id=active_journey.id,
        signal_timestamp=ETAEngine.freshness_timestamp(latest_log),
        history_logs=_lstm_history_logs(bus, active_journey, latest_log),
    )
    state["active_journey"] = True
    state["journey_id"] = active_journey.id
    state["direction"] = active_journey.direction
    state["status"] = state.get("signal_status", "live")

    return Response(state)


@api_view(["GET"])
def metrics_summary(request):
    active_journeys = Journey.objects.filter(is_active=True).count()
    active_buses = Bus.objects.filter(status="Active").count()
    summary = TelemetryTracker.get_metrics_summary(
        active_journeys_count=active_journeys,
        active_buses_count=active_buses,
    )
    return Response(summary)


# ---------------------------------------------------------------------------
# Driver self sign-up (protected by a driver code the operator hands out)
# ---------------------------------------------------------------------------
import hmac
import re

from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.auth.password_validation import validate_password
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,30}$")
_SIGNUP_LIMIT_PER_HOUR = 10


def _client_ip(request):
    fwd = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return (fwd.split(",")[0].strip() if fwd else request.META.get("REMOTE_ADDR", "")) or "unknown"


@api_view(["POST"])
def register_driver(request):
    """
    Create a driver account and log it in.

    Body: username, password, driver_code, full_name (optional), phone (optional)
    Returns the same payload as /api/auth/login/ (including the token).
    """
    expected_code = str(getattr(settings, "TRACKWAY_DRIVER_SIGNUP_CODE", "") or "").strip()
    if not expected_code:
        return Response({"error": "Driver sign-up is turned off. Ask the operator to create your account."},
                        status=status.HTTP_403_FORBIDDEN)

    # simple brute-force protection on the driver code
    rate_key = f"trackway:signup:{_client_ip(request)}"
    attempts = cache.get(rate_key, 0)
    if attempts >= _SIGNUP_LIMIT_PER_HOUR:
        return Response({"error": "Too many sign-up attempts. Try again in an hour."},
                        status=status.HTTP_429_TOO_MANY_REQUESTS)
    cache.set(rate_key, attempts + 1, 3600)

    username = str(request.data.get("username") or "").strip()
    password = str(request.data.get("password") or "")
    code = str(request.data.get("driver_code") or "").strip()
    full_name = str(request.data.get("full_name") or "").strip()[:150]
    phone = re.sub(r"[\s-]", "", str(request.data.get("phone") or ""))

    if not hmac.compare_digest(code.upper().encode("utf-8"), expected_code.upper().encode("utf-8")):
        return Response({"error": "Wrong driver code. Ask the bus operator for the correct code."},
                        status=status.HTTP_403_FORBIDDEN)
    if not _USERNAME_RE.match(username):
        return Response({"error": "Username must be 3-30 characters: letters, numbers, _ . or -"},
                        status=status.HTTP_400_BAD_REQUEST)
    if User.objects.filter(username__iexact=username).exists():
        return Response({"error": "This username is already taken. Choose another one."},
                        status=status.HTTP_400_BAD_REQUEST)
    if phone and not re.fullmatch(r"\+?\d{10,13}", phone):
        return Response({"error": "Enter a valid phone number (10 digits), or leave it empty."},
                        status=status.HTTP_400_BAD_REQUEST)
    if phone and Driver.objects.filter(phone=phone).exists():
        return Response({"error": "This phone number is already registered."},
                        status=status.HTTP_400_BAD_REQUEST)

    first, _, last = full_name.partition(" ")
    candidate = User(username=username, first_name=first[:150], last_name=last[:150])
    try:
        validate_password(password, user=candidate)
    except ValidationError as e:
        return Response({"error": " ".join(e.messages)}, status=status.HTTP_400_BAD_REQUEST)

    try:
        with transaction.atomic():
            user = User.objects.create_user(username=username, password=password,
                                            first_name=first[:150], last_name=last[:150])
            driver = Driver.objects.create(user=user, phone=phone or f"u{user.id}"[:15])
    except IntegrityError:
        return Response({"error": "This username or phone is already registered."},
                        status=status.HTTP_400_BAD_REQUEST)

    token, _ = Token.objects.get_or_create(user=user)
    logger.info(f"[SIGNUP] New driver account '{username}' (driver #{driver.id})")
    return Response({
        "token": token.key,
        "user_id": user.id,
        "username": user.username,
        "driver_id": driver.id,
        "has_active_journey": False,
        "bus_id": None,
        "bus_name": "",
        "bus_number": None,
        "route_id": None,
        "route_name": "",
        "active_journey_id": None,
        "start_time": None,
    }, status=status.HTTP_201_CREATED)
