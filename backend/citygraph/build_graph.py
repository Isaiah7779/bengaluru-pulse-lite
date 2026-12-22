"""Build the Whitefield road graph from OpenStreetMap data (OpenFreeMap tiles).

Run offline; the result is committed as `citygraph/data/whitefield_graph.json.gz`:

    python -m citygraph.build_graph --download          # fetch tiles, then build
    python -m citygraph.build_graph --tiles DIR         # build from saved tiles

Source: the `transportation` layer of OpenFreeMap's OpenMapTiles vector tiles at
zoom 14, which carries every OpenStreetMap road (motorway down to residential
streets and service lanes) with its class and one-way flag. Map data
(c) OpenStreetMap contributors, ODbL.

How the graph is made:
  * Every road vertex is put on the global zoom-14 tile grid (4096 units per tile,
    about 0.58 m at Bengaluru's latitude). OpenStreetMap junctions are shared
    vertices, so they land on the same grid point in every tile; a flyover that
    crosses a road without a shared vertex does not become a junction.
  * Tiles clip lines at their buffer edge. A clipped piece is joined to the matching
    piece from the neighbouring tile (same class, same straight line, overlapping),
    so roads continue across tile borders. Pieces that run off the downloaded area
    are dropped.
  * Vertices where three or more roads meet, dead ends, and points where class or
    one-way changes become graph nodes; the vertices between them become an edge's
    shape. Two-way roads give one edge each way; one-way roads give one edge.
  * Only the largest strongly connected part is kept, so every node can reach
    every other node by car.
"""

from __future__ import annotations

import argparse
import gzip
import json
import math
import os
import sys
import urllib.request
from collections import Counter, defaultdict
from typing import Dict, Iterable, List, Optional, Tuple

from citygraph import mvt

ZOOM = 14
EXTENT = 4096

# Whitefield and its immediate neighbourhoods: Hoodi, Kadugodi, ITPL, Brookefield,
# Kundalahalli, Hope Farm, Varthur Kodi, Siddapura, Immadihalli, Nallurhalli.
WHITEFIELD_BBOX = (12.940, 77.705, 13.010, 77.785)  # south, west, north, east

OPENFREEMAP_TILEJSON = "https://tiles.openfreemap.org/planet"

# OpenMapTiles road classes a car may use. Paths, tracks, rail and roads under
# construction are left out.
DRIVABLE_CLASSES = {"motorway", "trunk", "primary", "secondary", "tertiary", "minor", "service"}
EXCLUDED_SERVICE = {"parking_aisle", "drive_through"}

GPoint = Tuple[int, int]  # global grid coordinates at ZOOM


