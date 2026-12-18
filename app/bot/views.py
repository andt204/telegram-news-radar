"""Shared HTML view renderers used by both admin commands and inline callbacks."""

import html

from app.bot.deal_presets import is_deal_watch
from app.bot.topic_provisioner import CATEGORY_TOPIC_NAMES
from app.collectors.telegram_userbot import TelegramUserbot
from app.config import Settings
from app.models.schemas import SourceRecord, WatchItemRecord
from app.pipeline.rule_filter import DEFAULT_FAST_PASS_SOURCES
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.usage_repo import UsageRepository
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
    usage_repo: UsageRepository | None = None,
) -> str:
    """Build HTML overview text for the central control panel."""
    mode = await settings_repo.get_mode()
    threshold = await settings_repo.get_threshold()
    watches = await watch_repo.list_watches()
    sources = await source_repo.list_sources()
    stats = await post_repo.get_stats_24h()
    rule_mode = await settings_repo.get_rule_mode(default=settings.rule_filter_mode)
    triage_mode = await settings_repo.get_batch_triage_mode(default=settings.batch_triage_mode)
    rule_stats = await post_repo.get_rule_stats(hours=24, min_score=threshold)
    triage_stats = await post_repo.get_triage_stats(hours=24, min_score=threshold)

    active_watches = [w for w in watches if w.status == "active"]
    enabled_sources = [s for s in sources if s.enabled]
    errored_sources = [s for s in enabled_sources if s.last_error]
    if settings.ai_provider == "gemini":
        ai_model = settings.gemini_model
    else:
        primary_model, fb_count = settings.describe_openai_chain()
        ai_model = (
            f"{primary_model} (+{fb_count} fallback)"
            if fb_count > 0
            else primary_model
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
        (
            f"• <b>Rule Filter:</b> <code>{html.escape(rule_mode.upper())}</code>"
            + (
                f" (24h: lọc thử <b>{rule_stats['shadow_dropped']}</b>/{rule_stats['total']}, sót <b>{rule_stats['shadow_misses']}</b>)"
                if rule_mode == "shadow"
                else (
                    f" (24h: chặn <b>{rule_stats['dropped']}</b>/{rule_stats['total']} trước AI)"
                    if rule_mode == "enforce"
                    else ""
                )
            )
        ),
        (
            f"• <b>Batch Triage:</b> <code>{html.escape(triage_mode.upper())}</code>"
            + (
                f" (24h: lọc thử <b>{triage_stats['shadow_dropped']}</b>, sót <b>{triage_stats['shadow_misses']}</b>)"
                if triage_mode == "shadow"
                else (
                    f" (24h: chặn <b>{triage_stats['dropped']}</b> ở tầng 1)"
                    if triage_mode == "enforce"
                    else ""
                )
            )
        ),
    ]
    if usage_repo is not None:
        usage = await usage_repo.get_daily_summary()
        budget = await usage_repo.get_effective_budget(settings, settings_repo)
        tok_limit = budget["daily_token_limit"]
        req_limit = budget["daily_request_limit"]
        mode_badge = html.escape(str(budget["mode"]).upper())
        if budget.get("bypass_day") == usage["day_local"]:
            mode_badge += " (tạm mở)"
        err_note = ""
        if usage["error_requests"] or usage["fallback_requests"]:
            err_note = (
                f" | lỗi <b>{usage['error_requests']}</b>"
                f" (429/402: {usage['rate_limit_requests']}, fb: {usage['fallback_requests']})"
            )
        lines.append(
            f"• <b>AI hôm nay ({html.escape(usage['day_local'])}):</b> "
            f"<b>{usage['total_tokens']:,}</b>/{tok_limit:,} tok | "
            f"<b>{usage['requests']:,}</b>/{req_limit:,} req | "
            f"<code>{mode_badge}</code>{err_note}"
        )
    return "\n".join(lines)


async def render_status_text(
    *,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
    usage_repo: UsageRepository | None = None,
) -> str:
    """Build detailed status text including active watch topic bindings."""
    base = await render_dashboard_text(
        settings=settings,
        settings_repo=settings_repo,
        watch_repo=watch_repo,
        source_repo=source_repo,
        post_repo=post_repo,
        userbot=userbot,
        usage_repo=usage_repo,
    )
    sections: list[str] = [base]

    if usage_repo is not None:
        usage = await usage_repo.get_daily_summary()
        if usage["by_host"]:
            host_lines = ["\n<b>📡 AI Providers hôm nay:</b>"]
            for h in usage["by_host"]:
                host_lines.append(
                    f"  - <code>{html.escape(h['host'])}</code>: "
                    f"<b>{h['requests']:,}</b> req | "
                    f"<b>{h['total_tokens']:,}</b> tok | "
                    f"lỗi {h['error_requests']} (429/402: {h['rate_limit_requests']})"
                )
            sections.append("\n".join(host_lines))

    watches = await watch_repo.list_watches(("active",))
    if watches:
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
        sections.append("\n".join(extra))
    return "\n".join(sections)


