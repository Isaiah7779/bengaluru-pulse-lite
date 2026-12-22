"""The road graph: loading, nearest-node lookup, adjacency."""

from __future__ import annotations

import gzip
import json
import math
import os
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple

DATA_DIR = os.path.join(os.path.dirname(__file__), "data")
AREAS = {"whitefield": os.path.join(DATA_DIR, "whitefield_graph.json.gz")}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


@dataclass(frozen=True)
class Edge:
    id: int
    u: int
    v: int
    length_m: float
    road_class: str
    oneway: bool
    name: str
    shape: Tuple[Tuple[float, float], ...]  # interior points (lat, lon)


class RoadGraph:
    def __init__(self, data: Dict) -> None:
        self.area: str = data["area"]
        self.bbox: Tuple[float, float, float, float] = tuple(data["bbox"])  # type: ignore[assignment]
        self.source: str = data["source"]
        self.attribution: str = data["attribution"]
        self.stats: Dict = data.get("stats", {})
        self.nodes: List[Tuple[float, float]] = [tuple(n) for n in data["nodes"]]  # type: ignore[misc]
        self.edges: List[Edge] = [
            Edge(
                i,
                e["u"],
                e["v"],
                float(e["len"]),
                e["cls"],
                bool(e["ow"]),
                e.get("name") or "",
                tuple(tuple(p) for p in e.get("shape", ())),  # type: ignore[misc]
            )
            for i, e in enumerate(data["edges"])
        ]
        self.out_edges: List[List[int]] = [[] for _ in self.nodes]
        self.in_edges: List[List[int]] = [[] for _ in self.nodes]
        for e in self.edges:
            self.out_edges[e.u].append(e.id)
            self.in_edges[e.v].append(e.id)
        # coarse grid for nearest-node lookup (~110 m cells)
        self._cell = 0.001
        self._grid: Dict[Tuple[int, int], List[int]] = {}
        for i, (lat, lon) in enumerate(self.nodes):
            if self.out_edges[i]:
                self._grid.setdefault(self._key(lat, lon), []).append(i)

    def _key(self, lat: float, lon: float) -> Tuple[int, int]:
        return int(math.floor(lat / self._cell)), int(math.floor(lon / self._cell))

    @classmethod
    def from_file(cls, path: str) -> "RoadGraph":
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return cls(json.load(fh))

    def contains(self, lat: float, lon: float) -> bool:
        s, w, n, e = self.bbox
        return s <= lat <= n and w <= lon <= e

    def nearest_node(self, lat: float, lon: float, max_m: float = 600.0) -> Optional[Tuple[int, float]]:
        """Closest node with an outgoing road; (node, distance_m) or None."""

        ki, kj = self._key(lat, lon)
        best: Optional[Tuple[int, float]] = None
        rings = int(max_m / 100) + 1
        for r in range(rings + 1):
            for di in range(-r, r + 1):
                for dj in range(-r, r + 1):
                    if max(abs(di), abs(dj)) != r:
                        continue
                    for i in self._grid.get((ki + di, kj + dj), ()):
                        d = haversine_m(lat, lon, *self.nodes[i])
                        if best is None or d < best[1]:
                            best = (i, d)
            # a node found in ring r can still be beaten by one in ring r+1
            if best is not None and best[1] < r * 100:
                break
        if best is None or best[1] > max_m:
            return None
        return best

    def edge_points(self, edge_id: int) -> List[Tuple[float, float]]:
        e = self.edges[edge_id]
        return [self.nodes[e.u], *e.shape, self.nodes[e.v]]

    def path_points(self, edge_ids: Sequence[int]) -> List[Tuple[float, float]]:
        pts: List[Tuple[float, float]] = []
        for eid in edge_ids:
            ep = self.edge_points(eid)
            pts.extend(ep if not pts else ep[1:])
        return pts


@lru_cache(maxsize=4)
def load_area(area: str = "whitefield") -> RoadGraph:
    path = AREAS.get(area)
    if path is None:
        raise KeyError(area)
    return RoadGraph.from_file(path)
