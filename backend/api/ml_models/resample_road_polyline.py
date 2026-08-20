import os
import json
import math

def haversine_distance(lat1, lon1, lat2, lon2):
    R = 6371000.0  # Earth radius in meters
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dg = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0)**2 + math.cos(p1) * math.cos(p2) * math.sin(dg / 2.0)**2
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return R * c

def resample_polyline(input_path, output_path, max_step_meters=20.0):
    with open(input_path, "r") as f:
        pts = json.load(f)

    if not pts:
        print("Empty polyline input.")
        return

    n_before = len(pts)
    dists_before = [
        haversine_distance(pts[i]["latitude"], pts[i]["longitude"], pts[i+1]["latitude"], pts[i+1]["longitude"])
        for i in range(n_before - 1)
    ]
    max_gap_before = max(dists_before) if dists_before else 0.0
    avg_gap_before = sum(dists_before) / len(dists_before) if dists_before else 0.0
    gaps_gt_20m_before = sum(1 for d in dists_before if d > 20.0)

    new_pts = [pts[0]]

    for i in range(n_before - 1):
        p1 = pts[i]
        p2 = pts[i+1]
        dist = haversine_distance(p1["latitude"], p1["longitude"], p2["latitude"], p2["longitude"])

        if dist > max_step_meters:
            num_subsegments = math.ceil(dist / max_step_meters)
            for k in range(1, num_subsegments):
                frac = k / float(num_subsegments)
                sub_lat = p1["latitude"] + (p2["latitude"] - p1["latitude"]) * frac
                sub_lng = p1["longitude"] + (p2["longitude"] - p1["longitude"]) * frac
                new_pts.append({
                    "latitude": round(sub_lat, 6),
                    "longitude": round(sub_lng, 6)
                })
        new_pts.append(p2)

    n_after = len(new_pts)
    dists_after = [
        haversine_distance(new_pts[i]["latitude"], new_pts[i]["longitude"], new_pts[i+1]["latitude"], new_pts[i+1]["longitude"])
        for i in range(n_after - 1)
    ]
    max_gap_after = max(dists_after) if dists_after else 0.0
    avg_gap_after = sum(dists_after) / len(dists_after) if dists_after else 0.0
    gaps_gt_20m_after = sum(1 for d in dists_after if d > max_step_meters + 0.1)

    with open(output_path, "w") as f:
        json.dump(new_pts, f, indent=2)

    print("=== POLYLINE RESAMPLING REPORT ===")
    print(f"Points Before: {n_before} | Points After: {n_after}")
    print(f"Max Segment Gap Before: {max_gap_before:.2f}m | Max Segment Gap After: {max_gap_after:.2f}m")
    print(f"Avg Segment Gap Before: {avg_gap_before:.2f}m | Avg Segment Gap After: {avg_gap_after:.2f}m")
    print(f"Gaps > 20m Before: {gaps_gt_20m_before} | Gaps > 20m After: {gaps_gt_20m_after}")

if __name__ == "__main__":
    base_dir = os.path.dirname(os.path.abspath(__file__))
    poly_path = os.path.join(base_dir, "road_polyline.json")
    resample_polyline(poly_path, poly_path, max_step_meters=20.0)
