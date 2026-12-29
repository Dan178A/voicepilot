"""Application settings loaded from environment variables / `.env`."""

from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "voicepilot"
    env: str = "dev"
    database_url: str = "sqlite+aiosqlite:///./voicepilot.db"
    public_base_url: str = "http://localhost:8000"
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = "+15550100000"
    twilio_validate_signature: bool = True
    human_transfer_number: str = "+15550100001"
    admin_api_key: str = "dev-admin-key"
    webhook_signing_secret: str = "dev-webhook-secret"
    client_webhook_url: str = ""
    alerts_webhook_url: str = ""
    llm_api_key: str = ""
    llm_base_url: str = "https://api.openai.com/v1"
    llm_model: str = "gpt-4.1-mini"
    llm_use_fake: bool = True
    relay_voice: str = "en-US-Journey-O"
    relay_language: str = "en-US"
    default_timezone: str = "America/New_York"

    @field_validator("database_url")
    @classmethod
    def _normalize_database_url(cls, value: str) -> str:
        """Rewrite ``postgres://``/``postgresql://`` URLs to the asyncpg driver.

        Managed Postgres providers (Render, Heroku, Fly) hand out plain
        ``postgres://`` or ``postgresql://`` connection strings, which SQLAlchemy
        would route to a non-async driver that is not installed. Only the scheme
        is rewritten; any other URL (``sqlite+aiosqlite://``,
        ``postgresql+asyncpg://``, ...) is returned untouched.
        """
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+asyncpg://" + value[len(prefix) :]
        return value

    @property
    def ws_base_url(self) -> str:
        """Public base URL with the HTTP scheme swapped for WebSocket."""
        if self.public_base_url.startswith("https://"):
            return "wss://" + self.public_base_url[len("https://") :]
        if self.public_base_url.startswith("http://"):
            return "ws://" + self.public_base_url[len("http://") :]
        return self.public_base_url


@lru_cache
def get_settings() -> Settings:
    return Settings()