# ---------------------------------------------------------------- projection
def lonlat_to_global(lon: float, lat: float) -> Tuple[float, float]:
    n = 2**ZOOM * EXTENT
    x = (lon + 180.0) / 360.0 * n
    y = (1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n
    return x, y


def global_to_lonlat(x: float, y: float) -> Tuple[float, float]:
    n = 2**ZOOM * EXTENT
    lon = x / n * 360.0 - 180.0
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lon, lat


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def tile_range(bbox: Tuple[float, float, float, float]) -> Tuple[range, range]:
    s, w, n, e = bbox
    x0, y0 = lonlat_to_global(w, n)
    x1, y1 = lonlat_to_global(e, s)
    return range(int(x0 // EXTENT), int(x1 // EXTENT) + 1), range(int(y0 // EXTENT), int(y1 // EXTENT) + 1)


# ---------------------------------------------------------------- download
def download_tiles(bbox: Tuple[float, float, float, float], out_dir: str) -> str:
    """Saves the zoom-14 OpenFreeMap tiles covering bbox (plus a 1-tile margin)."""

    os.makedirs(out_dir, exist_ok=True)
    with urllib.request.urlopen(OPENFREEMAP_TILEJSON, timeout=30) as resp:
        template = json.load(resp)["tiles"][0]
    xs, ys = tile_range(bbox)
    for x in xs:
        for y in ys:
            url = template.replace("{z}", str(ZOOM)).replace("{x}", str(x)).replace("{y}", str(y))
            path = os.path.join(out_dir, f"{x}-{y}.pbf")
            if not os.path.exists(path):
                with urllib.request.urlopen(url, timeout=60) as resp:
                    data = resp.read()
                with open(path, "wb") as fh:
                    fh.write(data)
    return template


# ---------------------------------------------------------------- segments
class Seg:
    __slots__ = ("a", "b", "a_clip", "b_clip", "cls", "oneway", "tile", "level")

    def __init__(self, a, b, a_clip, b_clip, cls, oneway, tile, level=""):
        self.a, self.b, self.a_clip, self.b_clip = a, b, a_clip, b_clip
        self.cls, self.oneway, self.tile = cls, oneway, tile
        self.level = level  # "" at ground level, else "bridge"/"tunnel" (+layer)


def _is_clip(px: int, py: int, buffer: int) -> bool:
    return px <= -buffer or py <= -buffer or px >= EXTENT + buffer or py >= EXTENT + buffer


def _drivable(props: Dict) -> Optional[str]:
    cls = props.get("class")
    if cls not in DRIVABLE_CLASSES:
        return None
    if props.get("access") in ("no", "private"):
        return None
    if cls == "service" and props.get("service") in EXCLUDED_SERVICE:
        return None
    return cls


def read_segments(tiles: Dict[Tuple[int, int], bytes]):
    segs: List[Seg] = []
    names: Dict[Tuple[GPoint, GPoint], str] = {}
    for (tx, ty), data in tiles.items():
        layers = mvt.decode(data)
        layer = layers.get("transportation")
        if layer is None:
            continue
        # The tile buffer is the largest distance any vertex sits outside the tile.
        buffer = 0
        for f in layer.features:
            for line in f.lines:
                for px, py in line:
                    buffer = max(buffer, -px, -py, px - EXTENT, py - EXTENT)
        ox, oy = tx * EXTENT, ty * EXTENT
        for f in layer.features:
            cls = _drivable(f.properties)
            if cls is None:
                continue
            oneway = int(f.properties.get("oneway") or 0)
            brunnel = f.properties.get("brunnel") or ""
            level = f"{brunnel}{f.properties.get('layer') or ''}" if brunnel in ("bridge", "tunnel") else ""
            for line in f.lines:
                if oneway == -1:
                    line = list(reversed(line))
                for (x1, y1), (x2, y2) in zip(line, line[1:]):
                    if (x1, y1) == (x2, y2):
                        continue
                    segs.append(
                        Seg(
                            (ox + x1, oy + y1),
                            (ox + x2, oy + y2),
                            buffer > 0 and _is_clip(x1, y1, buffer),
                            buffer > 0 and _is_clip(x2, y2, buffer),
                            cls,
                            oneway != 0,
                            (tx, ty),
                            level,
                        )
                    )
        name_layer = layers.get("transportation_name")
        if name_layer is not None:
            for f in name_layer.features:
                name = f.properties.get("name_en") or f.properties.get("name")
                if not name:
                    continue
                for line in f.lines:
                    pts = [(ox + x, oy + y) for x, y in line]
                    for p, q in zip(pts, pts[1:]):
                        names[(p, q)] = name
                        names[(q, p)] = name
    return segs, names


def _perp_dist(p: GPoint, a: GPoint, b: GPoint) -> float:
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    ln = math.hypot(dx, dy)
    if ln == 0:
        return math.hypot(p[0] - ax, p[1] - ay)
    return abs(dx * (p[1] - ay) - dy * (p[0] - ax)) / ln


def _proj(p: GPoint, a: GPoint, b: GPoint) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    return ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)


def join_clipped(segs: List[Seg], tol: float = 2.0) -> Tuple[List[Seg], int, int]:
    """Replaces pieces clipped at tile buffers with the full segments they belong to."""

    whole = [s for s in segs if not s.a_clip and not s.b_clip]
    partial = [s for s in segs if s.a_clip or s.b_clip]
    cell = 64
    grid: Dict[Tuple[int, int], List[Seg]] = defaultdict(list)
    for s in segs:
        x0, x1 = sorted((s.a[0], s.b[0]))
        y0, y1 = sorted((s.a[1], s.b[1]))
        if (x1 - x0) // cell * ((y1 - y0) // cell) > 400:
            continue  # no road segment is this long inside the area
        for cx in range(x0 // cell, x1 // cell + 1):
            for cy in range(y0 // cell, y1 // cell + 1):
                grid[(cx, cy)].append(s)

    def candidates(p: GPoint, s: Seg) -> Iterable[Seg]:
        for o in grid.get((p[0] // cell, p[1] // cell), ()):
            if o is s or o.tile == s.tile or o.cls != s.cls or o.oneway != s.oneway:
                continue
            if _perp_dist(p, o.a, o.b) > tol:
                continue
            t = _proj(p, o.a, o.b)
            if -0.02 <= t <= 1.02 and _perp_dist(o.a, s.a, s.b) <= tol and _perp_dist(o.b, s.a, s.b) <= tol:
                yield o

    joined, dropped = 0, 0
    seen = set()
    for s in partial:
        a, b, a_clip, b_clip = s.a, s.b, s.a_clip, s.b_clip
        ok = True
        for _ in range(6):
            if not a_clip and not b_clip:
                break
            moved = False
            end = b if b_clip else a
            for o in candidates(end, s):
                # extend the clipped end to whichever end of o lies further out
                if b_clip:
                    if s.oneway and _proj(o.b, a, b) < _proj(o.a, a, b):
                        continue
                    far, far_clip = max(((o.a, o.a_clip), (o.b, o.b_clip)), key=lambda e: _proj(e[0], a, b))
                    if _proj(far, a, b) > 1.0001:
                        b, b_clip, moved = far, far_clip, True
                        break
                else:
                    if s.oneway and _proj(o.b, a, b) < _proj(o.a, a, b):
                        continue
                    far, far_clip = min(((o.a, o.a_clip), (o.b, o.b_clip)), key=lambda e: _proj(e[0], a, b))
                    if _proj(far, a, b) < -0.0001:
                        a, a_clip, moved = far, far_clip, True
                        break
            if not moved:
                ok = False
                break
        if ok and not a_clip and not b_clip:
            key = (a, b, s.oneway)
            if key not in seen:
                seen.add(key)
                whole.append(Seg(a, b, False, False, s.cls, s.oneway, s.tile, s.level))
                joined += 1
        else:
            dropped += 1
    return whole, joined, dropped


def _seg_dist(p: GPoint, a: GPoint, b: GPoint) -> Tuple[float, float]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)
    tc = max(0.0, min(1.0, t))
    return math.hypot(p[0] - (a[0] + tc * dx), p[1] - (a[1] + tc * dy)), t


def planarize(
    segs: List[Seg], snap: float = 1.75, names: Optional[Dict[Tuple[GPoint, GPoint], str]] = None
) -> Tuple[List[Seg], int, int]:
    """Restores junctions that tile simplification removed.

    Vector tiles drop a vertex that lies on a straight line, even when it is the
    OpenStreetMap node where a side street joins. Two repairs:
      * T-junctions: a road end lying within `snap` units (about 1 m) of another
        road's segment splits that segment there.
      * Crossings: two ground-level segments that cross get a junction at the
        crossing point. Bridges and tunnels never get one, so flyovers stay
        separate from the roads beneath them.
    """

    # deduplicate first
    uniq: Dict[Tuple, Seg] = {}
    for sg in segs:
        key = (sg.a, sg.b, True) if sg.oneway else ((min(sg.a, sg.b), max(sg.a, sg.b)), False)
        uniq.setdefault(key, sg)
    segs = list(uniq.values())

    cell = 32
    grid: Dict[Tuple[int, int], List[int]] = defaultdict(list)
    degree: Counter = Counter()
    for i, sg in enumerate(segs):
        degree[sg.a] += 1
        degree[sg.b] += 1
        x0, x1 = sorted((sg.a[0], sg.b[0]))
        y0, y1 = sorted((sg.a[1], sg.b[1]))
        for cx in range(int(x0 - snap) // cell, int(x1 + snap) // cell + 1):
            for cy in range(int(y0 - snap) // cell, int(y1 + snap) // cell + 1):
                grid[(cx, cy)].append(i)
    level_at: Dict[GPoint, set] = defaultdict(set)
    for sg in segs:
        level_at[sg.a].add(sg.level)
        level_at[sg.b].add(sg.level)

    splits: Dict[int, set] = defaultdict(set)
    t_joins = 0
    for p, deg in degree.items():
        if deg != 1:
            continue
        best = None
        for i in grid.get((p[0] // cell, p[1] // cell), ()):
            sg = segs[i]
            if p in (sg.a, sg.b) or (sg.level and sg.level not in level_at[p]):
                continue
            d, t = _seg_dist(p, sg.a, sg.b)
            if d <= snap and 0.0 < t < 1.0 and (best is None or d < best[0]):
                best = (d, i)
        if best is not None:
            splits[best[1]].add(p)
            t_joins += 1

    crossings = 0
    checked = set()
    for ids in grid.values():
        for x in range(len(ids)):
            i = ids[x]
            si = segs[i]
            if si.level:
                continue
            for y in range(x + 1, len(ids)):
                j = ids[y]
                if (i, j) in checked:
                    continue
                checked.add((i, j))
                sj = segs[j]
                if sj.level or {si.a, si.b} & {sj.a, sj.b}:
                    continue
                (x1, y1), (x2, y2) = si.a, si.b
                (x3, y3), (x4, y4) = sj.a, sj.b
                den = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
                if den == 0:
                    continue
                t = ((x1 - x3) * (y3 - y4) - (y1 - y3) * (x3 - x4)) / den
                u = -((x1 - x2) * (y1 - y3) - (y1 - y2) * (x1 - x3)) / den
                if 0.0 < t < 1.0 and 0.0 < u < 1.0:
                    q = (round(x1 + t * (x2 - x1)), round(y1 + t * (y2 - y1)))
                    if q in (si.a, si.b, sj.a, sj.b):
                        continue
                    splits[i].add(q)
                    splits[j].add(q)
                    crossings += 1

    out: List[Seg] = []
    for i, sg in enumerate(segs):
        pts = splits.get(i)
        if not pts:
            out.append(sg)
            continue
        dx, dy = sg.b[0] - sg.a[0], sg.b[1] - sg.a[1]
        chain = [sg.a] + sorted(pts, key=lambda q: (q[0] - sg.a[0]) * dx + (q[1] - sg.a[1]) * dy) + [sg.b]
        name = names.get((sg.a, sg.b)) if names is not None else None
        for a, b in zip(chain, chain[1:]):
            if a != b:
                if name:
                    names[(a, b)] = names[(b, a)] = name
                out.append(Seg(a, b, False, False, sg.cls, sg.oneway, sg.tile, sg.level))
    return out, t_joins, crossings


# ---------------------------------------------------------------- graph
def build(tiles: Dict[Tuple[int, int], bytes], bbox=WHITEFIELD_BBOX) -> Dict:
    segs, names = read_segments(tiles)
    segs, joined, dropped = join_clipped(segs)
    segs, t_joins, crossings = planarize(segs, names=names)

    # Deduplicate (tiles overlap in their buffers).
    undirected: Dict[Tuple[GPoint, GPoint], Tuple[str, bool]] = {}
    for s in segs:
        if s.oneway:
            key = (s.a, s.b)
            if (s.b, s.a) in undirected and not undirected[(s.b, s.a)][1]:
                continue
        else:
            key = (s.a, s.b) if s.a < s.b else (s.b, s.a)
            if key in undirected:
                continue
        undirected[key] = (s.cls, s.oneway)
    # A road drawn as one-way in one tile and two-way in another: keep two-way.
    for (a, b), (cls, ow) in list(undirected.items()):
        if ow and ((a, b) if a < b else (b, a)) in undirected and not undirected[(a, b) if a < b else (b, a)][1]:
            del undirected[(a, b)]

    adj: Dict[GPoint, List[Tuple[GPoint, str, bool, bool]]] = defaultdict(list)
    for (a, b), (cls, ow) in undirected.items():
        adj[a].append((b, cls, ow, True))  # True: geometry runs a -> b
        adj[b].append((a, cls, ow, False))

    def is_node(p: GPoint) -> bool:
        nb = adj[p]
        if len(nb) != 2:
            return True
        (_, c1, o1, f1), (_, c2, o2, f2) = nb
        if c1 != c2 or o1 != o2:
            return True
        if o1 and f1 == f2:  # two one-way pieces both leaving or both entering
            return True
        return False

    nodes = {p for p in adj if is_node(p)}
    visited_edges = set()
    chains = []  # (points, cls, oneway)
    for start in nodes:
        for nxt, cls, ow, fwd in adj[start]:
            if (start, nxt) in visited_edges:
                continue
            pts = [start, nxt]
            visited_edges.add((start, nxt))
            visited_edges.add((nxt, start))
            prev, cur = start, nxt
            while cur not in nodes:
                (n1, *_), (n2, *_) = adj[cur]
                nn = n2 if n1 == prev else n1
                visited_edges.add((cur, nn))
                visited_edges.add((nn, cur))
                pts.append(nn)
                prev, cur = cur, nn
                if cur == start:
                    break
            if ow and not fwd:
                pts.reverse()
            chains.append((pts, cls, ow))

    # Keep chains touching the area.
    s, w, n, e = bbox

    def inside(p: GPoint) -> bool:
        lon, lat = global_to_lonlat(*p)
        return s <= lat <= n and w <= lon <= e

    chains = [c for c in chains if any(inside(p) for p in c[0])]

    # Directed edges.
    directed = []  # (u, v, pts, cls, ow)
    for pts, cls, ow in chains:
        directed.append((pts[0], pts[-1], pts, cls, ow))
        if not ow:
            directed.append((pts[-1], pts[0], list(reversed(pts)), cls, ow))

    # Largest strongly connected component (iterative Kosaraju).
    out_adj: Dict[GPoint, List[GPoint]] = defaultdict(list)
    in_adj: Dict[GPoint, List[GPoint]] = defaultdict(list)
    for u, v, *_ in directed:
        out_adj[u].append(v)
        in_adj[v].append(u)
    all_nodes = set(out_adj) | set(in_adj)
    order, seen = [], set()
    for root in all_nodes:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(out_adj[root]))]
        while stack:
            node, it = stack[-1]
            for nb in it:
                if nb not in seen:
                    seen.add(nb)
                    stack.append((nb, iter(out_adj[nb])))
                    break
            else:
                stack.pop()
                order.append(node)
    comp: Dict[GPoint, int] = {}
    for root in reversed(order):
        if root in comp:
            continue
        cid = root
        stack = [root]
        comp[root] = cid
        while stack:
            node = stack.pop()
            for nb in in_adj[node]:
                if nb not in comp:
                    comp[nb] = cid
                    stack.append(nb)
    sizes = Counter(comp.values())
    main_comp = sizes.most_common(1)[0][0]
    keep = {p for p, c in comp.items() if c == main_comp}
    directed = [d for d in directed if d[0] in keep and d[1] in keep]

    # Serialise.
    index: Dict[GPoint, int] = {}
    node_list: List[List[float]] = []

    def nid(p: GPoint) -> int:
        if p not in index:
            lon, lat = global_to_lonlat(*p)
            index[p] = len(node_list)
            node_list.append([round(lat, 6), round(lon, 6)])
        return index[p]

    # Name lookup for pieces whose vertices differ from the name layer's (simplified
    # differently): the name of a parallel named line within 2 units of the midpoint.
    name_grid: Dict[Tuple[int, int], List[Tuple[GPoint, GPoint, str]]] = defaultdict(list)
    for (p, q), nm in names.items():
        if p < q:
            name_grid[((p[0] + q[0]) // 128, (p[1] + q[1]) // 128)].append((p, q, nm))

    def name_of(p: GPoint, q: GPoint) -> Optional[str]:
        nm = names.get((p, q))
        if nm:
            return nm
        mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        cx, cy = int(mid[0] // 64), int(mid[1] // 64)
        best = None
        for gx in (cx - 1, cx, cx + 1):
            for gy in (cy - 1, cy, cy + 1):
                for a, b, cand in name_grid.get((gx, gy), ()):
                    d, t = _seg_dist(mid, a, b)
                    if d <= 2.0 and -0.01 <= t <= 1.01 and _perp_dist(p, a, b) <= 2.0 and _perp_dist(q, a, b) <= 2.0:
                        if best is None or d < best[0]:
                            best = (d, cand)
        return best[1] if best else None

    edges = []
    class_len: Counter = Counter()
    for u, v, pts, cls, ow in directed:
        coords = [global_to_lonlat(*p) for p in pts]
        length = sum(haversine_m(la1, lo1, la2, lo2) for (lo1, la1), (lo2, la2) in zip(coords, coords[1:]))
        seg_names = Counter(name_of(p, q) for p, q in zip(pts, pts[1:]))
        seg_names.pop(None, None)
        name = " ".join(seg_names.most_common(1)[0][0].split()) if seg_names else ""
        edges.append(
            {
                "u": nid(u),
                "v": nid(v),
                "len": round(length, 1),
                "cls": cls,
                "ow": 1 if ow else 0,
                "name": name,
                "shape": [[round(la, 6), round(lo, 6)] for lo, la in coords[1:-1]],
            }
        )
        class_len[cls] += length
    return {
        "area": "Whitefield, Bengaluru",
        "bbox": list(bbox),
        "source": "OpenStreetMap via OpenFreeMap vector tiles (zoom 14, OpenMapTiles schema)",
        "attribution": "(c) OpenStreetMap contributors, ODbL",
        "nodes": node_list,
        "edges": edges,
        "stats": {
            "nodes": len(node_list),
            "directed_edges": len(edges),
            "road_km_by_class": {k: round(v / 1000, 1) for k, v in class_len.most_common()},
            "clipped_pieces_joined": joined,
            "clipped_pieces_dropped": dropped,
            "t_junctions_restored": t_joins,
            "crossings_restored": crossings,
            "strong_components": len(sizes),
            "largest_component_share": round(sizes[main_comp] / max(len(comp), 1), 3),
        },
    }


def load_tiles(tile_dir: str) -> Dict[Tuple[int, int], bytes]:
    tiles = {}
    for fn in os.listdir(tile_dir):
        if fn.endswith(".pbf"):
            x, y = fn[:-4].split("-")
            with open(os.path.join(tile_dir, fn), "rb") as fh:
                tiles[(int(x), int(y))] = fh.read()
    return tiles


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tiles", default="/tmp/whitefield_tiles", help="folder of {x}-{y}.pbf zoom-14 tiles")
    ap.add_argument("--download", action="store_true", help="download the tiles from OpenFreeMap first")
    ap.add_argument(
        "--out",
        default=os.path.join(os.path.dirname(__file__), "data", "whitefield_graph.json.gz"),
    )
    args = ap.parse_args(argv)
    if args.download:
        template = download_tiles(WHITEFIELD_BBOX, args.tiles)
        print("tiles:", template)
    graph = build(load_tiles(args.tiles))
    with gzip.open(args.out, "wt", encoding="utf-8") as fh:
        json.dump(graph, fh, separators=(",", ":"))
    print(json.dumps(graph["stats"], indent=2))
    print("wrote", args.out, os.path.getsize(args.out), "bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
