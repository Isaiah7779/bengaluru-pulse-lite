"""Live road speeds for the graph from TomTom traffic flow tiles.

A flow tile is a vector tile whose lines are roads TomTom has traffic for, each
carrying `traffic_level`: the current speed in km/h (`absolute` tiles) or the
current/free-flow ratio (`relative` tiles). TomTom draws each direction of a two-way
road as its own line, so the line's direction says which way the speed applies.
Covering Whitefield takes 20 zoom-14 tiles of each kind; tiles come from TomTom's
tile allowance, not the 2,500/day non-tile allowance the live site's routing uses.

Matching: both the graph (from OpenStreetMap) and the flow lines (TomTom's map) are
put on the same zoom-14 grid. Points are sampled every ~25 m along each directed
graph edge; a sample takes the value of the nearest flow line within 15 m that runs
the same way (within 40 degrees). An edge counts as live only when at least 60% of
its samples matched; its speed is the median of the matched samples. Every other
edge keeps an estimated time (see planner.py), and is labelled as such.
"""

from __future__ import annotations

import asyncio
import logging
import math
import statistics
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from citygraph import mvt
from citygraph.build_graph import EXTENT, ZOOM, lonlat_to_global, tile_range
from citygraph.graph import RoadGraph

logger = logging.getLogger(__name__)

FLOW_URL = "https://api.tomtom.com/traffic/map/4/tile/flow/{kind}/{z}/{x}/{y}.pbf"
ROAD_TYPES = "[0,1,2,3,4,5,6,7]"  # everything except non-public and parking roads
TAGS = "[road_type,traffic_level,traffic_road_coverage,road_closure]"

UNITS_PER_M = 1 / 0.58  # zoom-14 grid units per metre near 13 degrees N (approx.)
MATCH_TOL_M = 15.0
SAMPLE_EVERY_M = 25.0
MIN_DIR_COS = math.cos(math.radians(40))
MIN_MATCHED_SHARE = 0.6
FETCH_DEADLINE_S = 25.0  # a route request waits at most this long for live speeds


@dataclass
class FlowLine:
    points: List[Tuple[float, float]]  # global zoom-14 grid coordinates
    value: float  # km/h (absolute) or ratio 0..1 (relative)
    closed: bool
    two_way_side: bool  # True: this line is one direction of a two-way road
    road_type: str


@dataclass
class EdgeTraffic:
    speed_kmph: Optional[float]
    ratio: Optional[float]  # current speed / free-flow speed
    closed: bool
    matched_share: float


@dataclass
class TrafficSnapshot:
    fetched_at: Optional[datetime]
    edges: Dict[int, EdgeTraffic] = field(default_factory=dict)
    tiles_requested: int = 0
    tiles_ok: int = 0
    error: Optional[str] = None

    @property
    def available(self) -> bool:
        return bool(self.edges)


# ------------------------------------------------------------------ parsing
def flow_lines_from_tile(data: bytes, tx: int, ty: int) -> List[FlowLine]:
    lines: List[FlowLine] = []
    for layer in mvt.decode(data).values():
        scale = EXTENT / (layer.extent or EXTENT)
        ox, oy = tx * EXTENT, ty * EXTENT
        for f in layer.features:
            level = f.properties.get("traffic_level")
            if level is None:
                continue
            coverage = f.properties.get("traffic_road_coverage", "full")
            for line in f.lines:
                lines.append(
                    FlowLine(
                        [(ox + x * scale, oy + y * scale) for x, y in line],
                        float(level),
                        bool(f.properties.get("road_closure", False)),
                        coverage == "one_side",
                        str(f.properties.get("road_type", "")),
                    )
                )
    return lines