def _pct_str(used: int, limit: int) -> str:
    if limit <= 0:
        return "không giới hạn"
    return f"{(used / limit) * 100:.1f}%"


async def render_budget_status_html(
    *,
    settings: Settings,
    settings_repo: SettingsRepository,
    usage_repo: UsageRepository,
) -> str:
    """Render HTML summary of daily LLM token/request usage and budget caps."""
    usage = await usage_repo.get_daily_summary()
    budget = await usage_repo.get_effective_budget(settings, settings_repo)
    tok_limit = budget["daily_token_limit"]
    req_limit = budget["daily_request_limit"]
    mode_val = str(budget["mode"]).upper()
    bypass_note = (
        " <i>(đã /budget resume hôm nay)</i>"
        if budget.get("bypass_day") == usage["day_local"]
        else ""
    )
    otel_state = (
        f"BẬT → <code>{html.escape(settings.otel_project_name)}</code> "
        f"(sample low-value {int(settings.otel_low_value_sample_rate * 100)}%)"
        if settings.otel_enabled
        else "TẮT"
    )

    lines = [
        f"💳 <b>AI BUDGET &amp; TOKEN ({html.escape(usage['day_local'])}, UTC+7)</b>",
        f"• <b>Chế độ:</b> <code>{html.escape(mode_val)}</code>{bypass_note}",
        (
            f"• <b>Tokens:</b> <b>{usage['total_tokens']:,}</b> / {tok_limit:,} "
            f"({_pct_str(usage['total_tokens'], tok_limit)})"
        ),
        (
            f"  └ in <code>{usage['input_tokens']:,}</code> | "
            f"out <code>{usage['output_tokens']:,}</code> | "
            f"cache <code>{usage['cache_read_tokens']:,}</code> | "
            f"reason <code>{usage['reasoning_tokens']:,}</code>"
        ),
        (
            f"• <b>Requests:</b> <b>{usage['requests']:,}</b> / {req_limit:,} "
            f"({_pct_str(usage['requests'], req_limit)})"
        ),
        (
            f"  └ ok <code>{usage['ok_requests']}</code> | "
            f"lỗi <code>{usage['error_requests']}</code> "
            f"(429/402: <code>{usage['rate_limit_requests']}</code>) | "
            f"fallback <code>{usage['fallback_requests']}</code> | "
            f"avg <code>{usage['avg_duration_ms']}ms</code>"
        ),
        f"• <b>Phoenix Tracing:</b> {otel_state}",
    ]

    if usage["by_host"]:
        lines.append("\n<b>📡 Theo host / provider:</b>")
        for item in usage["by_host"]:
            lines.append(
                f"  - <code>{html.escape(item['host'])}</code>: "
                f"<b>{item['requests']:,}</b> req | "
                f"<b>{item['total_tokens']:,}</b> tok | "
                f"lỗi {item['error_requests']} (429/402: {item['rate_limit_requests']})"
            )

    if usage["by_model"]:
        lines.append("\n<b>🤖 Theo model (top):</b>")
        for item in usage["by_model"][:6]:
            lines.append(
                f"  - <code>{html.escape(item['model'])}</code> "
                f"[{html.escape(item['host'])}]: "
                f"{item['requests']:,} req | {item['total_tokens']:,} tok | "
                f"lỗi {item['error_requests']}"
            )

    lines.append(
        "\n<b>Lệnh nhanh:</b>\n"
        "• <code>/budget recent [N]</code> — N lượt gọi gần nhất\n"
        "• <code>/budget set tokens &lt;N&gt;</code> | <code>set requests &lt;N&gt;</code>\n"
        "• <code>/budget mode block|warn|off</code>\n"
        "• <code>/budget resume</code> — mở chạy tiếp hết hôm nay\n"
        "• <code>/budget reset</code> — xóa bộ đếm ngày hôm nay"
    )
    return "\n".join(lines)


