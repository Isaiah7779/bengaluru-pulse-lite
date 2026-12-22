import { useEffect, useMemo, useState } from "react";
import { CircleMarker, MapContainer, Polyline, Rectangle, Tooltip, useMap, useMapEvents, ZoomControl } from "react-leaflet";
import BaseMap, { BasemapSwitcher, loadBasemapChoice, saveBasemapChoice } from "./BaseMap";

// Colours by where a road's time came from (see the legend on the Streets page).
export const SOURCE_STYLE = {
  live: { color: "#5925B5", label: "Live TomTom speed" },
  estimate: { color: "#F47735", label: "Estimate from nearby live readings" },
  typical: { color: "#30152F", label: "Typical speed, no traffic data", dash: "2 8" },
  closed: { color: "#C2261D", label: "Closed" },
};
const CREAM = "#FBF7F1";
const INK = "#171419";

function ClickPicker({ onPick }) {
  useMapEvents({
    click(e) {
      onPick({ lat: e.latlng.lat, lon: e.latlng.lng });
    },
  });
  return null;
}

function FitRoute({ coordinates, bounds }) {
  const map = useMap();
  useEffect(() => {
    if (coordinates && coordinates.length > 1) map.fitBounds(coordinates, { padding: [40, 40] });
  }, [map, coordinates]);
  useEffect(() => {
    map.fitBounds(bounds, { padding: [10, 10] });
  }, [map, bounds]);
  return null;
}

/** Replays the junctions Dijkstra settled, in order, over about 1.2 s. */
function useReveal(points) {
  const [n, setN] = useState(0);
  useEffect(() => {
    if (!points || !points.length) return undefined;
    const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (reduce || typeof requestAnimationFrame === "undefined") {
      setN(points.length);
      return undefined;
    }
    let frame;
    const t0 = performance.now();
    const step = (now) => {
      const k = Math.min(1, (now - t0) / 1200);
      setN(Math.floor(points.length * k));
      if (k < 1) frame = requestAnimationFrame(step);
    };
    setN(0);
    frame = requestAnimationFrame(step);
    return () => cancelAnimationFrame(frame);
  }, [points]);
  return n;
}

export default function GraphMap({ bbox, start, destination, result, onPick }) {
  const [basemap, setBasemap] = useState(loadBasemapChoice);
  const bounds = useMemo(
    () => [
      [bbox.south, bbox.west],
      [bbox.north, bbox.east],
    ],
    [bbox.south, bbox.west, bbox.north, bbox.east],
  );
  const route = result && result.route;
  const explored = route && route.explored;
  const shown = useReveal(explored);
  const done = !explored || shown >= explored.length;
  const shortest = result && result.compare.shortest_distance;

  return (
    <MapContainer
      className={`map picking basemap-${basemap}`}
      bounds={bounds}
      maxBounds={[
        [bbox.south - 0.03, bbox.west - 0.03],
        [bbox.north + 0.03, bbox.east + 0.03],
      ]}
      minZoom={12}
      zoomControl={false}
      preferCanvas
    >
      <ZoomControl position="topright" />
      <BaseMap styleId={basemap} />
      <BasemapSwitcher
        value={basemap}
        onChange={(id) => {
          setBasemap(id);
          saveBasemapChoice(id);
        }}
      />
      <FitRoute coordinates={route && route.coordinates} bounds={bounds} />
      <ClickPicker onPick={onPick} />
      <Rectangle bounds={bounds} pathOptions={{ color: INK, weight: 1.5, dashArray: "6 6", fill: false, interactive: false }} />

      {explored &&
        explored
          .slice(0, shown)
          .map(([lat, lon], i) => (
            <CircleMarker
              key={`x${i}`}
              center={[lat, lon]}
              radius={2.5}
              pathOptions={{ stroke: false, fillColor: "#5925B5", fillOpacity: 0.35, interactive: false }}
            />
          ))}

      {done && shortest && !shortest.same_as_route && (
        <Polyline positions={shortest.coordinates} pathOptions={{ color: INK, weight: 3, opacity: 0.7, dashArray: "8 8" }}>
          <Tooltip sticky>
            Shortest distance: {(shortest.distance_m / 1000).toFixed(2)} km, {Math.round(shortest.duration_s / 60)} min
          </Tooltip>
        </Polyline>
      )}

      {done && route && (
        <>
          <Polyline positions={route.coordinates} pathOptions={{ color: CREAM, weight: 11, opacity: 0.95, interactive: false }} />
          {route.steps.map((s, i) => {
            const st = SOURCE_STYLE[s.source] || SOURCE_STYLE.typical;
            return (
              <Polyline
                key={`s${i}`}
                positions={s.coordinates}
                pathOptions={{ color: st.color, weight: 6, opacity: 1, dashArray: st.dash || null, lineCap: "round" }}
              >
                <Tooltip sticky>
                  {s.road}: {s.speed_kmph} km/h · {st.label}
                </Tooltip>
              </Polyline>
            );
          })}
        </>
      )}

      {start && (
        <CircleMarker center={[start.lat, start.lon]} radius={9} pathOptions={{ color: CREAM, weight: 3, fillColor: "#5925B5", fillOpacity: 1 }}>
          <Tooltip permanent direction="top" offset={[0, -8]} className="pin-label">
            <b>A</b> Start
          </Tooltip>
        </CircleMarker>
      )}
      {destination && (
        <CircleMarker
          center={[destination.lat, destination.lon]}
          radius={9}
          pathOptions={{ color: CREAM, weight: 3, fillColor: "#F47735", fillOpacity: 1 }}
        >
          <Tooltip permanent direction="top" offset={[0, -8]} className="pin-label">
            <b>B</b> Destination
          </Tooltip>
        </CircleMarker>
      )}
    </MapContainer>
  );
}
