"""AI analysis backend (Google Gemini primary, OpenAI-compatible fallback)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from loguru import logger
from openai import (
    APIConnectionError,
    APITimeoutError,
    AsyncOpenAI,
    AuthenticationError,
    InternalServerError,
)

from app.config import Settings, clean_model_id, needs_kado_safety_identifier
from app.models.schemas import (
    AIAnalysisResult,
    BatchTriageResult,
    RawPost,
    TriageKeepItem,
    WatchItemRecord,
)
from app.observability import (
    AttemptRecord,
    RadarTracer,
    extract_gemini_usage,
    extract_openai_usage,
    normalize_host,
)
from app.time_utils import format_utc7

if TYPE_CHECKING:
    from app.repositories.settings_repo import SettingsRepository
    from app.repositories.usage_repo import UsageRepository

_T = TypeVar("_T")


class BudgetExceededError(RuntimeError):
    """Raised when the daily AI token/request budget cap blocks further calls."""


async def _record_usage_attempt_safely(
    usage_repo: UsageRepository | None,
    *,
    source_name: str,
    external_id: str,
    attempt: AttemptRecord,
    relevance_score: int | None = None,
    matched_watch_count: int = 0,
) -> None:
    """Persist one physical LLM API call attempt without letting telemetry fail the caller."""
    if usage_repo is None:
        return
    try:
        await usage_repo.record_call(
            source_name=source_name,
            post_external_id=external_id,
            provider_label=attempt.provider_label,
            host=attempt.host,
            model=attempt.model,
            response_model=attempt.response_model,
            input_tokens=attempt.input_tokens,
            output_tokens=attempt.output_tokens,
            cache_read_tokens=attempt.cache_read_tokens,
            reasoning_tokens=attempt.reasoning_tokens,
            total_tokens=attempt.total_tokens,
            duration_ms=attempt.duration_ms,
            status=attempt.status,
            status_code=attempt.status_code,
            error_type=attempt.error_type,
            error_preview=attempt.error_preview,
            relevance_score=relevance_score,
            matched_watch_count=matched_watch_count,
            is_fallback=attempt.is_fallback,
        )
    except Exception as exc:
        logger.debug("UsageRepository.record_call ignored: {}", exc)


async def _record_attempt_safely(
    usage_repo: UsageRepository | None,
    post: RawPost,
    attempt: AttemptRecord,
    result: AIAnalysisResult | None = None,
) -> None:
    """Persist one physical LLM API call attempt for a RawPost."""
    await _record_usage_attempt_safely(
        usage_repo,
        source_name=post.source_name,
        external_id=post.external_id,
        attempt=attempt,
        relevance_score=result.relevance_score if result is not None else None,
        matched_watch_count=len(result.matched_watch_slugs) if result is not None else 0,
    )


class AIAnalyzerProtocol(Protocol):
    """Interface implemented by AI backends and test fakes."""

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        ...


def build_system_prompt(watch_items: list[WatchItemRecord]) -> str:
    """Build dynamic system instructions embedding user's active Watchlist profiles."""
    if watch_items:
        watch_blocks: list[str] = []
        for item in watch_items:
            block = [
                f"- slug: `{item.slug}` | Tên: {item.name} | Trạng thái: {item.status}",
                f"  Mô tả quan tâm: {item.description}",
            ]
            if item.exclude_rules:
                block.append(f"  Quy tắc loại trừ: {item.exclude_rules}")
            if item.negative_examples:
                examples = "; ".join(item.negative_examples[-8:])
                block.append(
                    f"  Các bài user từng đánh dấu KHÔNG PHÙ HỢP (tránh chọn nhầm): {examples}"
                )
            watch_blocks.append("\n".join(block))
        watch_section = "\n".join(watch_blocks)
    else:
        watch_section = "(Hiện chưa có mục Watchlist nào đang bật.)"

    return (
        "Bạn là trợ lý săn tin công nghệ, AI, việc làm IT (tuyển dụng), săn deal và VPS/Cloud chuyên nghiệp.\n"
        "Nhiệm vụ của bạn cho mỗi bài viết:\n"
        "1. Phát hiện spam, quảng cáo rác, lừa đảo, cá độ (`is_spam_or_ad = true`). "
        "Lưu ý quan trọng: các bài chia sẻ deal thật, mã giảm giá hợp lệ, gói miễn phí (free tier), "
        "tặng API credit, VPS miễn phí hoặc tin tuyển dụng IT thật khớp Watchlist KHÔNG phải spam/quảng cáo rác — PHẢI đặt `is_spam_or_ad = false`.\n"
        "2. Phân loại chủ đề lớn (`broad_category`): AI, Tech, Deal, Crypto, MMO, hoặc Other.\n"
        "3. Đối chiếu bài viết với danh sách WATCHLIST (nhu cầu hiện tại của người dùng) bên dưới:\n"
        f"{watch_section}\n\n"
        "Quy tắc chấm điểm Watchlist (bắt buộc tuân thủ):\n"
        "- Chỉ đưa các `slug` có thật trong danh sách WATCHLIST ở trên vào `matched_watch_slugs`; "
        'TUYỆT ĐỐI KHÔNG tự bịa slug (ví dụ: không dùng "deal_info", "crypto") và không nhồi nhét nhiều slug không liên quan.\n'
        "- Nếu bài viết vi phạm `Quy tắc loại trừ` hoặc khớp các ví dụ không phù hợp: đặt `matched_watch_slugs = []` và `relevance_score` từ 1 đến 4.\n"
        "- Với các Watchlist săn deal/credit/VPS: nếu bài chỉ là tin ra mắt model mới, quantization/chạy model local, benchmark, đánh giá/ý kiến cá nhân hay tin công nghệ chung không có ưu đãi/gói miễn phí/credit: đặt `matched_watch_slugs = []` và `relevance_score` từ 1 đến 4.\n"
        "- Với các Watchlist tuyển dụng (job): kiểm tra chặt 3 điều kiện (1) vai trò & tech stack khớp, (2) cấp bậc phù hợp Junior–Middle (2–4 năm kinh nghiệm; loại bỏ Intern, Fresher, Senior >=5 năm trở lên nếu không mở cho Middle, Lead, Architect, Manager), và (3) địa điểm Onsite/Hybrid tại Hà Nội / Bắc Ninh hoặc Remote VN/Global (loại bỏ Onsite ngoài Hà Nội / Bắc Ninh hoặc Remote khóa riêng US/EU/Ấn Độ).\n"
        "- `relevance_score` (1-10): 9-10 nếu trúng đích nhu cầu Watchlist và không vi phạm loại trừ, "
        "6-8 nếu liên quan gián tiếp hoặc thiếu vài chi tiết nhưng đáng cân nhắc, 1-4 nếu không khớp hoặc vi phạm loại trừ.\n"
        "- `importance_score` (1-10): độ giá trị chung của tin tức.\n"
        "- Dịch và tóm tắt sang tiếng Việt có dấu tự nhiên, trung thực với nội dung bài gốc (`title_vi`, `summary_vi` 2-4 gạch đầu dòng bắt đầu bằng '• '). "
        "Nếu là tin tuyển dụng, tóm tắt gọn: vị trí & công ty, tech stack chính, địa điểm/hình thức (Hà Nội / Bắc Ninh / Remote), mức kinh nghiệm/lương (nếu có) và cách ứng tuyển. "
        "KHÔNG chèn tên Watchlist vào `title_vi`. Giữ nguyên thuật ngữ chuyên ngành (VPS, LLM, API credit, Oracle Cloud, Promo code, Spring Boot, FastAPI, .NET...).\n"
        "- Nếu bài có khuyến mãi, gói miễn phí, coupon, giá ưu đãi hoặc tặng credit: điền `deal_info` "
        "(offer, promo_code, expires_at, action_url). Nếu không phải deal (kể cả tin tuyển dụng), để `deal_info` là null.\n"
        "- Mọi mốc thời gian hoặc hạn chót (`expires_at`) nếu có giờ cụ thể thì quy đổi/ghi theo múi giờ Việt Nam (UTC+7)."
    )


