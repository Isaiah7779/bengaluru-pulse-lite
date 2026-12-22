"""V3 assistant endpoints (docs/v3/ADR-0001-rag-mvp.md).

Signed-in users only (`current_user`, even when API_AUTH_REQUIRED=false). Deterministic
intent rules send live-traffic, comparison, forecast and weather questions to the facts
lane (TomTom readings, the forecast registry, Open-Meteo) and "how does it work" questions
to documentation retrieval. It never computes routes or ETAs and never invents values.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from api.deps import current_user, require_admin, settings_dep
from assistant import answer, llm, safety
from auth.security import LoginRateLimiter
from core.errors import AppError, NotFound
from core.settings import Settings, get_settings
from db.models import RagChunk, RagDocument, RagQuery, User
from db.session import get_db

logger = logging.getLogger("pulse.assistant")
router = APIRouter(tags=["assistant"])

limiter = LoginRateLimiter(get_settings().rag_rate_limit_per_10_min, 600)


class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=safety.MAX_QUESTION_CHARS)


class CitationOut(BaseModel):
    n: int
    chunk_id: int
    title: str
    source_ref: str
    heading: str
    measured_on: Optional[str] = None


class DataSourceOut(BaseModel):
    """One fact the answer quotes: kind is live_observation | historical_observation |
    ml_prediction | weather_observation."""

    kind: str
    provider: str
    label: str
    observed_at: Optional[str] = None
    details: Dict[str, Any] = {}


class AskOut(BaseModel):
    answer: str
    refused: bool
    refusal_code: Optional[str] = None
    reason: Optional[str] = None
    scope: Optional[str] = None
    citations: List[CitationOut] = []
    retriever: Optional[str] = None
    composer: str
    disclaimer: str
    latency_ms: float
    intent: Optional[str] = None
    data_sources: List[DataSourceOut] = []
    as_of: Optional[str] = None
    answer_mode: str = "rules"  # "ai": written by Claude from the cited sources; "rules": deterministic
    model: Optional[str] = None
    fallback_reason: Optional[str] = None


@router.post("/v1/assistant/ask", response_model=AskOut)
def ask(body: AskIn, user: User = Depends(current_user), db: Session = Depends(get_db),
        settings: Settings = Depends(settings_dep)):
    key = f"user:{user.id}"
    if limiter.blocked(key):
        raise AppError("Too many assistant questions; try again in a few minutes", code="rate_limited", status_code=429)
    limiter.record_failure(key)  # counts every request

    result = answer.ask(db, body.question, k=settings.rag_top_k, settings=settings,
                        composer=composer_for(settings), subject=llm.subject_for(user.id, settings))
    try:
        db.add(RagQuery(
            endpoint="ask",
            question=safety.clean_question(body.question) if settings.rag_query_retention_days > 0 else None,
            chunk_ids=[c.chunk_id for c in result.citations],
            refusal_code=result.refusal_code if result.refused else None,
            guard_result=(result.reason or "")[:32] or None,
            composer=result.composer,
            latency_ms=result.latency_ms,
        ))
        db.commit()
    except Exception:  # logging must never break an answer
        db.rollback()
        logger.warning("could not record assistant query", exc_info=True)
    out = {k: v for k, v in asdict(result).items() if k not in ("evidence", "fact_lines", "fact_allow", "llm_usage")}
    return AskOut(**{**out, "citations": [asdict(c) for c in result.citations],
                     "data_sources": [_data_source(d) for d in result.data_sources]})


_composer_cache: dict = {}


def composer_for(settings: Settings) -> Optional[llm.ClaudeComposer]:
    """One Claude client per process (None when ANTHROPIC_API_KEY is not set)."""

    if not settings.assistant_llm_configured:
        return None
    key = (settings.assistant_llm_model, settings.anthropic_key)
    if key not in _composer_cache:
        _composer_cache.clear()
        _composer_cache[key] = llm.ClaudeComposer(settings)
    return _composer_cache[key]


def _data_source(d: dict) -> dict:
    core = {"kind", "provider", "label", "observed_at"}
    return {**{k: d.get(k) for k in core}, "details": {k: v for k, v in d.items() if k not in core}}


@router.get("/v1/assistant/sources/{chunk_id}")
def source(chunk_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    row = db.execute(
        select(RagChunk, RagDocument).join(RagDocument, RagDocument.id == RagChunk.document_id)
        .where(RagChunk.id == chunk_id, RagDocument.visibility == "user")
    ).first()
    if row is None:
        raise NotFound("Source not found")
    chunk, doc = row
    return {
        "chunk_id": chunk.id,
        "title": doc.title,
        "source_ref": doc.source_ref,
        "heading": chunk.heading_path.split(" › ", 1)[-1],
        "measured_on": chunk.measured_on.isoformat() if chunk.measured_on else None,
        "commit_sha": doc.commit_sha,
        "text": safety.sanitize_passage(chunk.body),
    }


@router.get("/v1/admin/rag/status")
def status(_: User = Depends(require_admin), db: Session = Depends(get_db),
           settings: Settings = Depends(settings_dep)):
    return {
        "documents": db.scalar(select(func.count(RagDocument.id))),
        "chunks": db.scalar(select(func.count(RagChunk.id))),
        "commit_sha": db.scalar(select(RagDocument.commit_sha).limit(1)),
        "queries_logged": db.scalar(select(func.count(RagQuery.id))),
        "retriever": "postgres_fts" if db.get_bind().dialect.name == "postgresql" else "sqlite_bm25",
        "composer": "claude" if settings.assistant_llm_configured else "extractive",
        "claude_model": settings.assistant_llm_model if settings.assistant_llm_configured else None,
        "claude_usage_today": _usage_today(db),
    }


def _usage_today(db: Session) -> dict:
    from datetime import datetime, timezone

    from db.models import AssistantLlmUsage

    row = db.get(AssistantLlmUsage, (datetime.now(timezone.utc).date(), "global"))
    return {"calls": row.calls, "input_tokens": row.input_tokens, "output_tokens": row.output_tokens} if row else \
        {"calls": 0, "input_tokens": 0, "output_tokens": 0}
