"""One-shot LLM compiler turning Watchlist descriptions into multi-language rule profiles."""

from __future__ import annotations

import html
import re
from typing import Any

from loguru import logger

from app.models.schemas import WatchItemRecord, WatchRuleProfile
from app.pipeline.rule_filter import (
    _CJK_CHAR_RE,
    _GENERIC_OFFER_TERMS,
    _GENERIC_STOPWORDS,
    fold_vietnamese_ascii,
)
from app.repositories.watch_repo import WatchRepository

MAX_STRONG_PHRASES = 20
MAX_ENTITIES = 25
MAX_SIGNALS = 20
MAX_EXCLUDE_TERMS = 15
MAX_TERM_LEN = 60

_TOO_BROAD_STRONG_TERMS = frozenset(
    {
        "ai",
        "app",
        "apps",
        "tech",
        "vps",
        "cloud",
        "model",
        "models",
        "tool",
        "tools",
        "software",
        "game",
        "games",
        "cong nghe",
        "phan mem",
        "giảm giá",
        "giam gia",
        "khuyến mãi",
        "khuyen mai",
    }
)

_COMPILE_SYSTEM_PROMPT = (
    "Bạn là bộ biên dịch từ khóa đa ngôn ngữ (Tiếng Việt, English, 中文) cho bộ lọc bài viết tốc độ cao.\n"
    "Từ tên, mô tả nhu cầu và quy tắc loại trừ của một Watchlist, hãy sinh 1 JSON object DUY NHẤT (không markdown) "
    "gồm 4 mảng chuỗi ngắn chữ thường:\n"
    '{"strong_phrases": [...], "entities": [...], "signals": [...], "exclude_terms": [...]}\n\n'
    "Quy tắc nghiêm ngặt:\n"
    "1. `strong_phrases` (tối đa 20): Cụm 2-4 từ ĐẶC HIỆU chỉ cần thấy là đúng chủ đề "
    '(VD: "ssd nvme", "mechanical keyboard", "bàn phím cơ", "内存条"). '
    "TUYỆT ĐỐI KHÔNG đưa từ chung chung đơn lẻ như 'free', 'sale', 'deal', 'ai', 'app', 'giam gia', 'khuyen mai'.\n"
    "2. `entities` (tối đa 25): Tên hãng, dòng sản phẩm, nhà cung cấp, nền tảng hoặc danh từ cốt lõi (VD: 'samsung', 'keychron', 'wd', 'oracle').\n"
    "3. `signals` (tối đa 20): Thông số kỹ thuật, mã hiệu, hành động hoặc tín hiệu mua/săn deal đi kèm entity "
    "(VD: 'nvme', '1tb', 'ddr5', 'hot-swap', 'giảm', 'sale', 'credit', 'coupon', 'voucher', '优惠').\n"
    "4. `exclude_terms` (tối đa 15): CHỈ sinh các từ loại trừ bám sát mục 'Quy tắc loại trừ' (nếu trống hoặc không có loại trừ thì để []).\n"
    "5. Mỗi phần tử dài 2-60 ký tự, ưu tiên đa ngôn ngữ VI + EN + ZH sát nghĩa thực tế khi săn tin trên Telegram/Reddit/RSS."
)


def build_rule_compiler_prompts(watch: WatchItemRecord) -> tuple[str, str]:
    """Build compact system and user prompts for compiling one Watchlist rule profile."""
    parts = [
        f"Slug: {watch.slug}",
        f"Tên Watchlist: {watch.name}",
        f"Mô tả cần săn: {watch.description}",
    ]
    if watch.exclude_rules.strip():
        parts.append(f"Quy tắc loại trừ: {watch.exclude_rules.strip()}")
    else:
        parts.append("Quy tắc loại trừ: (không có)")
    if watch.negative_examples:
        sample_negs = "; ".join(watch.negative_examples[-5:])
        parts.append(f"Ví dụ bài KHÔNG phù hợp: {sample_negs}")
    return _COMPILE_SYSTEM_PROMPT, "\n".join(parts)


def _term_dedup_key(term: str) -> str:
    if _CJK_CHAR_RE.search(term):
        return term.lower()
    return fold_vietnamese_ascii(term)


def _clean_term_list(
    values: Any,
    *,
    max_items: int,
    drop_generic_offers: bool = False,
) -> list[str]:
    if values is None:
        return []
    if isinstance(values, str):
        raw_items = [values]
    elif isinstance(values, (list, tuple, set)):
        raw_items = list(values)
    else:
        return []

    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in raw_items:
        if raw is None:
            continue
        term = re.sub(r"\s+", " ", str(raw).strip().lower())
        if not term or len(term) > MAX_TERM_LEN:
            continue

        has_cjk = bool(_CJK_CHAR_RE.search(term))
        folded = fold_vietnamese_ascii(term) if not has_cjk else term
        if not has_cjk:
            alnum_only = re.sub(r"[^a-z0-9]", "", folded)
            if len(alnum_only) < 2:
                continue
            if " " not in folded and folded in _GENERIC_STOPWORDS:
                continue

        if drop_generic_offers and (
            term in _GENERIC_OFFER_TERMS
            or folded in _GENERIC_OFFER_TERMS
            or term in _TOO_BROAD_STRONG_TERMS
            or folded in _TOO_BROAD_STRONG_TERMS
        ):
            continue

        dedup_key = _term_dedup_key(term)
        if not dedup_key or dedup_key in seen:
            continue
        seen.add(dedup_key)
        cleaned.append(term)
        if len(cleaned) >= max_items:
            break
    return cleaned