def build_user_prompt(post: RawPost) -> str:
    """Format RawPost content into user prompt text."""
    body = post.content.strip()[:2500]
    return (
        f"Nguon: {post.source_name} ({post.source_type})\n"
        f"URL: {post.url or 'khong co'}\n"
        f"Thoi gian dang (UTC+7): {format_utc7(post.published_at)}\n"
        f"Tieu de goc: {post.title or '(khong co)'}\n"
        f"Noi dung:\n{body or '(khong co noi dung chu)'}"
    )


def _collapse_ws(text: str, limit: int) -> str:
    cleaned = re.sub(r"\s+", " ", (text or "").strip())
    return cleaned[:limit]


def build_triage_system_prompt(watch_items: list[WatchItemRecord]) -> str:
    """Build a compact Stage-1 system prompt for multi-post batch screening."""
    if watch_items:
        watch_lines = []
        for item in watch_items:
            desc = _collapse_ws(item.description, 160)
            line = f"- `{item.slug}` ({item.name}): {desc}"
            if item.exclude_rules:
                line += f" | Loại trừ: {_collapse_ws(item.exclude_rules, 100)}"
            watch_lines.append(line)
        watch_block = "\n".join(watch_lines)
    else:
        watch_block = "(Chưa có Watchlist nào.)"

    return (
        "Bạn là bộ sàng lọc tầng 1 (Batch Triage) cho hệ thống săn tin AI, Tuyển dụng IT, Free VPS/Cloud và Deal.\n"
        "Mục tiêu: Đọc danh sách bài viết đánh số [0], [1], ... và CHỈ giữ lại các bài có khả năng khớp WATCHLIST "
        "(deal/credit/free tier/promo giá trị HOẶC tin tuyển dụng khớp stack, level Junior–Middle và địa điểm Hà Nội / Bắc Ninh / Remote).\n"
        "WATCHLIST:\n"
        f"{watch_block}\n\n"
        "Quy tắc:\n"
        "- Chỉ xuất các bài ĐƯỢC GIỮ; bài tin tức chung/benchmark/drama/rác không khớp hoặc sai level/sai khu vực thì BỎ QUA không cần liệt kê.\n"
        "- Ưu tiên giữ Recall: nếu còn phân vân ranh giới (VD tiếng lóng, viết tắt, deal ẩn ý, hoặc tin tuyển dụng chưa ghi rõ hết thông tin) hãy GIỮ lại để AI tầng 2 chấm kỹ.\n"
        "- Chỉ dùng slug có thật trong WATCHLIST trên.\n"
        'Trả về DUY NHẤT JSON: {"keep": [{"i": 0, "slugs": ["slug"], "reason": "lý do ngắn <=12 từ"}]}'
    )


def build_triage_user_prompt(posts: list[RawPost], preview_chars: int = 240) -> str:
    """Format a compact numbered list of posts for Stage-1 batch triage."""
    lines: list[str] = []
    cap = max(80, preview_chars)
    for idx, post in enumerate(posts):
        title = _collapse_ws(post.title, 160) or "(no title)"
        body = _collapse_ws(post.content, cap)
        url = _collapse_ws(post.url, 120)
        lines.append(
            f"[{idx}] src={_collapse_ws(post.source_name, 40)} | title={title} | preview={body or '-'} | url={url or '-'}"
        )
    return "\n".join(lines)


