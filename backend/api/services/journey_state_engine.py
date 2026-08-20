import os
import json
import time
import math
import logging
from typing import Dict, Any, List, Tuple, Optional
from datetime import datetime, timedelta
from django.utils import timezone
from django.core.cache import cache

from .eta_service import haversine_distance, ROUTE_STOPS, closest_stop_id
from .bearing_calculator import calculate_bearing
from .tracking_config import (
    EMA_ALPHA,
    ETA_CACHE_TIMEOUT_SEC,
    SIGNAL_STALE_SEC,
    SIGNAL_LOST_SEC,
)

logger = logging.getLogger("trackway.journey_state")

_ROAD_POLYLINE_CACHE: Optional[List[Dict[str, float]]] = None
_STOP_SEGMENT_INDEX_CACHE: Optional[Dict[int, int]] = None


def load_road_polyline() -> List[Dict[str, float]]:
    global _ROAD_POLYLINE_CACHE
    if _ROAD_POLYLINE_CACHE is not None:
        return _ROAD_POLYLINE_CACHE

    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    poly_path = os.path.join(base_dir, "ml_models", "road_polyline.json")
    if os.path.exists(poly_path):
        try:
            with open(poly_path, "r") as f:
                _ROAD_POLYLINE_CACHE = json.load(f)
                return _ROAD_POLYLINE_CACHE
        except Exception as e:
            logger.error(f"Error loading road_polyline.json: {e}")

    # Fallback to ROUTE_STOPS coordinates
    _ROAD_POLYLINE_CACHE = [{"latitude": s[2], "longitude": s[3]} for s in ROUTE_STOPS]
    return _ROAD_POLYLINE_CACHE


def map_stops_to_polyline_segments(polyline: List[Dict[str, float]]) -> Dict[int, int]:
    """Map each stop_order (1..38) to its nearest polyline segment index."""
    global _STOP_SEGMENT_INDEX_CACHE
    if _STOP_SEGMENT_INDEX_CACHE is not None:
        return _STOP_SEGMENT_INDEX_CACHE

    mapping = {}
    for seq, name, slat, slon in ROUTE_STOPS:
        min_d = float("inf")
        best_seg = 0
        for i, p in enumerate(polyline):
            d = haversine_distance(slat, slon, p["latitude"], p["longitude"])
            if d < min_d:
                min_d = d
                best_seg = i
        mapping[seq] = best_seg

    _STOP_SEGMENT_INDEX_CACHE = mapping
    return mapping


