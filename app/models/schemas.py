"""Pydantic schemas and domain dataclasses shared across pipeline stages."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.time_utils import now_utc7, to_utc7

SourceType = Literal["telegram", "rss", "reddit"]
WatchStatus = Literal["active", "digest_only", "paused"]
BroadCategory = Literal["AI", "Tech", "Deal", "Crypto", "MMO", "Other"]
FilterMode = Literal["strict", "broad"]
RuleMode = Literal["off", "shadow", "enforce"]
RuleAction = Literal["pass", "drop", "shadow_drop"]
DeliveryStatus = Literal["sent", "queued_digest", "dropped", "cold_start", "failed"]


class RawPost(BaseModel):
    """Normalized incoming post emitted by any collector."""

    source_id: int
    source_type: SourceType
    source_name: str
    external_id: str
    title: str = ""
    content: str = ""
    url: str = ""
    media_paths: list[str] = Field(default_factory=list)
    published_at: datetime = Field(default_factory=now_utc7)
    force_reprocess: bool = False
    notify_chat_id: int | None = None
    priority: int = 1
    preferred_thread_id: int | None = None
    rule_mode: str = ""
    rule_action: str = ""
    rule_reason: str = ""
    rule_stage: str = ""
    ocr_used: bool = False
    ocr_lang: str = ""
    ocr_chars: int = 0
    ocr_ms: int = 0
    ocr_empty: bool = False

    @field_validator("published_at", mode="after")
    @classmethod
    def _ensure_utc7(cls, value: datetime) -> datetime:
        return to_utc7(value) or now_utc7()

    def _queue_sort_key(self) -> tuple[int, int, float, str]:
        return (
            0 if (self.force_reprocess or self.notify_chat_id) else 1,
            -self.priority,
            self.published_at.timestamp(),
            self.external_id,
        )

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, RawPost):
            return NotImplemented
        return self._queue_sort_key() < other._queue_sort_key()


class DealInfo(BaseModel):
    """Structured deal/promotion metadata extracted by AI."""

    offer: str = Field(default="", description="Gia uu dai, credit hoac goi mien phi")
    promo_code: str = Field(default="", description="Ma giam gia neu co")
    expires_at: str = Field(default="", description="Han ap dung hoac dieu kien")
    action_url: str = Field(default="", description="Link dang ky hoac nhan uu dai")

    @field_validator("offer", "promo_code", "expires_at", "action_url", mode="before")
    @classmethod
    def _coerce_null_str(cls, value: Any) -> str:
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)


class AIAnalysisResult(BaseModel):
    """Structured output returned by the LLM for each candidate post."""

    is_spam_or_ad: bool = Field(
        default=False,
        description="True neu la spam, lua dao, ca do, hoac quang cao rac khong gia tri",
    )
    broad_category: BroadCategory = Field(
        default="Other",
        description="Chu de lon phu hop nhat: AI, Tech, Deal, Crypto, MMO, Other",
    )
    matched_watch_slugs: list[str] = Field(
        default_factory=list,
        description="Danh sach slug trong Watchlist ma bai viet nay thuc su dap ung",
    )
    relevance_score: int = Field(
        default=1,
        ge=1,
        le=10,
        description="Diem khop voi Watchlist (1=khong lien quan, 10=trung dich)",
    )
    importance_score: int = Field(
        default=1,
        ge=1,
        le=10,
        description="Do quan trong chung cua tin tuc (1=tin nhat, 10=rat quan trong)",
    )
    match_reason: str = Field(
        default="",
        description="Ly do ngan gon bang tieng Viet vi sao bai nay khop hoac khong khop",
    )
    title_vi: str = Field(
        default="",
        description="Tieu de tieng Viet ngan gon, ro nghia, giu thuat ngu chuyen nganh",
    )
    summary_vi: str = Field(
        default="",
        description="Tom tat 2-4 y chinh bang tieng Viet, moi y bat dau bang dau cham tron",
    )
    deal_info: DealInfo | None = Field(
        default=None,
        description="Thong tin deal/VPS/goi AI neu bai viet chia se uu dai hoac mien phi",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Toi da 4 hashtag lien quan, vi du #FreeVPS, #Gemini",
    )

    @field_validator("match_reason", "title_vi", mode="before")
    @classmethod
    def _coerce_text_fields(cls, value: Any) -> str:
        if value is None:
            return ""
        return value if isinstance(value, str) else str(value)

    @field_validator("summary_vi", mode="before")
    @classmethod
    def _coerce_summary(cls, value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, list):
            lines: list[str] = []
            for item in value:
                txt = str(item).strip()
                if not txt:
                    continue
                lines.append(txt if txt.startswith("•") else f"• {txt}")
            return "\n".join(lines)
        return value if isinstance(value, str) else str(value)

    @field_validator("matched_watch_slugs", "tags", mode="before")
    @classmethod
    def _coerce_str_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, list):
            return [str(item) for item in value if item is not None]
        return [str(value)]

    @field_validator("relevance_score", "importance_score", mode="before")
    @classmethod
    def _coerce_clamped_score(cls, value: Any) -> int:
        if value is None:
            return 1
        try:
            num = int(float(value))
        except (TypeError, ValueError):
            return 1
        return max(1, min(10, num))

    @field_validator("broad_category", mode="before")
    @classmethod
    def _normalize_category(cls, value: Any) -> str:
        if not isinstance(value, str):
            return "Other"
        mapping = {
            "ai": "AI",
            "tech": "Tech",
            "deal": "Deal",
            "deals": "Deal",
            "crypto": "Crypto",
            "mmo": "MMO",
            "other": "Other",
        }
        return mapping.get(value.strip().lower(), "Other")


@dataclass(slots=True)
class SourceRecord:
    """Database record for a monitored source."""

    id: int
    type: SourceType
    identifier: str
    title: str
    poll_interval_min: int
    last_etag: str | None
    last_modified: str | None
    last_polled_at: str | None
    last_error: str | None
    enabled: bool
    created_at: str
    priority: int = 1
    preferred_thread_id: int | None = None
    rule_mode: str = ""
    rule_action: str = ""
    rule_reason: str = ""
    rule_stage: str = ""
    ocr_used: bool = False
    ocr_lang: str = ""
    ocr_chars: int = 0
    ocr_ms: int = 0
    ocr_empty: bool = False
    preferred_label: str = ""


class WatchRuleProfile(BaseModel):
    """LLM-compiled multi-language rule profile cached on a watch_items row."""

    strong_phrases: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    signals: list[str] = Field(default_factory=list)
    exclude_terms: list[str] = Field(default_factory=list)
    generated_by: str = ""

    @field_validator("strong_phrases", "entities", "signals", "exclude_terms", mode="before")
    @classmethod
    def _coerce_term_list(cls, value: Any) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(x).strip() for x in value if x is not None and str(x).strip()]
        cleaned = str(value).strip()
        return [cleaned] if cleaned else []

    @field_validator("generated_by", mode="before")
    @classmethod
    def _coerce_generated_by(cls, value: Any) -> str:
        if value is None:
            return ""
        return str(value).strip()

    def is_usable(self) -> bool:
        """Return True when the compiled profile has enough positive signals to match posts."""
        return bool(self.strong_phrases or (self.entities and self.signals))


@dataclass(slots=True)
class TriageKeepItem:
    """Single item selected by Stage-1 batch triage to proceed to Detail analysis."""

    index: int
    slugs: list[str] = field(default_factory=list)
    reason: str = ""


@dataclass(slots=True)
class BatchTriageResult:
    """Outcome from Stage-1 AI batch triage screening."""

    kept: dict[int, TriageKeepItem] = field(default_factory=dict)
    attempts: list[Any] = field(default_factory=list)
    model: str = ""
    start_ns: int = 0
    end_ns: int = 0


@dataclass(slots=True)
class WatchItemRecord:
    """Database record for an active/paused user interest item."""

    id: int
    slug: str
    name: str
    description: str
    exclude_rules: str
    negative_examples: list[str] = field(default_factory=list)
    status: WatchStatus = "active"
    target_thread_id: int | None = None
    created_at: str = ""
    rule_profile: WatchRuleProfile | None = None


@dataclass(slots=True)
class PostRecord:
    """Database record for an analyzed or cold-start-tracked post."""

    id: int
    source_id: int
    external_id: str
    raw_url: str
    canonical_url: str
    title_hash: str
    raw_title: str
    title_vi: str
    summary_vi: str
    broad_category: str
    matched_watch_slugs: list[str]
    relevance_score: int
    importance_score: int
    delivery_status: str
    digest_sent_at: str | None
    created_at: str
    source_name: str = ""
    rule_action: str = ""
    rule_reason: str = ""
    rule_stage: str = ""