def _parse_json_dict(payload: str) -> dict[str, Any]:
    parsed = json.loads(payload)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


_COMPACT_JSON_SPEC = (
    '{"is_spam_or_ad": false, "broad_category": "AI|Tech|Deal|Crypto|MMO|Other", '
    '"matched_watch_slugs": ["slug"], "relevance_score": 1-10, "importance_score": 1-10, '
    '"match_reason": "string", "title_vi": "Tiêu đề tiếng Việt", '
    '"summary_vi": "• Ý 1\\n• Ý 2", '
    '"deal_info": null | {"offer": "...", "promo_code": "...", "expires_at": "...", "action_url": "..."}, '
    '"tags": ["#Tag"]}'
)


def classify_quota_error(exc: Exception) -> tuple[bool, bool]:
    """Return (is_rate_or_quota_limit, is_hard_quota_exhausted)."""
    msg = str(exc).lower()
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    is_402 = (
        status_code == 402
        or "error code: 402" in msg
        or "free tier daily limit" in msg
        or "daily limit reached" in msg
        or "payment required" in msg
        or "insufficient credits" in msg
    )
    is_429 = (
        is_402
        or status_code == 429
        or "429" in msg
        or "rate limit" in msg
        or "too many requests" in msg
        or "resource_exhausted" in msg
        or "exceeded your current quota" in msg
    )
    is_hard_quota = (
        is_402
        or "exceeded your current quota" in msg
        or "check your plan and billing" in msg
        or "daily" in msg
    )
    return is_429, is_hard_quota


def _is_transient_server_error(exc: Exception) -> bool:
    """Return True for network/timeout/5xx upstream failures eligible for short cooldown."""
    if isinstance(exc, (TimeoutError, APITimeoutError, APIConnectionError, InternalServerError)):
        return True
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status_code, int) and status_code >= 500:
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "timed out",
            "timeout",
            "error code: 520",
            "error code: 521",
            "error code: 502",
            "error code: 503",
            "error code: 504",
        )
    )


def _select_active_models(
    candidates: list[str], cooldown_until: dict[str, float]
) -> list[str]:
    """Return ready models not in cooldown, or only the soonest-recovering probe model."""
    now = time.monotonic()
    ready = [m for m in candidates if now >= cooldown_until.get(m, 0.0)]
    if ready:
        return ready
    return [min(candidates, key=lambda m: cooldown_until.get(m, 0.0))]


def _record_model_failure(
    backend_name: str,
    model_name: str,
    exc: Exception,
    cooldown_until: dict[str, float],
    quota_cooldown_sec: float,
) -> bool:
    """Apply per-model 429/402 cooldown when quota/rate limited and log fallback warning."""
    is_429, is_hard_quota = classify_quota_error(exc)
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if is_429 and quota_cooldown_sec > 0:
        msg_compact = str(exc).replace(" ", "").lower()
        if (
            status_code == 402
            or "errorcode:402" in msg_compact
            or "perday" in msg_compact
            or "daily" in msg_compact
            or "dailylimit" in msg_compact
        ):
            cd = max(quota_cooldown_sec, 7200.0)
        elif is_hard_quota:
            cd = quota_cooldown_sec
        else:
            cd = min(90.0, quota_cooldown_sec)
        cooldown_until[model_name] = time.monotonic() + cd
        logger.warning(
            "{} model '{}' hit quota/rate limit ({}); cooling down for {}s...",
            backend_name,
            model_name,
            str(exc)[:140],
            int(cd),
        )
        return True
    logger.warning(
        "{} model '{}' failed ({}: {}); trying fallback model...",
        backend_name,
        model_name,
        type(exc).__name__,
        str(exc)[:180],
    )
    return False


_GEMINI_FALLBACK_MODELS = (
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
)


