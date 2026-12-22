import { useCallback, useEffect, useState } from "react";
import { apiWhileWaking } from "../api/client";
import GraphMap, { SOURCE_STYLE } from "../components/GraphMap";

const AREA = "whitefield";
// Fallback until /v1/graph-routing/whitefield answers (same box as the server's graph).
const DEFAULT_BBOX = { south: 12.94, west: 77.705, north: 13.01, east: 77.785 };

const TRIPS = [
  { label: "ITPL to Varthur Kodi", a: [12.986, 77.731], b: [12.956, 77.7466] },
  { label: "Hope Farm to Kundalahalli", a: [12.9846, 77.7536], b: [12.96, 77.717] },
  { label: "Hoodi to Brookefield", a: [12.9925, 77.716], b: [12.967, 77.719] },
  { label: "Kadugodi to Siddapura", a: [12.998, 77.76], b: [12.959, 77.758] },
  { label: "Across Whitefield", a: [13.005, 77.715], b: [12.945, 77.78] },
];

const ROAD_LABEL = {
  motorway: "Expressway",
  trunk: "Highway",
  primary: "Main road",
  secondary: "Secondary road",
  tertiary: "Link road",
  minor: "Residential street",
  service: "Service lane",
};

const km = (m) => (m / 1000).toFixed(m < 10000 ? 2 : 1);
const mins = (s) => (s < 600 ? (s / 60).toFixed(1) : Math.round(s / 60).toString());
const pct = (x) => `${Math.round((x || 0) * 100)}%`;
const pt = ([lat, lon]) => ({ lat, lon });

function TrafficLine({ traffic }) {
  if (!traffic) return null;
  if (traffic.live) {
    const at = traffic.fetched_at ? new Date(traffic.fetched_at).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit" }) : "";
    return (
      <p className="note" role="status">
        Live: TomTom has a current speed for {traffic.live_edges_in_area.toLocaleString("en-IN")} of {traffic.edges_in_area.toLocaleString("en-IN")}{" "}
        road pieces in Whitefield{at && `, read at ${at}`}. Roads without a reading use an estimate, and the route below says which is which.
      </p>
    );
  }
  return (
    <p className="warning" role="status">
      No live traffic right now ({(traffic.note || "no data").replace(/\.$/, "")}). Times use a typical speed for each kind of road, so they leave
      traffic out.
    </p>
  );
}