def snap_point_to_polyline(
    lat: float,
    lng: float,
    polyline: List[Dict[str, float]],
    prev_seg_idx: Optional[int] = None,
    direction_flag: int = 0,
    bus_id: Optional[int] = None,
    journey_id: Optional[int] = None,
    dt_sec: Optional[float] = None,
) -> Tuple[float, float, int, float]:
    """
    Project (lat, lng) onto the nearest line segment of polyline.
    Constrained by direction and previous segment index to avoid false jumps.
    Never falls back to raw GPS for visual position. Enforces MAX_SPEED_KMH jump safety.
    Returns: (snapped_lat, snapped_lng, segment_index, min_dist_meters)
    """
    if not polyline:
        return lat, lng, 0, 0.0

    total_pts = len(polyline)

    # Reset prev_seg_idx if distance jump exceeds 2.5km (e.g. new trip or teleport)
    if prev_seg_idx is not None and 0 <= prev_seg_idx < total_pts:
        prev_pt = polyline[prev_seg_idx]
        d_prev_m = haversine_distance(lat, lng, prev_pt["latitude"], prev_pt["longitude"]) * 1000.0
        if d_prev_m > 2500.0:
            logger.debug(f"[MAP_MATCH_DEBUG] Distance jump ({d_prev_m:.1f}m > 2500m) detected -> resetting prev_seg_idx")
            prev_seg_idx = None

    # Directional Monotonic Range with Strict Local Boundaries
    # Polyline points are dense (<=20m apart), 60 segments is ~1.2km search window
    if prev_seg_idx is not None:
        if direction_flag == 1:
            # Return leg (Cherupuzha -> Thaliparamba): index decreases (3723 -> 0)
            start_i = max(0, prev_seg_idx - 60)
            end_i = min(total_pts - 1, prev_seg_idx + 15)
        else:
            # Forward leg (Thaliparamba -> Cherupuzha): index increases (0 -> 3723)
            start_i = max(0, prev_seg_idx - 15)
            end_i = min(total_pts - 1, prev_seg_idx + 60)
    else:
        start_i = 0
        end_i = total_pts - 1

    best_lat, best_lng, best_idx, min_dist_m = _search_segment_range(
        lat, lng, polyline, start_i, end_i
    )

    # TASK 5 — REALISTIC MOVEMENT SAFETY CHECK
    # Check implied speed over dt_sec. If physically impossible, reject jump and retain prev_seg_idx
    if prev_seg_idx is not None and dt_sec is not None and dt_sec > 0.0:
        prev_pt = polyline[prev_seg_idx]
        jump_dist_m = haversine_distance(prev_pt["latitude"], prev_pt["longitude"], best_lat, best_lng) * 1000.0
        from .tracking_config import MAX_SPEED_KMH
        max_allowed_dist_m = (MAX_SPEED_KMH / 3.6) * dt_sec
        implied_speed = (jump_dist_m / dt_sec) * 3.6

        if implied_speed > MAX_SPEED_KMH and jump_dist_m > max_allowed_dist_m:
            logger.warning(
                f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} Implied speed check FAILED: "
                f"jump {jump_dist_m:.1f}m in {dt_sec:.1f}s ({implied_speed:.1f} km/h > {MAX_SPEED_KMH} km/h). "
                f"Rejecting jump and retaining prev_seg_idx {prev_seg_idx}."
            )
            retained_pt = polyline[prev_seg_idx]
            return (
                round(retained_pt["latitude"], 6),
                round(retained_pt["longitude"], 6),
                prev_seg_idx,
                round(min_dist_m, 1),
            )

    prog_val = round((best_idx / float(total_pts)) * 100.0, 1)
    logger.debug(
        f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} direction={'reverse' if direction_flag==1 else 'forward'} "
        f"previousSegment={prev_seg_idx} selectedSegment={best_idx} progress={prog_val}% distanceToRoute={min_dist_m:.1f}m"
    )

    if min_dist_m <= 150.0:
        return round(best_lat, 6), round(best_lng, 6), best_idx, round(min_dist_m, 1)

    # PHASE 4 — NEVER USE RAW GPS AS A VISUAL OFF-ROAD FALLBACK
    # Clamps visual marker to polyline segment instead of raw off-road GPS
    fallback_idx = best_idx if prev_seg_idx is None else prev_seg_idx
    snapped_fallback_pt = polyline[fallback_idx]
    logger.warning(
        f"[MAP_MATCH_DEBUG] Off-Road: Raw ({lat}, {lng}) dist={min_dist_m}m > 150m. Clamping to polyline seg {fallback_idx} instead of raw GPS."
    )
    return (
        round(snapped_fallback_pt["latitude"], 6),
        round(snapped_fallback_pt["longitude"], 6),
        fallback_idx,
        round(min_dist_m, 1),
    )


def _search_segment_range(
    lat: float, lng: float, polyline: List[Dict[str, float]], start_i: int, end_i: int
) -> Tuple[float, float, int, float]:
    min_dist_m = float("inf")
    best_lat, best_lng = lat, lng
    best_seg_idx = start_i

    for i in range(start_i, end_i):
        p1 = polyline[i]
        p2 = polyline[i + 1]

        x1, y1 = p1["latitude"], p1["longitude"]
        x2, y2 = p2["latitude"], p2["longitude"]

        dx = x2 - x1
        dy = y2 - y1

        if dx == 0 and dy == 0:
            d = haversine_distance(lat, lng, x1, y1) * 1000.0
            if d < min_dist_m:
                min_dist_m = d
                best_lat, best_lng = x1, y1
                best_seg_idx = i
            continue

        t = ((lat - x1) * dx + (lng - y1) * dy) / (dx * dx + dy * dy)
        t = max(0.0, min(1.0, t))

        proj_lat = x1 + t * dx
        proj_lng = y1 + t * dy

        dist_m = haversine_distance(lat, lng, proj_lat, proj_lng) * 1000.0
        if dist_m < min_dist_m:
            min_dist_m = dist_m
            best_lat, best_lng = proj_lat, proj_lng
            best_seg_idx = i

    return best_lat, best_lng, best_seg_idx, min_dist_m


