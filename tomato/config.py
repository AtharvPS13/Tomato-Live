from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", hide_input_in_errors=True)

    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "tomato"
    postgres_user: str = "tomato"
    postgres_password: SecretStr = Field(min_length=1)
    worker_heartbeat: Path | None = None
    enable_eval: bool = False
    enable_judging: bool = False
    eval_webhook_secret: SecretStr | None = None
    enable_demo_store: bool = False
    enable_idle_wakeups: bool = False
    enable_surge_wakeups: bool = False
    enable_pickup_eta: bool = False
    enable_fleet_traffic: bool = False
    enable_rate_limits: bool = False
    enable_handoff_code: bool = False
    enable_route_batching: bool = False
    web_origins: str = ""
    login_proxy: str | None = None
    jwt_secret: SecretStr | None = None
    webhook_secret: SecretStr | None = None
    webhook_tolerance_seconds: int = Field(default=300, ge=1, le=3600)
    gemini_api_key: SecretStr | None = None
    gemini_model: str = "gemini-3.1-flash-lite"

    @field_validator("web_origins")
    @classmethod
    def validate_origins(cls, value: str) -> str:
        if not value:
            return value
        origins = [origin.strip() for origin in value.split(",")]
        for origin in origins:
            parts = urlsplit(origin)
            local = parts.hostname in ("localhost", "127.0.0.1", "::1")
            if (
                not parts.hostname
                or parts.username is not None
                or parts.scheme not in (("https", "http") if local else ("https",))
                or origin != f"{parts.scheme}://{parts.netloc}"
                or any(c in origin for c in "*\\")
                or any(c.isspace() for c in origin)
                or not origin.isascii()
                or parts.port == 0
            ):
                raise ValueError("Use exact HTTPS origins or a local development origin")
        return ",".join(origins)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
