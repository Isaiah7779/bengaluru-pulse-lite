"""Edge travel times and route planning on the small-road graph.

Each edge's time comes from one of three sources, and every edge says which:

  live        TomTom's current speed on that road (traffic flow tile), time =
              length / live speed.
  estimate    no live reading on this road. Time = length / (typical speed for its
              road class x congestion factor). The congestion factor is the median
              current/free-flow ratio TomTom reports right now on roads of the same
              class in Whitefield (all classes, if fewer than 5 of that class have a
              reading). It is an estimate and is shown as one.
  typical     no live data at all (no TomTom key, tiles unavailable): length /
              typical speed for the road class, with no traffic.

The typical speeds below are assumptions for uncongested Bengaluru streets, not
measurements; they are listed in the API response so they can be questioned.
"""

from __future__ import annotations

import statistics
import time
from collections import defaultdict
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from citygraph.dijkstra import INF, bidirectional_dijkstra, dijkstra
from citygraph.graph import RoadGraph
from citygraph.live_traffic import TrafficSnapshot

TYPICAL_SPEED_KMPH: Dict[str, float] = {
    "motorway": 60.0,
    "trunk": 45.0,
    "primary": 35.0,
    "secondary": 30.0,
    "tertiary": 25.0,
    "minor": 20.0,  # residential and unclassified streets
    "service": 12.0,
}
ROAD_NAMES: Dict[str, str] = {
    "motorway": "expressway",
    "trunk": "highway",
    "primary": "main road",
    "secondary": "secondary road",
    "tertiary": "link road",
    "minor": "residential street",
    "service": "service lane",
}
MIN_SPEED_KMPH = 2.0
MIN_CLASS_READINGS = 5
MAX_SNAP_M = 600.0


class PlanError(ValueError):
    pass


@dataclass
class EdgeTime:
    seconds: float
    speed_kmph: float
    source: str  # live | estimate | typical | closed
    basis: str


def congestion_factors(graph: RoadGraph, snap: Optional[TrafficSnapshot]) -> Tuple[Dict[str, float], Optional[float], Dict[str, int]]:
    by_class: Dict[str, List[float]] = defaultdict(list)
    if snap is not None:
        for eid, t in snap.edges.items():
            if t.ratio is not None and not t.closed:
                by_class[graph.edges[eid].road_class].append(t.ratio)
    all_r = [r for rs in by_class.values() for r in rs]
    overall = statistics.median(all_r) if len(all_r) >= MIN_CLASS_READINGS else None
    factors = {c: statistics.median(rs) for c, rs in by_class.items() if len(rs) >= MIN_CLASS_READINGS}
    return factors, overall, {c: len(rs) for c, rs in by_class.items()}


def edge_times(graph: RoadGraph, snap: Optional[TrafficSnapshot], *, use_traffic: bool = True) -> List[EdgeTime]:
    factors, overall, counts = congestion_factors(graph, snap) if use_traffic else ({}, None, {})
    live = snap.edges if (snap is not None and use_traffic) else {}
    out: List[EdgeTime] = []
    for e in graph.edges:
        kind = ROAD_NAMES.get(e.road_class, e.road_class)
        plural = kind.replace("street", "streets").replace("road", "roads").replace("lane", "lanes").replace("highway", "highways").replace("expressway", "expressways")
        t = live.get(e.id)
        if t is not None and t.closed:
            out.append(EdgeTime(INF, 0.0, "closed", "TomTom reports this road closed"))
            continue
        if t is not None and t.speed_kmph is not None:
            v = max(t.speed_kmph, MIN_SPEED_KMPH)
            out.append(EdgeTime(e.length_m / (v / 3.6), v, "live", "TomTom live speed on this road"))
            continue
        typical = TYPICAL_SPEED_KMPH.get(e.road_class, 20.0)
        f = factors.get(e.road_class)
        if f is not None:
            v = max(typical * f, MIN_SPEED_KMPH)
            basis = (
                f"estimate: typical {typical:.0f} km/h for a {kind} x {f:.2f}, the median "
                f"traffic ratio on {counts[e.road_class]} {plural} with live readings"
            )
            out.append(EdgeTime(e.length_m / (v / 3.6), v, "estimate", basis))
        elif overall is not None:
            v = max(typical * overall, MIN_SPEED_KMPH)
            basis = (
                f"estimate: typical {typical:.0f} km/h for a {kind} x {overall:.2f}, the median "
                f"traffic ratio on all Whitefield roads with live readings"
            )
            out.append(EdgeTime(e.length_m / (v / 3.6), v, "estimate", basis))
        else:
            out.append(
                EdgeTime(
                    e.length_m / (typical / 3.6),
                    typical,
                    "typical",
                    f"no live data: typical {typical:.0f} km/h for a {kind}, traffic not included",
                )
            )
    return out


