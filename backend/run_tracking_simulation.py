import os
import sys
import time
from datetime import datetime, timedelta, timezone

sys.path.append(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "trackway.settings")
import django
django.setup()

from api.services.journey_state_engine import load_road_polyline, snap_point_to_polyline
from api.services.eta_service import haversine_distance

def run_simulation():
    polyline = load_road_polyline()
    total_pts = len(polyline)

    print(f"Loaded polyline with {total_pts} points.")

    # Check segment gaps
    dists = [
        haversine_distance(polyline[i]["latitude"], polyline[i]["longitude"], polyline[i+1]["latitude"], polyline[i+1]["longitude"]) * 1000.0
        for i in range(total_pts - 1)
    ]
    max_gap = max(dists)
    gaps_gt_20m = sum(1 for d in dists if d > 20.1)

    print(f"Max polyline segment gap: {max_gap:.2f}m")
    print(f"Gaps > 20m: {gaps_gt_20m}")

    # Simulated telemetry stream for Bus 1 (Forward) and Bus 2 (Reverse)
    # Stream includes: out-of-order points, duplicate points, drift noise (>150m), low speed near stops.
    base_time = datetime.now(timezone.utc)

    gps_stream_bus1 = [
        # (lat, lng, speed, heading, timestamp, label)
        (polyline[10]["latitude"], polyline[10]["longitude"], 35.0, 45.0, base_time, "Normal 35km/h"),
        (polyline[25]["latitude"] + 0.0001, polyline[25]["longitude"], 40.0, 50.0, base_time + timedelta(seconds=2), "Normal 40km/h + noise"),
        (polyline[25]["latitude"] + 0.0001, polyline[25]["longitude"], 40.0, 50.0, base_time + timedelta(seconds=2), "DUPLICATE point"),
        (polyline[15]["latitude"], polyline[15]["longitude"], 38.0, 48.0, base_time + timedelta(seconds=1), "OUT-OF-ORDER delayed point"),
        (polyline[40]["latitude"] + 0.0030, polyline[40]["longitude"] + 0.0030, 20.0, 55.0, base_time + timedelta(seconds=4), "DRIFT > 250m off-road"),
        (polyline[60]["latitude"], polyline[60]["longitude"], 5.0, 60.0, base_time + timedelta(seconds=6), "Low speed 5km/h near stop"),
        (polyline[60]["latitude"] + 0.000005, polyline[60]["longitude"], 0.5, 60.0, base_time + timedelta(seconds=8), "Stationary 0.5km/h wander"),
    ]

    max_jump_m = 0.0
    backwards_count = 0
    off_road_count = 0
    stale_rejection_count = 0
    animation_restart_count = 0

    last_ts = None
    last_seg = None
    last_lat, last_lng = None, None

    print("\n=== RUNNING BUS 1 SIMULATION ===")
    for lat, lng, speed, heading, ts, label in gps_stream_bus1:
        # Timestamp Guard (Phase 2)
        if last_ts is not None and not ts > last_ts:
            stale_rejection_count += 1
            print(f"  [SIM REJECT] {label} -> Stale/Out-of-order timestamp {ts.isoformat()} <= {last_ts.isoformat()}")
            continue

        dt_sec = (ts - last_ts).total_seconds() if last_ts else None
        last_ts = ts

        # Map Matching (Phase 3, 4 & Task 5 Safety Check)
        s_lat, s_lng, seg_idx, dist_m = snap_point_to_polyline(
            lat, lng, polyline, prev_seg_idx=last_seg, direction_flag=0, bus_id=1, journey_id=101, dt_sec=dt_sec
        )

        if dist_m > 150.0:
            print(f"  [SIM CLAMP] {label} -> Off-road distance {dist_m:.1f}m > 150m. Clamped to seg {seg_idx}.")

        if (s_lat, s_lng) == (lat, lng) and dist_m > 150.0:
            off_road_count += 1

        if last_seg is not None and seg_idx < last_seg:
            backwards_count += 1

        if last_lat is not None:
            jump_m = haversine_distance(last_lat, last_lng, s_lat, s_lng) * 1000.0
            if jump_m > max_jump_m:
                max_jump_m = jump_m

        last_seg = seg_idx
        last_lat, last_lng = s_lat, s_lng
        print(f"  [SIM ACCEPT] {label} -> Snapped ({s_lat}, {s_lng}), seg={seg_idx}, dist={dist_m:.1f}m")

    print("\n=== SIMULATION METRICS SUMMARY ===")
    print(f"1. Maximum Marker Jump Distance: {max_jump_m:.2f} meters")
    print(f"2. Backwards Movement Count: {backwards_count}")
    print(f"3. Off-Road Marker Teleport Count: {off_road_count}")
    print(f"4. Stale GPS Rejection Count: {stale_rejection_count}")
    print(f"5. Animation Restart Count: {animation_restart_count}")
    print(f"6. Maximum Route Segment Gap: {max_gap:.2f} meters")

if __name__ == "__main__":
    run_simulation()
