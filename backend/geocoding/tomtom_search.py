"""TomTom Search fallback for place search when Photon cannot be reached.

Used only when Photon fails, so the TomTom free-tier quota is spent on outages,
not on every keystroke. Results are restricted to the Bengaluru bounding box,
biased to the other route endpoint (or the city centre), cached for an hour,
and counted against the shared TomTom daily budget (`provider_calls`).
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

from core.settings import Settings
from geocoding.text import normalize
from providers.tomtom import ProviderError, TomTomProvider
from routing.geometry import haversine_m

logger = logging.getLogger(__name__)

TYPE_LABEL = {
    "Street": "Street", "Point Address": "Address", "Address Range": "Address",
    "Cross Street": "Street", "Geography": "Area",
}


class TomTomSearchUnavailable(Exception):
    pass


def tomtom_search_enabled(settings: Settings) -> bool:
    return bool(getattr(settings, "tomtom_search_fallback", True) and settings.tomtom_key)


def _tomtom_result(item: dict, near: Optional[Tuple[float, float]]) -> Optional[Dict[str, Any]]:
    pos = item.get("position") or {}
    try:
        lat, lon = float(pos["lat"]), float(pos["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    addr = item.get("address") or {}
    poi = item.get("poi") or {}
    kind = item.get("type") or ""
    street_line = " ".join(filter(None, [addr.get("streetNumber"), addr.get("streetName")])) or None
    name = poi.get("name") or (
        addr.get("municipalitySubdivision") if kind == "Geography" else None
    ) or street_line or addr.get("freeformAddress")
    if not name:
        return None
    area = addr.get("municipalitySubdivision") or addr.get("localName")
    parts = [name]
    for part in (street_line, area, addr.get("municipality"), addr.get("postalCode")):
        if part and part not in parts:
            parts.append(part)
    if kind == "POI":
        cats = poi.get("categories") or []
        category_label = (cats[0].title() if cats else "Place")
        subcategory = cats[0] if cats else "poi"
    else:
        category_label = TYPE_LABEL.get(kind, "Place")
        subcategory = kind.lower().replace(" ", "_") or "place"
    return {
        "id": f"tomtom:{item.get('id', '')}",
        "name": name,
        "label": ", ".join(parts),
        "address": ", ".join(parts[1:]) or None,
        "category": "poi" if kind == "POI" else "address",
        "category_label": category_label,
        "subcategory": subcategory,
        "locality": area,
        "housenumber": addr.get("streetNumber"),
        "street": addr.get("streetName"),
        "postcode": addr.get("postalCode"),
        "lat": lat,
        "lon": lon,
        "distance_m": round(haversine_m((near[1], near[0]), (lon, lat))) if near else None,
        "score": 0.0,
        "source": "tomtom",
    }


async def search_tomtom(
    settings: Settings, query: str, limit: int, near: Optional[Tuple[float, float]], provider: Optional[TomTomProvider] = None
) -> List[Dict[str, Any]]:
    """Fuzzy search inside Bengaluru; raises TomTomSearchUnavailable on failure."""

    # Imported lazily to share the Photon cache and bbox helpers without a cycle.
    from geocoding import service

    if not tomtom_search_enabled(settings):
        return []
    bias = near or service.BENGALURU_CENTER
    key = f"t|{normalize(query)}|{limit}|{bias[0]:.2f},{bias[1]:.2f}"
    cached = service._cache_get(key)
    if cached is not None:
        return cached
    west, south, east, north = service.BBOX
    provider = provider or TomTomProvider(settings)
    try:
        data = await provider._request(
            "GET",
            f"/search/2/search/{quote(query, safe='')}.json",
            endpoint="search",
            purpose="interactive",
            background=False,
            params={
                "typeahead": "true", "limit": min(limit * 2, 20), "countrySet": "IN", "language": "en-GB",
                "lat": bias[0], "lon": bias[1], "topLeft": f"{north},{west}", "btmRight": f"{south},{east}",
            },
        )
    except ProviderError as exc:
        logger.warning("TomTom search failed: %s", exc)
        raise TomTomSearchUnavailable(str(exc)) from exc
    results, seen = [], set()
    for item in data.get("results") or []:
        r = _tomtom_result(item, near)
        if r is None or not service.in_bengaluru(r["lat"], r["lon"]):
            continue
        dedupe = (r["label"].lower(), round(r["lat"], 3), round(r["lon"], 3))
        if dedupe in seen:
            continue
        seen.add(dedupe)
        results.append(r)
        if len(results) >= limit:
            break
    service._cache_put(key, results)
    return results
