"""One-off diagnostic 2: CMR Road origins as the live app geocodes them; where do mismatches come from?"""
import math, os, time
from urllib.parse import quote
import httpx

KEY = os.environ["TOMTOM_API_KEY"]
OSRM = "https://routing.openstreetmap.de/routed-car"
DEST = (13.0005555, 77.6807456)
calls = 0

def hav(a, b):  # [lon, lat]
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

def search(q):
    global calls
    calls += 1
    r = httpx.get(f"https://api.tomtom.com/search/2/search/{quote(q, safe='')}.json",
                  params={"typeahead": "true", "limit": 4, "countrySet": "IN", "language": "en-GB", "lat": 12.9716,
                          "lon": 77.5946, "topLeft": "13.25,77.35", "btmRight": "12.75,77.85", "key": KEY}, timeout=20)
    out = []
    for res in r.json().get("results", []):
        p = res.get("position") or {}
        label = (res.get("poi") or {}).get("name") or (res.get("address") or {}).get("freeformAddress", "")
        out.append((f"{q} -> {label[:40]}", (float(p["lat"]), float(p["lon"]))))
    return out

def tomtom(points, rep="summaryOnly", mode=None):
    global calls
    calls += 1
    o, d = points[0], points[-1]
    params = {"traffic": "true", "travelMode": "motorcycle", "routeType": "fastest", "computeTravelTimeFor": "all",
              "routeRepresentation": rep, "key": KEY}
    if mode:
        params["reconstructionMode"] = mode
    body = {"supportingPoints": [{"latitude": p[1], "longitude": p[0]} for p in points]}
    r = httpx.post(f"https://api.tomtom.com/routing/1/calculateRoute/{o[1]},{o[0]}:{d[1]},{d[0]}/json",
                   params=params, json=body, timeout=20)
    if r.status_code != 200:
        return None
    return r.json()["routes"][0]

def off_route(tt_pts, osrm_coords):
    """Length of the TomTom line farther than 40 m from every OSRM vertex, split into start/middle/end thirds."""
    dense = osrm_coords
    parts = [0.0, 0.0, 0.0]
    total = sum(hav(a, b) for a, b in zip(tt_pts, tt_pts[1:])) or 1
    run = 0.0
    for a, b in zip(tt_pts, tt_pts[1:]):
        seg = hav(a, b)
        mid = [(a[0] + b[0]) / 2, (a[1] + b[1]) / 2]
        if min(hav(mid, c) for c in dense) > 40:
            parts[min(2, int(3 * run / total))] += seg
        run += seg
    return parts

origins = [("diag1 point", (13.0206, 77.6418))]
for q in ["CMR Road", "Pixemix CMR Road", "Kalyan Nagar"]:
    origins += search(q)
    time.sleep(0.3)

for label, o in origins:
    r = httpx.get(f"{OSRM}/route/v1/driving/{o[1]},{o[0]};{DEST[1]},{DEST[0]}",
                  params={"overview": "full", "geometries": "geojson", "alternatives": "2", "steps": "false"}, timeout=20)
    routes = r.json().get("routes") or []
    print(f"\n== origin {label} @ {o[0]:.5f},{o[1]:.5f}; OSRM snapped start {routes[0]['geometry']['coordinates'][0] if routes else None}")
    for ri, route in enumerate(routes[:3]):
        coords = route["geometry"]["coordinates"]
        dist = route["distance"]
        tt = tomtom(downsample(coords, 120), rep="polyline")
        time.sleep(0.25)
        if tt is None:
            print(f"  route{ri} OSRM {dist/1000:.2f} km: TomTom error"); continue
        L = tt["summary"]["lengthInMeters"]
        diff = abs(L - dist) / dist
        line = f"  route{ri} OSRM {dist/1000:5.2f} km  TomTom {L/1000:5.2f} km  diff {diff:6.1%} {'MATCH ' if diff <= 0.08 else 'REJECT'}"
        line += f"  live {tt['summary']['travelTimeInSeconds']/60:4.1f} min"
        if diff > 0.08:
            pts = [[p["longitude"], p["latitude"]] for leg in tt["legs"] for p in leg["points"]]
            s, m, e = off_route(pts, coords)
            line += f"  | off-route m: start {s:.0f}, middle {m:.0f}, end {e:.0f}"
            tr = tomtom(downsample(coords, 120), mode="track")
            if tr:
                Lt = tr["summary"]["lengthInMeters"]
                line += f"  | track {Lt/1000:.2f} km diff {abs(Lt-dist)/dist:.1%}"
        print(line)
print(f"\nTomTom calls made: {calls}")
