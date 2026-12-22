"""Compare rules-only and Claude answers on the same questions (assistant/llm.py).

    cd backend
    python -m assistant.llm_eval                       # demo questions; uses DATABASE_URL
    python -m assistant.llm_eval --golden 20           # + the first 20 scored golden questions
    python -m assistant.llm_eval --out ../docs/v3/eval/LLM_EVAL_RESULTS.md

Needs ANTHROPIC_API_KEY in the environment for the Claude column (set it in your own
terminal; never paste it into code or chat). Without a key only the rules column runs and
the report says so. Each Claude answer goes through exactly the checks the live API uses,
and every call counts against the "eval" subject's daily limit. Expect roughly 1 to 3 US
cents per question on claude-opus-5-6.

Live-traffic and weather questions need collected readings in the database (point
DATABASE_URL at the production database, read-mostly: only usage counters and the
on-demand TomTom refresh write). On an empty local SQLite database they are answered
"no data" by the rules lane and are not sent to Claude.
"""

from __future__ import annotations

import argparse
import statistics
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional

from assistant import answer, golden, llm
from assistant.chunking import HEADING_SEP
from assistant.ingest import load_snapshot
from core.settings import get_settings
from db.models import RagChunk
from db.session import init_db, session_scope

DEMO_QUESTIONS = [
    "How's traffic in Whitefield right now?",
    "Compare traffic in Whitefield and Electronic City.",
    "Does rain affect traffic in Bengaluru?",
    "What is a shortcut in Pulse?",
    "How are community shortcuts verified?",
    "When is a traffic reading considered stale?",
    "How does the V1 Random Forest model work?",
    "Where does the live traffic data come from?",
]


def _row(q: str, r: answer.AskResult, must: List[str]) -> Dict:
    text = r.answer.lower()
    return {
        "question": q,
        "mode": r.answer_mode,
        "refused": r.refused,
        "fallback": r.fallback_reason,
        "intent": r.intent,
        "citations": len(r.citations),
        "cited": [f"{c.source_ref} › {c.heading}" for c in r.citations],
        "must_hits": sum(1 for m in must if m.lower() in text),
        "must_total": len(must),
        "latency_ms": r.latency_ms,
        "answer": r.answer,
        "model": r.model,
    }


def run(golden_n: int = 0, out: Optional[str] = None) -> int:
    settings = get_settings()
    composer = llm.ClaudeComposer.from_settings(settings)
    items = [{"question": q, "must_include": [], "expected_sources": []} for q in DEMO_QUESTIONS]
    if golden_n:
        items += [i for i in golden.scored(golden.load()) if i["expected_behavior"] == "answer"][:golden_n]

    if settings.is_sqlite:  # a throwaway local database: create the tables
        init_db()
    rows = []
    with session_scope() as s:
        if s.query(RagChunk).count() == 0:
            load_snapshot(s)
        for item in items:
            q = item["question"]
            rules = answer.ask(s, q, settings=settings, composer=None)
            ai = None
            if composer is not None:
                ai = answer.ask(s, q, settings=settings, composer=composer, subject="eval")
            exp = item.get("expected_sources") or []

            def hit(r):
                return any(golden.matches(e, c.source_ref, f"{c.title}{HEADING_SEP}{c.heading}")
                           for e in exp for c in r.citations)

            rows.append({"rules": _row(q, rules, item.get("must_include", [])),
                         "claude": _row(q, ai, item.get("must_include", [])) if ai else None,
                         "expected_hit": (hit(rules), hit(ai) if ai else None) if exp else None,
                         "usage": ai.llm_usage if ai else {}})

    report = render(rows, settings, composer is not None, golden_n)
    print(report)
    if out:
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(report)
        print(f"\nWritten to {out}", file=sys.stderr)
    return 0


def render(rows: List[Dict], settings, has_key: bool, golden_n: int) -> str:
    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"# Ask assistant: rules-only vs Claude ({when})", ""]
    if not has_key:
        lines += ["**ANTHROPIC_API_KEY is not set, so only the rules column ran. No Claude results are claimed.**",
                  "Run again with the key set in your terminal to fill the Claude column.", ""]
    else:
        lines += [f"Model: `{settings.assistant_llm_model}`, effort `{settings.assistant_llm_effort}`.", ""]

    def summary(side: str) -> List[str]:
        rs = [r[side] for r in rows if r[side]]
        if not rs:
            return [f"- {side}: not run"]
        answered = [r for r in rs if not r["refused"]]
        ai = [r for r in rs if r["mode"] == "ai"]
        fallbacks: Dict[str, int] = {}
        for r in rs:
            if r["fallback"]:
                fallbacks[r["fallback"]] = fallbacks.get(r["fallback"], 0) + 1
        must_total = sum(r["must_total"] for r in rs)
        out = [f"- **{side}**: {len(answered)}/{len(rs)} answered"
               + (f", {len(ai)} written by Claude" if side == "claude" else "")
               + f", median latency {statistics.median(r['latency_ms'] for r in rs):.0f} ms"
               + f", average citations {statistics.mean(r['citations'] for r in rs):.1f}"]
        if must_total:
            out.append(f"  - golden must-include terms found: {sum(r['must_hits'] for r in rs)}/{must_total}")
        if side == "claude":
            used = [r["usage"] for r in rows if r.get("usage", {}).get("input_tokens")]
            if used:
                tin = sum(u["input_tokens"] for u in used)
                tout = sum(u["output_tokens"] for u in used)
                cost = llm.cost_usd(settings.assistant_llm_model, tin, tout)
                out.append(f"  - Claude calls: {len(used)}, tokens in/out {tin}/{tout}"
                           + (f", about ${cost:.3f} in total (${cost / len(used):.4f} per call)" if cost is not None else ""))
        if fallbacks and side == "claude":
            out.append("  - fell back to rules: " + ", ".join(f"{k} ×{v}" for k, v in sorted(fallbacks.items())))
        return out

    lines += ["## Summary", ""] + summary("rules") + summary("claude")
    hits = [r["expected_hit"] for r in rows if r["expected_hit"]]
    if hits:
        lines.append(f"- cited the expected document section: rules {sum(1 for h in hits if h[0])}/{len(hits)}"
                     + (f", Claude {sum(1 for h in hits if h[1])}/{len(hits)}" if has_key else ""))
    lines += ["", "## Answers", ""]
    for r in rows:
        lines += [f"### {r['rules']['question']}", "", f"**Rules** ({r['rules']['intent']}, "
                  f"{'refused' if r['rules']['refused'] else 'answered'}, {r['rules']['latency_ms']:.0f} ms):", "",
                  _quote(r["rules"]["answer"]), ""]
        if r["claude"]:
            c = r["claude"]
            label = f"Claude, {c['model']}" if c["mode"] == "ai" else f"rules fallback: {c['fallback']}"
            lines += [f"**Claude column** ({label}, {c['latency_ms']:.0f} ms):", "", _quote(c["answer"]), ""]
            if c["cited"]:
                lines += ["Sources: " + "; ".join(c["cited"]), ""]
    return "\n".join(lines)


def _quote(text: str) -> str:
    return "\n".join("> " + ln for ln in text.splitlines())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--golden", type=int, default=0, help="also run the first N scored golden questions")
    p.add_argument("--out", help="write the Markdown report here")
    args = p.parse_args()
    return run(args.golden, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
