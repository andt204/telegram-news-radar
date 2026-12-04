"""Application settings loaded from environment variables and .env."""

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """Runtime configuration parsed from environment / .env."""

    model_config = SettingsConfigDict(
        env_file=str(PROJECT_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Telegram Bot API
    bot_token: str = ""
    target_group_id: int | None = None
    admin_user_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)

    # Telethon Userbot (optional)
    telegram_api_id: int | None = None
    telegram_api_hash: str = ""
    telegram_session_path: str = "data/telethon.session"

    # AI Provider
    ai_provider: Literal["gemini", "openai"] = "gemini"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash"
    openai_api_key: str = ""
    openai_base_url: str | None = None
    openai_model: str = "gpt-4o-mini"
    openai_fallback_models: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Filter & Scheduler defaults
    default_filter_mode: Literal["strict", "broad"] = "strict"
    default_relevance_threshold: int = Field(default=7, ge=1, le=10)
    digest_hour: int = Field(default=21, ge=0, le=23)
    digest_minute: int = Field(default=0, ge=0, le=59)
    timezone: str = "Asia/Ho_Chi_Minh"

    # Polling & Pipeline
    default_poll_interval_min: int = Field(default=10, ge=1, le=1440)
    reddit_user_agent: str = "python:telegram-news-radar:v1.0 (by /u/news_radar_bot)"
    album_buffer_seconds: float = Field(default=2.0, ge=0.2, le=10.0)
    worker_concurrency: int = Field(default=1, ge=1, le=8)
    ai_min_interval_sec: float = Field(default=6.5, ge=0.0, le=120.0)
    ai_quota_cooldown_sec: float = Field(default=600.0, ge=0.0, le=86400.0)

    # Local Storage Paths
    database_path: str = "data/radar.db"
    seed_file_path: str = "data/seed_sources.yaml"
    tmp_media_dir: str = "data/tmp_media"
    log_dir: str = "logs"

    @field_validator("target_group_id", "telegram_api_id", mode="before")
    @classmethod
    def _empty_str_to_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("openai_base_url", mode="before")
    @classmethod
    def _empty_url_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("openai_fallback_models", mode="before")
    @classmethod
    def _parse_fallback_models(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item).strip() for item in value if str(item).strip()]
        if isinstance(value, str):
            cleaned = value.strip().strip("[]")
            if not cleaned:
                return []
            return [part.strip() for part in cleaned.split(",") if part.strip()]
        return []

    @field_validator("admin_user_ids", mode="before")
    @classmethod
    def _parse_admin_ids(cls, value: Any) -> list[int]:
        if value is None:
            return []
        if isinstance(value, int):
            return [value]
        if isinstance(value, list):
            return [int(item) for item in value if str(item).strip()]
        if isinstance(value, str):
            cleaned = value.strip().strip("[]")
            if not cleaned:
                return []
            return [int(part.strip()) for part in cleaned.split(",") if part.strip()]
        return []

    @property
    def has_userbot_credentials(self) -> bool:
        """Whether Telegram API_ID and API_HASH are both configured."""
        return bool(self.telegram_api_id and self.telegram_api_hash.strip())

    def ensure_directories(self) -> None:
        """Create required runtime directories on disk."""
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.telegram_session_path).parent.mkdir(parents=True, exist_ok=True)
        Path(self.tmp_media_dir).mkdir(parents=True, exist_ok=True)
        Path(self.log_dir).mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached Settings instance."""
    return Settings()
