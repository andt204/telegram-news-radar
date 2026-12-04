"""Shared HTML view renderers used by both admin commands and inline callbacks."""

import html

from app.bot.deal_presets import is_deal_watch
from app.bot.topic_provisioner import CATEGORY_TOPIC_NAMES
from app.collectors.telegram_userbot import TelegramUserbot
from app.config import Settings
from app.models.schemas import SourceRecord, WatchItemRecord
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository
from app.time_utils import format_utc7, now_utc7


def _score_bar(score: int) -> str:
    clamped = max(1, min(10, score))
    return "■" * clamped + "□" * (10 - clamped)


async def render_dashboard_text(
    *,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
) -> str:
    """Build HTML overview text for the central control panel."""
    mode = await settings_repo.get_mode()
    threshold = await settings_repo.get_threshold()
    watches = await watch_repo.list_watches()
    sources = await source_repo.list_sources()
    stats = await post_repo.get_stats_24h()

    active_watches = [w for w in watches if w.status == "active"]
    enabled_sources = [s for s in sources if s.enabled]
    errored_sources = [s for s in enabled_sources if s.last_error]
    if settings.ai_provider == "gemini":
        ai_model = settings.gemini_model
    else:
        fb_count = len(settings.openai_fallback_models)
        ai_model = (
            f"{settings.openai_model} (+{fb_count} fallback)"
            if fb_count > 0
            else settings.openai_model
        )
    mode_desc = (
        "Chỉ gửi tin khớp Watchlist đang bật"
        if mode == "strict"
        else "Gửi cả tin khớp Watchlist + tin AI/Tech/Deal"
    )

    lines = [
        "🎛 <b>BẢNG ĐIỀU KHIỂN NEWS RADAR</b>",
        "",
        f"• <b>Giờ hệ thống:</b> <code>{format_utc7(now_utc7(), '%H:%M %d/%m/%Y (UTC+7)')}</code>",
        f"• <b>Lịch Digest:</b> <code>{settings.digest_hour:02d}:{settings.digest_minute:02d} hằng ngày (UTC+7)</code>",
        f"• <b>Chế độ:</b> <code>{mode.upper()}</code> — <i>{mode_desc}</i>",
        f"• <b>Ngưỡng AI:</b> <code>{_score_bar(threshold)} {threshold}/10</code>",
        f"• <b>AI Engine:</b> <code>{html.escape(settings.ai_provider)} / {html.escape(ai_model)}</code>",
        f"• <b>Telethon Userbot:</b> <code>{'Đang chạy' if userbot.is_running else 'RSS + Telegram Web'}</code>",
        f"• <b>Watchlist bật:</b> <b>{len(active_watches)}/{len(watches)}</b> mục",
        f"• <b>Nguồn đang bật:</b> <b>{len(enabled_sources)}/{len(sources)}</b>"
        + (f" (⚠️ {len(errored_sources)} lỗi)" if errored_sources else ""),
        (
            f"• <b>24h qua:</b> Gửi <b>{stats.get('sent', 0)}</b> | "
            f"Digest <b>{stats.get('queued_digest', 0)}</b> | "
            f"Lọc bỏ <b>{stats.get('dropped', 0)}</b>"
        ),
    ]
    return "\n".join(lines)


async def render_status_text(
    *,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
) -> str:
    """Build detailed status text including active watch topic bindings."""
    base = await render_dashboard_text(
        settings=settings,
        settings_repo=settings_repo,
        watch_repo=watch_repo,
        source_repo=source_repo,
        post_repo=post_repo,
        userbot=userbot,
    )
    watches = await watch_repo.list_watches(("active",))
    if not watches:
        return base

    extra = ["\n<b>🎯 Đang săn tin cho:</b>"]
    for w in watches:
        topic_str = (
            f"Topic <code>{w.target_thread_id}</code>"
            if w.target_thread_id is not None
            else "Chưa bind Topic (fallback)"
        )
        extra.append(
            f"  - <code>{html.escape(w.slug)}</code>: {html.escape(w.name)} ({topic_str})"
        )
    return base + "\n".join(extra)


def render_watch_list_text(watches: list[WatchItemRecord]) -> str:
    if not watches:
        return "🎯 <b>WATCHLIST TRỐNG</b>\nDùng <code>/watch add Tên | Mô tả | Loại trừ</code> để thêm."
    return (
        f"🎯 <b>DANH SÁCH WATCHLIST ({len(watches)})</b>\n"
        "Bấm vào từng mục để xem mô tả đầy đủ, bật/tắt hoặc xóa.\n"
        "<i>Nếu tên bị thu gọn, bấm nút ↔️ Trượt ở dưới để đọc hết chữ.</i>"
    )


