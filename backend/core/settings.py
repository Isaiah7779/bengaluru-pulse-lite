"""Typed runtime configuration loaded from environment variables / .env.

All configuration lives here. Secrets are SecretStr so they never appear in
repr(), logs or error messages.
"""

from __future__ import annotations

import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path
from typing import List, Literal, Optional

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent

logger = logging.getLogger(__name__)


def resolve_backend_path(value: str | Path) -> Path:
    """Resolve relative paths against the backend directory."""

    path = Path(value)
    return path if path.is_absolute() else BASE_DIR / path


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # -- application ---------------------------------------------------------
    environment: Literal["development", "test", "production"] = "development"
    app_name: str = "Bengaluru Pulse API"
    app_description: str = "Bengaluru navigation and traffic forecasting API"
    app_version: str = "3.0.0"
    log_level: str = "INFO"
    log_json: bool = False

    cors_origins_raw: str = Field(
        "http://localhost:3000,http://127.0.0.1:3000,http://localhost:3001,http://127.0.0.1:3001,http://localhost:8080",
        alias="CORS_ORIGINS",
    )
    # Optional regex for origins that cannot be listed in advance, e.g. Vercel preview
    # deployments: ^https://bengaluru-pulse(-[a-z0-9-]+)?\.vercel\.app$
    cors_origin_regex: Optional[str] = None

    # -- database ------------------------------------------------------------
    database_url: str = f"sqlite:///{(BASE_DIR / 'runtime' / 'pulse.db').as_posix()}"
    db_auto_create: bool = Field(
        True,
        description="Create tables with metadata.create_all (dev/test). "
        "Production uses Alembic migrations and sets this to false.",
    )

    # -- routing -------------------------------------------------------------
    osrm_url: str = "http://localhost:5000"  # car graph (legacy name kept)
    osrm_foot_url: Optional[str] = None
    osrm_bicycle_url: Optional[str] = None
    osrm_timeout_seconds: float = 10.0
    # False for public OSRM servers (e.g. routing.openstreetmap.de) that reject
    # `exclude`; avoid options are then not offered instead of failing at request time.
    osrm_exclude_supported: bool = True
    # Corridor via-routes requested per route (beyond OSRM's own alternatives) and how
    # many OSRM calls run at once. Lower both for rate-limited public servers.
    osrm_corridor_max: int = 10
    osrm_max_concurrency: int = 5
    # Extra via-routes per request that look for shorter (direct-line) and parallel-street
    # (detour) alternatives. Each is one OSRM call; 0 disables them.
    osrm_extra_candidates_max: int = Field(4, ge=0, le=12)
    # Via-routes that turned into a dead-end (U-turn spur) are re-requested through the
    # point where they left the road, at most this many per request (one OSRM call each).
    osrm_spur_repair_max: int = Field(3, ge=0, le=12)
    # End-to-end wall-clock limit of one route request, from the endpoint's first
    # dependency to the response: OSRM calls get all but the last min(5 s, 25 %), then
    # TomTom timing, database evidence and weather share the rest (concurrently, in worker
    # threads). Unfinished work is abandoned and the routes found so far are returned;
    # without a primary route the request fails with 503 routing_deadline_exceeded.
    route_plan_deadline_s: float = Field(20.0, gt=0.0, le=120.0)
    max_route_candidates: int = 5
    # Near-duplicate rule: a candidate is dropped when more than this share of its length
    # (or of a kept route's length) is shared with a kept route, or when its own,
    # non-shared part is shorter than route_min_unique_m.
    route_max_shared_fraction: float = Field(0.70, gt=0.0, le=1.0)
    route_min_unique_m: float = Field(500.0, ge=0.0)

    # -- providers -------------------------------------------------------------
    tomtom_api_key: Optional[SecretStr] = None
    tomtom_daily_budget: int = Field(
        2000, description="Hard cap on TomTom non-tile calls per UTC day (free tier is 2,500)."
    )
    tomtom_timeout_seconds: float = 6.0
    tomtom_route_eval_max: int = Field(
        5, description="Max route candidates evaluated with TomTom per route request."
    )
    openmeteo_url: str = "https://api.open-meteo.com/v1/forecast"
    photon_url: Optional[str] = "https://photon.komoot.io"
    geocode_fallback_enabled: bool = True  # Photon address search on/off (name kept for compatibility)
    geocode_timeout_seconds: float = 6.0
    geocode_min_chars: int = 3
    tomtom_search_fallback: bool = True  # TomTom Search when Photon fails (uses the TomTom daily budget)
    # TomTom Routing when the OSRM server for car/motorcycle cannot be reached. Routes are
    # labelled as TomTom's in data_sources and warnings; walk and bicycle never fall back.
    tomtom_route_fallback: bool = True

    # -- small-road graph routing prototype (citygraph, Whitefield) -------------------
    # Live speeds come from TomTom traffic flow *tiles*, a separate free allowance from the
    # non-tile calls above (200K tile requests a month on the free plan). One refresh of the
    # Whitefield area costs 40 tile requests (20 tiles x absolute speed + relative speed).
    citygraph_enabled: bool = True
    citygraph_live_traffic: bool = True
    citygraph_tile_daily_budget: int = Field(
        3000, description="Hard cap on TomTom traffic-flow tile requests per UTC day for citygraph."
    )
    citygraph_traffic_cache_minutes: float = Field(10.0, gt=0)

    # -- collector -------------------------------------------------------------
    collector_enabled: bool = False
    collector_flow_interval_minutes: int = 30
    collector_weather_interval_minutes: int = 30
    collector_incident_interval_minutes: int = 60
    observation_stale_minutes: int = 90

    # -- retention / privacy -------------------------------------------------
    retention_observation_days: int = 730
    retention_trip_days: int = 180
    retention_submission_trace_days: int = 90

    # -- auth ----------------------------------------------------------------
    jwt_secret: Optional[SecretStr] = None
    jwt_algorithm: str = "HS256"
    access_token_minutes: int = 60
    login_max_attempts: int = 5
    login_window_seconds: int = 300
    # Firebase Authentication. Only the project ID is needed to verify ID tokens
    # (Google's public signing keys); no service-account key is required.
    firebase_project_id: Optional[str] = None
    # Require a signed-in, verified user for application endpoints (health stays public).
    api_auth_required: bool = True
    # Built-in e-mail/password accounts (pre-Firebase). Kept during the transition;
    # set LEGACY_AUTH_ENABLED=false once every account signs in through Firebase.
    legacy_auth_enabled: bool = True
    legacy_registration_enabled: bool = True

    # -- V3 assistant (docs/v3/RAG_SAFETY.md) ---------------------------------
    rag_query_retention_days: int = Field(
        30, description="Days to keep assistant question text (no user id is stored); 0 = never store text."
    )
    rag_rate_limit_per_10_min: int = 30
    rag_top_k: int = 5
    # Load backend/assistant/corpus_snapshot.json into rag_* tables at startup (deployments
    # have no git checkout or docs/ to ingest from). Unchanged documents are skipped.
    rag_load_snapshot_on_start: bool = True
    # Facts lane (assistant/facts.py): a collected TomTom reading older than this is
    # refreshed with one on-demand Flow Segment request (quota-guarded) before answering.
    rag_live_max_age_minutes: int = 40
    rag_live_tomtom_enabled: bool = True
    # Claude answer composer (assistant/llm.py). Off unless ANTHROPIC_API_KEY is set on the
    # server; any failure, timeout or limit falls back to the rules-based answer.
    anthropic_api_key: Optional[SecretStr] = None
    assistant_llm_enabled: bool = True
    assistant_llm_model: str = "claude-opus-5-6"
    assistant_llm_effort: str = Field("low", pattern="^(low|medium|high)$")
    assistant_llm_timeout_seconds: float = Field(20.0, gt=0.0, le=60.0)
    assistant_llm_max_tokens: int = Field(3000, ge=256, le=8000)
    assistant_llm_daily_per_user: int = Field(20, ge=0, description="Claude answers per user per UTC day.")
    assistant_llm_daily_global: int = Field(200, ge=0, description="Claude answers per UTC day, all users.")

    # -- legacy ML artifacts -------------------------------------------------
    traffic_model_path: str = "traffic_model_tuned.pkl"
    area_encoder_path_raw: str = Field("area_encoder.pkl", alias="AREA_ENCODER_PATH")
    road_encoder_path_raw: str = Field("road_encoder.pkl", alias="ROAD_ENCODER_PATH")
    weather_encoder_path_raw: str = Field("weather_encoder.pkl", alias="WEATHER_ENCODER_PATH")
    traffic_dataset_path: str = "Banglore_traffic_Dataset.csv"
    model_registry_dir: str = "models"

    # ------------------------------------------------------------------------
    @field_validator("firebase_project_id", mode="before")
    @classmethod
    def _empty_is_none(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("cors_origin_regex", mode="before")
    @classmethod
    def _empty_regex_is_none(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("tomtom_api_key", "jwt_secret", "anthropic_api_key", mode="before")
    @classmethod
    def _empty_secret_is_none(cls, value):
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        return value

    @model_validator(mode="after")
    def _production_requirements(self) -> "Settings":
        if self.environment == "production":
            if self.jwt_secret is None or len(self.jwt_secret.get_secret_value()) < 32:
                raise ValueError("JWT_SECRET (>=32 chars) is required in production")
            if "*" in self.cors_origins:
                raise ValueError("Wildcard CORS origin is not allowed in production")
            if self.cors_origin_regex and self.cors_origin_regex.strip() in {".*", "^.*$", "https://.*"}:
                raise ValueError("Match-all CORS_ORIGIN_REGEX is not allowed in production")
            if os.environ.get("FIREBASE_AUTH_EMULATOR_HOST"):
                raise ValueError("FIREBASE_AUTH_EMULATOR_HOST must not be set in production")
        return self

    # ------------------------------------------------------------------------
    @property
    def cors_origins(self) -> List[str]:
        return [o.strip() for o in self.cors_origins_raw.split(",") if o.strip()]

    @property
    def is_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def tomtom_key(self) -> Optional[str]:
        return self.tomtom_api_key.get_secret_value() if self.tomtom_api_key else None

    @property
    def anthropic_key(self) -> Optional[str]:
        return self.anthropic_api_key.get_secret_value() if self.anthropic_api_key else None

    @property
    def assistant_llm_configured(self) -> bool:
        return bool(self.assistant_llm_enabled and self.anthropic_key)

    def osrm_url_for(self, profile: str) -> Optional[str]:
        """Base URL of the OSRM server built for an OSRM profile, if configured."""

        return {
            "driving": self.osrm_url,
            "foot": self.osrm_foot_url,
            "cycling": self.osrm_bicycle_url,
        }.get(profile)

    # legacy attribute names used by services.ModelBundle / IncidentService
    @property
    def model_path(self) -> Path:
        return resolve_backend_path(self.traffic_model_path)

    @property
    def area_encoder_path(self) -> Path:
        return resolve_backend_path(self.area_encoder_path_raw)

    @property
    def road_encoder_path(self) -> Path:
        return resolve_backend_path(self.road_encoder_path_raw)

    @property
    def weather_encoder_path(self) -> Path:
        return resolve_backend_path(self.weather_encoder_path_raw)

    @property
    def dataset_path(self) -> Path:
        return resolve_backend_path(self.traffic_dataset_path)

    @property
    def registry_path(self) -> Path:
        return resolve_backend_path(self.model_registry_dir)


_EPHEMERAL_JWT_SECRET = secrets.token_urlsafe(48)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    if settings.jwt_secret is None:
        # Development convenience only: tokens die on restart. Production refuses
        # to start without JWT_SECRET (see validator above).
        logger.warning("JWT_SECRET not set; using an ephemeral development secret")
        settings.jwt_secret = SecretStr(_EPHEMERAL_JWT_SECRET)
    return settings