def _snap(graph: RoadGraph, lat: float, lon: float, label: str) -> Tuple[int, float]:
    if not graph.contains(lat, lon):
        s, w, n, e = graph.bbox
        raise PlanError(f"The {label} is outside the Whitefield area ({s}..{n} N, {w}..{e} E).")
    hit = graph.nearest_node(lat, lon, MAX_SNAP_M)
    if hit is None:
        raise PlanError(f"No drivable road within {MAX_SNAP_M:.0f} m of the {label}.")
    return hit


def _summarise(graph: RoadGraph, edges: List[int], times: List[EdgeTime]) -> Dict:
    dist = sum(graph.edges[e].length_m for e in edges)
    dur = sum(times[e].seconds for e in edges)
    by_src: Dict[str, float] = defaultdict(float)
    by_cls: Dict[str, float] = defaultdict(float)
    for e in edges:
        by_src[times[e].source] += graph.edges[e].length_m
        by_cls[graph.edges[e].road_class] += graph.edges[e].length_m
    return {
        "distance_m": round(dist, 1),
        "duration_s": round(dur, 1),
        "length_share_by_source": {k: round(v / dist, 3) for k, v in by_src.items()} if dist else {},
        "length_m_by_road_class": {k: round(v, 1) for k, v in sorted(by_cls.items(), key=lambda kv: -kv[1])},
    }


def _steps(graph: RoadGraph, edges: List[int], times: List[EdgeTime]) -> List[Dict]:
    """Consecutive edges with the same road name and time source, merged."""

    steps: List[Dict] = []
    for eid in edges:
        e, t = graph.edges[eid], times[eid]
        name = e.name or f"Unnamed {ROAD_NAMES.get(e.road_class, e.road_class)}"
        prev = steps[-1] if steps else None
        same_road = prev is not None and (
            prev["road"].lower() == name.lower()
            # an unnamed piece continuing a road of the same class (map names are often
            # missing on short pieces at junctions) is shown as part of that road
            or (not e.name and prev["road_class"] == e.road_class)
        )
        if prev is not None and same_road and prev["source"] == t.source:
            s = steps[-1]
            s["distance_m"] += e.length_m
            s["duration_s"] += t.seconds
            s["edge_ids"].append(eid)
        else:
            steps.append(
                {
                    "road": name,
                    "road_class": e.road_class,
                    "source": t.source,
                    "basis": t.basis,
                    "distance_m": e.length_m,
                    "duration_s": t.seconds,
                    "edge_ids": [eid],
                }
            )
    for s in steps:
        s["coordinates"] = [[round(a, 6), round(b, 6)] for a, b in graph.path_points(s["edge_ids"])]
        s["speed_kmph"] = round(s["distance_m"] / s["duration_s"] * 3.6, 1) if s["duration_s"] else None
        s["distance_m"] = round(s["distance_m"], 1)
        s["duration_s"] = round(s["duration_s"], 1)
    return steps


