"""Central configuration for Verbatim.

Every tunable in the system lives here as a documented field on
:class:`Settings`, populated from environment variables via
``pydantic-settings``. Secrets are loaded from the environment only; they are
never logged and never written to disk by this module.

Import :data:`settings` (a module-level singleton) everywhere rather than
constructing :class:`Settings` directly, so the whole process shares one view of
configuration.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, loaded from environment variables.

    Field names map to upper-cased environment variables (e.g. ``database_url``
    ← ``DATABASE_URL``). Fields with defaults are optional; secret fields
    default to ``None`` so that :func:`missing_capabilities` can report which
    capability degrades when one is absent rather than crashing at import time.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ------------------------------------------------------------------ secrets
    kalshi_api_key_id: str | None = Field(
        default=None, description="Kalshi API key id used to sign REST/WS requests."
    )
    kalshi_private_key_path: str | None = Field(
        default=None, description="Filesystem path to the Kalshi RSA private key (PEM)."
    )
    hf_token: str | None = Field(
        default=None, description="HuggingFace token; required for gated pyannote models."
    )
    anthropic_api_key: str | None = Field(
        default=None, description="Anthropic API key for the rules parser."
    )
    ntfy_url: str | None = Field(
        default=None, description="Base URL of the ntfy server used for push alerts."
    )
    ntfy_topic: str | None = Field(
        default=None, description="ntfy topic to publish alerts to."
    )
    database_url: str = Field(
        default="postgresql+asyncpg://verbatim:verbatim@localhost:5432/verbatim",
        description="SQLAlchemy async database URL (Postgres).",
    )

    # ------------------------------------------------------------------- Kalshi
    kalshi_api_base: str = Field(
        default="https://api.elections.kalshi.com/trade-api/v2",
        description="Base URL for the Kalshi REST API v2.",
    )
    kalshi_ws_url: str = Field(
        default="wss://api.elections.kalshi.com/trade-api/ws/v2",
        description="Kalshi websocket endpoint for orderbook streaming.",
    )
    kalshi_ws_reconnect_base_s: float = Field(
        default=1.0, description="Initial websocket reconnect backoff in seconds."
    )
    kalshi_ws_reconnect_max_s: float = Field(
        default=60.0, description="Maximum websocket reconnect backoff in seconds."
    )

    # ---------------------------------------------------------------- watchlist
    watchlist_discovery_query: str = Field(
        default="say",
        description=(
            "Substring/keyword used to discover mention markets in the Kalshi "
            "series/event taxonomy. Configurable because the taxonomy shifts."
        ),
    )
    watchlist_refresh_seconds: int = Field(
        default=900, description="Interval between watchlist discovery refreshes."
    )
    anthropic_model: str = Field(
        default="claude-sonnet-4-6", description="Model id used for rules parsing."
    )
    anthropic_max_tokens: int = Field(
        default=1024, description="Max tokens for the rules-parser completion."
    )

    # ----------------------------------------------------------------- ingest
    ingest_sample_rate: int = Field(default=16000, description="PCM sample rate (Hz).")
    ingest_chunk_seconds: float = Field(
        default=4.0, description="Target voiced-chunk length in seconds (3-5s window)."
    )
    ingest_chunk_overlap_seconds: float = Field(
        default=0.5, description="Overlap between consecutive chunks to avoid word splits."
    )
    ingest_ring_buffer_seconds: int = Field(
        default=180, description="Rolling raw-audio ring buffer length per stream (s)."
    )
    ingest_restart_base_s: float = Field(
        default=2.0, description="Initial backoff when restarting a dead ingest pipe."
    )
    ingest_restart_max_s: float = Field(
        default=30.0, description="Maximum backoff when restarting a dead ingest pipe."
    )
    youtube_cookies_path: str | None = Field(
        default=None, description="Optional path to cookies.txt for yt-dlp throttling."
    )

    # -------------------------------------------------------------------- STT
    stt_stage1_model: str = Field(
        default="distil-large-v3", description="faster-whisper stage-1 (streaming) model."
    )
    stt_stage2_model: str = Field(
        default="large-v3", description="faster-whisper stage-2 (confirmation) model."
    )
    stt_compute_type: str = Field(
        default="int8_float16", description="CTranslate2 compute type for both models."
    )
    stt_stage1_beam: int = Field(default=1, description="Beam size for stage-1 decoding.")
    stt_stage2_beam: int = Field(default=5, description="Beam size for stage-2 decoding.")
    stt_transcript_window_seconds: int = Field(
        default=60, description="Rolling per-stream transcript window length (s)."
    )
    stt_stage2_context_seconds: float = Field(
        default=10.0, description="Half-width of the ±Ns audio window for stage 2."
    )
    vram_ceiling_gb: float = Field(
        default=7.2, description="Hard ceiling for total model VRAM; startup fails above."
    )
    diarization_model: str = Field(
        default="pyannote/speaker-diarization-3.1",
        description="Gated pyannote diarization pipeline id.",
    )

    # ------------------------------------------------------------------ matcher
    match_near_miss_threshold: float = Field(
        default=75.0, description="rapidfuzz score for a console near-miss pulse."
    )
    match_candidate_threshold: float = Field(
        default=85.0, description="rapidfuzz score that triggers stage-2 confirmation."
    )
    match_confirm_threshold: float = Field(
        default=90.0, description="Stage-2 rapidfuzz score required to confirm a detection."
    )
    match_dedup_cooldown_seconds: int = Field(
        default=120, description="Cooldown collapsing repeats into one detection event."
    )

    # --------------------------------------------------------------- marketdata
    orderbook_snapshot_seconds: int = Field(
        default=300, description="Interval for full orderbook snapshots."
    )
    reaction_move_cents: int = Field(
        default=3, description="Mid move (¢) from pre-utterance mean counted as a reaction."
    )
    reaction_baseline_seconds: int = Field(
        default=60, description="Pre-utterance window used for the baseline mid mean."
    )
    orderbook_prune_days: int = Field(
        default=14, description="Age after which non-detection orderbook deltas are pruned."
    )
    detection_retention_minutes: int = Field(
        default=30, description="± window around detections kept forever."
    )

    # ----------------------------------------------------------------- scheduler
    schedule_scrape_url: str = Field(
        default="https://www.whitehouse.gov/briefing-room/",
        description="Configurable scrape source for the daily public schedule.",
    )
    schedule_refresh_seconds: int = Field(
        default=3600, description="Interval between public-schedule scrapes."
    )

    # -------------------------------------------------------------------- misc
    transcript_chunk_retention_hours: int = Field(
        default=48, description="Retention for rolling transcript_chunks rows."
    )
    clips_dir: str = Field(
        default="clips", description="Directory where evidence WAV clips are written/served."
    )
    log_level: str = Field(default="INFO", description="Root log level for all services.")
    log_json: bool = Field(
        default=True, description="Emit structured JSON logs when true, else console text."
    )
    api_host: str = Field(default="0.0.0.0", description="FastAPI bind host.")
    api_port: int = Field(default=8000, description="FastAPI bind port.")


# List of (attribute, capability-degradation message) for optional secrets.
_OPTIONAL_SECRETS: tuple[tuple[str, str], ...] = (
    (
        "anthropic_api_key",
        "ANTHROPIC_API_KEY missing → watchlist parser runs in raw-rules mode "
        "(markets flagged needs_review, no phrase extraction).",
    ),
    (
        "ntfy_url",
        "NTFY_URL missing → push alerts disabled; detections logged only.",
    ),
    (
        "ntfy_topic",
        "NTFY_TOPIC missing → push alerts disabled; detections logged only.",
    ),
    (
        "kalshi_api_key_id",
        "KALSHI_API_KEY_ID missing → market discovery and orderbook logging disabled.",
    ),
    (
        "kalshi_private_key_path",
        "KALSHI_PRIVATE_KEY_PATH missing → Kalshi request signing disabled.",
    ),
)


def missing_capabilities(cfg: Settings) -> list[str]:
    """Return human-readable degradation notes for each missing optional secret.

    The HuggingFace token is intentionally *not* in this list: diarization is a
    hard requirement, so a missing ``HF_TOKEN`` is handled as a fatal startup
    error by the STT service (with license-acceptance instructions) rather than
    a soft degradation here.
    """
    notes: list[str] = []
    for attr, message in _OPTIONAL_SECRETS:
        if not getattr(cfg, attr):
            notes.append(message)
    return notes


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` singleton (cached)."""
    return Settings()


settings = get_settings()
