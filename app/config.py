"""App settings, read from environment variables (Railway → Variables)."""
from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_ignore_empty=True)

    app_name: str = "Shine Platform"
    # Railway MySQL gives "mysql://user:pass@host:port/railway"; we convert it for PyMySQL.
    # Uses DATABASE_URL, or MYSQL_URL if that is what Railway's "connect a database" added.
    database_url: str = Field(default="sqlite:///./local.db",
                              validation_alias=AliasChoices("DATABASE_URL", "MYSQL_URL", "database_url"))

    jwt_secret: str = "change-me"
    jwt_expire_minutes: int = 720

    admin_email: str | None = None
    admin_password: str | None = None

    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"
    chat_system_prompt: str = (
        "You are a helpful assistant for a jewelry business. Answer clearly and briefly."
    )
    chat_history_messages: int = 20

    # Per-user chat limits (0 = unlimited). Admins are never limited.
    rate_limit_per_minute: int = 10
    rate_limit_per_day: int = 200

    # Shopify: one secret per store app, comma separated (any one may match).
    shopify_webhook_secrets: str = ""
    # Generic senders: "source1=secret1,source2=secret2"
    generic_webhook_secrets: str = ""
    webhook_tolerance_seconds: int = 300
    webhook_max_attempts: int = 5
    webhook_retry_base_seconds: int = 60
    retry_worker_interval_seconds: int = 30
    retry_worker_enabled: bool = True

    # Existing MySQL tables the dashboard may show (read-only), comma separated.
    existing_tables: str = ""
    cors_origins: str = ""

    @field_validator("database_url")
    @classmethod
    def _normalise_db_url(cls, v: str) -> str:
        if v.startswith("mysql://"):
            v = "mysql+pymysql://" + v[len("mysql://"):]
        if v.startswith("mysql+pymysql://") and "charset=" not in v:
            v += ("&" if "?" in v else "?") + "charset=utf8mb4"
        return v

    @property
    def shopify_secret_list(self) -> list[str]:
        return [s.strip() for s in self.shopify_webhook_secrets.split(",") if s.strip()]

    @property
    def generic_secret_map(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for pair in self.generic_webhook_secrets.split(","):
            if "=" in pair:
                k, v = pair.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    @property
    def existing_table_list(self) -> list[str]:
        # The app's own tables (users holds password hashes) are never exposed here.
        own = {"users", "conversations", "messages", "webhook_events", "orders", "alembic_version"}
        return [t.strip() for t in self.existing_tables.split(",") if t.strip() and t.strip() not in own]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