class GeminiBackend:
    """Google Gemini Structured Output backend via official google-genai SDK."""

    def __init__(
        self,
        api_key: str,
        model: str,
        quota_cooldown_sec: float = 600.0,
        usage_repo: UsageRepository | None = None,
        tracer: RadarTracer | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("GEMINI_API_KEY chua duoc cau hinh.")
        # Fail fast on 429/503 per model so fallback switches immediately instead of waiting on SDK retries.
        self.client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                retry_options=types.HttpRetryOptions(attempts=1)
            ),
        )
        self.model = model
        self.quota_cooldown_sec = quota_cooldown_sec
        self._cooldown_until: dict[str, float] = {}
        self._transient_failures: dict[str, int] = {}
        self._usage_repo = usage_repo
        self._tracer = tracer

    def _candidate_models(self) -> list[str]:
        candidates = [self.model, *_GEMINI_FALLBACK_MODELS]
        seen: set[str] = set()
        ordered: list[str] = []
        for m in candidates:
            cleaned = m.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
        return ordered

    def _active_candidate_models(self) -> list[str]:
        return _select_active_models(self._candidate_models(), self._cooldown_until)

    async def _run_gemini_chain(
        self,
        *,
        contents: list | str,
        config: types.GenerateContentConfig,
        source_name: str,
        external_id: str,
        parse_response: Callable[[Any], _T],
        score_fn: Callable[[_T], tuple[int | None, int]] | None = None,
        attempts_out: list[AttemptRecord] | None = None,
    ) -> tuple[_T, str]:
        attempts = attempts_out if attempts_out is not None else []
        last_exc: Exception | None = None
        for idx, model_name in enumerate(self._active_candidate_models()):
            attempt_start_ns = time.time_ns()
            mono_start = time.monotonic()
            usage_info: dict[str, int | str] = {}
            try:
                response = await self.client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                usage_info = extract_gemini_usage(response)
                result = parse_response(response)
                self._cooldown_until.pop(model_name, None)
                end_ns = time.time_ns()
                rec = AttemptRecord(
                    provider_label="Gemini",
                    host="generativelanguage.googleapis.com",
                    model=model_name,
                    response_model=str(usage_info.get("response_model") or model_name),
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    input_tokens=int(usage_info.get("input_tokens", 0)),
                    output_tokens=int(usage_info.get("output_tokens", 0)),
                    cache_read_tokens=int(usage_info.get("cache_read_tokens", 0)),
                    reasoning_tokens=int(usage_info.get("reasoning_tokens", 0)),
                    total_tokens=int(usage_info.get("total_tokens", 0)),
                    status="ok",
                    status_code=200,
                    is_fallback=idx > 0,
                )
                attempts.append(rec)
                rel_score, match_cnt = score_fn(result) if score_fn is not None else (None, 0)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                    relevance_score=rel_score,
                    matched_watch_count=match_cnt,
                )
                return result, model_name
            except genai_errors.APIError as exc:
                last_exc = exc
                end_ns = time.time_ns()
                status_label = "rate_limit" if exc.code == 429 else "error"
                rec = AttemptRecord(
                    provider_label="Gemini",
                    host="generativelanguage.googleapis.com",
                    model=model_name,
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    status=status_label,
                    status_code=int(exc.code) if isinstance(exc.code, int) else None,
                    error_type=type(exc).__name__,
                    error_preview=str(exc)[:240],
                    is_fallback=idx > 0,
                )
                attempts.append(rec)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                )
                if exc.code in (404, 429, 503):
                    if exc.code == 429:
                        _record_model_failure(
                            "Gemini",
                            model_name,
                            exc,
                            self._cooldown_until,
                            self.quota_cooldown_sec,
                        )
                    else:
                        logger.warning(
                            "Gemini model '{}' unavailable (HTTP {}); trying fallback model...",
                            model_name,
                            exc.code,
                        )
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                end_ns = time.time_ns()
                rec = AttemptRecord(
                    provider_label="Gemini",
                    host="generativelanguage.googleapis.com",
                    model=model_name,
                    response_model=str(usage_info.get("response_model") or ""),
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    input_tokens=int(usage_info.get("input_tokens", 0)),
                    output_tokens=int(usage_info.get("output_tokens", 0)),
                    cache_read_tokens=int(usage_info.get("cache_read_tokens", 0)),
                    reasoning_tokens=int(usage_info.get("reasoning_tokens", 0)),
                    total_tokens=int(usage_info.get("total_tokens", 0)),
                    status="error",
                    error_type=type(exc).__name__,
                    error_preview=str(exc)[:240],
                    is_fallback=idx > 0,
                )
                attempts.append(rec)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                )
                raise

        assert last_exc is not None
        raise last_exc

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        source_name: str,
        external_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        timeout: float = 45.0,
    ) -> tuple[dict[str, Any], str, list[AttemptRecord]]:
        del timeout
        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            temperature=temperature,
            max_output_tokens=max_tokens,
        )
        attempts: list[AttemptRecord] = []

        def _parse(resp: Any) -> dict[str, Any]:
            if not getattr(resp, "text", None):
                raise RuntimeError("Gemini tra ve JSON rong.")
            return _parse_json_dict(extract_json_payload(resp.text))

        parsed, model_name = await self._run_gemini_chain(
            contents=user_prompt,
            config=config,
            source_name=source_name,
            external_id=external_id,
            parse_response=_parse,
            attempts_out=attempts,
        )
        return parsed, model_name, attempts

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        system_prompt = build_system_prompt(watch_items)
        user_prompt = build_user_prompt(post)

        contents: list | str = user_prompt
        if len(post.content.strip()) < 80 and post.media_paths:
            parts: list = [user_prompt]
            for path_str in post.media_paths[:2]:
                p = Path(path_str)
                if p.exists():
                    parts.append(
                        types.Part.from_bytes(
                            data=p.read_bytes(),
                            mime_type="image/jpeg",
                        )
                    )
            contents = parts

        config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            response_mime_type="application/json",
            response_schema=AIAnalysisResult,
            temperature=0.2,
        )

        def _parse_analysis(resp: Any) -> AIAnalysisResult:
            if isinstance(getattr(resp, "parsed", None), AIAnalysisResult):
                return resp.parsed
            if getattr(resp, "text", None):
                return AIAnalysisResult.model_validate_json(resp.text)
            raise RuntimeError("Gemini tra ve ket qua rong.")

        post_start_ns = time.time_ns()
        attempts: list[AttemptRecord] = []
        try:
            result, _ = await self._run_gemini_chain(
                contents=contents,
                config=config,
                source_name=post.source_name,
                external_id=post.external_id,
                parse_response=_parse_analysis,
                score_fn=lambda r: (r.relevance_score, len(r.matched_watch_slugs)),
                attempts_out=attempts,
            )
            if self._tracer is not None:
                self._tracer.emit_post_trace(
                    post,
                    attempts,
                    result=result,
                    start_ns=post_start_ns,
                    end_ns=attempts[-1].end_ns if attempts else time.time_ns(),
                )
            return result
        except Exception as exc:
            if self._tracer is not None:
                self._tracer.emit_post_trace(
                    post,
                    attempts,
                    final_error=exc,
                    start_ns=post_start_ns,
                    end_ns=time.time_ns(),
                )
            raise


_DEFAULT_KADO_SAFETY_ID = hashlib.sha256(b"telegram-news-radar:kado:v1").hexdigest()