def render_watch_detail_text(item: WatchItemRecord) -> str:
    topic_str = (
        f"<code>{item.target_thread_id}</code>"
        if item.target_thread_id is not None
        else "Chưa bind Topic (fallback theo chủ đề)"
    )
    lines = [
        f"🎯 <b>{html.escape(item.name)}</b> (#{item.id})",
        f"• <b>Slug:</b> <code>{html.escape(item.slug)}</code>",
        f"• <b>Trạng thái:</b> <code>{html.escape(item.status)}</code>",
        f"• <b>Topic đích:</b> {topic_str}",
        f"\n📝 <b>Mô tả cần săn:</b>\n{html.escape(item.description)}",
    ]
    if item.exclude_rules:
        lines.append(f"\n🚫 <b>Quy tắc loại trừ:</b>\n{html.escape(item.exclude_rules)}")
    if item.negative_examples:
        lines.append(f"\n👎 <b>Đã học tránh {len(item.negative_examples)} bài không phù hợp.</b>")
    return "\n".join(lines)


def render_source_list_text(sources: list[SourceRecord]) -> str:
    if not sources:
        return "📡 <b>CHƯA CÓ NGUỒN NÀO</b>\nDùng <code>/source add @kênh | r/sub | URL</code> để thêm."
    return (
        f"📡 <b>DANH SÁCH NGUỒN TIN ({len(sources)})</b>\n"
        "Bấm vào từng nguồn để xem link đầy đủ, quét thử (🔄), bật/tắt hoặc xóa.\n"
        "<i>(✅ Hoạt động • ⚠️ Đang lỗi • ⏸ Tạm tắt — bấm ↔️ Trượt nếu tên dài)</i>"
    )


def render_source_detail_text(src: SourceRecord) -> str:
    state = "✅ Đang bật" if src.enabled else "⏸ Đang tạm tắt"
    polled = format_utc7(
        src.last_polled_at,
        "%H:%M:%S %d/%m/%Y (UTC+7)",
        fallback="Chưa quét lần nào",
    )
    prio_map = {
        2: "🔥 Cao (quét nhanh & ưu tiên đầu hàng đợi AI)",
        1: "⚡ Thường",
        0: "🌙 Thấp (tiết kiệm quota)",
    }
    prio_str = prio_map.get(src.priority, "⚡ Thường")
    topic_str = (
        f"📌 <b>{html.escape(src.preferred_label or f'Topic #{src.preferred_thread_id}')}</b> "
        f"(<code>#{src.preferred_thread_id}</code>)"
        if src.preferred_thread_id is not None
        else "🔄 <i>Tự động phân loại theo AI</i>"
    )
    lines = [
        f"📡 <b>{html.escape(src.title)}</b> (#{src.id})",
        f"• <b>Loại:</b> <code>{src.type.upper()}</code>",
        f"• <b>Trạng thái:</b> {state}",
        f"• <b>Mức ưu tiên:</b> {prio_str}",
        f"• <b>Topic ưu tiên đích:</b> {topic_str}",
        f"• <b>Chu kỳ quét:</b> mỗi <code>{src.poll_interval_min}</code> phút",
        f"• <b>Lần quét gần nhất:</b> <code>{html.escape(polled)}</code>",
        f"\n🔗 <b>Địa chỉ nguồn đầy đủ:</b>\n<code>{html.escape(src.identifier)}</code>",
    ]
    if src.last_error:
        lines.append(f"\n⚠️ <b>Lỗi gần nhất:</b>\n<code>{html.escape(src.last_error[:350])}</code>")
    return "\n".join(lines)


async def render_topic_list_text(
    *,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    current_thread_id: int | None,
    in_group: bool,
) -> str:
    watches = await watch_repo.list_watches()
    routes = await settings_repo.list_topic_routes()

    lines = ["🧵 <b>CẤU HÌNH TOPIC HIỆN TẠI</b>"]
    if in_group:
        here_label = (
            f"<code>{current_thread_id}</code>"
            if current_thread_id is not None
            else "<code>General (chính)</code>"
        )
        lines.append(f"📍 Bạn đang ở Topic: {here_label} — <i>Bấm nút bên dưới để gán nhanh vào đây!</i>")

    lines.append("\n<b>1. Theo từng mục Watchlist (Ưu tiên cao nhất):</b>")
    for w in watches:
        t_val = w.target_thread_id if w.target_thread_id is not None else "Chưa bind"
        lines.append(f"• <code>{html.escape(w.slug)}</code> — <b>{html.escape(w.name)}</b>: <code>{t_val}</code>")

    lines.append("\n<b>2. Theo chủ đề chung (Broad / Digest / Fallback):</b>")
    for cat, tid, enabled in routes:
        t_val = f"#{tid}" if tid is not None else "General / Chưa bind"
        if cat == "Digest":
            badge = "🌙 Bản tin cuối ngày"
        elif enabled:
            badge = "🌐 Nhận tin chung"
        else:
            badge = "🎯 Chỉ theo Watchlist"
        lines.append(f"• <code>{html.escape(cat)}</code> ({badge}): <code>{t_val}</code>")

    if not in_group:
        lines.append("\n<i>Mẹo: Vào thẳng Topic trong Group rồi gõ</i> <code>/topic</code> <i>để bấm nút gán 1 chạm!</i>")
    return "\n".join(lines)


