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
