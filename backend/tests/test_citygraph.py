"""Small-road graph routing prototype (citygraph): graph, Dijkstra, live matching, API."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import random
import struct
from collections import deque

import pytest

from citygraph import mvt
from citygraph.build_graph import EXTENT, global_to_lonlat, lonlat_to_global
from citygraph.dijkstra import INF, dijkstra
from citygraph.graph import RoadGraph, load_area
from citygraph.live_traffic import EdgeTraffic, FlowLine, TrafficSnapshot, flow_lines_from_tile, match_edges
from citygraph.planner import PlanError, TYPICAL_SPEED_KMPH, edge_times, plan_route

ITPL = (12.9860, 77.7310)
HOPE_FARM = (12.9846, 77.7536)
VARTHUR_KODI = (12.9560, 77.7466)
KUNDALAHALLI = (12.9600, 77.7170)


@pytest.fixture(scope="module")
def graph() -> RoadGraph:
    return load_area("whitefield")


# ------------------------------------------------------------------ graph
def test_graph_covers_small_roads(graph):
    classes = {e.road_class for e in graph.edges}
    assert {"primary", "tertiary", "minor", "service"} <= classes
    minor_km = sum(e.length_m for e in graph.edges if e.road_class == "minor") / 1000
    assert minor_km > 300  # residential streets dominate the network
    assert len(graph.nodes) > 5000


def test_every_junction_reaches_every_other(graph):
    def reach(adj):
        seen = {0}
        q = deque([0])
        while q:
            u = q.popleft()
            for v in adj[u]:
                if v not in seen:
                    seen.add(v)
                    q.append(v)
        return len(seen)

    fwd = [[] for _ in graph.nodes]
    rev = [[] for _ in graph.nodes]
    for e in graph.edges:
        fwd[e.u].append(e.v)
        rev[e.v].append(e.u)
    assert reach(fwd) == len(graph.nodes)
    assert reach(rev) == len(graph.nodes)


def test_one_way_roads_have_a_single_edge(graph):
    pairs = {(e.u, e.v) for e in graph.edges}
    one_way = [e for e in graph.edges if e.oneway]
    assert one_way
    two_way = [e for e in graph.edges if not e.oneway]
    assert all((e.v, e.u) in pairs for e in two_way)


def test_nearest_node_and_bbox(graph):
    node, dist = graph.nearest_node(*ITPL)
    assert dist < 200
    assert graph.nearest_node(12.80, 77.50) is None


def test_projection_round_trip():
    x, y = lonlat_to_global(77.75, 12.97)
    lon, lat = global_to_lonlat(x, y)
    assert abs(lon - 77.75) < 1e-9 and abs(lat - 12.97) < 1e-9


# ------------------------------------------------------------------ Dijkstra
def _tiny_graph(n=40, m=160, seed=7):
    rnd = random.Random(seed)
    nodes = [[12.95 + rnd.random() * 0.01, 77.72 + rnd.random() * 0.01] for _ in range(n)]
    edges = []
    for i in range(n):  # a ring keeps it strongly connected
        edges.append({"u": i, "v": (i + 1) % n, "len": rnd.uniform(50, 500), "cls": "minor", "ow": 1})
    for _ in range(m):
        u, v = rnd.sample(range(n), 2)
        edges.append({"u": u, "v": v, "len": rnd.uniform(50, 500), "cls": "minor", "ow": 1})
    return RoadGraph({"area": "t", "bbox": [12.9, 77.7, 13.0, 77.8], "source": "", "attribution": "", "nodes": nodes, "edges": edges})


def _bellman_ford(g, src, w):
    dist = [INF] * len(g.nodes)
    dist[src] = 0
    for _ in range(len(g.nodes)):
        for e in g.edges:
            if dist[e.u] + w[e.id] < dist[e.v]:
                dist[e.v] = dist[e.u] + w[e.id]
    return dist


def test_dijkstra_matches_bellman_ford():
    g = _tiny_graph()
    w = [e.length_m for e in g.edges]
    ref = _bellman_ford(g, 0, w)
    for t in range(1, len(g.nodes)):
        r = dijkstra(g, 0, t, w)
        assert r.found
        assert r.cost == pytest.approx(ref[t])
        assert sum(w[e] for e in r.edges) == pytest.approx(r.cost)
        assert g.edges[r.edges[0]].u == 0 and g.edges[r.edges[-1]].v == t
        for a, b in zip(r.edges, r.edges[1:]):
            assert g.edges[a].v == g.edges[b].u


def test_dijkstra_skips_closed_edges():
    g = _tiny_graph()
    w = [e.length_m for e in g.edges]
    r = dijkstra(g, 0, 5, w)
    closed = list(w)
    for e in r.edges:
        closed[e] = INF
    r2 = dijkstra(g, 0, 5, closed)
    assert not set(r.edges) & set(r2.edges)
    assert r2.cost >= r.cost


# ------------------------------------------------------------------ planner without live data
def test_route_without_live_data_is_labelled_typical(graph):
    r = plan_route(graph, ITPL, VARTHUR_KODI, None, include_explored=100)
    route = r["route"]
    assert r["traffic"]["live"] is False
    assert route["length_share_by_source"] == {"typical": 1.0}
    assert all(s["source"] == "typical" and "traffic not included" in s["basis"] for s in route["steps"])
    assert 2000 < route["distance_m"] < 12000
    assert route["junctions_settled"] > 0 and 0 < len(route["explored"]) <= 120
    # time equals distance at the typical speeds
    expect = sum(graph.edges[e].length_m / (TYPICAL_SPEED_KMPH[graph.edges[e].road_class] / 3.6)
                 for s in route["steps"] for e in s["edge_ids"])
    assert route["duration_s"] == pytest.approx(expect, rel=1e-3)
    assert r["compare"]["chosen_without_traffic"]["same_as_route"] is True


def test_route_outside_whitefield_is_refused(graph):
    with pytest.raises(PlanError):
        plan_route(graph, ITPL, (12.9172, 77.6228), None)  # Silk Board


# ------------------------------------------------------------------ live traffic
def _route_edges(graph, a, b):
    return plan_route(graph, a, b, None)["route"]["steps"]


def _flow_lines_for(graph, edge_ids, speed, ratio, offset_m=4.0):
    """Flow lines that follow the given edges, shifted sideways like a second map would be."""

    abs_lines, rel_lines = [], []
    for eid in edge_ids:
        pts = [lonlat_to_global(lon, lat) for lat, lon in graph.edge_points(eid)]
        shifted = [(x + offset_m / 0.58, y) for x, y in pts]
        abs_lines.append(FlowLine(shifted, speed, False, True, "Major road"))
        rel_lines.append(FlowLine(shifted, ratio, False, True, "Major road"))
    return abs_lines, rel_lines


def test_live_speeds_match_their_roads_and_direction(graph):
    steps = _route_edges(graph, HOPE_FARM, VARTHUR_KODI)
    main = [e for s in steps if s["road_class"] == "primary" for e in s["edge_ids"]]
    assert main
    abs_l, rel_l = _flow_lines_for(graph, main, 9.0, 0.3)
    matched = match_edges(graph, abs_l, rel_l)
    long_main = [e for e in main if graph.edges[e].length_m > 30]
    assert all(e in matched and matched[e].speed_kmph == 9.0 for e in long_main)
    # the opposite direction of a two-way road is not given this direction's speed
    opposite = {o.id for e in long_main for o in graph.edges
                if o.u == graph.edges[e].v and o.v == graph.edges[e].u}
    assert opposite and not (opposite & set(matched))


def test_congestion_moves_the_route_and_labels_estimates(graph):
    base = plan_route(graph, HOPE_FARM, VARTHUR_KODI, None)
    main = [e for s in base["route"]["steps"] for e in s["edge_ids"] if graph.edges[e].road_class == "primary"]
    abs_l, rel_l = _flow_lines_for(graph, main, 3.0, 0.1)  # a jam on the usual road
    edges = match_edges(graph, abs_l, rel_l)
    # smaller roads elsewhere flow freely
    for cls in ("minor", "tertiary", "secondary"):
        free = [e for e in graph.edges if e.road_class == cls and e.id not in edges][:20]
        for e in free:
            edges[e.id] = EdgeTraffic(TYPICAL_SPEED_KMPH[cls] * 0.9, 0.9, False, 1.0)
    snap = TrafficSnapshot(None, edges)
    r = plan_route(graph, HOPE_FARM, VARTHUR_KODI, snap)
    assert r["traffic"]["live"] is True
    assert r["route"]["duration_s"] < base["route"]["duration_s"] * (35 / 3)  # not stuck in the jam
    assert r["compare"]["chosen_without_traffic"]["same_as_route"] is False
    assert r["compare"]["chosen_without_traffic"]["duration_s"] > r["route"]["duration_s"]
    srcs = {s["source"] for s in r["route"]["steps"]}
    assert srcs <= {"live", "estimate"}
    for s in r["route"]["steps"]:
        if s["source"] == "estimate":
            assert "median traffic ratio" in s["basis"]


def test_closed_road_is_avoided(graph):
    base = plan_route(graph, ITPL, KUNDALAHALLI, None)
    used = [e for s in base["route"]["steps"] for e in s["edge_ids"]]
    used = used[len(used) // 3 : 2 * len(used) // 3]  # close the middle third
    snap = TrafficSnapshot(None, {e: EdgeTraffic(0.0, 0.0, True, 1.0) for e in used})
    r = plan_route(graph, ITPL, KUNDALAHALLI, snap)
    again = {e for s in r["route"]["steps"] for e in s["edge_ids"]}
    assert not again & set(used)


def test_edge_times_sources(graph):
    e0 = graph.edges[0]
    snap = TrafficSnapshot(None, {0: EdgeTraffic(10.0, 0.5, False, 1.0)})
    t = edge_times(graph, snap)
    assert t[0].source == "live" and t[0].seconds == pytest.approx(e0.length_m / (10 / 3.6))
    # one reading is not enough for a congestion factor: other roads stay "typical"
    assert t[1].source == "typical"


# ------------------------------------------------------------------ vector tile decoding
def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _field(num, wire, payload):
    key = _varint((num << 3) | wire)
    if wire == 2:
        return key + _varint(len(payload)) + payload
    return key + payload


def _zz(n):
    return (n << 1) ^ (n >> 63)


def _line_geometry(pts):
    cmds = [(1 << 3) | 1]
    x = y = 0
    (px, py), rest = pts[0], pts[1:]
    cmds += [_zz(px - x), _zz(py - y)]
    x, y = px, py
    cmds.append((len(rest) << 3) | 2)
    for px, py in rest:
        cmds += [_zz(px - x), _zz(py - y)]
        x, y = px, py
    return b"".join(_varint(c) for c in cmds)


def _tile(features):
    keys, values, feats = [], [], []
    for props, pts in features:
        tags = []
        for k, v in props.items():
            if k not in keys:
                keys.append(k)
            if v not in values:
                values.append(v)
            tags += [keys.index(k), values.index(v)]
        f = _field(2, 2, b"".join(_varint(t) for t in tags)) + _field(3, 0, _varint(2)) + _field(4, 2, _line_geometry(pts))
        feats.append(f)

    def enc_value(v):
        if isinstance(v, bool):
            return _field(7, 0, _varint(int(v)))
        if isinstance(v, float):
            return _field(3, 1, struct.pack("<d", v))
        return _field(1, 2, v.encode())

    layer = _field(15, 0, _varint(2)) + _field(1, 2, b"Traffic flow")
    layer += b"".join(_field(2, 2, f) for f in feats)
    layer += b"".join(_field(3, 2, k.encode()) for k in keys)
    layer += b"".join(_field(4, 2, enc_value(v)) for v in values)
    layer += _field(5, 0, _varint(EXTENT))
    return _field(3, 2, layer)


def test_flow_tile_decoding():
    data = _tile([
        ({"traffic_level": 23.5, "traffic_road_coverage": "one_side", "road_type": "Local road"}, [(10, 10), (500, 10), (500, 900)]),
        ({"traffic_level": 4.0, "traffic_road_coverage": "full", "road_closure": True}, [(0, 0), (-20, 4100)]),
    ])
    lines = flow_lines_from_tile(data, 11730, 7595)
    assert len(lines) == 2
    a, b = lines
    assert a.value == 23.5 and a.two_way_side and not a.closed
    assert a.points[0] == (11730 * EXTENT + 10, 7595 * EXTENT + 10) and len(a.points) == 3
    assert b.closed and not b.two_way_side and b.points[1] == (11730 * EXTENT - 20, 7595 * EXTENT + 4100)


# ------------------------------------------------------------------ API
def test_api_route_and_info(client):
    info = client.get("/v1/graph-routing/whitefield").json()
    assert info["stats"]["nodes"] > 5000
    assert info["live_traffic_configured"] is False
    r = client.post(
        "/v1/graph-routing/whitefield/route",
        json={"origin": {"lat": ITPL[0], "lon": ITPL[1]}, "destination": {"lat": VARTHUR_KODI[0], "lon": VARTHUR_KODI[1]}},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["traffic"]["live"] is False and "TomTom key" in body["traffic"]["note"]
    assert body["route"]["coordinates"][0] and body["route"]["steps"]

    bad = client.post(
        "/v1/graph-routing/whitefield/route",
        json={"origin": {"lat": 12.9172, "lon": 77.6228}, "destination": {"lat": VARTHUR_KODI[0], "lon": VARTHUR_KODI[1]}},
    )
    assert bad.status_code == 422
    assert client.get("/v1/graph-routing/koramangala").status_code == 404


def test_api_traffic_without_key(client):
    body = client.get("/v1/graph-routing/whitefield/traffic").json()
    assert body["live_edges"] == 0 and body["error"]
    assert len(body["edge_speeds"]) == body["edges"]
    assert {s for _, _, s in body["edge_speeds"]} == {"typical"}


def test_slow_or_failing_tiles_fall_back_to_estimates(graph, monkeypatch):
    from citygraph import live_traffic
    from core.settings import get_settings

    lt = live_traffic.LiveTraffic(graph, get_settings())

    async def boom():
        raise RuntimeError("bad tile")

    monkeypatch.setattr(lt, "_fetch", boom)
    snap = asyncio.run(lt.get())
    assert not snap.available and "estimates" in snap.error
    r = plan_route(graph, ITPL, VARTHUR_KODI, snap)
    assert r["traffic"]["live"] is False and r["traffic"]["note"] == snap.error

    async def slow():
        await asyncio.sleep(5)

    lt2 = live_traffic.LiveTraffic(graph, get_settings())
    monkeypatch.setattr(lt2, "_fetch", slow)
    monkeypatch.setattr(live_traffic, "FETCH_DEADLINE_S", 0.05)
    assert "too long" in asyncio.run(lt2.get()).error


def test_steps_carry_their_own_line(graph):
    r = plan_route(graph, ITPL, VARTHUR_KODI, None)
    steps = r["route"]["steps"]
    assert all(len(s["coordinates"]) >= 2 for s in steps)
    assert steps[0]["coordinates"][0] == r["route"]["coordinates"][0]
    assert steps[-1]["coordinates"][-1] == r["route"]["coordinates"][-1]


def test_bidirectional_matches_dijkstra_on_whitefield(graph):
    from citygraph.dijkstra import bidirectional_dijkstra

    rnd = random.Random(3)
    w = [e.length_m / (TYPICAL_SPEED_KMPH[e.road_class] / 3.6) for e in graph.edges]
    fewer = 0
    for _ in range(150):
        a, b = rnd.randrange(len(graph.nodes)), rnd.randrange(len(graph.nodes))
        one, two = dijkstra(graph, a, b, w), bidirectional_dijkstra(graph, a, b, w)
        assert one.found and two.found
        assert two.cost == pytest.approx(one.cost, abs=1e-6)
        assert sum(w[e] for e in two.edges) == pytest.approx(two.cost)
        if a != b:
            assert graph.edges[two.edges[0]].u == a and graph.edges[two.edges[-1]].v == b
        for x, y in zip(two.edges, two.edges[1:]):
            assert graph.edges[x].v == graph.edges[y].u  # one-way streets kept
        fewer += two.settled < one.settled
    assert fewer > 100  # it usually searches fewer junctions


def test_bidirectional_on_tiny_graphs_and_closures():
    from citygraph.dijkstra import bidirectional_dijkstra

    for seed in range(5):
        g = _tiny_graph(seed=seed)
        w = [e.length_m for e in g.edges]
        ref = _bellman_ford(g, 0, w)
        for t in range(len(g.nodes)):
            r = bidirectional_dijkstra(g, 0, t, w, record_order=True)
            assert r.cost == pytest.approx(ref[t])
            assert set(r.explore_side) <= {0, 1}
    g = _tiny_graph()
    w = [INF] * len(g.edges)  # every road closed
    assert not bidirectional_dijkstra(g, 0, 5, w).found


def test_route_reports_both_searches(graph):
    r = plan_route(graph, ITPL, VARTHUR_KODI, None, include_explored=200)
    cmp = r["search_comparison"]
    assert cmp["same_travel_time"] is True
    assert cmp["bidirectional"]["junctions_settled"] < cmp["one_directional"]["junctions_settled"]
    assert {p[2] for p in r["route"]["explored"]} == {0, 1}
    assert r["route"]["explored_one_directional"]