async def render_budget_recent_html(
    *,
    usage_repo: UsageRepository,
    limit: int = 10,
) -> str:
    """Render HTML list of the most recent LLM calls."""
    calls = await usage_repo.get_recent_calls(limit=limit)
    if not calls:
        return "📭 Chưa có lượt gọi AI nào được ghi nhận."

    lines = [f"🧾 <b>{len(calls)} lượt gọi AI gần nhất:</b>"]
    for idx, call in enumerate(calls, start=1):
        ts_raw = str(call.get("created_at") or "")
        ts_short = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
        status = str(call.get("status") or "ok")
        icon = "✅" if status == "ok" else ("⏳" if status == "rate_limit" else "❌")
        code = call.get("status_code")
        code_str = f" {code}" if code is not None else ""
        fb_str = " [fb]" if call.get("is_fallback") else ""
        score = call.get("relevance_score")
        score_str = f" | score={score}" if score is not None else ""
        model_str = html.escape(str(call.get("response_model") or call.get("model") or "?"))
        host_str = html.escape(str(call.get("host") or "?"))
        src_str = html.escape(str(call.get("source_name") or "-"))[:28]

        line = (
            f"{idx}. {icon} <code>{html.escape(ts_short)}</code> "
            f"<code>{host_str}</code> / <code>{model_str}</code>{fb_str}{code_str} — "
            f"<b>{int(call.get('total_tokens') or 0):,}</b> tok, "
            f"{int(call.get('duration_ms') or 0)}ms{score_str} "
            f"<i>({src_str})</i>"
        )
        err_preview = str(call.get("error_preview") or "").strip()
        if err_preview:
            snippet = err_preview[:90] + ("..." if len(err_preview) > 90 else "")
            line += f"\n   ↳ <code>{html.escape(snippet)}</code>"
        lines.append(line)

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3920].rsplit("\n", 1)[0] + "\n<i>... (đã rút gọn)</i>"
    return text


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
    if item.rule_profile is not None and item.rule_profile.is_usable():
        rp = item.rule_profile
        model_tag = f" ({html.escape(rp.generated_by)})" if rp.generated_by else ""
        lines.append(
            f"\n🧠 <b>Rule AI đã biên dịch:</b> <code>{len(rp.strong_phrases)}</code> cụm mạnh, "
            f"<code>{len(rp.entities)}</code> thực thể, <code>{len(rp.signals)}</code> tín hiệu{model_tag}"
        )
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


def _fmt_rule_window(label: str, st: dict) -> list[str]:
    tot = int(st.get("total") or 0)
    dropped = int(st.get("dropped") or 0)
    sh_dropped = int(st.get("shadow_dropped") or 0)
    filtered = dropped + sh_dropped
    drop_pct = (filtered / tot * 100.0) if tot > 0 else 0.0
    hv = int(st.get("high_value_total") or 0)
    misses = int(st.get("shadow_misses") or 0)
    recall_str = f"{max(0.0, (1.0 - misses / hv) * 100.0):.1f}%" if hv > 0 else "N/A"
    return [
        f"• <b>{html.escape(label)}:</b> <b>{tot:,}</b> bài đánh giá | "
        f"qua AI thẳng: <b>{int(st.get('passed') or 0):,}</b> | "
        f"rule gắn cờ: <b>{filtered:,}</b> ({drop_pct:.1f}%)",
        f"  └ chặn thật: <code>{dropped:,}</code> | shadow: <code>{sh_dropped:,}</code> | "
        f"sót bài hay (misses): <code>{misses}</code> (Recall: <code>{recall_str}</code>)",
    ]