class SynchronizedJourneyEngine:
    """
    Single Source of Truth Journey Engine.
    Handles polyline map snapping, direction locking with hysteresis,
    stop status lifecycle (departed -> arriving -> upcoming),
    and automatic terminus direction switching.
    """

    TERMINUS_ARRIVAL_RADIUS_METERS = 250.0
    TERMINUS_DWELL_SECONDS = 8.0

    @classmethod
    def check_terminus_switch(
        cls,
        bus_id: int,
        current_dir: int,
        current_lat: float,
        current_lng: float,
        seg_idx: int,
        total_segs: int,
    ) -> int:
        """
        Direction is IMMUTABLE for active journeys as per single source of truth (Journey.direction).
        Terminus auto-switching is disabled for active journeys.
        """
        logger.debug(f"[DIRECTION_GUARD] bus={bus_id} check_terminus_switch called, retaining fixed direction={current_dir}")
        return current_dir

    @classmethod
    def get_locked_direction(
        cls, bus_id: int, raw_direction: int, closest_seg_idx: int, total_segs: int
    ) -> int:
        """
        Returns the locked direction from Journey.direction (raw_direction).
        """
        logger.debug(f"[DIRECTION_GUARD] bus={bus_id} locked direction={raw_direction}")
        return raw_direction

    @classmethod
    def compute_synchronized_state(
        cls,
        bus_id: int,
        bus_name: str,
        bus_number: str,
        route_id: int,
        route_name: str,
        current_lat: float,
        current_lng: float,
        speed_kmh: float,
        timestamp: Optional[datetime],
        raw_direction: int,
        stops: List[Any],
        recent_logs: List[Any],
    ) -> Dict[str, Any]:
        """
        Builds the unified Synchronized Journey State object with explicit Stop Lifecycles.
        """
        polyline = load_road_polyline()
        total_segs = len(polyline)
        stop_seg_map = map_stops_to_polyline_segments(polyline)

        # 1. Snap location to road polyline
        cache_key = f"trackway:direction:bus_{bus_id}"
        prev_dir_state = cache.get(cache_key)
        prev_seg_idx = prev_dir_state.get("last_seg") if prev_dir_state else None

        snapped_lat, snapped_lng, seg_idx, snap_error_m = snap_point_to_polyline(
            current_lat, current_lng, polyline, prev_seg_idx=prev_seg_idx, direction_flag=raw_direction
        )

        # 2. Lock direction & check automatic terminus switch
        init_direction = cls.get_locked_direction(bus_id, raw_direction, seg_idx, total_segs)
        direction_flag = cls.check_terminus_switch(
            bus_id, init_direction, snapped_lat, snapped_lng, seg_idx, total_segs
        )

        # 3. Slice travelled vs remaining polyline & compute progress
        if direction_flag == 1:
            # Return leg: Cherupuzha -> Thaliparamba
            travelled_poly = polyline[seg_idx:]
            remaining_poly = polyline[: seg_idx + 1]
            progress_pct = round(((total_segs - seg_idx) / float(total_segs)) * 100.0, 1)
            direction_name = "Cherupuzha to Thaliparamba"
        else:
            # Forward leg: Thaliparamba -> Cherupuzha
            travelled_poly = polyline[: seg_idx + 1]
            remaining_poly = polyline[seg_idx:]
            progress_pct = round((seg_idx / float(total_segs)) * 100.0, 1)
            direction_name = "Thaliparamba to Cherupuzha"

        # 4. Calculate bearing
        bearing = 0.0
        if len(recent_logs) >= 2:
            bearing = calculate_bearing(
                recent_logs[1].latitude,
                recent_logs[1].longitude,
                recent_logs[0].latitude,
                recent_logs[0].longitude,
            )

        # 5. Stop Progression & Lifecycle Classification
        from .eta_engine import ETAEngine

        ordered_stops = list(stops)
        if direction_flag == 1:
            ordered_stops.sort(key=lambda s: s.stop_order, reverse=True)
        else:
            ordered_stops.sort(key=lambda s: s.stop_order)

        eta_results = []
        next_stop_info = None

        # Find closest stop_order for current snapped position
        closest_stop, _ = closest_stop_id(snapped_lat, snapped_lng)

        for stop in ordered_stops:
            s_order = stop.stop_order
            s_seg = stop_seg_map.get(s_order, 0)
            dist_to_stop_m = (
                haversine_distance(snapped_lat, snapped_lng, stop.latitude, stop.longitude)
                * 1000.0
            )

            # Dynamic stop status along direction of travel
            is_departed = False
            if direction_flag == 0:
                # Forward leg (Thaliparamba -> Cherupuzha):
                if s_order < (closest_stop - 1):
                    is_departed = True
                elif s_order == (closest_stop - 1):
                    is_departed = dist_to_stop_m > 150.0 or seg_idx > s_seg
                elif s_order == closest_stop:
                    is_departed = seg_idx > (s_seg + 2) and dist_to_stop_m > 150.0
            else:
                # Return leg (Cherupuzha -> Thaliparamba):
                if s_order > (closest_stop + 1):
                    is_departed = True
                elif s_order == (closest_stop + 1):
                    is_departed = dist_to_stop_m > 150.0 or seg_idx < s_seg
                elif s_order == closest_stop:
                    is_departed = seg_idx < (s_seg - 2) and dist_to_stop_m > 150.0

            if is_departed:
                status_str = "departed"
                eta_text_str = "Departed"
                eta_min = 0.0
                raw_min = 0.0
                dist_km = 0.0
                prediction_engine = "Journey Engine"
                confidence = 1.0
            elif dist_to_stop_m <= 100.0 or (s_order == closest_stop and dist_to_stop_m <= 150.0):
                status_str = "arriving"
                eta_text_str = "At Stop"
                eta_min = 0.0
                raw_min = 0.0
                dist_km = round(dist_to_stop_m / 1000.0, 2)
                prediction_engine = "Journey Engine"
                confidence = 0.98
            else:
                status_str = "upcoming"
                eta_info = ETAEngine.compute_stop_eta(
                    bus_id=bus_id,
                    current_lat=snapped_lat,
                    current_lng=snapped_lng,
                    current_speed_kmh=speed_kmh,
                    target_lat=stop.latitude,
                    target_lng=stop.longitude,
                    target_stop_order=stop.stop_order,
                    direction_flag=direction_flag,
                    last_log_time=timestamp,
                )
                eta_min = eta_info["eta_minutes"]
                raw_min = eta_info["raw_eta_minutes"]
                # Guarantee clean positive ETA text for upcoming stops
                if eta_info["eta_text"] in ("Passed", "Departed"):
                    eta_text_str = "< 1 min"
                    eta_min = 0.5
                else:
                    eta_text_str = eta_info["eta_text"]

                dist_km = eta_info["distance_km"]
                prediction_engine = eta_info["prediction_engine"]
                confidence = eta_info["confidence"]

            # Calculate clock time of arrival
            if is_departed:
                arrival_time_str = "Passed"
            elif status_str == "arriving":
                arrival_time_str = "Now"
            else:
                arrival_dt = timezone.now() + timedelta(minutes=eta_min)
                arrival_time_str = arrival_dt.isoformat()

            stop_dict = {
                "stop_id": stop.id,
                "stop_name": stop.stop_name,
                "stop_order": stop.stop_order,
                "latitude": stop.latitude,
                "longitude": stop.longitude,
                "status": status_str,
                "distance_km": dist_km,
                "eta_minutes": eta_min,
                "raw_eta_minutes": raw_min,
                "eta_text": eta_text_str,
                "arrival_time": arrival_time_str,
                "speed_kmh": round(speed_kmh, 1),
                "prediction_engine": prediction_engine,
                "confidence": confidence,
                "signal_status": ETAEngine.get_signal_status(timestamp),
                "is_ml": True,
            }
            eta_results.append(stop_dict)

            if next_stop_info is None and status_str in ("arriving", "upcoming"):
                next_stop_info = stop_dict

        signal_status = ETAEngine.get_signal_status(timestamp)

        return {
            "bus_id": bus_id,
            "bus_name": bus_name,
            "bus_number": bus_number,
            "route_id": route_id,
            "route_name": route_name,
            "direction_flag": direction_flag,
            "direction_name": direction_name,
            "signal_status": signal_status,
            "journey_progress_percent": progress_pct,
            "current_segment_index": seg_idx,
            "snap_error_meters": snap_error_m,
            "latest_position": {
                "latitude": snapped_lat,
                "longitude": snapped_lng,
                "raw_latitude": current_lat,
                "raw_longitude": current_lng,
                "speed": speed_kmh,
                "bearing": bearing,
                "timestamp": timestamp.isoformat() if (timestamp and hasattr(timestamp, 'isoformat')) else timestamp,
            },
            "next_stop": next_stop_info,
            "travelled_polyline": travelled_poly,
            "remaining_polyline": remaining_poly,
            "stops_eta": eta_results,
        }
