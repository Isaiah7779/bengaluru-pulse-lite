import { fireEvent, render, screen } from "@testing-library/react";
import StreetsPage from "./pages/StreetsPage";
import { setToken } from "./api/client";

// Leaflet needs a real layout engine; the map is covered by browser testing.
jest.mock("./components/GraphMap", () => {
  const SOURCE_STYLE = {
    live: { color: "#1", label: "Live" },
    estimate: { color: "#2", label: "Est" },
    typical: { color: "#3", label: "Typ", dash: "2 8" },
  };
  const GraphMap = ({ onPick }) => (
    <button type="button" data-testid="map" onClick={() => onPick({ lat: 12.98, lon: 77.73 })}>
      map
    </button>
  );
  return { __esModule: true, default: GraphMap, SOURCE_STYLE };
});

// TEST FIXTURES (response shapes), not real traffic data.
const INFO = {
  area: "Whitefield",
  bbox: { south: 12.94, west: 77.705, north: 13.01, east: 77.785 },
  stats: { nodes: 8175, directed_edges: 18036 },
  attribution: "(c) OpenStreetMap contributors",
};
const step = (source, road) => ({
  road,
  road_class: "primary",
  source,
  basis: source === "live" ? "TomTom live speed" : "estimate: typical 35 km/h x 0.50",
  distance_m: 1000,
  duration_s: 120,
  speed_kmph: 30,
  edge_ids: [1],
  coordinates: [
    [12.98, 77.73],
    [12.97, 77.74],
  ],
});
const ROUTE = (live) => ({
  traffic: {
    live,
    fetched_at: live ? "2026-12-22T13:00:00Z" : null,
    live_edges_in_area: live ? 900 : 0,
    edges_in_area: 18036,
    note: live ? null : "Live traffic is off: no TomTom key on this server.",
  },
  route: {
    distance_m: 2000,
    duration_s: 240,
    junctions_settled: 1234,
    search_ms: 4.2,
    length_share_by_source: live ? { live: 0.5, estimate: 0.5 } : { typical: 1 },
    length_m_by_road_class: { primary: 2000 },
    coordinates: [
      [12.98, 77.73],
      [12.96, 77.75],
    ],
    explored: [[12.97, 77.74, 0]],
    explored_one_directional: [[12.97, 77.74]],
    steps: live ? [step("live", "Whitefield Main Road"), step("estimate", "Varthur Road")] : [step("typical", "Whitefield Main Road")],
  },
  search_comparison: {
    bidirectional: { junctions_settled: 1234, search_ms: 4.2 },
    one_directional: { junctions_settled: 2000, search_ms: 6.1 },
    same_travel_time: true,
    settled_saving: 0.383,
  },
  compare: {
    shortest_distance: { distance_m: 1800, duration_s: 300, same_as_route: false, coordinates: [] },
    chosen_without_traffic: { distance_m: 1900, duration_s: 330, same_as_route: !live, coordinates: [] },
  },
});

function mockApi(live) {
  global.fetch = jest.fn(async (url, opts = {}) => {
    const path = new URL(url).pathname;
    if (path === "/v1/graph-routing/whitefield") return { ok: true, status: 200, json: async () => INFO };
    if (path === "/v1/graph-routing/whitefield/route" && opts.method === "POST") return { ok: true, status: 200, json: async () => ROUTE(live) };
    return { ok: false, status: 404, json: async () => ({ error: { code: "not_found", message: "no mock" } }) };
  });
}

beforeEach(() => setToken("t"));

test("a preset trip shows the route with every stretch labelled live or estimate", async () => {
  mockApi(true);
  render(<StreetsPage />);
  fireEvent.change(screen.getByLabelText("Try a trip"), { target: { value: "0" } });
  expect(await screen.findByText(/TomTom has a current speed for 900 of 18,036/)).toBeInTheDocument();
  expect(screen.getAllByText("1,234").length).toBeGreaterThan(0);
  expect(screen.getByText(/vs 2,000 searching from one end/)).toBeInTheDocument();
  expect(screen.getByText(/checking 38% fewer junctions/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Replay one-directional" }));
  expect(screen.getByRole("button", { name: "Replay one-directional" })).toHaveClass("on");
  expect(screen.getByText("Live TomTom speed on this road")).toBeInTheDocument();
  expect(screen.getByText(/estimate: typical 35 km\/h/)).toBeInTheDocument();
  expect(screen.getByText(/Live traffic changed the choice/)).toBeInTheDocument();
  const body = JSON.parse(global.fetch.mock.calls.find(([u]) => String(u).endsWith("/route"))[1].body);
  expect(body.origin).toEqual({ lat: 12.986, lon: 77.731 });
});

test("without live traffic the page says times leave traffic out", async () => {
  mockApi(false);
  render(<StreetsPage />);
  fireEvent.click(screen.getByTestId("map"));
  expect(screen.getByText(/Now click the destination/)).toBeInTheDocument();
  fireEvent.click(screen.getByTestId("map"));
  expect(await screen.findByText(/No live traffic right now/)).toBeInTheDocument();
  expect(screen.getByText(/so they leave traffic out/)).toBeInTheDocument();
  expect(screen.queryByText("Picked ignoring traffic")).not.toBeInTheDocument();
});