def render_deal_hub_text(
    watches: list[WatchItemRecord],
    deal_broad_enabled: bool,
    deal_thread_id: int | None,
) -> str:
    """Build overview HTML text for the interactive Deal & Sale Hub."""
    topic_str = (
        f"<code>#{deal_thread_id}</code> (🔥 Săn Sale &amp; Deal)"
        if deal_thread_id is not None
        else "<i>Chưa gắn Topic</i>"
    )
    mode_str = (
        "🌐 <b>Nhận tất cả Deal chung</b> (đang mở đại trà)"
        if deal_broad_enabled
        else "🎯 <b>Chỉ nhận Deal khớp nhu cầu bên dưới</b> (đã khóa rác đại trà)"
    )
    active_deals = [w for w in watches if w.status == "active" and is_deal_watch(w, deal_thread_id)]
    lines = [
        "🔥 <b>TRUNG TÂM SĂN SALE &amp; DEAL</b>",
        "",
        f"• <b>Topic đích:</b> {topic_str}",
        f"• <b>Chế độ lọc Deal:</b> {mode_str}",
        f"• <b>Đang bật săn:</b> <b>{len(active_deals)}</b> tiêu chí Deal",
        "",
        "👇 Bấm vào từng gói mẫu bên dưới để <b>Bật (✅) / Tắt (⏸)</b> 1 chạm,",
        "hoặc bấm <b>✍️ Tự thêm món muốn săn riêng</b> (không cần gõ lệnh!).",
    ]
    return "\n".join(lines)


async def list_assignable_topics(
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
) -> list[tuple[int, str]]:
    """Return deduplicated (thread_id, label) pairs for category & Watchlist topics."""
    topics: list[tuple[int, str]] = []
    seen_threads: set[int] = set()

    for cat, tid, _ in await settings_repo.list_topic_routes():
        if cat == "Digest" or tid is None or tid in seen_threads:
            continue
        seen_threads.add(tid)
        topics.append((tid, CATEGORY_TOPIC_NAMES.get(cat, f"📂 {cat}")))

    for w in await watch_repo.list_watches():
        if w.target_thread_id is None or w.target_thread_id in seen_threads:
            continue
        seen_threads.add(w.target_thread_id)
        topics.append((w.target_thread_id, f"🎯 {w.name}"))

    return topics


def render_quick_scan_text(sources: list[SourceRecord]) -> str:
    """Build overview text for the 1-tap manual per-source quick scanner."""
    enabled_cnt = sum(1 for s in sources if s.enabled)
    return (
        f"⚡ <b>QUÉT THỦ CÔNG TỪNG NGUỒN ({enabled_cnt} nguồn đang bật)</b>\n\n"
        "Bấm vào bất kỳ nguồn nào bên dưới để <b>ép kiểm tra bài mới ngay lập tức</b> "
        "(bỏ qua thời gian chờ và ưu tiên đưa lên đầu hàng đợi dịch AI).\n"
        "Hoặc bấm <b>🚀 Quét TẤT CẢ</b> để rà toàn bộ ngay!"
    )


def render_topic_sources_text(
    topic_label: str,
    thread_id: int,
    sources: list[SourceRecord],
) -> str:
    """Build status text for assigning priority sources directly to a Forum Topic."""
    bound = [s for s in sources if s.preferred_thread_id == thread_id]
    lines = [
        f"⭐ <b>NGUỒN ƯU TIÊN CHO TOPIC: {html.escape(topic_label)}</b> (<code>#{thread_id}</code>)",
        f"• <b>Đang gán ưu tiên:</b> <b>{len(bound)}</b> nguồn",
        "",
        "Các nguồn được đánh dấu ⭐ sẽ tự động nâng lên mức <b>🔥 Ưu tiên Cao</b> "
        "và đẩy bài phù hợp thẳng vào Topic này.",
    ]
    if bound:
        lines.append("\n<b>Danh sách đang ưu tiên:</b>")
        for s in bound[:10]:
            lines.append(f"  ⭐ {html.escape(s.title)}")
    return "\n".join(lines)
