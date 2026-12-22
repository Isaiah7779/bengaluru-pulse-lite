import { useState } from "react";
import { api } from "../api/client";

// V3 assistant. Traffic, comparison, forecast and weather questions are answered from
// TomTom readings, the forecast registry and Open-Meteo (each fact with its time);
// "how does it work" questions quote the documentation with citations. It never
// computes routes or travel times.
const EXAMPLES = [
  "How's traffic in Whitefield?",
  "What is a shortcut in Pulse?",
  "How are community shortcuts verified?",
  "When is a traffic reading considered stale?",
  "Does weather change the ETA?",
];

// Labels for the kind of answer (intent) and for each quoted fact.
const INTENT_LABELS = {
  live_traffic: "Live traffic",
  historical_traffic: "Historical traffic",
  traffic_trend: "Traffic trend",
  location_comparison: "Traffic comparison",
  traffic_prediction: "Traffic prediction",
  weather_impact: "Weather and traffic",
  knowledge_query: "Documentation",
};
const KIND_LABELS = {
  live_observation: "Current observation",
  historical_observation: "Historical observation",
  ml_prediction: "ML prediction",
  weather_observation: "Weather observation",
};

function formatTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString("en-IN", { dateStyle: "medium", timeStyle: "short" });
}

function DataSources({ items }) {
  if (!items || items.length === 0) return null;
  return (
    <>
      <h3 className="small">Data used</h3>
      <ul className="ask-sources">
        {items.map((d, i) => (
          <li key={i} className="ask-source">
            <strong>{KIND_LABELS[d.kind] || d.kind}</strong> · {d.provider} · {d.label}
            {d.observed_at ? <span className="muted small"> · {formatTime(d.observed_at)}</span> : null}
          </li>
        ))}
      </ul>
    </>
  );
}

function Source({ citation }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState(null);
  const [error, setError] = useState(null);

  async function toggle() {
    setOpen(!open);
    if (!open && text === null) {
      try {
        const src = await api(`/v1/assistant/sources/${citation.chunk_id}`);
        setText(src.text);
      } catch (err) {
        setError(err.message);
      }
    }
  }

  return (
    <li className="ask-source">
      <button type="button" className="link-btn" onClick={toggle} aria-expanded={open}>
        [{citation.n}] {citation.title} › {citation.heading}
      </button>
      <span className="muted small">
        {" "}
        {citation.source_ref}
        {citation.measured_on ? ` · documented ${citation.measured_on}` : ""}
      </span>
      {open && (error ? <div className="error-box">{error}</div> : <pre className="ask-passage">{text ?? "Loading…"}</pre>)}
    </li>
  );
}

export default function AskPage() {
  const [question, setQuestion] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);

  async function submit(e, text) {
    if (e) e.preventDefault();
    const q = (text ?? question).trim();
    if (!q) return;
    setQuestion(q);
    setBusy(true);
    setError(null);
    try {
      setResult(await api("/v1/assistant/ask", { method: "POST", body: { question: q } }));
    } catch (err) {
      setResult(null);
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="page">
      <header className="page-head">
        <p className="eyebrow">Assistant · live traffic and documentation answers</p>
        <h2 className="page-title">Ask Pulse</h2>
        <p className="page-lede">
          Ask about current traffic at Pulse's monitored points, compare areas, or ask how Bengaluru Pulse works: routes,
          shortcuts, traffic data, forecasts, accounts. Traffic answers quote TomTom readings with the time they were
          observed; how-it-works answers quote the documentation with sources. For routes use Navigate.
        </p>
      </header>

      <section className="panel">
        <form className="stack-form" onSubmit={submit}>
          <label>
            Your question
            <textarea
              rows={2}
              maxLength={500}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="e.g. How are community shortcuts verified?"
            />
          </label>
          <button className="primary" disabled={busy || !question.trim()}>
            {busy ? <span className="spinner" aria-hidden="true" /> : null}
            {busy ? "Searching…" : "Ask"}
          </button>
        </form>
        <div className="ask-examples">
          {EXAMPLES.map((ex) => (
            <button key={ex} type="button" className="ghost-btn" disabled={busy} onClick={() => submit(null, ex)}>
              {ex}
            </button>
          ))}
        </div>
      </section>

      {error && (
        <div className="error-box" role="alert">
          {error}
        </div>
      )}

      {result && (
        <section className="panel" aria-live="polite">
          {result.intent && INTENT_LABELS[result.intent] ? (
            <p className="eyebrow" data-intent={result.intent}>
              {INTENT_LABELS[result.intent]}
              {result.as_of ? ` · data as of ${formatTime(result.as_of)}` : ""}
            </p>
          ) : null}
          {result.refused ? (
            <div className="ask-refusal" data-code={result.refusal_code}>
              {result.answer.split("\n").map((line, i) => (
                <p key={i}>{line}</p>
              ))}
            </div>
          ) : (
            <div className="ask-answer">
              {result.answer.split("\n").map((line, i) => (
                <p key={i}>{line}</p>
              ))}
            </div>
          )}
          {result.citations && result.citations.length > 0 && (
            <>
              <h3 className="small">Sources</h3>
              <ol className="ask-sources">
                {result.citations.map((c) => (
                  <Source key={c.chunk_id} citation={c} />
                ))}
              </ol>
            </>
          )}
          <DataSources items={result.data_sources} />
          <p className="muted small">{result.disclaimer}</p>
        </section>
      )}
    </div>
  );
}
