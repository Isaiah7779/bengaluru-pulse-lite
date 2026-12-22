"""Ask pipeline: safety → intent → scope → facts lane or documentation retrieval.

No LLM (owner decision D2). Deterministic intent rules (assistant/intent.py) pick the
source a question needs:

* live traffic, comparisons, forecasts and current weather come from the facts lane
  (assistant/facts.py), which quotes TomTom, the forecast registry and Open-Meteo with
  their timestamps and says plainly when data is missing;
* "how does it work" questions use documentation retrieval: sentences copied verbatim
  from retrieved chunks plus fixed connective text with no numbers, so every number is
  present in a cited passage (`ground_check`).

Documentation is never used as a substitute for live data. Routes and ETAs are never
computed here.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from assistant import facts, intent, safety, scope
from core.errors import UpstreamUnavailable
from core.settings import Settings, get_settings
from assistant.retrieval import Hit, build_query, get_retriever
from assistant.text import content_tokens
from db.models import RagChunk, RagDocument

logger = logging.getLogger("pulse.assistant")

MAX_SENTENCES = 3
MAX_CITATIONS = 3
MIN_OVERLAP = 1  # content words a sentence must share with the question

NOT_FOUND = (
    "I could not find this in the Bengaluru Pulse documentation, so I won't guess. "
    "Try rephrasing, or use the Navigate and Traffic pages for live results."
)
LEAD = "From the Bengaluru Pulse documentation:"
DISCLAIMER = (
    "Answers quote project documentation only. Live routes, travel times and traffic come "
    "from the Navigate and Traffic pages, not from the assistant."
)
FACTS_DISCLAIMER = (
    "Traffic readings come from TomTom at fixed monitored points on major roads, with the time each was "
    "observed; they are samples, not area-wide coverage. The assistant never estimates a value it has "
    "not observed, and it does not compute routes or travel times."
)
PREDICTION_UNAVAILABLE = (
    "{lead} The V1 Random Forest model can't fill in for one: it estimates a same-day congestion index "
    "from that day's observed traffic volume and average speed, which are not known in advance, so its "
    "output is an estimate of the present, not a forecast. Ask \"How does the V1 model work?\" for its "
    "evaluation."
)
WEATHER_NOTE = (
    "Bengaluru Pulse has no evaluated model that measures how much rain slows traffic, so weather is shown "
    "as context and advisories and is not added to travel times."
)
CITY_CENTRE = (12.9716, 77.5946)

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9*`(])")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


@dataclass
class Citation:
    n: int
    chunk_id: int
    title: str
    source_ref: str
    heading: str
    measured_on: Optional[str]


@dataclass
class AskResult:
    answer: str
    refused: bool
    refusal_code: Optional[str] = None
    reason: Optional[str] = None
    scope: Optional[str] = None
    citations: List[Citation] = field(default_factory=list)
    retriever: Optional[str] = None
    composer: str = "extractive"
    disclaimer: str = DISCLAIMER
    latency_ms: float = 0.0
    intent: Optional[str] = None
    data_sources: List[dict] = field(default_factory=list)
    as_of: Optional[str] = None  # newest observation time quoted by a facts answer
    answer_mode: str = "rules"  # "ai" when Claude wrote the answer (assistant/llm.py)
    model: Optional[str] = None
    fallback_reason: Optional[str] = None  # why a rules answer was shown instead of Claude's
    # Evidence for the Claude composer; never returned by the API.
    evidence: List[dict] = field(default_factory=list)  # retrieved documentation passages
    fact_lines: List[str] = field(default_factory=list)  # verified facts-lane lines
    fact_allow: List[str] = field(default_factory=list)  # fixed context whose numbers may appear
    llm_usage: dict = field(default_factory=dict)  # tokens and latency of the Claude call, if any


def _clean(text: str) -> str:
    text = safety.sanitize_passage(text)
    text = re.sub(r"\*\*|`|^#+\s*", "", text, flags=re.MULTILINE)
    text = re.sub(r"(^|\s)[*-]\s+", r"\1", text)  # list markers
    return re.sub(r"\s+", " ", text).strip()


# The product name appears in almost every chunk; it says nothing about relevance.
_NAME = re.compile(r"\b(bengaluru pulse|pulse|bengaluru|bangalore)\b", re.IGNORECASE)


def _sentences(body: str) -> List[str]:
    out = []
    for block in re.split(r"\n\s*\n", body):
        stripped = block.lstrip()
        if stripped.startswith("```") or "-->" in block or stripped.startswith("flowchart"):
            continue  # code and diagrams are not quotable prose
        if stripped.startswith("|"):  # a table row set is one unit
            rows = [r for r in block.splitlines() if r.strip() and not set(r.replace("|", "").strip()) <= set("-: ")]
            out += [_clean(" ".join(c.strip() for c in r.strip("|").split("|"))) for r in rows[1:]]
            continue
        out += [_clean(s) for s in _SENTENCE.split(block.replace("\n", " "))]
    return [s for s in out if 4 <= len(s.split()) <= 80]


def _pick(question_terms: Sequence[str], hits: Sequence[Hit], bodies: dict,
          require: Sequence[str] = ()) -> List[tuple]:
    """Best sentences by overlap with the question; (score, rank, hit, sentence).

    `require`: when given, a sentence must contain at least one of these words (lower case)."""

    terms = set(question_terms)
    scored = []
    for rank, hit in enumerate(hits):
        for s in _sentences(bodies[hit.chunk_id]):
            if require and not any(w in s.lower() for w in require):
                continue
            overlap = len(terms & set(content_tokens(s)))
            if overlap >= MIN_OVERLAP:
                scored.append((overlap, -rank, hit, s))
    scored.sort(key=lambda x: (-x[0], -x[1]))
    chosen, seen = [], set()
    for item in scored:
        if item[3] in seen:
            continue
        seen.add(item[3])
        chosen.append(item)
        if len(chosen) == MAX_SENTENCES:
            break
    return chosen


def ground_check(answer: str, cited_bodies: Sequence[str]) -> bool:
    """Every number in the answer must appear in a cited passage (RAG_SAFETY.md §2 rule 1)."""

    evidence = " ".join(_clean(b) for b in cited_bodies)
    return all(num in evidence for num in _NUMBER.findall(answer))


def documentation(session: Session, q: str, k: int = 5, require: Sequence[str] = ()) -> AskResult:
    """The documentation pipeline (retrieval → extractive grounded answer → citations)."""

    def done(result: AskResult) -> AskResult:
        return result

    retriever = get_retriever(session)
    query = _NAME.sub(" ", q).strip() or q
    try:
        hits = retriever.search(query, k=k)
    except SQLAlchemyError as exc:  # RAG_SAFETY.md §8: 503, no partial answer
        session.rollback()
        raise UpstreamUnavailable("The assistant's document store is unavailable; try again shortly",
                                  code="assistant_unavailable") from exc
    if not hits:
        return done(AskResult(NOT_FOUND, False, scope=scope.IN_SCOPE, retriever=retriever.name,
                              reason="no_retrieval_hits"))

    bodies = {c.id: c.body for c in session.query(RagChunk).filter(RagChunk.id.in_([h.chunk_id for h in hits]))}
    titles = dict(session.query(RagDocument.source_ref, RagDocument.title)
                  .filter(RagDocument.source_ref.in_({h.source_ref for h in hits})).all())
    passages = _passages(hits, bodies, titles, require)

    def done(result: AskResult) -> AskResult:
        result.evidence = passages
        return result

    chosen = _pick(build_query(query).terms, hits, bodies, require)
    if not chosen:
        return done(AskResult(NOT_FOUND, False, scope=scope.IN_SCOPE, retriever=retriever.name,
                              reason="insufficient_evidence"))

    numbers: dict = {}
    citations: List[Citation] = []
    lines = [LEAD]
    for _, _, hit, sentence in chosen:
        if hit.chunk_id not in numbers:
            if len(citations) == MAX_CITATIONS:
                continue
            numbers[hit.chunk_id] = len(citations) + 1
            heading = hit.heading_path.split(" › ", 1)[-1]
            citations.append(Citation(numbers[hit.chunk_id], hit.chunk_id, titles.get(hit.source_ref, hit.source_ref),
                                      hit.source_ref, heading,
                                      hit.measured_on.isoformat() if hit.measured_on else None))
        n = numbers[hit.chunk_id]
        cited = citations[n - 1]
        dated = f" (as documented on {cited.measured_on})" if cited.measured_on else ""
        lines.append(f"- {sentence} [{n}]{dated}")
    answer = "\n".join(lines)

    # The date suffix adds digits that are in chunk metadata, not body text; check the body sentences.
    body_only = "\n".join(s for _, _, _, s in chosen)
    if not ground_check(body_only, [bodies[c.chunk_id] for c in citations]):
        return done(AskResult(NOT_FOUND, False, scope=scope.IN_SCOPE, retriever=retriever.name, reason="guard_failed"))
    return done(AskResult(answer, False, scope=scope.IN_SCOPE, citations=citations, retriever=retriever.name))


def _passages(hits: Sequence[Hit], bodies: dict, titles: dict, require: Sequence[str] = ()) -> List[dict]:
    """The top retrieved chunks, as evidence for the Claude composer (assistant/llm.py)."""

    from assistant.llm import MAX_PASSAGES, PASSAGE_CHARS

    out = []
    for hit in hits:
        body = safety.sanitize_passage(bodies.get(hit.chunk_id, ""))
        if not body.strip() or (require and not any(w in body.lower() for w in require)):
            continue
        heading = hit.heading_path.split(" › ", 1)[-1]
        out.append({"text": body[:PASSAGE_CHARS], "title": f"{titles.get(hit.source_ref, hit.source_ref)} › {heading}",
                    "citation": Citation(0, hit.chunk_id, titles.get(hit.source_ref, hit.source_ref), hit.source_ref,
                                         heading, hit.measured_on.isoformat() if hit.measured_on else None)})
        if len(out) == MAX_PASSAGES:
            break
    return out


UNVERIFIED = (
    "I couldn't verify every number in this answer against the data it quotes, so I'm not showing it. "
    "Please try again, or check the Traffic page."
)


def _as_of(sources) -> Optional[str]:
    """Newest observation time among the quoted facts (ISO 8601), for the response's `as_of`."""

    times = []
    for d in sources:
        if d.get("kind") != "ml_prediction" and d.get("observed_at"):
            try:
                times.append(datetime.fromisoformat(d["observed_at"]))
            except ValueError:
                pass
    return max(times).isoformat() if times else None