# ------------------------------------------------------------------ matching
class _FlowIndex:
    CELL = 64.0

    def __init__(self, lines: Sequence[FlowLine]) -> None:
        self.segs: List[Tuple[Tuple[float, float], Tuple[float, float], FlowLine]] = []
        self.grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
        pad = MATCH_TOL_M * UNITS_PER_M
        for line in lines:
            for a, b in zip(line.points, line.points[1:]):
                if a == b:
                    continue
                i = len(self.segs)
                self.segs.append((a, b, line))
                x0, x1 = sorted((a[0], b[0]))
                y0, y1 = sorted((a[1], b[1]))
                for cx in range(int((x0 - pad) // self.CELL), int((x1 + pad) // self.CELL) + 1):
                    for cy in range(int((y0 - pad) // self.CELL), int((y1 + pad) // self.CELL) + 1):
                        self.grid[(cx, cy)].append(i)

    def nearest(self, p: Tuple[float, float], direction: Tuple[float, float]) -> Optional[FlowLine]:
        best: Optional[Tuple[float, FlowLine]] = None
        tol = MATCH_TOL_M * UNITS_PER_M
        for i in self.grid.get((int(p[0] // self.CELL), int(p[1] // self.CELL)), ()):
            a, b, line = self.segs[i]
            dx, dy = b[0] - a[0], b[1] - a[1]
            ln = math.hypot(dx, dy)
            cos = (dx * direction[0] + dy * direction[1]) / ln
            if line.two_way_side:
                if cos < MIN_DIR_COS:
                    continue
            elif abs(cos) < MIN_DIR_COS:
                continue
            t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (ln * ln)))
            d = math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))
            if d <= tol and (best is None or d < best[0]):
                best = (d, line)
        return best[1] if best else None


def _samples(points: Sequence[Tuple[float, float]]) -> Iterable[Tuple[Tuple[float, float], Tuple[float, float]]]:
    """(point, unit direction) every SAMPLE_EVERY_M along a polyline in grid units."""

    step = SAMPLE_EVERY_M * UNITS_PER_M
    total = sum(math.dist(a, b) for a, b in zip(points, points[1:]))
    if total == 0:
        return
    n = max(1, int(total // step))
    targets = [(k + 0.5) * total / n for k in range(n)]
    walked, ti = 0.0, 0
    for a, b in zip(points, points[1:]):
        seg = math.dist(a, b)
        if seg == 0:
            continue
        while ti < len(targets) and targets[ti] <= walked + seg:
            t = (targets[ti] - walked) / seg
            yield (a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), ((b[0] - a[0]) / seg, (b[1] - a[1]) / seg)
            ti += 1
        walked += seg


def match_edges(
    graph: RoadGraph, absolute: Sequence[FlowLine], relative: Sequence[FlowLine]
) -> Dict[int, EdgeTraffic]:
    abs_idx, rel_idx = _FlowIndex(absolute), _FlowIndex(relative)
    node_xy = [lonlat_to_global(lon, lat) for lat, lon in graph.nodes]
    out: Dict[int, EdgeTraffic] = {}
    for e in graph.edges:
        pts = [node_xy[e.u], *(lonlat_to_global(lon, lat) for lat, lon in e.shape), node_xy[e.v]]
        speeds: List[float] = []
        ratios: List[float] = []
        closed = 0
        n = 0
        for p, d in _samples(pts):
            n += 1
            a = abs_idx.nearest(p, d)
            if a is not None:
                speeds.append(a.value)
                closed += a.closed
            r = rel_idx.nearest(p, d)
            if r is not None:
                ratios.append(r.value)
        if n == 0:
            continue
        share = len(speeds) / n
        if share >= MIN_MATCHED_SHARE:
            ratio = statistics.median(ratios) if len(ratios) / n >= MIN_MATCHED_SHARE else None
            out[e.id] = EdgeTraffic(statistics.median(speeds), ratio, closed * 2 > len(speeds), round(share, 2))
    return out


# ------------------------------------------------------------------ fetching
class LiveTraffic:
    """Fetches and caches the area's flow tiles; one refresh at a time."""

    def __init__(self, graph: RoadGraph, settings) -> None:
        self.graph = graph
        self.settings = settings
        self.snapshot: Optional[TrafficSnapshot] = None
        self._lock = asyncio.Lock()
        self._fetched_monotonic = 0.0

    def _fresh(self) -> bool:
        ttl = self.settings.citygraph_traffic_cache_minutes * 60
        return self.snapshot is not None and time.monotonic() - self._fetched_monotonic < ttl

    async def get(self) -> TrafficSnapshot:
        if self._fresh():
            return self.snapshot  # type: ignore[return-value]
        async with self._lock:
            if self._fresh():
                return self.snapshot  # type: ignore[return-value]
            try:
                snap = await asyncio.wait_for(self._fetch(), timeout=FETCH_DEADLINE_S)
            except asyncio.TimeoutError:
                snap = TrafficSnapshot(
                    datetime.now(timezone.utc), error="TomTom traffic tiles took too long; using estimates."
                )
            except Exception as exc:  # live speeds are optional: the route must still work
                logger.warning("citygraph live traffic failed: %s", type(exc).__name__)
                snap = TrafficSnapshot(datetime.now(timezone.utc), error="Live traffic could not be read; using estimates.")
            # Keep a failed attempt for a minute only, so a short outage doesn't stick.
            self.snapshot = snap
            self._fetched_monotonic = time.monotonic() - (
                0 if snap.available else max(self.settings.citygraph_traffic_cache_minutes * 60 - 60, 0)
            )
            return snap

    async def _fetch(self) -> TrafficSnapshot:
        key = self.settings.tomtom_key
        if not key or not self.settings.citygraph_live_traffic:
            return TrafficSnapshot(None, error="Live traffic is off: no TomTom key on this server.")
        from core.http import async_client
        from providers.quota import QuotaExceeded, QuotaGuard

        quota = QuotaGuard("tomtom_tiles", self.settings.citygraph_tile_daily_budget, background_reserve=0)
        xs, ys = tile_range(self.graph.bbox)
        jobs = [(kind, x, y) for kind in ("absolute", "relative") for x in xs for y in ys]
        try:
            if quota.remaining() < len(jobs):
                return TrafficSnapshot(None, tiles_requested=0, error="Daily traffic-tile budget used up.")
        except Exception:  # no database (e.g. local run): rely on the cache interval alone
            quota = None  # type: ignore[assignment]

        results: Dict[str, List[FlowLine]] = {"absolute": [], "relative": []}
        ok = 0
        sem = asyncio.Semaphore(4)

        async with async_client(self.settings.tomtom_timeout_seconds) as client:

            async def one(kind: str, x: int, y: int) -> None:
                nonlocal ok
                async with sem:
                    call_id = None
                    if quota is not None:
                        try:
                            call_id = quota.acquire(f"flow-tile/{kind}", "citygraph")
                        except QuotaExceeded:
                            return
                    status = None
                    try:
                        resp = await client.get(
                            FLOW_URL.format(kind=kind, z=ZOOM, x=x, y=y),
                            params={"key": key, "roadTypes": ROAD_TYPES, "tags": TAGS},
                        )
                        status = resp.status_code
                        if status == 200:
                            results[kind].extend(flow_lines_from_tile(resp.content, x, y))
                            ok += 1
                    except Exception as exc:  # never log the URL: it carries the key
                        logger.warning("citygraph flow tile %s failed: %s", kind, type(exc).__name__)
                    finally:
                        if call_id is not None:
                            quota.finish(call_id, status, status == 200)

            await asyncio.gather(*(one(*j) for j in jobs))

        fetched = datetime.now(timezone.utc)
        if ok == 0:
            return TrafficSnapshot(fetched, tiles_requested=len(jobs), error="TomTom traffic tiles could not be fetched.")
        edges = await asyncio.to_thread(match_edges, self.graph, results["absolute"], results["relative"])
        return TrafficSnapshot(fetched, edges, len(jobs), ok, None if ok == len(jobs) else f"{len(jobs) - ok} tiles failed")
