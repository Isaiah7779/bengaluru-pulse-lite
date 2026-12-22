"""Dijkstra's shortest-path algorithm on the road graph.

Written out by hand (a binary heap of tentative times) rather than taken from a
library, so the search can be explained and inspected: it reports how many
junctions it settled, and the demo can replay the order it explored them in.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence

from citygraph.graph import RoadGraph

INF = float("inf")


@dataclass
class SearchResult:
    found: bool
    cost: float  # sum of edge weights (seconds for time weights, metres for length)
    edges: List[int] = field(default_factory=list)
    settled: int = 0  # junctions whose best cost was fixed
    explore_order: List[int] = field(default_factory=list)  # settled nodes, in order
    # bidirectional search only: 0 = settled by the search from the start, 1 = from the destination
    explore_side: List[int] = field(default_factory=list)


def dijkstra(
    graph: RoadGraph,
    source: int,
    target: int,
    weight: Callable[[int], float] | Sequence[float],
    *,
    record_order: bool = False,
) -> SearchResult:
    """Cheapest path from source to target.

    `weight` gives each edge's non-negative cost, as a list indexed by edge id or a
    function of the edge id; an infinite cost (a closed road) removes the edge.
    """

    w = weight.__getitem__ if not callable(weight) else weight
    n = len(graph.nodes)
    dist = [INF] * n
    via: List[Optional[int]] = [None] * n  # edge that reached each node
    done = bytearray(n)
    dist[source] = 0.0
    heap = [(0.0, source)]
    order: List[int] = []
    settled = 0
    while heap:
        d, u = heapq.heappop(heap)
        if done[u]:
            continue  # stale heap entry
        done[u] = 1
        settled += 1
        if record_order:
            order.append(u)
        if u == target:
            break
        for eid in graph.out_edges[u]:
            c = w(eid)
            if c == INF:
                continue
            v = graph.edges[eid].v
            nd = d + c
            if nd < dist[v]:
                dist[v] = nd
                via[v] = eid
                heapq.heappush(heap, (nd, v))
    if dist[target] == INF:
        return SearchResult(False, INF, [], settled, order)
    path: List[int] = []
    node = target
    while node != source:
        eid = via[node]
        assert eid is not None
        path.append(eid)
        node = graph.edges[eid].u
    path.reverse()
    return SearchResult(True, dist[target], path, settled, order)


def bidirectional_dijkstra(
    graph: RoadGraph,
    source: int,
    target: int,
    weight: Callable[[int], float] | Sequence[float],
    *,
    record_order: bool = False,
) -> SearchResult:
    """Cheapest path found by two Dijkstra searches that meet in the middle.

    One search grows forward from the start along road directions; the other grows
    backward from the destination against them (so one-way streets stay one-way).
    The side with the smaller next cost takes each step. Every edge joining a
    junction reached from the start to one reached from the destination is a
    candidate meeting point; `best` keeps the cheapest. The search stops once the
    two frontiers' next costs add up to at least `best`: no unexplored path can be
    cheaper, so the answer equals plain Dijkstra's, usually after settling far fewer
    junctions (each search covers roughly a disc of half the radius).
    """

    w = weight.__getitem__ if not callable(weight) else weight
    n = len(graph.nodes)
    edges = graph.edges
    dist = ([INF] * n, [INF] * n)
    via: tuple = ([None] * n, [None] * n)  # edge used to reach each node, per side
    done = (bytearray(n), bytearray(n))
    heaps = ([(0.0, source)], [(0.0, target)])
    dist[0][source] = 0.0
    dist[1][target] = 0.0
    adjacency = (graph.out_edges, graph.in_edges)
    best, meet = (0.0, source) if source == target else (INF, -1)
    order: List[int] = []
    sides: List[int] = []
    settled = 0

    def top(side: int) -> float:
        h = heaps[side]
        while h and done[side][h[0][1]]:
            heapq.heappop(h)
        return h[0][0] if h else INF

    while True:
        tf, tb = top(0), top(1)
        if tf + tb >= best or (tf == INF and tb == INF):
            break
        side = 0 if tf <= tb else 1
        d, u = heapq.heappop(heaps[side])
        done[side][u] = 1
        settled += 1
        if record_order:
            order.append(u)
            sides.append(side)
        other = 1 - side
        for eid in adjacency[side][u]:
            c = w(eid)
            if c == INF:
                continue
            v = edges[eid].v if side == 0 else edges[eid].u
            nd = d + c
            if nd < dist[side][v]:
                dist[side][v] = nd
                via[side][v] = eid
                heapq.heappush(heaps[side], (nd, v))
            if dist[other][v] < INF and nd + dist[other][v] < best:
                best, meet = nd + dist[other][v], v

    if best == INF:
        return SearchResult(False, INF, [], settled, order, sides)
    path: List[int] = []
    node = meet
    while node != source:
        eid = via[0][node]
        path.append(eid)
        node = edges[eid].u
    path.reverse()
    node = meet
    while node != target:
        eid = via[1][node]
        path.append(eid)
        node = edges[eid].v
    return SearchResult(True, best, path, settled, order, sides)