export default function StreetsPage() {
  const [info, setInfo] = useState(null);
  const [start, setStart] = useState(null);
  const [dest, setDest] = useState(null);
  const [result, setResult] = useState(null);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState(null);

  useEffect(() => {
    apiWhileWaking(`/v1/graph-routing/${AREA}`)
      .then(setInfo)
      .catch(() => setInfo(null));
  }, []);

  const solve = useCallback(async (a, b) => {
    setError(null);
    setBusy("Finding the quickest route… the first search of a session also reads live speeds and can take up to 30 seconds.");
    try {
      const r = await apiWhileWaking(
        `/v1/graph-routing/${AREA}/route`,
        { method: "POST", body: { origin: a, destination: b, live_traffic: true, explored_points: 700 } },
        { onWaiting: () => setBusy("Waking the server (free hosting sleeps when idle)…") },
      );
      setResult(r);
    } catch (e) {
      setResult(null);
      setError(e.message);
    } finally {
      setBusy("");
    }
  }, []);

  const pick = (p) => {
    if (busy) return;
    if (!start || (start && dest)) {
      setStart(p);
      setDest(null);
      setResult(null);
      return;
    }
    setDest(p);
    solve(start, p);
  };

  const chooseTrip = (i) => {
    const t = TRIPS[i];
    if (!t) return;
    setStart(pt(t.a));
    setDest(pt(t.b));
    solve(pt(t.a), pt(t.b));
  };

  const bbox = (info && info.bbox) || DEFAULT_BBOX;
  const route = result && result.route;
  const shortest = result && result.compare.shortest_distance;
  const noTraffic = result && result.compare.chosen_without_traffic;
  const share = route ? route.length_share_by_source : {};
  const hint =
    busy || (!start ? "Click the map to set the start (A)." : !dest ? "Now click the destination (B)." : "Click again to start a new trip.");

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <p className="eyebrow">Whitefield prototype · graph routing</p>
          <h2 className="page-title">
            Every street, <em>counted.</em>
          </h2>
        </div>
        <p className="page-lede">
          Every drivable road in Whitefield, residential lanes included, is a graph: junctions are nodes, roads are edges and each edge weighs its
          travel time. Our own Dijkstra search spreads out from the start, junction by junction, and finds the quickest path. Live TomTom speeds set
          the time wherever TomTom has them.
        </p>
      </header>

      <div className="streets-grid">
        <div className="map-frame streets-map">
          <GraphMap bbox={bbox} start={start} destination={dest} result={result} onPick={pick} />
          <div className="map-legend">
            {["live", "estimate", "typical"].map((k) => (
              <span key={k}>
                <i className="lg-line" style={{ borderTopColor: SOURCE_STYLE[k].color, borderTopStyle: SOURCE_STYLE[k].dash ? "dotted" : "solid" }} />
                {SOURCE_STYLE[k].label}
              </span>
            ))}
            <span>
              <i className="lg-line" style={{ borderTopColor: "var(--ink)", borderTopStyle: "dashed", borderTopWidth: 3 }} />
              Shortest distance
            </span>
          </div>
        </div>

        <aside className="streets-side">
          <div className="panel">
            <label className="field-label" htmlFor="streets-trip">
              Try a trip
            </label>
            <select id="streets-trip" defaultValue="" onChange={(e) => chooseTrip(e.target.value)} disabled={!!busy}>
              <option value="">Choose a trip, or click the map</option>
              {TRIPS.map((t, i) => (
                <option key={t.label} value={i}>
                  {t.label}
                </option>
              ))}
            </select>
            <p className={busy ? "note" : "muted small"} role="status" style={{ marginTop: 10 }}>
              {hint}
            </p>
            {error && (
              <div className="error-box" role="alert">
                {error}
              </div>
            )}
          </div>

          {route && (
            <div className="stat-row streets-stats">
              <div className="stat stat--dark">
                <p className="eyebrow">Travel time</p>
                <b>
                  {mins(route.duration_s)}
                  <small> min</small>
                </b>
              </div>
              <div className="stat">
                <p className="eyebrow">Distance</p>
                <b>
                  {km(route.distance_m)}
                  <small> km</small>
                </b>
              </div>
              <div className="stat">
                <p className="eyebrow">Junctions searched</p>
                <b>{route.junctions_settled.toLocaleString("en-IN")}</b>
                <span>in {route.search_ms} ms on the server</span>
              </div>
              <div className="stat">
                <p className="eyebrow">Route on live speeds</p>
                <b>{pct(share.live)}</b>
                <span>
                  {pct(share.estimate)} estimate · {pct(share.typical)} typical
                </span>
              </div>
            </div>
          )}
        </aside>
      </div>

      {result && <TrafficLine traffic={result.traffic} />}

      {route && (
        <div className="two-col">
          <section className="panel">
            <div className="panel-head">
              <h3>Directions</h3>
              <span className="muted small">{route.steps.length} stretches</span>
            </div>
            <ol className="streets-steps">
              {route.steps.map((s, i) => (
                <li key={i}>
                  <span className="streets-dot" style={{ background: (SOURCE_STYLE[s.source] || SOURCE_STYLE.typical).color }} aria-hidden="true" />
                  <div>
                    <b>{s.road}</b> <span className="muted small">{ROAD_LABEL[s.road_class] || s.road_class}</span>
                    <div className="small">
                      {km(s.distance_m)} km · {mins(s.duration_s)} min · {s.speed_kmph} km/h
                    </div>
                    <div className="muted small">{s.source === "live" ? "Live TomTom speed on this road" : s.basis}</div>
                  </div>
                </li>
              ))}
            </ol>
          </section>

          <section className="panel">
            <div className="panel-head">
              <h3>Why this route</h3>
            </div>
            <table className="table">
              <thead>
                <tr>
                  <th>Route</th>
                  <th>Time now</th>
                  <th>Distance</th>
                </tr>
              </thead>
              <tbody>
                <tr className="sel">
                  <td>Quickest (Dijkstra by time)</td>
                  <td>{mins(route.duration_s)} min</td>
                  <td>{km(route.distance_m)} km</td>
                </tr>
                <tr>
                  <td>Shortest (Dijkstra by distance)</td>
                  <td>{mins(shortest.duration_s)} min</td>
                  <td>{km(shortest.distance_m)} km</td>
                </tr>
                {result.traffic.live && (
                  <tr>
                    <td>Picked ignoring traffic</td>
                    <td>{mins(noTraffic.duration_s)} min</td>
                    <td>{km(noTraffic.distance_m)} km</td>
                  </tr>
                )}
              </tbody>
            </table>
            <p className="muted small">
              {shortest.same_as_route
                ? "Here the shortest path is also the quickest."
                : `The quickest route is ${mins(shortest.duration_s - route.duration_s)} min faster than the shortest one, because it uses faster roads.`}{" "}
              {result.traffic.live &&
                (noTraffic.same_as_route
                  ? "Live traffic did not change the choice on this trip."
                  : `Live traffic changed the choice: the route picked without traffic would take ${mins(noTraffic.duration_s)} min now.`)}
            </p>
            <div className="panel-head" style={{ marginTop: 14 }}>
              <h3>Roads used</h3>
            </div>
            {Object.entries(route.length_m_by_road_class)
              .filter(([, m]) => m >= 10)
              .map(([cls, m]) => (
                <div className="streets-bar" key={cls}>
                  <span>{ROAD_LABEL[cls] || cls}</span>
                  <i style={{ width: `${(m / route.distance_m) * 100}%` }} />
                  <b>{km(m)} km</b>
                </div>
              ))}
          </section>
        </div>
      )}

      <section className="panel" style={{ marginTop: 16 }}>
        <div className="panel-head">
          <h3>How it works</h3>
        </div>
        <p className="small">
          The graph has {info ? info.stats.nodes.toLocaleString("en-IN") : "about 8,000"} junctions and{" "}
          {info ? info.stats.directed_edges.toLocaleString("en-IN") : "about 18,000"} one-direction road pieces, built from OpenStreetMap. Each
          piece's time is its length divided by a speed: TomTom's live speed for that road and direction when it has one; otherwise an estimate (a
          typical speed for that kind of road, scaled by how congested similar roads are right now); or, with no live data at all, the typical speed
          alone. Typical speeds are our assumptions: main road 35, link road 25, residential 20, service lane 12 km/h. Turn delays and signals are not
          counted. This page covers Whitefield only; the Navigate page plans routes across Bengaluru.
        </p>
        <p className="muted small">{info ? info.attribution : "© OpenStreetMap contributors"} · Traffic: TomTom</p>
      </section>
    </div>
  );
}