def sanitize_rule_profile(
    raw: dict[str, Any], *, generated_by: str = ""
) -> WatchRuleProfile:
    """Normalize, deduplicate, stopword-strip, and bound an LLM-generated rule profile."""
    strong = _clean_term_list(
        raw.get("strong_phrases"), max_items=MAX_STRONG_PHRASES, drop_generic_offers=True
    )
    entities = _clean_term_list(
        raw.get("entities"), max_items=MAX_ENTITIES, drop_generic_offers=True
    )
    signals = _clean_term_list(
        raw.get("signals"), max_items=MAX_SIGNALS, drop_generic_offers=False
    )
    exclude = _clean_term_list(
        raw.get("exclude_terms"), max_items=MAX_EXCLUDE_TERMS, drop_generic_offers=False
    )

    positive_keys = {_term_dedup_key(t) for t in (*strong, *entities)}
    exclude = [t for t in exclude if _term_dedup_key(t) not in positive_keys]

    return WatchRuleProfile(
        strong_phrases=strong,
        entities=entities,
        signals=signals,
        exclude_terms=exclude,
        generated_by=str(generated_by or "").strip(),
    )


async def compile_watch_rule_profile(
    watch: WatchItemRecord, ai_processor: Any
) -> WatchRuleProfile | None:
    """Call LLM once to compile a multi-language rule profile; returns None on failure."""
    if ai_processor is None or not hasattr(ai_processor, "complete_json"):
        return None

    system_prompt, user_prompt = build_rule_compiler_prompts(watch)
    try:
        parsed, model_name, _ = await ai_processor.complete_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            source_name="watch_rule_compiler",
            external_id=f"watch:{watch.slug}",
            max_tokens=768,
            temperature=0.1,
            max_retries=1,
        )
    except Exception as exc:
        logger.warning(
            "Compile WatchRuleProfile failed for '{}' (fallback to keyword rule): {}",
            watch.slug,
            exc,
        )
        return None

    if not isinstance(parsed, dict):
        logger.warning(
            "Compile WatchRuleProfile returned non-dict for '{}'; ignoring.",
            watch.slug,
        )
        return None

    profile = sanitize_rule_profile(parsed, generated_by=model_name)
    if not profile.is_usable():
        logger.warning(
            "Compiled WatchRuleProfile empty/unusable for '{}'; keeping fallback matcher.",
            watch.slug,
        )
        return None
    return profile


async def compile_and_save_watch_profile(
    watch: WatchItemRecord,
    watch_repo: WatchRepository,
    ai_processor: Any,
) -> tuple[WatchItemRecord, WatchRuleProfile | None]:
    """Compile rule profile for one Watchlist and persist it to SQLite when valid."""
    profile = await compile_watch_rule_profile(watch, ai_processor)
    if profile is None:
        return watch, None
    updated = await watch_repo.update_rule_profile(watch.id, profile)
    return (updated or watch), profile


def format_rule_profile_summary_html(profile: WatchRuleProfile | None) -> str:
    """Format a compact HTML summary of compiled rule profile terms for Telegram replies."""
    if profile is None or not profile.is_usable():
        return "⚠️ <i>Chưa biên dịch được rule AI (đang dùng matcher dự phòng theo từ khóa).</i>"

    parts: list[str] = ["🧠 <b>Rule Filter (AI biên dịch 1 lần):</b>"]
    if profile.strong_phrases:
        sample = ", ".join(f"<code>{html.escape(t)}</code>" for t in profile.strong_phrases[:5])
        more = f" (+{len(profile.strong_phrases) - 5})" if len(profile.strong_phrases) > 5 else ""
        parts.append(f"• Cụm mạnh ({len(profile.strong_phrases)}): {sample}{more}")
    if profile.entities:
        sample = ", ".join(f"<code>{html.escape(t)}</code>" for t in profile.entities[:5])
        more = f" (+{len(profile.entities) - 5})" if len(profile.entities) > 5 else ""
        parts.append(f"• Thực thể/Hãng ({len(profile.entities)}): {sample}{more}")
    if profile.signals:
        sample = ", ".join(f"<code>{html.escape(t)}</code>" for t in profile.signals[:5])
        more = f" (+{len(profile.signals) - 5})" if len(profile.signals) > 5 else ""
        parts.append(f"• Tín hiệu ({len(profile.signals)}): {sample}{more}")
    if profile.exclude_terms:
        sample = ", ".join(f"<code>{html.escape(t)}</code>" for t in profile.exclude_terms[:4])
        parts.append(f"• Loại trừ ({len(profile.exclude_terms)}): {sample}")
    if profile.generated_by:
        parts.append(f"• Model: <code>{html.escape(profile.generated_by)}</code>")
    return "\n".join(parts)
