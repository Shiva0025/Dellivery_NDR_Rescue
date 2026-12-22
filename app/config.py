"""Runtime settings, read from environment variables (and a local .env in development)."""

from functools import lru_cache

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
    poll_interval_seconds: int = 60
    slot_windows: str = "morning:09-12,afternoon:12-16,evening:16-19"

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