@dataclass(frozen=True)
class OpenAIEndpointSpec:
    """Single OpenAI-compatible endpoint + model slot in a failover chain."""

    base_url: str | None
    api_key: str
    model: str
    label: str = "OpenAI/9router"
    safety_identifier: str = ""

    @property
    def normalized_base_url(self) -> str | None:
        cleaned = (self.base_url or "").strip().rstrip("/")
        return cleaned or None

    @property
    def key(self) -> str:
        return f"{self.normalized_base_url or 'openai'}::{self.model}"

    @property
    def auth_scope(self) -> tuple[str, ...]:
        if normalize_host(self.normalized_base_url) == "9router" and "/" in self.model:
            return ("9router", self.model.split("/", 1)[0].lower(), self.api_key)
        return ((self.normalized_base_url or "openai").lower(), self.api_key)


def build_openai_endpoints(settings: Settings) -> list[OpenAIEndpointSpec]:
    """Build ordered, deduplicated OpenAI-compatible endpoints from Settings."""
    optional_tiers = (
        ("LLM_BASE_URL/LLM_MODEL", "LLM_API_KEY", settings.llm_base_url, settings.llm_model, settings.llm_api_key),
        (
            "LLM_FALLBACK_BASE_URL/LLM_FALLBACK_MODEL",
            "LLM_FALLBACK_API_KEY",
            settings.llm_fallback_base_url,
            settings.llm_fallback_model,
            settings.llm_fallback_api_key,
        ),
        (
            "LLM_FALLBACK2_BASE_URL/LLM_FALLBACK2_MODEL",
            "LLM_FALLBACK2_API_KEY",
            settings.llm_fallback2_base_url,
            settings.llm_fallback2_model,
            settings.llm_fallback2_api_key,
        ),
    )
    for cfg_label, key_name, base_url, model, api_key in optional_tiers:
        if base_url and model.strip() and not api_key.strip():
            logger.warning(
                "{} configured ({}), skipping because {} is empty.",
                cfg_label,
                model.strip(),
                key_name,
            )
    if not settings.openai_api_key.strip() and (
        settings.openai_model.strip() or settings.openai_fallback_models
    ):
        logger.warning(
            "OPENAI_MODEL/OPENAI_FALLBACK_MODELS configured, skipping because OPENAI_API_KEY is empty."
        )

    custom_sid = settings.llm_safety_identifier.strip() or _DEFAULT_KADO_SAFETY_ID
    return [
        OpenAIEndpointSpec(
            base_url=base_url,
            api_key=api_key,
            model=model,
            label=label,
            safety_identifier=(custom_sid if needs_kado_safety_identifier(base_url, model) else ""),
        )
        for base_url, api_key, model, label in settings.iter_openai_endpoint_specs(
            include_unkeyed=False
        )
    ]


_UNQUOTED_TAG_MISSING_OPEN_RE = re.compile(
    r'([\[,]\s*)(#[A-Za-z0-9_\u00C0-\u024F\u1E00-\u1EFF-]+)"'
)
_UNQUOTED_TAG_BOTH_RE = re.compile(
    r'([\[,]\s*)(#[A-Za-z0-9_\u00C0-\u024F\u1E00-\u1EFF-]+)(?=\s*[,\]])'
)
_UNQUOTED_TAG_MISSING_CLOSE_RE = re.compile(
    r'([\[,]\s*")(#[A-Za-z0-9_\u00C0-\u024F\u1E00-\u1EFF-]+)(?=\s*[,\]])'
)


def _repair_unquoted_json_hashtags(text: str) -> str:
    """Quote unquoted `#Tag` items occasionally emitted by weaker JSON models."""
    repaired = _UNQUOTED_TAG_MISSING_OPEN_RE.sub(r'\1"\2"', text)
    repaired = _UNQUOTED_TAG_MISSING_CLOSE_RE.sub(r'\1\2"', repaired)
    return _UNQUOTED_TAG_BOTH_RE.sub(r'\1"\2"', repaired)


def _decode_first_json_object(text: str, decoder: json.JSONDecoder) -> str | None:
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                return json.dumps(obj, ensure_ascii=False)
        except json.JSONDecodeError:
            pass
        start = text.find("{", start + 1)
    return None


