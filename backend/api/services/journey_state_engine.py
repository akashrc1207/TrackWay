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

from .eta_interval import apply_range as apply_eta_range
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
    (Public wrapper; see _snap_point_with_status for the details.)
    """
    lat_o, lng_o, idx_o, dist_o, _status = _snap_point_with_status(
        lat, lng, polyline, prev_seg_idx, direction_flag, bus_id, journey_id, dt_sec
    )
    return lat_o, lng_o, idx_o, dist_o


# Slack for the realistic-movement checks: GPS noise of one fix plus the
# polyline discretisation (points are ~13-20 m apart). Without it a bus doing
# 110-125 km/h failed the 130 km/h check purely from rounding (2026-10-02).
SNAP_MOVEMENT_SLACK_M = 60.0

# After this many rejected fixes in a row (~10 s at one fix per 2 s) the
# matcher trusts the GPS again instead of keeping the bus frozen.
MAP_MATCH_MAX_REJECTS = 5

# Stop lifecycle: a stop is "departed" once the matched position is this many
# polyline vertices past it (~12 m each) and the bus is > 100 m from it.
DEPARTED_SEG_MARGIN = 3
DEPARTED_LATCH_TIMEOUT_SEC = 6 * 3600


def _snap_point_with_status(
    lat: float,
    lng: float,
    polyline: List[Dict[str, float]],
    prev_seg_idx: Optional[int] = None,
    direction_flag: int = 0,
    bus_id: Optional[int] = None,
    journey_id: Optional[int] = None,
    dt_sec: Optional[float] = None,
) -> Tuple[float, float, int, float, str]:
    """
    Project (lat, lng) onto the nearest line segment of polyline.
    Returns (snapped_lat, snapped_lng, seg_idx, dist_m, status) where status is
    "ok", "rejected" (a movement check refused the point and the previous
    segment was retained) or "offroad" (>150 m from the road, clamped).
    Constrained by direction and previous segment index to avoid false jumps.
    Never falls back to raw GPS for visual position. Enforces MAX_SPEED_KMH jump safety.
    Returns: (snapped_lat, snapped_lng, segment_index, min_dist_meters)
    """
    if not polyline:
        return lat, lng, 0, 0.0, "ok"

    total_pts = len(polyline)

    orig_prev_seg_idx = prev_seg_idx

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

    # After a >2.5km reset, only accept the global match if it is physically
    # reachable along the road in the elapsed time; otherwise keep the old position.
    if (
        prev_seg_idx is None
        and orig_prev_seg_idx is not None
        and 0 <= orig_prev_seg_idx < total_pts
        and dt_sec is not None
        and dt_sec > 0.0
    ):
        from .tracking_config import MAX_SPEED_KMH
        along_m = _along_route_distance_m(polyline, orig_prev_seg_idx, best_idx)
        if along_m > (MAX_SPEED_KMH / 3.6) * dt_sec + 200.0:
            logger.warning(
                f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} teleport rejected: "
                f"{along_m:.0f}m along route in {dt_sec:.1f}s. Retaining seg {orig_prev_seg_idx}."
            )
            kept = polyline[orig_prev_seg_idx]
            return round(kept["latitude"], 6), round(kept["longitude"], 6), orig_prev_seg_idx, round(min_dist_m, 1), "rejected"

    # TASK 5 — REALISTIC MOVEMENT SAFETY CHECK
    # Distance is measured ALONG THE ROAD between the two matched segments
    # (not straight-line from the previous segment's start vertex, which
    # over-counted by up to one segment) and gets SNAP_MOVEMENT_SLACK_M of
    # tolerance. dt_sec must be the time since the last ACCEPTED position (see
    # match_latest_position) so that a rejection can never become permanent.
    if prev_seg_idx is not None and dt_sec is not None and dt_sec > 0.0:
        from .tracking_config import MAX_SPEED_KMH
        jump_dist_m = _along_route_distance_m(polyline, prev_seg_idx, best_idx)
        max_allowed_dist_m = (MAX_SPEED_KMH / 3.6) * dt_sec + SNAP_MOVEMENT_SLACK_M

        if jump_dist_m > max_allowed_dist_m:
            implied_speed = (jump_dist_m / dt_sec) * 3.6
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
                "rejected",
            )

    prog_val = round((best_idx / float(total_pts)) * 100.0, 1)
    logger.debug(
        f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} direction={'reverse' if direction_flag==1 else 'forward'} "
        f"previousSegment={prev_seg_idx} selectedSegment={best_idx} progress={prog_val}% distanceToRoute={min_dist_m:.1f}m"
    )

    if min_dist_m <= 150.0:
        return round(best_lat, 6), round(best_lng, 6), best_idx, round(min_dist_m, 1), "ok"

    # FIX (marker freeze-then-jump): the bus may simply have travelled beyond the
    # short local window (signal gap, offline queue flush, passenger reopened the
    # app). Before clamping, search the rest of the route AHEAD in the journey's
    # direction only (never behind), still bounded by the physical speed limit.
    if prev_seg_idx is not None:
        if direction_flag == 1:
            ext_start, ext_end = 0, max(0, prev_seg_idx - 15)
        else:
            ext_start, ext_end = min(total_pts - 1, prev_seg_idx + 15), total_pts - 1
        if ext_end > ext_start:
            e_lat, e_lng, e_idx, e_dist = _search_segment_range(lat, lng, polyline, ext_start, ext_end)
            if e_dist <= 150.0:
                plausible = True
                if dt_sec is not None and dt_sec > 0.0:
                    from .tracking_config import MAX_SPEED_KMH
                    along_m = _along_route_distance_m(polyline, prev_seg_idx, e_idx)
                    plausible = along_m <= (MAX_SPEED_KMH / 3.6) * dt_sec + 200.0 + SNAP_MOVEMENT_SLACK_M
                if plausible:
                    logger.info(
                        f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} window miss -> "
                        f"extended forward match seg {prev_seg_idx} -> {e_idx} ({e_dist:.1f}m from route)"
                    )
                    return round(e_lat, 6), round(e_lng, 6), e_idx, round(e_dist, 1), "ok"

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
        "offroad",
    )


def _along_route_distance_m(polyline: List[Dict[str, float]], i: int, j: int) -> float:
    a, b = (i, j) if i <= j else (j, i)
    total = 0.0
    for k in range(a, min(b, len(polyline) - 1)):
        p1, p2 = polyline[k], polyline[k + 1]
        total += haversine_distance(p1["latitude"], p1["longitude"], p2["latitude"], p2["longitude"]) * 1000.0
    return total


def match_latest_position(
    bus_id: int,
    journey_id: Optional[int],
    direction_flag: int,
    raw_lat: float,
    raw_lng: float,
    log_timestamp: Optional[datetime],
) -> Tuple[float, float, int, float]:
    """
    Single shared map-matching step used by BOTH /latest-gps (marker) and /eta
    (travelled/remaining polyline + stop statuses), so they can never disagree.
    State is kept per bus + journey. Re-matching the same GPS log is idempotent.
    """
    polyline = load_road_polyline()
    cache_key = f"trackway:map_match:bus_{bus_id}:journey_{journey_id}"
    mm_state = cache.get(cache_key) or {}
    ts_str = (
        log_timestamp.isoformat()
        if (log_timestamp is not None and hasattr(log_timestamp, "isoformat"))
        else (str(log_timestamp) if log_timestamp is not None else None)
    )

    if ts_str is not None and mm_state.get("last_ts") == ts_str and "last_seg" in mm_state:
        return (
            mm_state["snapped_lat"],
            mm_state["snapped_lng"],
            mm_state["last_seg"],
            mm_state.get("dist_m", 0.0),
        )

    prev_seg_idx = mm_state.get("last_seg")

    # dt is measured from the last ACCEPTED position ("anchor_ts"), not from the
    # last processed fix. Before 2026-10-02 it was the last processed fix, so once
    # one point was rejected the retained position fell further behind every
    # 2 s while dt stayed 2 s — the matcher could never catch up and stayed
    # frozen for the rest of the trip (Nayana, journey 128, near Chenayannur).
    anchor_str = mm_state.get("anchor_ts") or mm_state.get("last_ts")
    dt_sec = None
    if anchor_str and log_timestamp is not None:
        try:
            prev_dt = datetime.fromisoformat(anchor_str)
            dt_sec = max(0.1, (log_timestamp - prev_dt).total_seconds())
        except Exception:
            dt_sec = None

    snapped_lat, snapped_lng, seg_idx, dist_m, match_status = _snap_point_with_status(
        raw_lat,
        raw_lng,
        polyline,
        prev_seg_idx=prev_seg_idx,
        direction_flag=direction_flag,
        bus_id=bus_id,
        journey_id=journey_id,
        dt_sec=dt_sec,
    )

    rejected_streak = int(mm_state.get("rejected_streak", 0))
    if match_status == "rejected":
        rejected_streak += 1
        if rejected_streak >= MAP_MATCH_MAX_REJECTS:
            # Safety net: the phone keeps reporting on-road positions the matcher
            # refuses. Trust the GPS and re-anchor rather than freeze the bus.
            r_lat, r_lng, r_idx, r_dist, r_status = _snap_point_with_status(
                raw_lat, raw_lng, polyline, prev_seg_idx=None,
                direction_flag=direction_flag, bus_id=bus_id, journey_id=journey_id,
            )
            if r_dist <= 150.0:
                logger.warning(
                    f"[MAP_MATCH_DEBUG] bus={bus_id} journey={journey_id} {rejected_streak} rejections in a row -> "
                    f"re-anchoring seg {prev_seg_idx} -> {r_idx}"
                )
                snapped_lat, snapped_lng, seg_idx, dist_m, match_status = r_lat, r_lng, r_idx, r_dist, "ok"
    if match_status == "rejected":
        new_anchor = anchor_str
    else:
        rejected_streak = 0
        new_anchor = ts_str

    cache.set(
        cache_key,
        {
            "last_seg": seg_idx,
            "snapped_lat": snapped_lat,
            "snapped_lng": snapped_lng,
            "dist_m": dist_m,
            "last_ts": ts_str,
            "anchor_ts": new_anchor,
            "rejected_streak": rejected_streak,
        },
        timeout=6 * 3600,
    )
    return snapped_lat, snapped_lng, seg_idx, dist_m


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


def road_bearing_at(polyline: List[Dict[str, float]], seg_idx: int, direction_flag: int, look: int = 3) -> float:
    """Bearing of the road at seg_idx, looking a few points ahead in travel direction."""
    n = len(polyline)
    if n < 2:
        return 0.0
    seg_idx = max(0, min(n - 1, seg_idx))
    if direction_flag == 1:
        a, b = seg_idx, max(0, seg_idx - look)
        if a == b:
            a, b = min(n - 1, seg_idx + 1), seg_idx
    else:
        a, b = seg_idx, min(n - 1, seg_idx + look)
        if a == b:
            a, b = max(0, seg_idx - 1), seg_idx
    p1, p2 = polyline[a], polyline[b]
    return round(calculate_bearing(p1["latitude"], p1["longitude"], p2["latitude"], p2["longitude"]), 1)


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
        journey_id: Optional[int] = None,
        signal_timestamp: Optional[datetime] = None,
        history_logs: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        """
        Builds the unified Synchronized Journey State object with explicit Stop Lifecycles.
        signal_timestamp: when the server last heard from the bus (defaults to timestamp).
        """
        sig_ts = signal_timestamp if signal_timestamp is not None else timestamp
        polyline = load_road_polyline()
        total_segs = len(polyline)
        stop_seg_map = map_stops_to_polyline_segments(polyline)

        # 1. Snap location to road polyline — shared, direction-constrained state
        #    (same result the /latest-gps marker uses).
        snapped_lat, snapped_lng, seg_idx, snap_error_m = match_latest_position(
            bus_id, journey_id, raw_direction, current_lat, current_lng, timestamp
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

        # 4. Bearing = direction of the ROAD at the bus position, in travel direction
        bearing = road_bearing_at(polyline, seg_idx, direction_flag)

        # 5. Stop Progression & Lifecycle Classification
        from .eta_engine import ETAEngine

        ordered_stops = list(stops)
        if direction_flag == 1:
            ordered_stops.sort(key=lambda s: s.stop_order, reverse=True)
        else:
            ordered_stops.sort(key=lambda s: s.stop_order)

        eta_results = []
        next_stop_info = None
        # First upcoming stop = the stop the V5 LSTM predicts for (training
        # definition: the next stop changes when the bus enters 100 m).
        lstm_next_order = None

        departed_key = f"trackway:departed_upto:bus_{bus_id}:journey_{journey_id}:dir_{direction_flag}"
        departed_upto = cache.get(departed_key) if journey_id is not None else None
        new_departed_upto = departed_upto

        # Find closest stop_order for current snapped position
        closest_stop, _ = closest_stop_id(snapped_lat, snapped_lng)

        for stop in ordered_stops:
            s_order = stop.stop_order
            s_seg = stop_seg_map.get(s_order, 0)
            dist_to_stop_m = (
                haversine_distance(snapped_lat, snapped_lng, stop.latitude, stop.longitude)
                * 1000.0
            )

            # Departed = the map-matched bus is past the stop ALONG THE ROAD and
            # outside its 100 m arrival circle. The matcher never moves
            # backwards, so this is monotonic. (The old rule used the
            # straight-line closest stop, which wobbles between nearby stops
            # such as Alakode New Bazar / Alakode and made "Departed" flip
            # back to "Next".) Once departed, a stop stays departed for the
            # rest of the journey (latched in the shared cache).
            if direction_flag == 0:
                past_on_road = seg_idx > s_seg + DEPARTED_SEG_MARGIN
                latched = departed_upto is not None and s_order <= departed_upto
            else:
                past_on_road = seg_idx < s_seg - DEPARTED_SEG_MARGIN
                latched = departed_upto is not None and s_order >= departed_upto
            is_departed = latched or (past_on_road and dist_to_stop_m > 100.0)
            if is_departed and not latched:
                if direction_flag == 0:
                    new_departed_upto = s_order if new_departed_upto is None else max(new_departed_upto, s_order)
                else:
                    new_departed_upto = s_order if new_departed_upto is None else min(new_departed_upto, s_order)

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
                if lstm_next_order is None:
                    lstm_next_order = s_order
                    if history_logs:
                        from .eta_service import prime_v5_predictor
                        prime_v5_predictor(
                            bus_id, direction_flag, lstm_next_order, history_logs
                        )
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
                    next_stop_order=lstm_next_order,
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
                "signal_status": ETAEngine.get_signal_status(sig_ts),
                "is_ml": True,
            }
            if status_str == "upcoming":
                # Honest ETA range (weekly conformal calibration); no-op until calibrated.
                apply_eta_range(stop_dict)
            eta_results.append(stop_dict)

            if next_stop_info is None and status_str in ("arriving", "upcoming"):
                next_stop_info = stop_dict

        if journey_id is not None and new_departed_upto != departed_upto:
            cache.set(departed_key, new_departed_upto, timeout=DEPARTED_LATCH_TIMEOUT_SEC)

        signal_status = ETAEngine.get_signal_status(sig_ts)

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
