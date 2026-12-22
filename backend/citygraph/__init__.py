"""Small-road graph routing prototype (Whitefield).

Every drivable road in the area, small residential streets and service lanes
included, is an edge of a directed graph whose weight is a travel time. A
hand-written Dijkstra search finds the quickest path. Where TomTom's traffic flow
tiles give a live speed for a road, that speed sets the edge time; elsewhere the
time is an estimate, and every edge says which one it is. See docs/CITYGRAPH.md.

This package is separate from the live OSRM/TomTom routing in `routing/`.
"""