async def render_rules_status_html(
    *,
    settings: Settings,
    settings_repo: SettingsRepository,
    post_repo: PostRepository,
) -> str:
    """Render HTML summary of Pre-AI Rule Filter and Stage-1 Batch Triage stats."""
    rule_mode = await settings_repo.get_rule_mode(default=settings.rule_filter_mode)
    triage_mode = await settings_repo.get_batch_triage_mode(default=settings.batch_triage_mode)
    threshold = await settings_repo.get_threshold()
    allow_sources = await settings_repo.list_rule_allow_sources()
    s24 = await post_repo.get_rule_stats(hours=24, min_score=threshold)
    s7d = await post_repo.get_rule_stats(hours=168, min_score=threshold)
    t24 = await post_repo.get_triage_stats(hours=24, min_score=threshold)
    t7d = await post_repo.get_triage_stats(hours=168, min_score=threshold)

    mode_desc = {
        "shadow": "Chạy song song để đo lọc bỏ &amp; Recall, chưa chặn AI",
        "enforce": "Chặn hẳn bài rác/ngoài Watchlist trước khi gọi AI",
        "off": "Tạm tắt bộ lọc rule trước AI",
    }.get(rule_mode, rule_mode)

    triage_desc = {
        "shadow": "Sàng lọc lô song song để đo Recall, chưa chặn Detail AI",
        "enforce": "Loại bài không khớp ở tầng 1, chỉ gọi Detail AI cho bài giữ lại",
        "off": "Tắt sàng lọc theo lô (gọi thẳng Detail AI)",
    }.get(triage_mode, triage_mode)

    lines = [
        "🛡 <b>PRE-AI RULE FILTER (TẦNG 0 — VI/EN/ZH)</b>",
        f"• <b>Chế độ:</b> <code>{html.escape(rule_mode.upper())}</code> — <i>{mode_desc}</i>",
        "",
        *_fmt_rule_window("24h qua", s24),
        *_fmt_rule_window("7 ngày qua", s7d),
    ]

    if s7d.get("by_reason"):
        lines.append("\n<b>📉 Lý do lọc nhiều nhất (7 ngày):</b>")
        for r in s7d["by_reason"]:
            lines.append(
                f"  - <code>{html.escape(str(r.get('rule_reason') or '-'))}</code> "
                f"[{html.escape(str(r.get('rule_action') or '-'))}]: <b>{int(r.get('cnt') or 0):,}</b>"
            )

    fast_builtin = ", ".join(f"<code>{html.escape(x)}</code>" for x in DEFAULT_FAST_PASS_SOURCES)
    custom_allow = (
        ", ".join(f"<code>{html.escape(x)}</code>" for x in allow_sources)
        if allow_sources
        else "<i>(chưa thêm)</i>"
    )
    lines.append(f"\n• <b>Fast-pass mặc định:</b> {fast_builtin}")
    lines.append(f"• <b>Allowlist riêng:</b> {custom_allow}")

    lines.extend(
        [
            "",
            "🧺 <b>BATCH TRIAGE (TẦNG 1 → DETAIL)</b>",
            f"• <b>Chế độ:</b> <code>{html.escape(triage_mode.upper())}</code> — <i>{triage_desc}</i>",
            (
                f"• <b>Gom lô:</b> tối đa <code>{settings.batch_triage_size}</code> bài | "
                f"tối thiểu <code>{settings.batch_triage_min_items}</code> | "
                f"cửa sổ <code>{settings.batch_triage_window_sec:.0f}s</code>"
            ),
            (
                f"• <b>24h qua:</b> chặn <code>{t24['dropped']:,}</code> | "
                f"shadow <code>{t24['shadow_dropped']:,}</code> | sót <code>{t24['shadow_misses']}</code>"
            ),
            (
                f"• <b>7 ngày:</b> chặn <code>{t7d['dropped']:,}</code> | "
                f"shadow <code>{t7d['shadow_dropped']:,}</code> | sót <code>{t7d['shadow_misses']}</code>"
            ),
        ]
    )

    lines.append(
        "\n<b>Lệnh nhanh:</b>\n"
        "• <code>/rules mode shadow|enforce|off</code>\n"
        "• <code>/rules triage shadow|enforce|off</code>\n"
        "• <code>/rules recompile [slug|all]</code> — biên dịch rule AI cho Watchlist\n"
        "• <code>/rules misses [N]</code> — xem bài hay bị shadow gắn cờ\n"
        "• <code>/rules allow list|add &lt;từ_nguồn&gt;|del &lt;từ_nguồn&gt;</code>"
    )
    return "\n".join(lines)


async def render_rules_misses_html(
    *,
    post_repo: PostRepository,
    limit: int = 10,
    min_score: int = 7,
) -> str:
    """Render HTML list of recent shadow-dropped posts that AI still rated high."""
    misses = await post_repo.get_shadow_misses(hours=168, limit=limit, min_score=min_score)
    if not misses:
        return "✅ 7 ngày qua chưa ghi nhận bài giá trị nào bị Shadow Filter gắn cờ sót."

    lines = [f"🔎 <b>{len(misses)} bài hay bị Shadow Filter gắn cờ (7 ngày gần nhất):</b>"]
    for idx, row in enumerate(misses, start=1):
        title = str(row.get("title_vi") or row.get("raw_title") or "(không tiêu đề)")[:95]
        src = str(row.get("source_name") or "-")[:28]
        reason = str(row.get("rule_reason") or "-")
        score = int(row.get("relevance_score") or 0)
        status = str(row.get("delivery_status") or "-")
        lines.append(
            f"{idx}. <b>#{row['id']}</b> [<code>{score}/10</code>, {html.escape(status)}] "
            f"<i>{html.escape(src)}</i>\n"
            f"   {html.escape(title)}\n"
            f"   ↳ rule: <code>{html.escape(reason)}</code>"
        )
    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3920].rsplit("\n", 1)[0] + "\n<i>... (đã rút gọn)</i>"
    return text
