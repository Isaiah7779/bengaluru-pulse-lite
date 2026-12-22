import { useEffect, useState } from "react";
import { CircleMarker, MapContainer, Polyline, Tooltip, useMap, useMapEvents, ZoomControl } from "react-leaflet";
import { BENGALURU_BOUNDS, BENGALURU_CENTER, CONGESTION_COLORS } from "../config";
import BaseMap, { BasemapSwitcher, loadBasemapChoice, saveBasemapChoice } from "./BaseMap";

const toLatLng = (coords) => coords.map(([lon, lat]) => [lat, lon]);
const SELECTED = "#5925B5"; // vivid violet
const ALTERNATE = "#30152F"; // deep plum
const ORANGE = "#F47735";
const CREAM = "#FBF7F1";
const shortLabel = (p) => (p.label || "").split(",")[0];

function ClickPicker({ onPick }) {
  useMapEvents({
    click(e) {
      if (onPick) onPick({ lat: e.latlng.lat, lon: e.latlng.lng });
    },
  });
  return null;
}

function FitTo({ routes, selectedId, origin, destination, padLeft }) {
  const map = useMap();
  useEffect(() => {
    const route = routes.find((r) => r.id === selectedId) || routes[0];
    if (route) {
      map.fitBounds(toLatLng(route.geometry.coordinates), { paddingTopLeft: [padLeft, 60], paddingBottomRight: [40, 60] });
    } else if (origin && destination) {
      map.fitBounds(
        [
          [origin.lat, origin.lon],
          [destination.lat, destination.lon],
        ],
        { paddingTopLeft: [padLeft + 20, 80], paddingBottomRight: [60, 60] }
      );
    } else if (origin || destination) {
      const p = origin || destination;
      map.setView([p.lat, p.lon], 14);
    }
  }, [map, routes, selectedId, origin, destination, padLeft]);
  return null;
}

export default function MapView({
  routes = [],
  selectedId,
  onSelect,
  origin,
  destination,
  picking,
  onPick,
  segments = [],
  incidents = [],
  shortcuts = [],
  fitPaddingLeft = 40,
}) {
  const selected = routes.find((r) => r.id === selectedId);
  const [basemap, setBasemap] = useState(loadBasemapChoice);
  const chooseBasemap = (id) => {
    setBasemap(id);
    saveBasemapChoice(id);
  };
  return (
    <MapContainer
      className={`map ${picking ? "picking" : ""} basemap-${basemap}`}
      center={BENGALURU_CENTER}
      zoom={12}
      minZoom={10}
      maxBounds={[
        [12.4, 77.0],
        [13.6, 78.3],
      ]}
      bounds={BENGALURU_BOUNDS}
      zoomControl={false}
    >
      <ZoomControl position="topright" />
      <BaseMap styleId={basemap} />
      <BasemapSwitcher value={basemap} onChange={chooseBasemap} />
      <ClickPicker onPick={picking ? onPick : null} />
      <FitTo routes={routes} selectedId={selectedId} origin={origin} destination={destination} padLeft={fitPaddingLeft} />

      {segments.map((s) =>
        s.observation && s.geometry ? (
          <Polyline
            key={`seg-${s.segment_id}`}
            positions={toLatLng(s.geometry.coordinates)}
            pathOptions={{
              color: CONGESTION_COLORS[s.observation.congestion] || "#6b7280",
              weight: 5,
              opacity: s.status === "fresh" ? 0.85 : 0.35,
              dashArray: s.status === "fresh" ? null : "6 6",
            }}
          >
            <Tooltip sticky>
              {s.name}: {s.observation.congestion} · {s.observation.current_speed_kmph} km/h (
              {Math.round(s.observation.speed_ratio * 100)}% of free-flow) · {s.status}
            </Tooltip>
          </Polyline>
        ) : null
      )}

      {routes
        .filter((r) => r.id !== selectedId)
        .map((r) => (
          <Polyline
            key={r.id}
            positions={toLatLng(r.geometry.coordinates)}
            pathOptions={{ color: ALTERNATE, weight: 5, opacity: 0.55, dashArray: "1 9", lineCap: "round" }}
            eventHandlers={{ click: () => onSelect && onSelect(r.id) }}
          >
            <Tooltip sticky>
              Route {r.id}: {Math.round(r.eta_s / 60)} min · {(r.distance_m / 1000).toFixed(1)} km
            </Tooltip>
          </Polyline>
        ))}
      {selected && (
        <>
          <Polyline positions={toLatLng(selected.geometry.coordinates)} pathOptions={{ color: ALTERNATE, weight: 13, opacity: 0.18 }} />
          <Polyline positions={toLatLng(selected.geometry.coordinates)} pathOptions={{ color: CREAM, weight: 10, opacity: 0.95 }} />
          <Polyline positions={toLatLng(selected.geometry.coordinates)} pathOptions={{ color: SELECTED, weight: 6, opacity: 1, lineCap: "round", lineJoin: "round" }} />
          {selected.incidents.map((i) => (
            <CircleMarker
              key={`ri-${i.id}`}
              center={[i.lat, i.lon]}
              radius={7}
              pathOptions={{ color: "#7f1d1d", fillColor: "#ef4444", fillOpacity: 0.9 }}
            >
              <Tooltip>
                {i.category.replace(/_/g, " ")}
                {i.road ? ` – ${i.road}` : ""} ({i.source})
              </Tooltip>
            </CircleMarker>
          ))}
        </>
      )}

      {incidents.map((i) => (
        <CircleMarker
          key={`inc-${i.id}`}
          center={[i.lat, i.lon]}
          radius={5}
          pathOptions={{ color: "#991b1b", fillColor: "#f87171", fillOpacity: 0.7, weight: 1 }}
        >
          <Tooltip>
            {i.category.replace(/_/g, " ")}
            {i.road_from ? ` – ${i.road_from}` : ""} ({i.source})
          </Tooltip>
        </CircleMarker>
      ))}

      {shortcuts.map((s) => (
        <Polyline key={`sc-${s.id}`} positions={toLatLng(s.geometry.coordinates)} pathOptions={{ color: ORANGE, weight: 4, dashArray: "2 8" }}>
          <Tooltip sticky>
            Verified community {s.classification} ({s.confirmations} confirmations)
          </Tooltip>
        </Polyline>
      ))}

      {origin && (
        <CircleMarker center={[origin.lat, origin.lon]} radius={9} pathOptions={{ color: CREAM, weight: 3, fillColor: SELECTED, fillOpacity: 1 }}>
          <Tooltip permanent direction="top" offset={[0, -8]} className="pin-label">
            <b>A</b> {shortLabel(origin)}
          </Tooltip>
        </CircleMarker>
      )}
      {destination && (
        <CircleMarker center={[destination.lat, destination.lon]} radius={9} pathOptions={{ color: CREAM, weight: 3, fillColor: ORANGE, fillOpacity: 1 }}>
          <Tooltip permanent direction="top" offset={[0, -8]} className="pin-label">
            <b>B</b> {shortLabel(destination)}
          </Tooltip>
        </CircleMarker>
      )}
    </MapContainer>
  );
}