def _facts_result(answer_: "facts.FactsAnswer", kind: str, rule: str) -> AskResult:
    if not facts.verify_numbers(answer_.lines, answer_.sources, answer_.allow):
        logger.warning("facts answer withheld: unverified number (intent %s)", kind)
        return AskResult(UNVERIFIED, True, answer_.refusal_code, f"intent_{kind}:{rule}:guard_failed",
                         scope=scope.IN_SCOPE, composer="facts", disclaimer=FACTS_DISCLAIMER, intent=kind)
    text = "\n".join(answer_.lines)
    if answer_.no_data:
        return AskResult(text, True, answer_.refusal_code, f"intent_{kind}:{rule}:no_data",
                         scope=scope.IN_SCOPE, composer="facts", disclaimer=FACTS_DISCLAIMER, intent=kind,
                         data_sources=answer_.sources, as_of=_as_of(answer_.sources))
    return AskResult(text, False, reason=f"intent_{kind}:{rule}", scope=scope.IN_SCOPE,
                     composer="facts", disclaimer=FACTS_DISCLAIMER, intent=kind, data_sources=answer_.sources,
                     as_of=_as_of(answer_.sources), fact_lines=list(answer_.lines), fact_allow=list(answer_.allow))


def _prediction(tf: "facts.TrafficFacts", it: "intent.Intent", q: str, flagged_message: str) -> AskResult:
    include_current = bool(intent._TRAFFIC.search(intent._norm(q)))
    served, context = facts.prediction(tf, it.places, include_current)
    if served is not None:
        return _facts_result(served, it.kind, it.rule)
    unmonitored = [p.name for p in it.places if not p.monitored]
    lines = [PREDICTION_UNAVAILABLE.format(lead=flagged_message)]
    if unmonitored:
        lines.append(f"Bengaluru Pulse also has no monitored traffic point in {', '.join(unmonitored)}.")
    if context.lines and facts.verify_numbers(context.lines, context.sources, context.allow):
        lines += context.lines
        sources = context.sources
    else:
        sources = []
    return AskResult("\n".join(lines), True, "prediction_unavailable", f"intent_{it.kind}:{it.rule}:no_active_model",
                     scope=scope.IN_SCOPE, composer="facts", disclaimer=FACTS_DISCLAIMER, intent=it.kind,
                     data_sources=sources, as_of=_as_of(sources))


