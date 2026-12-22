"""Small-road graph routing prototype for Whitefield (see docs/CITYGRAPH.md).

Separate from /v1/route: this does not change how the main route planner works.
"""

from __future__ import annotations

import asyncio
from typing import Dict

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from api.deps import settings_dep
from core.errors import AppError, NotFound
from core.settings import Settings

router = APIRouter(tags=["citygraph"])

_live: Dict[str, object] = {}


class Point(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)


class GraphRouteRequest(BaseModel):
    origin: Point
    destination: Point
    live_traffic: bool = True
    explored_points: int = Field(0, ge=0, le=3000, description="Sample of junctions Dijkstra settled, for animation")


def _graph(area: str, settings: Settings):
    if not settings.citygraph_enabled:
        raise NotFound("Graph routing is turned off on this server.")
    from citygraph.graph import load_area

    try:
        return load_area(area)
    except KeyError:
        raise NotFound(f"No road graph for '{area}'. Available: whitefield.") from None


def _traffic(area: str, graph, settings: Settings):
    from citygraph.live_traffic import LiveTraffic

    lt = _live.get(area)
    if lt is None:
        lt = _live[area] = LiveTraffic(graph, settings)
    return lt


@router.get("/v1/graph-routing/{area}")
def area_info(area: str, settings: Settings = Depends(settings_dep)):
    g = _graph(area, settings)
    lt = _live.get(area)
    snap = getattr(lt, "snapshot", None)
    return {
        "area": g.area,
        "bbox": {"south": g.bbox[0], "west": g.bbox[1], "north": g.bbox[2], "east": g.bbox[3]},
        "source": g.source,
        "attribution": g.attribution,
        "stats": g.stats,
        "live_traffic_configured": bool(settings.tomtom_key and settings.citygraph_live_traffic),
        "last_traffic_fetch": snap.fetched_at.isoformat() if snap and snap.fetched_at else None,
    }


@router.get("/v1/graph-routing/{area}/network")
def network(area: str, settings: Settings = Depends(settings_dep)):
    """Every directed road edge: [u, v, length_m, class, one_way, name] and node coordinates."""

    g = _graph(area, settings)
    return {
        "nodes": g.nodes,
        "edges": [[e.u, e.v, e.length_m, e.road_class, int(e.oneway), e.name, e.shape] for e in g.edges],
        "attribution": g.attribution,
    }


@router.get("/v1/graph-routing/{area}/traffic")
async def traffic(area: str, settings: Settings = Depends(settings_dep)):
    """Current edge speeds: live where TomTom has a reading, otherwise the estimate and its basis."""

    from citygraph.planner import congestion_factors, edge_times

    g = _graph(area, settings)
    snap = await _traffic(area, g, settings).get()
    times = await asyncio.to_thread(edge_times, g, snap)
    factors, overall, counts = congestion_factors(g, snap)
    return {
        "fetched_at": snap.fetched_at.isoformat() if snap.fetched_at else None,
        "error": snap.error,
        "tiles_requested": snap.tiles_requested,
        "tiles_ok": snap.tiles_ok,
        "live_edges": len(snap.edges),
        "edges": len(g.edges),
        "congestion_factor_by_class": factors,
        "congestion_factor_overall": overall,
        "live_readings_by_class": counts,
        # [edge_id, speed_kmph, source] for every edge
        "edge_speeds": [[i, round(t.speed_kmph, 1), t.source] for i, t in enumerate(times)],
    }


@router.post("/v1/graph-routing/{area}/route")
async def route(area: str, req: GraphRouteRequest, settings: Settings = Depends(settings_dep)):
    from citygraph.planner import PlanError, plan_route

    g = _graph(area, settings)
    snap = await _traffic(area, g, settings).get() if req.live_traffic else None
    try:
        return await asyncio.to_thread(
            plan_route,
            g,
            (req.origin.lat, req.origin.lon),
            (req.destination.lat, req.destination.lon),
            snap,
            include_explored=req.explored_points,
        )
    except PlanError as exc:
        raise AppError(str(exc), code="graph_route_unavailable", status_code=422) from None