def plan_route(
    graph: RoadGraph,
    origin: Tuple[float, float],
    destination: Tuple[float, float],
    snap: Optional[TrafficSnapshot],
    *,
    include_explored: int = 0,
) -> Dict:
    o, o_off = _snap(graph, *origin, "start")
    d, d_off = _snap(graph, *destination, "destination")
    if o == d:
        raise PlanError("Start and destination are at the same junction.")

    times = edge_times(graph, snap)
    t0 = time.perf_counter()
    weights = [t.seconds for t in times]
    best = bidirectional_dijkstra(graph, o, d, weights, record_order=include_explored > 0)
    search_ms = (time.perf_counter() - t0) * 1000
    # Plain one-directional Dijkstra on the same weights, for the comparison shown on the page.
    t1 = time.perf_counter()
    plain = dijkstra(graph, o, d, weights, record_order=include_explored > 0)
    plain_ms = (time.perf_counter() - t1) * 1000
    if not best.found:
        raise PlanError("No drivable path joins these two points inside the Whitefield graph.")

    # Comparisons, all re-timed with the same current edge times so they are fair:
    #   shortest distance, and the route chosen with no traffic (typical speeds only).
    shortest = dijkstra(graph, o, d, [e.length_m for e in graph.edges])
    no_traffic_times = edge_times(graph, None, use_traffic=False)
    no_traffic = dijkstra(graph, o, d, [t.seconds for t in no_traffic_times])

    live_used = any(t.source in ("live", "estimate") for t in times)
    result: Dict = {
        "area": graph.area,
        "algorithm": "Bidirectional Dijkstra (binary heaps), edge weight = travel time in seconds",
        "search_comparison": {
            "bidirectional": {"junctions_settled": best.settled, "search_ms": round(search_ms, 1)},
            "one_directional": {"junctions_settled": plain.settled, "search_ms": round(plain_ms, 1)},
            "same_travel_time": abs(plain.cost - best.cost) <= 1e-6 * max(1.0, best.cost),
            "settled_saving": round(1 - best.settled / plain.settled, 3) if plain.settled else None,
        },
        "traffic": {
            "live": live_used,
            "fetched_at": snap.fetched_at.isoformat() if snap and snap.fetched_at else None,
            "live_edges_in_area": len(snap.edges) if snap else 0,
            "edges_in_area": len(graph.edges),
            "note": None if live_used else (snap.error if snap and snap.error else "No live traffic data."),
        },
        "start": {"lat": origin[0], "lon": origin[1], "snapped_node": o, "snap_distance_m": round(o_off, 1)},
        "destination": {"lat": destination[0], "lon": destination[1], "snapped_node": d, "snap_distance_m": round(d_off, 1)},
        "route": {
            **_summarise(graph, best.edges, times),
            "junctions_settled": best.settled,
            "search_ms": round(search_ms, 1),
            "coordinates": [[round(lat, 6), round(lon, 6)] for lat, lon in graph.path_points(best.edges)],
            "steps": _steps(graph, best.edges, times),
        },
        "compare": {
            "shortest_distance": {
                **_summarise(graph, shortest.edges, times),
                "same_as_route": shortest.edges == best.edges,
                "coordinates": [[round(a, 6), round(b, 6)] for a, b in graph.path_points(shortest.edges)],
            },
            "chosen_without_traffic": {
                **_summarise(graph, no_traffic.edges, times),
                "same_as_route": no_traffic.edges == best.edges,
                "coordinates": [[round(a, 6), round(b, 6)] for a, b in graph.path_points(no_traffic.edges)],
            },
        },
        "typical_speeds_kmph": TYPICAL_SPEED_KMPH,
        "limitations": [
            "Prototype for Whitefield only; separate from the main route planner.",
            "Turn delays and signals are not modelled; time is the sum of road times.",
            "Road network from OpenStreetMap via OpenFreeMap tiles; a few junctions may be missing or merged.",
            "Times marked estimate or typical are not measured on that road.",
        ],
        "attribution": [graph.attribution, "Traffic: TomTom" if live_used else None],
    }
    result["attribution"] = [a for a in result["attribution"] if a]
    if include_explored:
        # [lat, lon, side]: side 0 = searched from the start, 1 = from the destination
        order, sides = best.explore_order, best.explore_side
        stride = max(1, len(order) // include_explored)
        result["route"]["explored"] = [[*graph.nodes[n], sides[i]] for i, n in enumerate(order) if i % stride == 0]
        # the same sample of the one-directional search, so the page can replay both
        p_order = plain.explore_order
        p_stride = max(1, len(p_order) // include_explored)
        result["route"]["explored_one_directional"] = [list(graph.nodes[n]) for n in p_order[::p_stride]]
    return result