def extract_json_payload(raw_text: str) -> str:
    """Strip <think> tags, fenced blocks, trailing text, and decode first JSON object."""
    cleaned = re.sub(
        r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE
    ).strip()
    decoder = json.JSONDecoder(strict=False)
    fenced = re.search(
        r"```(?:json)?\s*(.*?)\s*```",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    candidates = [fenced.group(1).strip(), cleaned] if fenced else [cleaned]
    for candidate in candidates:
        decoded = _decode_first_json_object(candidate, decoder)
        if decoded is not None:
            return decoded
    for candidate in candidates:
        repaired = _repair_unquoted_json_hashtags(candidate)
        if repaired != candidate:
            decoded = _decode_first_json_object(repaired, decoder)
            if decoded is not None:
                return decoded
    start = candidates[0].find("{")
    end = candidates[0].rfind("}")
    if start != -1 and end > start:
        return candidates[0][start : end + 1]
    return candidates[0]


class OpenAIBackend:
    """OpenAI-compatible JSON backend (xKiro, Synap402, 9router, OpenRouter, DeepSeek, OpenAI)."""

    def __init__(
        self,
        api_key: str = "",
        model: str = "",
        base_url: str | None = None,
        fallback_models: list[str] | None = None,
        client: AsyncOpenAI | None = None,
        quota_cooldown_sec: float = 600.0,
        endpoints: list[OpenAIEndpointSpec] | None = None,
        client_factory: Callable[[str, str | None], AsyncOpenAI] | None = None,
        usage_repo: UsageRepository | None = None,
        tracer: RadarTracer | None = None,
    ) -> None:
        ordered: list[OpenAIEndpointSpec] = []
        seen_keys: set[str] = set()

        if endpoints is not None:
            for spec in endpoints:
                cleaned_model = clean_model_id(spec.model)
                cleaned_key = spec.api_key.strip()
                if not cleaned_model or (client is None and not cleaned_key):
                    continue
                normalized = OpenAIEndpointSpec(
                    base_url=spec.normalized_base_url,
                    api_key=cleaned_key,
                    model=cleaned_model,
                    label=spec.label,
                    safety_identifier=(
                        spec.safety_identifier.strip()
                        or (
                            _DEFAULT_KADO_SAFETY_ID
                            if needs_kado_safety_identifier(spec.normalized_base_url, cleaned_model)
                            else ""
                        )
                    ),
                )
                if normalized.key not in seen_keys:
                    seen_keys.add(normalized.key)
                    ordered.append(normalized)
            if not ordered:
                raise ValueError("Chua co endpoint/API key hop le cho OpenAIBackend.")
        else:
            if client is None and not api_key.strip():
                raise ValueError("OPENAI_API_KEY chua duoc cau hinh.")
            for raw_model in [model, *(fallback_models or [])]:
                cleaned_model = clean_model_id(raw_model)
                if not cleaned_model:
                    continue
                normalized = OpenAIEndpointSpec(
                    base_url=base_url,
                    api_key=api_key.strip(),
                    model=cleaned_model,
                    label="OpenAI/9router",
                    safety_identifier=(
                        _DEFAULT_KADO_SAFETY_ID
                        if needs_kado_safety_identifier(base_url, cleaned_model)
                        else ""
                    ),
                )
                if normalized.key not in seen_keys:
                    seen_keys.add(normalized.key)
                    ordered.append(normalized)
            if not ordered:
                raise ValueError("OPENAI_MODEL chua duoc cau hinh.")

        self._endpoints = ordered
        self._injected_client = client
        self._client_factory = client_factory
        self._clients: dict[tuple[str | None, str], AsyncOpenAI] = {}
        if client is not None:
            self.client = client
        self.quota_cooldown_sec = quota_cooldown_sec
        self._cooldown_until: dict[str, float] = {}
        self._transient_failures: dict[str, int] = {}
        self._usage_repo = usage_repo
        self._tracer = tracer

    def _get_client(self, spec: OpenAIEndpointSpec) -> AsyncOpenAI:
        if self._injected_client is not None:
            return self._injected_client
        cache_key = (spec.normalized_base_url, spec.api_key)
        existing = self._clients.get(cache_key)
        if existing is None:
            if self._client_factory is not None:
                existing = self._client_factory(spec.api_key, spec.normalized_base_url)
            else:
                existing = AsyncOpenAI(
                    api_key=spec.api_key,
                    base_url=spec.normalized_base_url,
                    max_retries=0,
                )
            self._clients[cache_key] = existing
        return existing

    def _candidate_models(self) -> list[str]:
        return [spec.key for spec in self._endpoints]

    def _active_endpoints(self) -> list[OpenAIEndpointSpec]:
        spec_by_key = {spec.key: spec for spec in self._endpoints}
        active_keys = _select_active_models(list(spec_by_key.keys()), self._cooldown_until)
        return [spec_by_key[key] for key in active_keys]

    async def _run_openai_chain(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        source_name: str,
        external_id: str,
        parse_payload: Callable[[str], _T],
        max_tokens: int = 1536,
        temperature: float = 0.2,
        timeout: float = 45.0,
        score_fn: Callable[[_T], tuple[int | None, int]] | None = None,
        attempts_out: list[AttemptRecord] | None = None,
    ) -> tuple[_T, OpenAIEndpointSpec]:
        attempts = attempts_out if attempts_out is not None else []
        failed_auth_scopes: set[tuple[str, ...]] = set()
        has_multiple_auth_scopes = len({s.auth_scope for s in self._endpoints}) > 1
        last_exc: Exception | None = None
        for spec in self._active_endpoints():
            if spec.auth_scope in failed_auth_scopes:
                continue
            client = self._get_client(spec)
            attempt_start_ns = time.time_ns()
            mono_start = time.monotonic()
            is_fallback = len(attempts) > 0
            host = normalize_host(spec.normalized_base_url, spec.label)
            usage_info: dict[str, int | str] = {}
            got_response = False
            try:
                create_kwargs: dict[str, Any] = {
                    "model": spec.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": temperature,
                    "max_tokens": max_tokens,
                    "timeout": timeout,
                }
                if spec.safety_identifier:
                    create_kwargs["extra_body"] = {"safety_identifier": spec.safety_identifier}
                resp = await client.chat.completions.create(**create_kwargs)
                got_response = True
                usage_info = extract_openai_usage(resp)
                raw_content = resp.choices[0].message.content or ""
                payload = extract_json_payload(raw_content)
                result = parse_payload(payload)
                self._cooldown_until.pop(spec.key, None)
                self._transient_failures.pop(spec.key, None)
                end_ns = time.time_ns()
                rec = AttemptRecord(
                    provider_label=spec.label,
                    host=host,
                    model=spec.model,
                    response_model=str(usage_info.get("response_model") or spec.model),
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    input_tokens=int(usage_info.get("input_tokens", 0)),
                    output_tokens=int(usage_info.get("output_tokens", 0)),
                    cache_read_tokens=int(usage_info.get("cache_read_tokens", 0)),
                    reasoning_tokens=int(usage_info.get("reasoning_tokens", 0)),
                    total_tokens=int(usage_info.get("total_tokens", 0)),
                    status="ok",
                    status_code=200,
                    is_fallback=is_fallback,
                )
                attempts.append(rec)
                rel_score, match_cnt = score_fn(result) if score_fn is not None else (None, 0)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                    relevance_score=rel_score,
                    matched_watch_count=match_cnt,
                )
                return result, spec
            except AuthenticationError as exc:
                last_exc = exc
                end_ns = time.time_ns()
                rec = AttemptRecord(
                    provider_label=spec.label,
                    host=host,
                    model=spec.model,
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    status="auth_error",
                    status_code=getattr(exc, "status_code", 401),
                    error_type=type(exc).__name__,
                    error_preview=str(exc)[:240],
                    is_fallback=is_fallback,
                )
                attempts.append(rec)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                )
                failed_auth_scopes.add(spec.auth_scope)
                if has_multiple_auth_scopes and self.quota_cooldown_sec > 0:
                    until = time.monotonic() + max(self.quota_cooldown_sec, 3600.0)
                    for candidate in self._endpoints:
                        if candidate.auth_scope == spec.auth_scope:
                            self._cooldown_until[candidate.key] = until
                logger.warning(
                    "{} endpoint '{}' failed authentication; skipping credential scope...",
                    spec.label,
                    spec.key,
                )
                continue
            except Exception as exc:
                last_exc = exc
                end_ns = time.time_ns()
                is_429, _ = classify_quota_error(exc)
                raw_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
                status_code = 200 if (got_response and raw_code is None) else (int(raw_code) if isinstance(raw_code, int) else None)
                rec = AttemptRecord(
                    provider_label=spec.label,
                    host=host,
                    model=spec.model,
                    response_model=str(usage_info.get("response_model") or ""),
                    start_ns=attempt_start_ns,
                    end_ns=end_ns,
                    duration_ms=int((time.monotonic() - mono_start) * 1000),
                    input_tokens=int(usage_info.get("input_tokens", 0)),
                    output_tokens=int(usage_info.get("output_tokens", 0)),
                    cache_read_tokens=int(usage_info.get("cache_read_tokens", 0)),
                    reasoning_tokens=int(usage_info.get("reasoning_tokens", 0)),
                    total_tokens=int(usage_info.get("total_tokens", 0)),
                    status="rate_limit" if is_429 else "error",
                    status_code=status_code,
                    error_type=type(exc).__name__,
                    error_preview=str(exc)[:240],
                    is_fallback=is_fallback,
                )
                attempts.append(rec)
                await _record_usage_attempt_safely(
                    self._usage_repo,
                    source_name=source_name,
                    external_id=external_id,
                    attempt=rec,
                )
                cooled_by_quota = _record_model_failure(
                    spec.label,
                    spec.key,
                    exc,
                    self._cooldown_until,
                    self.quota_cooldown_sec,
                )
                if not cooled_by_quota and _is_transient_server_error(exc):
                    fail_count = self._transient_failures.get(spec.key, 0) + 1
                    self._transient_failures[spec.key] = fail_count
                    if fail_count >= 2 and self.quota_cooldown_sec > 0:
                        cd = min(180.0, self.quota_cooldown_sec)
                        self._cooldown_until[spec.key] = time.monotonic() + cd
                        self._transient_failures.pop(spec.key, None)
                        logger.warning(
                            "{} model '{}' failed {} consecutive transient errors; cooling down for {}s...",
                            spec.label,
                            spec.key,
                            fail_count,
                            int(cd),
                        )
                continue

        assert last_exc is not None
        raise last_exc

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        source_name: str,
        external_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        timeout: float = 45.0,
    ) -> tuple[dict[str, Any], str, list[AttemptRecord]]:
        attempts: list[AttemptRecord] = []
        parsed, spec = await self._run_openai_chain(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            source_name=source_name,
            external_id=external_id,
            parse_payload=_parse_json_dict,
            max_tokens=max_tokens,
            temperature=temperature,
            timeout=timeout,
            attempts_out=attempts,
        )
        return parsed, spec.model, attempts

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        system_prompt = (
            f"{build_system_prompt(watch_items)}\n\n"
            "Trả về DUY NHẤT một JSON object hợp lệ đúng cấu trúc sau (không markdown):\n"
            f"{_COMPACT_JSON_SPEC}"
        )
        user_prompt = build_user_prompt(post)

        post_start_ns = time.time_ns()
        attempts: list[AttemptRecord] = []
        try:
            result, spec = await self._run_openai_chain(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                source_name=post.source_name,
                external_id=post.external_id,
                parse_payload=AIAnalysisResult.model_validate_json,
                max_tokens=1536,
                temperature=0.2,
                timeout=45.0,
                score_fn=lambda r: (r.relevance_score, len(r.matched_watch_slugs)),
                attempts_out=attempts,
            )
            if self._tracer is not None:
                self._tracer.emit_post_trace(
                    post,
                    attempts,
                    result=result,
                    start_ns=post_start_ns,
                    end_ns=attempts[-1].end_ns if attempts else time.time_ns(),
                )
            logger.info(
                "AI analyzed via {} [{}] -> rel={}/10, imp={}/10, slugs={}",
                spec.label,
                spec.model,
                result.relevance_score,
                result.importance_score,
                result.matched_watch_slugs,
            )
            return result
        except Exception as exc:
            if self._tracer is not None:
                self._tracer.emit_post_trace(
                    post,
                    attempts,
                    final_error=exc,
                    start_ns=post_start_ns,
                    end_ns=time.time_ns(),
                )
            raise


