"""Application settings loaded from environment variables and .env."""

from functools import lru_cache
from pathlib import Path
import re
from typing import Annotated, Any, Literal
from urllib.parse import urlparse

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def clean_model_id(model: str) -> str:
    """Strip UI thinking suffixes like '(medium)' from 9router model IDs."""
    return re.sub(
        r"\((?:low|medium|high|xhigh)\)$", "", model.strip(), flags=re.IGNORECASE
    ).strip()


def _split_csv_models(raw: str) -> list[str]:
    """Split a comma-separated model string into non-empty stripped model names."""
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def is_kado_base_url(base_url: str | None) -> bool:
    """Return True when ``base_url`` targets Kado's API host (requires ``safety_identifier``)."""
    cleaned = (base_url or "").strip()
    if not cleaned:
        return False
    host = (urlparse(cleaned if "://" in cleaned else f"https://{cleaned}").hostname or "").lower()
    return host == "kado.so" or host.endswith(".kado.so")


def needs_kado_safety_identifier(base_url: str | None, model: str) -> bool:
    """Return True when calling Kado directly or via a 9router ``kado/*`` model ID."""
    return is_kado_base_url(base_url) or clean_model_id(model).lower().startswith("kado/")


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
    llm_base_url: str | None = None
    llm_api_key: str = ""
    llm_model: str = ""
    llm_fallback_base_url: str | None = None
    llm_fallback_api_key: str = ""
    llm_fallback_model: str = ""
    llm_fallback2_base_url: str | None = None
    llm_fallback2_api_key: str = ""
    llm_fallback2_model: str = ""
    llm_safety_identifier: str = ""
    openai_api_key: str = ""
    openai_base_url: str | None = None
    openai_model: str = "gpt-4o-mini"
    openai_fallback_models: Annotated[list[str], NoDecode] = Field(default_factory=list)

    # Filter & Scheduler defaults
    default_filter_mode: Literal["strict", "broad"] = "strict"
    default_relevance_threshold: int = Field(default=7, ge=1, le=10)
    rule_filter_mode: Literal["off", "shadow", "enforce"] = "shadow"
    batch_triage_mode: Literal["off", "shadow", "enforce"] = "shadow"
    batch_triage_size: int = Field(default=15, ge=3, le=25)
    batch_triage_min_items: int = Field(default=3, ge=2, le=25)
    batch_triage_window_sec: float = Field(default=20.0, ge=0.0, le=60.0)
    batch_triage_preview_chars: int = Field(default=240, ge=80, le=1000)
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
    rsshub_base_url: str = ""

    # Local Image OCR (RapidOCR ONNX)
    ocr_enabled: bool = False
    ocr_download_web_images: bool = True
    ocr_trigger_max_text_chars: int = Field(default=80, ge=0, le=1000)
    ocr_max_images_per_post: int = Field(default=2, ge=1, le=5)
    ocr_min_confidence: float = Field(default=0.55, ge=0.0, le=1.0)
    ocr_max_image_side: int = Field(default=1280, ge=320, le=4096)
    ocr_drop_empty_image_posts: bool = True

    # Observability & AI Budget Control
    otel_enabled: bool = True
    otel_phoenix_endpoint: str = "http://127.0.0.1:6006/v1/traces"
    otel_phoenix_api_key: str = ""
    otel_project_name: str = "telegram-news-radar"
    otel_low_value_sample_rate: float = Field(default=0.15, ge=0.0, le=1.0)
    otel_preview_max_chars: int = Field(default=800, ge=100, le=8000)
    ai_budget_mode: Literal["block", "warn", "off"] = "block"
    ai_daily_token_limit: int = Field(default=3_000_000, ge=0)
    ai_daily_request_limit: int = Field(default=1500, ge=0)
    ai_budget_warn_ratio: float = Field(default=0.8, ge=0.0, le=1.0)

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

    @field_validator(
        "openai_base_url",
        "llm_base_url",
        "llm_fallback_base_url",
        "llm_fallback2_base_url",
        mode="before",
    )
    @classmethod
    def _empty_url_to_none(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("rsshub_base_url", mode="before")
    @classmethod
    def _normalize_rsshub_url(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip().rstrip("/")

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

    def iter_openai_endpoint_specs(
        self, *, include_unkeyed: bool = False
    ) -> list[tuple[str | None, str, str, str]]:
        """Return deduplicated (base_url, api_key, model, label) tuples for OpenAI-compatible tiers."""
        tiers: list[tuple[str | None, str, list[str], str]] = [
            (
                self.llm_base_url,
                self.llm_api_key,
                _split_csv_models(self.llm_model),
                "xKiro/primary",
            ),
            (
                self.llm_fallback_base_url,
                self.llm_fallback_api_key,
                _split_csv_models(self.llm_fallback_model),
                "Synap402/fallback",
            ),
            (
                self.llm_fallback2_base_url,
                self.llm_fallback2_api_key,
                _split_csv_models(self.llm_fallback2_model),
                "OpenTyphoon/fallback2",
            ),
            (
                self.openai_base_url,
                self.openai_api_key,
                [self.openai_model, *self.openai_fallback_models],
                "OpenAI/9router",
            ),
        ]
        results: list[tuple[str | None, str, str, str]] = []
        seen_keys: set[str] = set()
        kado_labels = {
            "xKiro/primary": "Kado/primary",
            "Synap402/fallback": "Kado/fallback",
            "OpenTyphoon/fallback2": "Kado/fallback2",
        }
        for base_url, api_key, raw_models, default_label in tiers:
            cleaned_url = base_url.strip().rstrip("/") if isinstance(base_url, str) and base_url.strip() else None
            cleaned_key = api_key.strip()
            if default_label != "OpenAI/9router" and not cleaned_url:
                continue
            if not cleaned_key and not include_unkeyed:
                continue
            label = kado_labels[default_label] if (default_label in kado_labels and is_kado_base_url(cleaned_url)) else default_label
            for raw_model in raw_models:
                cleaned_model = clean_model_id(raw_model)
                if not cleaned_model:
                    continue
                dedup_key = f"{cleaned_url or 'openai'}::{cleaned_model}"
                if dedup_key in seen_keys:
                    continue
                seen_keys.add(dedup_key)
                results.append((cleaned_url, cleaned_key, cleaned_model, label))
        return results

    def describe_openai_chain(self) -> tuple[str, int]:
        """Return (primary_model_name, fallback_count) for the configured OpenAI-compatible chain."""
        active = self.iter_openai_endpoint_specs(include_unkeyed=False)
        specs = active or self.iter_openai_endpoint_specs(include_unkeyed=True)
        if not specs:
            return (clean_model_id(self.openai_model) or "unconfigured", 0)
        return (specs[0][2], max(0, len(specs) - 1))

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
