# Small-road graph routing (Whitefield prototype)

**Status:** prototype with its own page, **Small roads** (`#/streets`, `frontend/src/pages/StreetsPage.js`).
It is separate from the main route planner (`/v1/route`, OSRM + TomTom) and the Navigate page,
which do not change.

## Idea

Every drivable road in Whitefield, small residential streets and service lanes included,
is an edge of a directed graph. Junctions are nodes. Each edge's weight is its travel time,
and a hand-written Dijkstra search (`citygraph/dijkstra.py`, binary heap) finds the quickest
path. Where TomTom has a live speed for a road, that speed sets the time, so the search
itself steers around congestion.

## Search

The route comes from **bidirectional Dijkstra** (`bidirectional_dijkstra` in `citygraph/dijkstra.py`):
one search grows from the start along road directions, one from the destination against them,
and they stop once the two frontiers' next costs add up to at least the best meeting path found.
It returns the same travel time as plain Dijkstra (checked on random Whitefield pairs in the tests)
while settling about a third fewer junctions on average (300 random pairs: 2,599 vs 4,073).
Each route also runs plain Dijkstra and reports both in `search_comparison`; the page can replay either.

## The graph (`citygraph/build_graph.py`)

* Area: 12.940–13.010 N, 77.705–77.785 E (Hoodi, Kadugodi, ITPL, Brookefield, Kundalahalli,
  Hope Farm, Varthur Kodi, Siddapura, Immadihalli, Nallurhalli).
* Source: OpenStreetMap roads from OpenFreeMap's zoom-14 vector tiles (20 tiles).
  © OpenStreetMap contributors, ODbL.
* Result (committed, `citygraph/data/whitefield_graph.json.gz`, 289 KB): 8,175 junctions and
  18,036 one-direction road pieces. Residential streets are about 460 km of the ~620 km of road.
* Repairs: tile clipping is undone by joining pieces across tile borders; junctions that tile
  simplification dropped are restored (4,691 T-junctions, 1,149 ground-level crossings;
  bridges and tunnels never get a junction). Only the largest strongly connected part (92%)
  is kept so any junction can reach any other.
* Rebuild: `python -m citygraph.build_graph --download --tiles /tmp/whitefield_tiles`.

## Edge times (`citygraph/planner.py`)

| Source | When | Time |
|---|---|---|
| `live` | TomTom traffic flow tile has a speed for this road, this direction | length ÷ live speed |
| `estimate` | no reading on this road, but readings exist on others | length ÷ (typical speed × median live ratio for that road class) |
| `typical` | no live data at all | length ÷ typical speed (assumption, no traffic) |
| `closed` | TomTom reports a closure | edge removed |

Typical speeds are assumptions (trunk 45, primary 35, secondary 30, tertiary 25,
residential 20, service 12 km/h). Every route step carries its source and the basis text.

## Live traffic (`citygraph/live_traffic.py`)

TomTom **traffic flow vector tiles** (`/traffic/map/4/tile/flow/{absolute|relative}/14/x/y.pbf`)
give a speed for each road and direction TomTom covers. One refresh = 40 tile requests,
cached 10 minutes, capped at `CITYGRAPH_TILE_DAILY_BUDGET` (3,000) a day and recorded in
`provider_calls` as `tomtom_tiles`. Tiles have their own free allowance (200K a month on
TomTom's pricing page), separate from the non-tile calls the live site's routing uses.
Flow lines are matched to graph edges by sampling every 25 m: nearest flow line within 15 m
running the same way (±40°); an edge is live only if ≥60% of samples matched.

## API (signed-in users, like the rest of the app)

* `GET /v1/graph-routing/whitefield`: area, graph stats, whether live traffic is configured.
* `GET /v1/graph-routing/whitefield/network`: nodes and edges.
* `GET /v1/graph-routing/whitefield/traffic`: every edge's speed and source.
* `POST /v1/graph-routing/whitefield/route` `{origin:{lat,lon}, destination:{lat,lon}}`:
  quickest route, its steps with sources, junctions settled, and comparisons with the
  shortest-distance route and the route chosen without traffic.

## On Render (free plan)

* The graph is loaded on the first request to these endpoints: about 13 MB, under a second.
* The first route of a session reads live speeds (40 tile requests, then cached 10 minutes).
  Matching takes ~0.7 s on a laptop, so several seconds on Render's free CPU. A route never
  waits more than 25 s for live speeds: after that, or if TomTom refuses or fails, it uses
  typical speeds and the page says "No live traffic right now".
* To turn the page's live speeds off without a deploy: set `CITYGRAPH_LIVE_TRAFFIC=false`.
  To turn the endpoints off: `CITYGRAPH_ENABLED=false` (the page then shows an error).

## Limits

* Whitefield only. Turn delays and signals are not modelled.
* Junction repair is geometric; a handful of junctions may be missing or wrongly joined.
* The live matching has been tested with synthetic flow lines only; it has not yet run
  against real TomTom tiles (needs the key, which lives on Render).
* Settings: `CITYGRAPH_ENABLED`, `CITYGRAPH_LIVE_TRAFFIC`, `CITYGRAPH_TILE_DAILY_BUDGET`,
  `CITYGRAPH_TRAFFIC_CACHE_MINUTES`.