class AIProcessor:
    """Resilient AI analyzer with rate pacing, retries, budget guard, and tracing."""

    def __init__(
        self,
        settings: Settings,
        backend: AIAnalyzerProtocol | None = None,
        *,
        usage_repo: UsageRepository | None = None,
        settings_repo: SettingsRepository | None = None,
        tracer: RadarTracer | None = None,
    ) -> None:
        self.settings = settings
        self._backend = backend
        self._usage_repo = usage_repo
        self._settings_repo = settings_repo
        self._tracer = tracer
        self._pace_lock = asyncio.Lock()
        self._last_call_ts: float | None = None
        self._last_warn_msg: str = ""
        self._last_block_log_mono: float = 0.0

    def _get_backend(self) -> AIAnalyzerProtocol:
        if self._backend is not None:
            return self._backend
        if self.settings.ai_provider == "openai":
            self._backend = OpenAIBackend(
                endpoints=build_openai_endpoints(self.settings),
                quota_cooldown_sec=self.settings.ai_quota_cooldown_sec,
                usage_repo=self._usage_repo,
                tracer=self._tracer,
            )
        else:
            self._backend = GeminiBackend(
                api_key=self.settings.gemini_api_key,
                model=self.settings.gemini_model,
                quota_cooldown_sec=self.settings.ai_quota_cooldown_sec,
                usage_repo=self._usage_repo,
                tracer=self._tracer,
            )
        return self._backend

    async def _wait_for_slot(self) -> None:
        interval = self.settings.ai_min_interval_sec
        if interval <= 0:
            return
        async with self._pace_lock:
            now = time.monotonic()
            if self._last_call_ts is not None:
                wait_s = interval - (now - self._last_call_ts)
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
            self._last_call_ts = time.monotonic()

    async def _check_budget_gate(self) -> None:
        if self._usage_repo is None:
            return
        action, reason = await self._usage_repo.check_budget_gate(
            self.settings, self._settings_repo
        )
        if action == "block":
            now_m = time.monotonic()
            if now_m - self._last_block_log_mono >= 300.0:
                logger.warning("AI budget gate blocking call: {}", reason)
                self._last_block_log_mono = now_m
            raise BudgetExceededError(reason)
        if action == "warn" and reason and reason != self._last_warn_msg:
            logger.warning("{}", reason)
            self._last_warn_msg = reason

    async def _call_with_retry(
        self, fn: Callable[[], Awaitable[_T]], *, max_retries: int = 1
    ) -> _T:
        await self._check_budget_gate()
        last_exc: Exception | None = None
        total_attempts = 1 + max(0, max_retries)
        for attempt in range(total_attempts):
            await self._wait_for_slot()
            try:
                return await fn()
            except (AuthenticationError, BudgetExceededError):
                raise
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < total_attempts:
                    delay = 8.0 if self.settings.ai_min_interval_sec > 0 else 0.05
                    logger.warning(
                        "AI call failed (attempt {}/{}): {}. Retrying in {}s...",
                        attempt + 1,
                        total_attempts,
                        str(exc)[:180],
                        delay,
                    )
                    await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        backend = self._get_backend()
        return await self._call_with_retry(lambda: backend.analyze(post, watch_items), max_retries=1)

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        source_name: str,
        external_id: str,
        max_tokens: int = 1024,
        temperature: float = 0.1,
        timeout: float = 30.0,
        max_retries: int = 1,
    ) -> tuple[dict[str, Any], str, list[AttemptRecord]]:
        backend = self._get_backend()
        complete_fn = getattr(backend, "complete_json", None)
        if complete_fn is None:
            raise RuntimeError(
                f"Backend {type(backend).__name__} khong ho tro complete_json()."
            )
        return await self._call_with_retry(
            lambda: complete_fn(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                source_name=source_name,
                external_id=external_id,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=timeout,
            ),
            max_retries=max_retries,
        )

    async def triage_batch(
        self,
        posts: list[RawPost],
        watch_items: list[WatchItemRecord],
        *,
        preview_chars: int = 240,
    ) -> BatchTriageResult:
        """Screen a batch of candidate posts in one LLM call before running Detail analysis."""
        start_ns = time.time_ns()
        if not posts:
            return BatchTriageResult(kept={}, attempts=[], model="", start_ns=start_ns, end_ns=start_ns)

        system_prompt = build_triage_system_prompt(watch_items)
        user_prompt = build_triage_user_prompt(posts, preview_chars=preview_chars)
        parsed, model_name, attempts = await self.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            source_name="batch_triage",
            external_id=f"batch:{len(posts)}:{posts[0].external_id[:60]}",
            max_tokens=1024,
            temperature=0.1,
            max_retries=1,
        )

        raw_keep = parsed.get("keep")
        if not isinstance(raw_keep, list):
            raise ValueError("Invalid batch triage JSON: missing 'keep' list")

        valid_slugs = {w.slug for w in watch_items}
        kept: dict[int, TriageKeepItem] = {}
        for entry in raw_keep:
            if isinstance(entry, int):
                idx = entry
                slugs: list[str] = []
                reason = ""
            elif isinstance(entry, dict):
                raw_idx = entry.get("i") if "i" in entry else entry.get("index")
                try:
                    idx = int(raw_idx)  # type: ignore[arg-type]
                except (TypeError, ValueError):
                    continue
                raw_slugs = entry.get("slugs") or []
                if isinstance(raw_slugs, str):
                    raw_slugs = [raw_slugs]
                elif not isinstance(raw_slugs, list):
                    raw_slugs = []
                slugs = [
                    str(s).strip()
                    for s in raw_slugs
                    if str(s).strip() and (not valid_slugs or str(s).strip() in valid_slugs)
                ]
                reason = _collapse_ws(str(entry.get("reason") or ""), 120)
            else:
                continue

            if 0 <= idx < len(posts) and idx not in kept:
                kept[idx] = TriageKeepItem(index=idx, slugs=slugs, reason=reason)

        end_ns = attempts[-1].end_ns if attempts else time.time_ns()
        return BatchTriageResult(
            kept=kept,
            attempts=attempts,
            model=model_name,
            start_ns=start_ns,
            end_ns=end_ns,
        )