def _weather(session: Session, q: str, k: int, settings: Settings, weather_service=None) -> AskResult:
    from weather.service import WeatherService

    lines, sources = [], []
    try:
        service = weather_service or WeatherService(settings)
        w = facts._run(service.current(*CITY_CENTRE))
    except Exception:  # noqa: BLE001 - reported as unavailable, never filled
        w = None
    if w:
        when = facts.ist(datetime.fromisoformat(w["time"]))
        parts = [w.get("description") or "conditions reported"]
        if w.get("temperature_c") is not None:
            parts.append(f"{w['temperature_c']:g} °C")
        if w.get("precipitation_mm") is not None:
            parts.append(f"precipitation {w['precipitation_mm']:g} mm")
        where = f" near {w['area']}" if w.get("area") else " in central Bengaluru"
        lines.append(f"Current weather{where} (Open-Meteo, {w['source']}, observed {when}): {', '.join(parts)}.")
        sources.append({"kind": "weather_observation", "provider": "Open-Meteo", "label": w.get("area") or "central Bengaluru",
                        "observed_at": w["time"], "retrieval": w["source"], "attribution": w.get("attribution"),
                        "temperature_c": w.get("temperature_c"), "precipitation_mm": w.get("precipitation_mm")})
    else:
        lines.append("Current weather data is unavailable right now.")
    if not facts.verify_numbers(lines, sources):
        lines, sources = ["Current weather data is unavailable right now."], []
    lines.append(WEATHER_NOTE)
    observed = facts.rain_comparison(facts.TrafficFacts(session, settings))
    if observed and facts.verify_numbers(observed.lines, observed.sources):
        lines += observed.lines
        sources += observed.sources
    fact_lines = list(lines)
    docs = documentation(session, f"{q} weather", k, require=("weather", "rain", "meteo"))
    if docs.citations:
        lines += docs.answer.splitlines()
    return AskResult("\n".join(lines), False, reason="intent_weather_impact", scope=scope.IN_SCOPE,
                     evidence=docs.evidence, fact_lines=fact_lines,
                     citations=docs.citations, retriever=docs.retriever,
                     composer="facts+extractive" if docs.citations else "facts",
                     disclaimer=FACTS_DISCLAIMER + " Documentation passages are cited.", intent=intent.WEATHER_IMPACT,
                     data_sources=sources, as_of=_as_of(sources))


