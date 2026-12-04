"""AI analysis backend (Google Gemini primary, OpenAI-compatible fallback)."""

import asyncio
import json
from pathlib import Path
import re
import time
from typing import Protocol

from google import genai
from google.genai import errors as genai_errors
from google.genai import types
from loguru import logger
from openai import AsyncOpenAI, AuthenticationError

from app.config import Settings
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord
from app.time_utils import format_utc7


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
                f"- slug: `{item.slug}` | Ten: {item.name} | Trang thai: {item.status}",
                f"  Mo ta quan tam: {item.description}",
            ]
            if item.exclude_rules:
                block.append(f"  Quy tac loai tru: {item.exclude_rules}")
            if item.negative_examples:
                examples = "; ".join(item.negative_examples[-8:])
                block.append(f"  Cac bai user tung danh dau KHONG PHU HOP (tranh chon nham): {examples}")
            watch_blocks.append("\n".join(block))
        watch_section = "\n".join(watch_blocks)
    else:
        watch_section = "(Hien chua co muc Watchlist nao dang bat.)"

    return (
        "Ban la tro ly san tin cong nghe, AI, san deal va VPS/Cloud chuyen nghiep.\n"
        "Nhiem vu cua ban cho moi bai viet:\n"
        "1. Phat hien spam, quang cao rac, lua dao, ca do (is_spam_or_ad = true).\n"
        "2. Phan loai chu de lon (broad_category): AI, Tech, Deal, Crypto, MMO, hoac Other.\n"
        "3. Doi chieu bai viet voi danh sach WATCHLIST (nhu cau hien tai cua nguoi dung) ben duoi:\n"
        f"{watch_section}\n\n"
        "Quy tac cham diem Watchlist:\n"
        "- Chi dua slug vao `matched_watch_slugs` neu noi dung bai viet THUC SU dap ung mo ta cua muc do "
        "va KHONG vi pham quy tac loai tru / cac vi du khong phu hop.\n"
        "- `relevance_score` (1-10): 8-10 neu trung dich nhu cau Watchlist, 5-7 neu lien quan gian tiep, "
        "1-4 neu khong khop Watchlist.\n"
        "- `importance_score` (1-10): do gia tri chung cua tin tuc.\n"
        "- Dich va tom tat sang tieng Viet tu nhien (`title_vi`, `summary_vi` 2-4 gach dau dong bat dau bang '• '). "
        "Giu nguyen thuat ngu chuyen nganh (VPS, LLM, API credit, Oracle Cloud, Promo code...).\n"
        "- Neu bai co khuyen mai, goi mien phi, coupon, gia uu dai hoac tang credit: dien `deal_info` "
        "(offer, promo_code, expires_at, action_url). Neu khong phai deal, de `deal_info` la null.\n"
        "- Moi moc thoi gian hoac han chot (expires_at) neu co gio cu the thi quy doi/ghi theo mui gio Viet Nam (UTC+7)."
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


_COMPACT_JSON_SPEC = (
    '{"is_spam_or_ad": false, "broad_category": "AI|Tech|Deal|Crypto|MMO|Other", '
    '"matched_watch_slugs": ["slug"], "relevance_score": 1-10, "importance_score": 1-10, '
    '"match_reason": "string", "title_vi": "Tiêu đề tiếng Việt", '
    '"summary_vi": "• Ý 1\\n• Ý 2", '
    '"deal_info": null | {"offer": "...", "promo_code": "...", "expires_at": "...", "action_url": "..."}, '
    '"tags": ["#Tag"]}'
)


def classify_quota_error(exc: Exception) -> tuple[bool, bool]:
    """Return (is_rate_or_quota_429, is_hard_quota_exhausted)."""
    msg = str(exc).lower()
    status_code = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    is_429 = (
        status_code == 429
        or "429" in msg
        or "rate limit" in msg
        or "too many requests" in msg
        or "resource_exhausted" in msg
        or "exceeded your current quota" in msg
    )
    is_hard_quota = (
        "exceeded your current quota" in msg
        or "check your plan and billing" in msg
        or "daily" in msg
    )
    return is_429, is_hard_quota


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
) -> None:
    """Apply per-model 429 cooldown when quota/rate limited and log fallback warning."""
    is_429, is_hard_quota = classify_quota_error(exc)
    if is_429 and quota_cooldown_sec > 0:
        msg_compact = str(exc).replace(" ", "").lower()
        if "perday" in msg_compact or "daily" in msg_compact:
            cd = max(quota_cooldown_sec, 7200.0)
        elif is_hard_quota:
            cd = quota_cooldown_sec
        else:
            cd = min(90.0, quota_cooldown_sec)
        cooldown_until[model_name] = time.monotonic() + cd
        logger.warning(
            "{} model '{}' hit 429 quota/rate limit ({}); cooling down for {}s...",
            backend_name,
            model_name,
            str(exc)[:140],
            int(cd),
        )
        return
    logger.warning(
        "{} model '{}' failed ({}: {}); trying fallback model...",
        backend_name,
        model_name,
        type(exc).__name__,
        str(exc)[:180],
    )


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

        last_exc: Exception | None = None
        for model_name in self._active_candidate_models():
            try:
                response = await self.client.aio.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
                if isinstance(response.parsed, AIAnalysisResult):
                    self._cooldown_until.pop(model_name, None)
                    return response.parsed
                if response.text:
                    result = AIAnalysisResult.model_validate_json(response.text)
                    self._cooldown_until.pop(model_name, None)
                    return result
                raise RuntimeError(f"Gemini ({model_name}) tra ve ket qua rong.")
            except genai_errors.APIError as exc:
                last_exc = exc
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

        assert last_exc is not None
        raise last_exc


