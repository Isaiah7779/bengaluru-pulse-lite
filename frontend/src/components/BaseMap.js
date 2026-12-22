import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import L from "leaflet";
import { TileLayer, useMap } from "react-leaflet";
import { BASEMAP_STYLES, TILE_ATTRIBUTION, TILE_URL } from "../config";

const STORAGE_KEY = "bp.basemap";

export function loadBasemapChoice() {
  try {
    const saved = window.localStorage.getItem(STORAGE_KEY);
    if (saved && BASEMAP_STYLES.some((s) => s.id === saved)) return saved;
  } catch (e) {
    /* storage blocked: fall through to the default */
  }
  return BASEMAP_STYLES[0].id;
}

export function saveBasemapChoice(id) {
  try {
    window.localStorage.setItem(STORAGE_KEY, id);
  } catch (e) {
    /* storage blocked: the choice just won't persist */
  }
}

function supportsWebGL() {
  try {
    const canvas = document.createElement("canvas");
    return !!(canvas.getContext("webgl2") || canvas.getContext("webgl"));
  } catch (e) {
    return false;
  }
}

// Modern vector basemap (OpenFreeMap styles rendered by MapLibre GL inside Leaflet), so
// every Leaflet overlay (routes, traffic, incidents, pins, map-click picking) keeps working
// on top. MapLibre is loaded on demand to keep the first page load light. If WebGL is
// missing or the style fails to load, it falls back to the plain OpenStreetMap raster tiles.
export default function BaseMap({ styleId }) {
  const map = useMap();
  const [failed, setFailed] = useState(() => !supportsWebGL());
  const layerRef = useRef(null);
  const style = BASEMAP_STYLES.find((s) => s.id === styleId) || BASEMAP_STYLES[0];

  useEffect(() => {
    if (failed) return undefined;
    let cancelled = false;
    Promise.all([import("maplibre-gl"), import("@maplibre/maplibre-gl-leaflet"), import("maplibre-gl/dist/maplibre-gl.css")])
      .then(([maplibre, plugin]) => {
        if (cancelled) return;
        // CRA's Babel step rewrites the worker code bundled inside maplibre-gl and breaks it,
        // so load the untouched worker copied into public/ by scripts/copy-maplibre-worker.js.
        const ml = maplibre.default || maplibre;
        if (ml.setWorkerUrl) ml.setWorkerUrl(`${process.env.PUBLIC_URL || ""}/maplibre-gl-csp-worker.js`);
        const make = plugin.maplibreGL || plugin.default || L.maplibreGL;
        const layer = make({ style: style.url, attribution: style.attribution, interactive: false });
        layer.addTo(map);
        layerRef.current = layer;
        const glMap = layer.getMaplibreMap && layer.getMaplibreMap();
        if (glMap) {
          glMap.on("error", (ev) => {
            // A failed style fetch leaves a blank map: swap to raster tiles. Single missing
            // tiles or sprites are harmless and ignored.
            if (!glMap.isStyleLoaded() && !cancelled && ev && ev.error && /style/i.test(String(ev.error.message || ""))) {
              setFailed(true);
            }
          });
        }
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
      if (layerRef.current) {
        map.removeLayer(layerRef.current);
        layerRef.current = null;
      }
    };
  }, [map, style.url, style.attribution, failed]);

  useEffect(() => {
    const el = map.getContainer();
    el.dataset.basemap = failed ? "raster" : style.id;
  }, [map, style.id, failed]);

  if (failed) return <TileLayer url={TILE_URL} attribution={TILE_ATTRIBUTION} maxZoom={19} />;
  return null;
}

export function BasemapSwitcher({ value, onChange }) {
  const map = useMap();
  const ref = useRef(null);
  // Sit in Leaflet's top-right control corner, stacked under the zoom buttons, so it never
  // collides with the traffic legend or the attribution line at the bottom.
  const corner = map._controlCorners && map._controlCorners.topright;
  useEffect(() => {
    // Keep clicks on the switcher from reaching the map (they would drop a pin in pick mode).
    if (ref.current) {
      L.DomEvent.disableClickPropagation(ref.current);
      L.DomEvent.disableScrollPropagation(ref.current);
    }
  }, []);
  const control = (
    <div ref={ref} className="basemap-switcher leaflet-control" role="radiogroup" aria-label="Map style">
      {BASEMAP_STYLES.map((s) => (
        <button
          key={s.id}
          type="button"
          role="radio"
          aria-checked={value === s.id}
          className={value === s.id ? "on" : ""}
          onClick={() => onChange(s.id)}
          title={`${s.label} map`}
        >
          <span className={`swatch swatch-${s.id}`} aria-hidden="true" />
          {s.label}
        </button>
      ))}
    </div>
  );
  return corner ? createPortal(control, corner) : control;
}
