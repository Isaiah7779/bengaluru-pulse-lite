import { useState } from "react";
import { api } from "../api/client";

// V3 assistant (retrieval-augmented generation). Safety and scope checks run first; the
// backend then retrieves documentation passages or live facts (TomTom readings, the
// forecast registry, Open-Meteo) and, when Claude is configured on the server, Claude
// writes the answer from that evidence only. Every number is checked against the sources;
// if Claude is unavailable or a check fails, the rules-based answer is shown instead.
// It never computes routes or travel times.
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

// Why a rules-based answer was shown instead of Claude's (fallback_reason), in plain words.
const FALLBACK_LABELS = {
  ai_not_configured: "AI answers are not switched on for this server",
  daily_user_limit: "your AI answers for today are used up",
  daily_global_limit: "today's AI answer budget is used up",
  timeout: "the AI model took too long",
  api_error: "the AI model could not be reached",
  ungrounded_number: "the AI draft had a number the sources don't contain",
  unknown_source: "the AI draft cited a source that wasn't retrieved",
  no_evidence: "there was nothing retrieved to write from",
};

function AnswerMode({ result }) {
  if (result.refused) return null;
  const n = (result.citations?.length || 0) + (result.data_sources?.length || 0);
  if (result.answer_mode === "ai") {
    return (
      <p className="ask-mode ask-mode-ai" data-mode="ai">
        <span className="ask-badge">AI answer</span> Written by Claude{result.model ? ` (${result.model})` : ""} from{" "}
        {n} retrieved source{n === 1 ? "" : "s"} · numbers checked against the sources
      </p>
    );
  }
  const why = FALLBACK_LABELS[result.fallback_reason] || (result.fallback_reason ? "the AI answer was not used" : null);
  return (
    <p className="ask-mode" data-mode="rules">
      <span className="ask-badge ask-badge-rules">Rules-based answer</span> Quoted directly from the sources
      {why ? ` · ${why}` : ""}
    </p>
  );
}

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
        <p className="eyebrow">Assistant · retrieval-augmented answers with sources</p>
        <h2 className="page-title">Ask Pulse</h2>
        <p className="page-lede">
          Ask about current traffic at Pulse's monitored points, compare areas, or ask how Bengaluru Pulse works: routes,
          shortcuts, traffic data, forecasts, accounts. Pulse first retrieves live TomTom and weather readings or project
          documentation, then writes an answer from that evidence only, with sources and observation times. For routes
          use Navigate.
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
            {busy ? "Thinking…" : "Ask"}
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
          <AnswerMode result={result} />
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