AI_DISCLAIMER = (
    "Written by Claude from the sources listed below only. Every number in it was checked against "
    "those sources before it was shown; if a check fails you get the rules-based answer instead."
)
AI_NOT_COVERED = "Written by Claude: the retrieved sources do not fully cover this question."


def ask(session: Session, question: str, k: int = 5, settings: Optional[Settings] = None,
        traffic: Optional["facts.TrafficFacts"] = None, weather_service=None,
        composer: Optional["llm.ClaudeComposer"] = None, subject: Optional[str] = None) -> AskResult:
    """Rules pipeline, then (when `composer` is given) Claude rewrites the evidence.

    `subject`: the keyed user hash for the daily Claude limits (llm.subject_for)."""

    started = time.perf_counter()
    settings = settings or get_settings()
    result = _rules(session, question, k, settings, traffic, weather_service)
    result = with_claude(session, question, result, composer, subject, settings)
    result.latency_ms = round((time.perf_counter() - started) * 1000, 2)
    return result


def claude_sources(result: AskResult) -> List["llm.Source"]:
    from assistant import llm

    sources = [llm.Source(f"F{i}", "fact", line) for i, line in
               enumerate([ln for ln in result.fact_lines if ln.strip()][:llm.MAX_FACT_LINES], 1)]
    sources += [llm.Source(f"D{i}", "doc", p["text"], p["title"], p["citation"])
                for i, p in enumerate(result.evidence, 1)]
    return sources


