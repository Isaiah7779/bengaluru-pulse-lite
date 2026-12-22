"""One-off diagnostic: does TomTom reconstruct OSRM routes within 8% length? Prints numbers only."""
import math, os, time
import httpx

KEY = os.environ["TOMTOM_API_KEY"]
OSRM = "https://routing.openstreetmap.de/routed-car"
TRIPS = {
    "cmr_to_whitefield_rd": ((13.0206, 77.6418), (13.0005555, 77.6807456)),
    "mg_rd_to_koramangala": ((12.9756, 77.6050), (12.9352, 77.6245)),
    "silkboard_to_ecity": ((12.9177, 77.6233), (12.8452, 77.6602)),
    "hebbal_to_manyata": ((13.0358, 77.5970), (13.0475, 77.6200)),
    "indiranagar_to_whitefield": ((12.9784, 77.6408), (12.9698, 77.7500)),
    "jayanagar_to_majestic": ((12.9250, 77.5938), (12.9767, 77.5713)),
}

def hav(a, b):
    R = 6371000.0
    p1, p2 = math.radians(a[1]), math.radians(b[1])
    dp, dl = p2 - p1, math.radians(b[0] - a[0])
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * R * math.asin(math.sqrt(h))

def downsample(points, n):
    if len(points) <= n:
        return list(points)
    step = (len(points) - 1) / (n - 1)
    return [points[round(i * step)] for i in range(n)]

def by_spacing(points, spacing_m, cap):
    out, acc = [points[0]], 0.0
    for a, b in zip(points, points[1:]):
        acc += hav(a, b)
        if acc >= spacing_m:
            out.append(b); acc = 0.0
    if out[-1] != points[-1]:
        out.append(points[-1])
    return downsample(out, cap)

def tomtom(points, mode, travel_mode):
    o, d = points[0], points[-1]
    params = {"traffic": "true", "travelMode": travel_mode, "routeType": "fastest",
              "computeTravelTimeFor": "all", "routeRepresentation": "summaryOnly", "key": KEY}
    if mode:
        params["reconstructionMode"] = mode
    body = {"supportingPoints": [{"latitude": p[1], "longitude": p[0]} for p in points]}
    try:
        r = httpx.post(f"https://api.tomtom.com/routing/1/calculateRoute/{o[1]},{o[0]}:{d[1]},{d[0]}/json",
                       params=params, json=body, timeout=20)
    except httpx.HTTPError as exc:
        return None, type(exc).__name__
    if r.status_code != 200:
        msg = ""
        try:
            j = r.json()
            msg = str((j.get("detailedError") or j.get("error") or {}).get("message", ""))[:160]
        except Exception:
            pass
        return None, f"HTTP {r.status_code} {msg}".replace(KEY, "***")
    return r.json()["routes"][0]["summary"], ""

calls = 0
for name, (o, d) in TRIPS.items():
    r = httpx.get(f"{OSRM}/route/v1/driving/{o[1]},{o[0]};{d[1]},{d[0]}",
                  params={"overview": "full", "geometries": "geojson", "alternatives": "2", "steps": "false"}, timeout=20)
    routes = r.json().get("routes") or []
    for ri, route in enumerate(routes[:2]):
        coords = route["geometry"]["coordinates"]
        dist = route["distance"]
        print(f"\n== {name} route{ri}: OSRM {dist/1000:.2f} km, free-flow {route['duration']/60:.1f} min, {len(coords)} pts")
        variants = [
            ("current: idx120 normal car", downsample(coords, 120), None, "car"),
            ("current: idx120 normal motorcycle", downsample(coords, 120), None, "motorcycle"),
            ("all points normal car", coords, None, "car"),
            ("spacing25m normal car", by_spacing(coords, 25, 1000), None, "car"),
            ("idx120 track car", downsample(coords, 120), "track", "car"),
            ("all points strict car", coords, "strict", "car"),
        ]
        for label, pts, mode, tm in variants:
            s, err = tomtom(pts, mode, tm)
            calls += 1
            time.sleep(0.25)
            if s is None:
                print(f"  {label:36s} ERROR {err}")
                continue
            L = s["lengthInMeters"]
            diff = abs(L - dist) / dist
            print(f"  {label:36s} TomTom {L/1000:6.2f} km diff {diff:6.1%} {'MATCH ' if diff <= 0.08 else 'REJECT'}"
                  f" live {s['travelTimeInSeconds']/60:5.1f} min noTraffic {s.get('noTrafficTravelTimeInSeconds', 0)/60:5.1f} min pts {len(pts)}")
print(f"\nTomTom calls made: {calls}")
