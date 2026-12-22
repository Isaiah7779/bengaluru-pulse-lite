import { fireEvent, render, screen } from "@testing-library/react";
import AskPage from "./pages/AskPage";

function respond(handler) {
  global.fetch = jest.fn(async (url, opts = {}) => {
    const [status, body] = handler(new URL(url).pathname, opts);
    return { ok: status < 400, status, json: async () => body };
  });
}

const ANSWER = {
  answer: "From the Bengaluru Pulse documentation:\n- SHORTCUT — shorter distance and shorter travel time. [1]",
  refused: false,
  citations: [{ n: 1, chunk_id: 7, title: "Routing", source_ref: "docs/ROUTING.md", heading: "Shortcut / longcut classification", measured_on: "2026-10-22" }],
  composer: "extractive",
  disclaimer: "Answers quote project documentation only.",
  latency_ms: 4,
};

test("shows a cited answer and opens its source passage", async () => {
  respond((path, opts) => {
    if (path === "/v1/assistant/ask") {
      expect(JSON.parse(opts.body)).toEqual({ question: "What is a shortcut?" });
      return [200, ANSWER];
    }
    if (path === "/v1/assistant/sources/7") return [200, { text: "SHORTCUT — shorter distance and shorter travel time." }];
    return [404, {}];
  });
  render(<AskPage />);
  fireEvent.change(screen.getByLabelText("Your question"), { target: { value: "What is a shortcut?" } });
  fireEvent.click(screen.getByRole("button", { name: "Ask" }));
  expect(await screen.findByText(/shorter distance and shorter travel time\. \[1\]/)).toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /\[1\] Routing/ }));
  expect(await screen.findByText("SHORTCUT — shorter distance and shorter travel time.")).toBeInTheDocument();
});

test("shows refusals as plain text and server errors", async () => {
  respond(() => [200, { ...ANSWER, refused: true, refusal_code: "out_of_scope", citations: [],
    answer: "I can only help with Bengaluru Pulse. <b>not html</b>" }]);
  render(<AskPage />);
  fireEvent.click(screen.getByRole("button", { name: "Does weather change the ETA?" }));
  expect(await screen.findByText("I can only help with Bengaluru Pulse. <b>not html</b>")).toBeInTheDocument();

  respond(() => [429, { error: { code: "rate_limited", message: "Too many assistant questions" } }]);
  fireEvent.click(screen.getByRole("button", { name: "What is a shortcut in Pulse?" }));
  expect(await screen.findByRole("alert")).toHaveTextContent("Too many assistant questions");
});

test("labels live traffic answers and lists the data used", async () => {
  respond(() => [200, {
    answer: "Current traffic (live observations from TomTom):\n- ITPL Main Road, Whitefield: heavy traffic. 20 km/h against a free-flow speed of 41 km/h (49% of free-flow).",
    refused: false,
    intent: "live_traffic",
    citations: [],
    data_sources: [{ kind: "live_observation", provider: "TomTom Traffic Flow", label: "ITPL Main Road, Whitefield (for Whitefield)",
      observed_at: "2026-11-06T05:41:00+00:00", details: { current_speed_kmph: 20 } }],
    composer: "facts",
    as_of: "2026-11-06T05:41:00+00:00",
    disclaimer: "Traffic readings come from TomTom at fixed monitored points on major roads.",
    latency_ms: 9,
  }]);
  render(<AskPage />);
  fireEvent.click(screen.getByRole("button", { name: "How's traffic in Whitefield?" }));
  expect(await screen.findByText(/20 km\/h against a free-flow speed of 41 km\/h/)).toBeInTheDocument();
  expect(screen.getByText(/^Live traffic · data as of/)).toBeInTheDocument();
  expect(screen.getByText("Current observation")).toBeInTheDocument();
  expect(screen.queryByText("Sources")).not.toBeInTheDocument();
});

test("shows an unavailable live answer line by line", async () => {
  respond(() => [200, {
    answer: "Current traffic (live observations from TomTom):\n- Whitefield: live traffic data is currently unavailable (TomTom is not configured on this server).",
    refused: true, refusal_code: "no_live_data", intent: "live_traffic", citations: [], data_sources: [],
    composer: "facts", disclaimer: "", latency_ms: 3,
  }]);
  render(<AskPage />);
  fireEvent.click(screen.getByRole("button", { name: "How's traffic in Whitefield?" }));
  expect(await screen.findByText(/live traffic data is currently unavailable/)).toBeInTheDocument();
  expect(screen.queryByText("Data used")).not.toBeInTheDocument();
});

test("labels Claude answers and rules fallbacks", async () => {
  respond(() => [200, { ...ANSWER, answer: "A shortcut is shorter in distance and time. [1]", answer_mode: "ai",
    model: "claude-opus-5-6", composer: "claude+extractive" }]);
  render(<AskPage />);
  fireEvent.click(screen.getByRole("button", { name: "What is a shortcut in Pulse?" }));
  expect(await screen.findByText("AI answer")).toBeInTheDocument();
  expect(screen.getByText(/Written by Claude \(claude-opus-5-6\) from 1 retrieved source/)).toBeInTheDocument();

  respond(() => [200, { ...ANSWER, answer_mode: "rules", fallback_reason: "timeout" }]);
  fireEvent.click(screen.getByRole("button", { name: "What is a shortcut in Pulse?" }));
  expect(await screen.findByText("Rules-based answer")).toBeInTheDocument();
  expect(screen.getByText(/the AI model took too long/)).toBeInTheDocument();
});
