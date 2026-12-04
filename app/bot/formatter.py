"""Safe HTML formatting for Telegram post notifications and daily digests."""

import html

from app.models.schemas import AIAnalysisResult, PostRecord, RawPost, WatchItemRecord
from app.time_utils import format_utc7, now_utc7


def _truncate_text(text: str, max_chars: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)].rstrip() + "..."


def format_post_html(
    raw_post: RawPost,
    analysis: AIAnalysisResult,
    matched_watches: list[WatchItemRecord],
    is_watch_hit: bool,
    max_len: int = 3800,
) -> str:
    """Format an analyzed post into Telegram-safe HTML."""
    lines: list[str] = []

    if is_watch_hit and matched_watches:
        watch_labels = ", ".join(html.escape(w.name) for w in matched_watches)
        lines.append(
            f"🎯 <b>{watch_labels}</b> • Khớp <code>{analysis.relevance_score}/10</code>"
        )
    else:
        lines.append(
            f"📰 <b>Chủ đề: {html.escape(analysis.broad_category)}</b> • Độ quan trọng <code>{analysis.importance_score}/10</code>"
        )

    lines.append("")
    lines.append(f"<b>{html.escape(analysis.title_vi)}</b>")

    deal = analysis.deal_info
    deal_lines: list[str] = []
    if deal:
        if deal.offer.strip():
            deal_lines.append(f"💰 <b>Ưu đãi:</b> {html.escape(deal.offer.strip())}")
        if deal.promo_code.strip():
            deal_lines.append(f"🎟 <b>Mã:</b> <code>{html.escape(deal.promo_code.strip())}</code>")
        if deal.expires_at.strip():
            deal_lines.append(f"⏳ <b>Điều kiện/Hạn:</b> {html.escape(deal.expires_at.strip())}")

    tags_text = ""
    if analysis.tags:
        clean_tags = [
            f"#{t.lstrip('#').strip()}" for t in analysis.tags[:4] if t.strip()
        ]
        if clean_tags:
            tags_text = " ".join(html.escape(t) for t in clean_tags)

    footer_parts = [
        f"📡 <i>{html.escape(raw_post.source_name)}</i>",
        f"🕒 <code>{format_utc7(raw_post.published_at, '%H:%M %d/%m (UTC+7)')}</code>",
    ]
    if tags_text:
        footer_parts.append(tags_text)
    footer = "\n" + " • ".join(footer_parts)

    deal_block = ("\n\n" + "\n".join(deal_lines)) if deal_lines else ""
    header_block = "\n".join(lines)

    overhead = len(header_block) + len(deal_block) + len(footer) + 4
    summary_budget = max(120, max_len - overhead)
    summary_safe = html.escape(_truncate_text(analysis.summary_vi, summary_budget))

    body = f"{header_block}\n\n{summary_safe}{deal_block}{footer}"
    return body[:max_len]


def format_digest_html(posts: list[PostRecord]) -> str:
    """Format queued medium-priority posts into a daily digest HTML message."""
    lines = [
        f"🌙 <b>BẢN TIN TỔNG HỢP — {format_utc7(now_utc7(), '%H:%M %d/%m/%Y (UTC+7)')} ({len(posts)} tin)</b>",
        "",
    ]
    for idx, post in enumerate(posts, start=1):
        title = html.escape(post.title_vi or post.raw_title or "Tin không tiêu đề")
        source = html.escape(post.source_name or "Nguồn")
        cat = html.escape(post.broad_category)
        score = post.relevance_score if post.matched_watch_slugs else post.importance_score
        link_html = (
            f' — <a href="{html.escape(post.raw_url, quote=True)}">Xem gốc</a>'
            if post.raw_url.startswith(("http://", "https://"))
            else ""
        )
        lines.append(f"<b>{idx}.</b> [{cat} • {score}/10] {title} <i>({source})</i>{link_html}")

    text = "\n".join(lines)
    return text[:4000]