def with_claude(session: Session, question: str, result: AskResult, composer, subject: Optional[str],
                settings: Settings) -> AskResult:
    from assistant import llm

    if result.refused:  # safety, scope, no data or failed checks: the fixed text stands
        return result
    if composer is None:
        result.fallback_reason = "ai_not_configured" if not settings.assistant_llm_configured else None
        return result
    sources = claude_sources(result)
    if not sources:
        result.fallback_reason = "no_evidence"
        return result
    limit = llm.reserve(session, subject, settings)
    if limit:
        result.fallback_reason = limit
        return result
    outcome = composer.compose(safety.clean_question(question), sources, list(result.data_sources) + result.fact_allow)
    llm.record_tokens(session, subject, outcome.detail.get("input_tokens", 0), outcome.detail.get("output_tokens", 0))
    result.llm_usage = dict(outcome.detail)
    if outcome.composed is None:
        result.fallback_reason = outcome.fallback_reason
        return result
    c = outcome.composed
    text, citations = llm.renumber(c.answer, c.cited)
    result.answer = text
    result.citations = citations
    result.composer = "claude+" + result.composer
    result.answer_mode = "ai"
    result.model = c.model
    result.fallback_reason = None
    result.disclaimer = AI_DISCLAIMER if c.covered else AI_NOT_COVERED + " " + AI_DISCLAIMER
    if not c.covered:
        result.reason = f"{result.reason or 'answer'}:not_covered"
    return result


def _rules(session: Session, question: str, k: int, settings: Settings,
           traffic: Optional["facts.TrafficFacts"], weather_service) -> AskResult:
    def done(result: AskResult) -> AskResult:
        return result

    q = safety.clean_question(question or "")
    refusal = safety.check(q)
    flagged = refusal is not None and refusal.reason == "prediction_unavailable"
    if refusal and not flagged:
        return done(AskResult(refusal.message, True, refusal.code, refusal.reason))

    it = intent.detect(q, prediction_flagged=flagged)
    tf = traffic or facts.TrafficFacts(session, settings)
    if flagged:  # a forecast request: served only by an active, evaluated model
        return done(_prediction(tf, it, q, refusal.message))

    decision = scope.classify(q)
    if decision.decision != scope.IN_SCOPE:
        # "Compare Whitefield and Electronic City": two monitored places and nothing else is
        # the one place-only question the facts lane can answer (scope rule 6 leaves it unclear).
        comparable = (it.kind == intent.LOCATION_COMPARISON and decision.rule == "6-travel"
                      and sum(p.monitored for p in it.places) >= 2)
        # "Explain how our Random Forest model works": a Pulse model named explicitly. The scope
        # vocabulary is frozen (SCOPE_CHECK.md §10), so this lifts only an unclear decision.
        own_model = (it.kind == intent.KNOWLEDGE_QUERY and decision.decision == scope.SCOPE_UNCLEAR
                     and intent.names_pulse_subject(q))
        if not (comparable or own_model):
            return done(AskResult(decision.message, True, decision.decision, f"scope_rule_{decision.rule}",
                                  scope=decision.decision))

    try:
        if it.kind == intent.LIVE_TRAFFIC:
            return done(_facts_result(facts.live_traffic(tf, it.places, why=it.rule == "why_place"), it.kind, it.rule))
        if it.kind == intent.HISTORICAL_TRAFFIC:
            return done(_facts_result(facts.history_summary(tf, it.places, it.window), it.kind, it.rule))
        if it.kind == intent.TRAFFIC_TREND:
            return done(_facts_result(facts.trend(tf, it.places), it.kind, it.rule))
        if it.kind == intent.LOCATION_COMPARISON:
            return done(_facts_result(facts.comparison(tf, it.places), it.kind, it.rule))
        if it.kind == intent.TRAFFIC_PREDICTION:
            return done(_prediction(tf, it, q, safety.refusal("prediction_unavailable").message))
        if it.kind == intent.WEATHER_IMPACT:
            return done(_weather(session, q, k, settings, weather_service))
    except SQLAlchemyError as exc:  # RAG_SAFETY.md §8: 503, no partial answer
        session.rollback()
        raise UpstreamUnavailable("The assistant's data store is unavailable; try again shortly",
                                  code="assistant_unavailable") from exc
    result = documentation(session, q, k)
    result.intent = intent.KNOWLEDGE_QUERY
    return done(result)
