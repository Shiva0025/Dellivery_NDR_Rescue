"""Runtime settings, read from environment variables (and a local .env in development)."""

from functools import lru_cache

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_env: str = "development"
    database_url: str = "sqlite+aiosqlite:///./ndr.db"

    tms_base_url: str = "https://d2fx6o52qv8n2b.cloudfront.net"
    tms_api_key: str = ""
    tms_rate_limit_per_minute: int = 30
    # Requests kept back for writes so the poller can never starve a booking.
    tms_write_reserve: int = 5
    # Optional pacing: reads may not burst more than this many in any 60 * burst / limit seconds.
    # 0 = off (default): live runs showed it slows ordinary replies more than it trims the worst one.
    tms_burst: int = 0
    tms_timeout_seconds: float = 10.0

    anthropic_api_key: str = ""
    llm_model: str = "claude-opus-5-5"
    # The LLM is a fallback for messages the rules cannot read. Off = rules only (also the default
    # when no Anthropic credentials are configured).
    llm_enabled: bool = True
    llm_timeout_seconds: float = 20.0
    usd_to_inr: float = 85.0

    # Who a STOP applies to. "phone": the customer's number, across every shipment (production intent).
    # "shipment": this AWB only. The sandbox gives every NDR the same placeholder phone, so the demo
    # deploy uses "shipment" or one STOP would silence every later test conversation.
    opt_out_scope: str = "phone"

    eval_endpoints_enabled: bool = False
    reminder_after_minutes: int = 120
    handoff_after_reminder_minutes: int = 120

    # Background jobs (app/jobs.py): the NDR poller, reminders, no-reply handoffs and outbox retries.
    background_jobs_enabled: bool = True
    scheduler_interval_seconds: int = 15
    # The poller reads the last pages of the feed every poll_interval_seconds (new NDRs are appended)
    # and walks every page every full_sweep_minutes (2,000 NDRs = 41 requests).
    poll_interval_seconds: int = 60
    full_sweep_minutes: int = 30
    # Older NDRs are not contacted: the parcel is usually on its way back by then.
    ingest_max_age_hours: int = 48
    # Public URL of this service, for the TMS webhook. Render sets RENDER_EXTERNAL_URL itself.
    public_base_url: str = Field(default="", validation_alias=AliasChoices("PUBLIC_BASE_URL", "RENDER_EXTERNAL_URL"))
    webhook_register: bool = True
    # Render's free plan spins a web service down after 15 minutes without inbound traffic: background
    # jobs stop and the next request waits about 50 s for a boot. Every keep_warm_minutes the app GETs
    # its own public /livez (no SQL, so Neon still sleeps). 0 = off; the free deploy sets 5 (render.yaml).
    keep_warm_minutes: int = 0
    slot_windows: str = "morning:09-12,afternoon:12-16,evening:16-19"

    # Ops console logins, "email:password:role" (role agent or ops_head), comma separated. These are
    # the published test logins (README); a real deployment sets its own.
    console_users: str = "agent@ndr.demo:agent-demo-2026:agent,lead@ndr.demo:lead-demo-2026:ops_head"
    # "Seed demo NDRs" (ops head): creates fresh sandbox NDRs on TMS_API_KEY and contacts them. Each one
    # costs two requests from that key's 30 a minute, so it is capped and rate limited.
    seed_max: int = 8
    seed_cooldown_seconds: int = 120

    session_secret: str = "dev-only-change-me"
    pii_hash_salt: str = "dev-only-change-me"

    def insecure_defaults(self) -> list[str]:
        """Names of secrets still at their development default (logged as a warning in production)."""
        return [name for name in ("session_secret", "pii_hash_salt")
                if getattr(self, name) in ("dev-only-change-me", "change-me", "")]

    @property
    def async_database_url(self) -> str:
        """Normalise provider URLs (Render/Neon give postgres:// or postgresql://) to the psycopg async driver."""
        url = self.database_url
        for prefix in ("postgres://", "postgresql://"):
            if url.startswith(prefix):
                return "postgresql+psycopg://" + url[len(prefix):]
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