def clean_model_id(model: str) -> str:
    """Strip UI thinking suffixes like '(medium)' from 9router model IDs."""
    return re.sub(
        r"\((?:low|medium|high|xhigh)\)$", "", model.strip(), flags=re.IGNORECASE
    ).strip()


def extract_json_payload(raw_text: str) -> str:
    """Strip <think> tags, fenced blocks (ignoring trailing notes), and extra text around JSON."""
    cleaned = re.sub(
        r"<think>.*?</think>", "", raw_text, flags=re.DOTALL | re.IGNORECASE
    ).strip()
    fenced = re.search(
        r"```(?:json)?\s*(\{.*?\})\s*```",
        cleaned,
        flags=re.DOTALL | re.IGNORECASE,
    )
    if fenced:
        return fenced.group(1).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start != -1 and end != -1 and end > start:
        return cleaned[start : end + 1]
    return cleaned


class OpenAIBackend:
    """OpenAI-compatible JSON backend (9router, OpenRouter, DeepSeek, Groq, OpenAI)."""

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str | None = None,
        fallback_models: list[str] | None = None,
        client: AsyncOpenAI | None = None,
        quota_cooldown_sec: float = 600.0,
    ) -> None:
        if client is None and not api_key:
            raise ValueError("OPENAI_API_KEY chua duoc cau hinh.")
        self.client = client or AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            max_retries=0,
        )
        self.model = model
        self.fallback_models = list(fallback_models or [])
        self.quota_cooldown_sec = quota_cooldown_sec
        self._cooldown_until: dict[str, float] = {}

    def _candidate_models(self) -> list[str]:
        candidates = [self.model, *self.fallback_models]
        seen: set[str] = set()
        ordered: list[str] = []
        for m in candidates:
            cleaned = clean_model_id(m)
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
        return ordered

    def _active_candidate_models(self) -> list[str]:
        return _select_active_models(self._candidate_models(), self._cooldown_until)

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        system_prompt = (
            f"{build_system_prompt(watch_items)}\n\n"
            "Tra ve DUY NHAT mot JSON object hop le dung cau truc sau (khong markdown):\n"
            f"{_COMPACT_JSON_SPEC}"
        )
        user_prompt = build_user_prompt(post)

        last_exc: Exception | None = None
        for model_name in self._active_candidate_models():
            try:
                resp = await self.client.chat.completions.create(
                    model=model_name,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.2,
                    timeout=45.0,
                )
                raw_content = resp.choices[0].message.content or ""
                payload = extract_json_payload(raw_content)
                result = AIAnalysisResult.model_validate_json(payload)
                self._cooldown_until.pop(model_name, None)
                return result
            except AuthenticationError:
                raise
            except Exception as exc:
                last_exc = exc
                _record_model_failure(
                    "OpenAI/9router",
                    model_name,
                    exc,
                    self._cooldown_until,
                    self.quota_cooldown_sec,
                )
                continue

        assert last_exc is not None
        raise last_exc


class AIProcessor:
    """Resilient AI analyzer with rate pacing, retries, and provider selection."""

    def __init__(self, settings: Settings, backend: AIAnalyzerProtocol | None = None) -> None:
        self.settings = settings
        self._backend = backend
        self._pace_lock = asyncio.Lock()
        self._last_call_ts: float | None = None

    def _get_backend(self) -> AIAnalyzerProtocol:
        if self._backend is not None:
            return self._backend
        if self.settings.ai_provider == "openai":
            self._backend = OpenAIBackend(
                api_key=self.settings.openai_api_key,
                model=self.settings.openai_model,
                base_url=self.settings.openai_base_url,
                fallback_models=self.settings.openai_fallback_models,
                quota_cooldown_sec=self.settings.ai_quota_cooldown_sec,
            )
        else:
            self._backend = GeminiBackend(
                api_key=self.settings.gemini_api_key,
                model=self.settings.gemini_model,
                quota_cooldown_sec=self.settings.ai_quota_cooldown_sec,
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

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        backend = self._get_backend()
        last_exc: Exception | None = None
        for attempt in range(2):
            await self._wait_for_slot()
            try:
                return await backend.analyze(post, watch_items)
            except AuthenticationError:
                raise
            except Exception as exc:
                last_exc = exc
                if attempt == 0:
                    delay = 8.0 if self.settings.ai_min_interval_sec > 0 else 0.05
                    logger.warning(
                        "AI call failed (attempt 1/2): {}. Retrying in {}s...",
                        str(exc)[:180],
                        delay,
                    )
                    await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc
