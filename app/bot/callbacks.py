"""Inline button callback handlers for dashboard, watchlists, sources, topics, and feedback."""

import html

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.bot.deal_presets import PRESET_BY_SLUG
from app.bot.keyboards import (
    build_dashboard_keyboard,
    build_deal_hub_keyboard,
    build_quick_scan_keyboard,
    build_source_detail_keyboard,
    build_source_list_keyboard,
    build_source_topic_picker_keyboard,
    build_sync_tg_keyboard,
    build_topic_bind_keyboard,
    build_topic_picker_for_sources_keyboard,
    build_topic_source_assign_keyboard,
    build_watch_detail_keyboard,
    build_watch_list_keyboard,
)
from app.bot.middlewares import is_admin
from app.bot.publisher import TelegramPublisher
from app.bot.topic_provisioner import auto_provision_all_topics, ensure_watch_topic
from app.bot.views import (
    list_assignable_topics,
    render_dashboard_text,
    render_deal_hub_text,
    render_quick_scan_text,
    render_source_detail_text,
    render_source_list_text,
    render_topic_list_text,
    render_topic_sources_text,
    render_watch_detail_text,
    render_watch_list_text,
)
from app.collectors.feed_poller import FeedPoller
from app.collectors.telegram_userbot import TelegramUserbot
from app.config import Settings
from app.pipeline.ai_processor import AIProcessor
from app.pipeline.rule_compiler import compile_and_save_watch_profile
from app.pipeline.rule_filter import CURATED_WATCH_SLUGS
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.usage_repo import UsageRepository
from app.repositories.watch_repo import WatchRepository
from app.scheduler.jobs import run_digest_job

callback_router = Router(name="callbacks")


async def _safe_edit(
    message: Message | None,
    text: str,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if message is None:
        return
    try:
        await message.edit_text(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


async def _refresh_topic_bind_message(
    message: Message | None,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    *,
    explicit_thread_id: int | None = None,
    use_message_thread: bool = True,
) -> None:
    """Re-render the topic list and 1-tap bind/toggle keyboard in place."""
    if message is None:
        return
    in_group = message.chat.type in ("group", "supergroup")
    thread_id = message.message_thread_id if use_message_thread else explicit_thread_id
    watches = await watch_repo.list_watches()
    routes = await settings_repo.list_topic_routes()
    text = await render_topic_list_text(
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        current_thread_id=thread_id,
        in_group=in_group,
    )
    await _safe_edit(
        message,
        text,
        reply_markup=build_topic_bind_keyboard(
            watches,
            [c for c, _, _ in routes],
            thread_id,
            in_group=in_group,
            disabled_categories={c for c, _, en in routes if not en},
        ),
    )


async def _refresh_deal_hub_message(
    message: Message | None,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
) -> None:
    """Re-render the Deal & Sale Hub status and preset toggles in place."""
    if message is None:
        return
    watches = await watch_repo.list_watches()
    deal_thread_id = (await settings_repo.get_all_topic_threads()).get("Deal")
    disabled_cats = await settings_repo.get_disabled_categories()
    deal_broad_enabled = "Deal" not in disabled_cats
    await _safe_edit(
        message,
        render_deal_hub_text(watches, deal_broad_enabled, deal_thread_id),
        reply_markup=build_deal_hub_keyboard(watches, deal_broad_enabled, deal_thread_id),
    )


@callback_router.callback_query(F.data == "ui:noop")
async def cb_noop(callback: CallbackQuery) -> None:
    await callback.answer()


@callback_router.callback_query(F.data == "ui:close")
async def cb_close(callback: CallbackQuery, settings: Settings) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return
    if callback.message:
        await callback.message.delete()
    await callback.answer()


@callback_router.callback_query(F.data.startswith("dash:"))
async def cb_dashboard(
    callback: CallbackQuery,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
    publisher: TelegramPublisher,
    usage_repo: UsageRepository | None = None,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    parts = (callback.data or "").split(":", 2)
    group = parts[1] if len(parts) > 1 else ""
    action = parts[2] if len(parts) > 2 else ""

    if group == "mode" and action == "toggle":
        current = await settings_repo.get_mode()
        new_mode = "broad" if current == "strict" else "strict"
        await settings_repo.set_mode(new_mode)  # type: ignore[arg-type]
        await callback.answer(f"Đã chuyển sang chế độ {new_mode.upper()}")
        action = "home"
        group = "nav"
    elif group == "thresh" and action in ("up", "down"):
        current = await settings_repo.get_threshold()
        new_val = min(10, current + 1) if action == "up" else max(1, current - 1)
        await settings_repo.set_threshold(new_val)
        await callback.answer(f"Ngưỡng AI: {new_val}/10")
        action = "home"
        group = "nav"
    elif group == "act" and action == "digest":
        count = await run_digest_job(post_repo, settings_repo, publisher)
        msg = (
            f"✅ Đã gửi bản tin tổng hợp gồm {count} bài."
            if count > 0
            else "📭 Hiện chưa có bài nào trong hàng đợi Digest."
        )
        await callback.answer(msg, show_alert=True)
        return
    elif group == "act" and action == "sync_tg":
        if not userbot.is_running:
            await callback.answer(
                "⚠️ Chưa bật Telethon Userbot (cần TELEGRAM_API_ID & TELEGRAM_API_HASH trong .env). "
                "Kênh công khai @username vẫn tự quét được bình thường qua nút /source add!",
                show_alert=True,
            )
            return
        channels = await userbot.list_joined_channels(limit=30)
        if not channels:
            await callback.answer("Userbot chưa tham gia kênh nào.", show_alert=True)
            return
        existing = {
            s.identifier.lower()
            for s in await source_repo.list_sources(source_type="telegram")
        }
        await _safe_edit(
            callback.message,
            "📲 <b>Chọn kênh Telegram Userbot đã tham gia để bật/tắt theo dõi:</b>",
            reply_markup=build_sync_tg_keyboard(channels, existing),
        )
        await callback.answer()
        return
    elif group == "help":
        if action == "watch_add":
            help_html = (
                "➕ <b>THÊM NHU CẦU MỚI (WATCHLIST)</b>\n\n"
                "Hãy gửi tin nhắn theo mẫu sau:\n"
                "<code>/watch add Tên ngắn gọn | Mô tả rõ nội dung muốn săn | Điều kiện loại trừ (tùy chọn)</code>\n\n"
                "<b>Ví dụ:</b>\n"
                "<code>/watch add Tool Dev | Tài khoản sinh viên, gói miễn phí GitHub Copilot, JetBrains, Cursor | Bỏ qua tuyển dụng</code>"
            )
            back_cb = "dash:nav:watch"
        else:
            help_html = (
                "➕ <b>THÊM NGUỒN TIN MỚI</b>\n\n"
                "• <b>Kênh Telegram:</b> <code>/source add @ten_kenh</code> (hoặc <b>Forward</b> 1 bài bất kỳ vào chat riêng với Bot)\n"
                "• <b>Reddit (lọc sẵn):</b> <code>/source add r/vps+selfhosted | free OR promo</code>\n"
                "• <b>Website / RSS:</b> <code>/source add https://lowendbox.com</code>\n"
                "• <b>Facebook / LinkedIn (qua RSSHub):</b> <code>/source add https://www.facebook.com/bloggiamgia.vn</code> hoặc <code>https://www.linkedin.com/company/huggingface</code>"
            )
            back_cb = "dash:nav:source"
        await _safe_edit(
            callback.message,
            help_html,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text="⬅️ Quay lại", callback_data=back_cb)]]
            ),
        )
        await callback.answer()
        return
    else:
        await callback.answer()

    if group == "nav":
        if action == "home":
            mode = await settings_repo.get_mode()
            threshold = await settings_repo.get_threshold()
            text = await render_dashboard_text(
                settings=settings,
                settings_repo=settings_repo,
                watch_repo=watch_repo,
                source_repo=source_repo,
                post_repo=post_repo,
                userbot=userbot,
                usage_repo=usage_repo,
            )
            await _safe_edit(
                callback.message,
                text,
                reply_markup=build_dashboard_keyboard(mode, threshold),
            )
        elif action == "watch":
            watches = await watch_repo.list_watches()
            await _safe_edit(
                callback.message,
                render_watch_list_text(watches),
                reply_markup=build_watch_list_keyboard(watches, shift=0),
            )
        elif action == "source":
            sources = await source_repo.list_sources()
            await _safe_edit(
                callback.message,
                render_source_list_text(sources),
                reply_markup=build_source_list_keyboard(sources, page=0, shift=0),
            )
        elif action == "topic":
            await _refresh_topic_bind_message(callback.message, watch_repo, settings_repo)
        elif action == "block":
            kws = await settings_repo.list_blocked_keywords()
            kw_lines = (
                "\n".join(f"• <code>{html.escape(k)}</code>" for k in kws)
                if kws
                else "<i>Danh sách đang trống.</i>"
            )
            await _safe_edit(
                callback.message,
                f"🚫 <b>TỪ KHÓA CHẶN ({len(kws)})</b>\n{kw_lines}\n\n"
                "Dùng <code>/block add &lt;từ&gt;</code> hoặc <code>/block del &lt;từ&gt;</code>.",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home")]
                    ]
                ),
            )


@callback_router.callback_query(F.data.startswith("fb:"))
async def cb_feedback(
    callback: CallbackQuery,
    settings: Settings,
    post_repo: PostRepository,
    watch_repo: WatchRepository,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới đánh giá được.", show_alert=True)
        return

    parts = (callback.data or "").split(":", 2)
    if len(parts) != 3 or not parts[2].isdigit():
        await callback.answer("Dữ liệu không hợp lệ.")
        return

    action = parts[1]
    post_id = int(parts[2])
    if action == "up":
        await callback.answer("👍 Đã ghi nhận bài chuẩn nhu cầu!")
        return

    if action == "down":
        post = await post_repo.get_by_id(post_id)
        if post is None:
            await callback.answer("Không tìm thấy bài viết trong DB.")
            return
        sample_title = post.raw_title or post.title_vi
        added_any = False
        for slug in post.matched_watch_slugs:
            if await watch_repo.add_negative_example(slug, sample_title):
                added_any = True
        msg = (
            "👎 Đã lưu mẫu loại trừ để AI tránh gửi bài tương tự!"
            if added_any
            else "👎 Đã ghi nhận phản hồi."
        )
        await callback.answer(msg, show_alert=True)


@callback_router.callback_query(F.data.startswith("deal:"))
async def cb_deal_hub(
    callback: CallbackQuery,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    ai_processor: AIProcessor | None = None,
) -> None:
    """Handle Deal & Sale Hub navigation, mode toggle, and 1-tap preset switches."""
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    parts = (callback.data or "").split(":", 2)
    action = parts[1] if len(parts) > 1 else ""

    if action == "hub":
        await callback.answer()
        await _refresh_deal_hub_message(callback.message, watch_repo, settings_repo)
        return

    if action == "mode" and (parts[2] if len(parts) > 2 else "") == "toggle":
        res = await settings_repo.toggle_category_enabled("Deal")
        if res is not None:
            _, new_enabled = res
            msg = (
                "🌐 Đã mở nhận tất cả Deal chung!"
                if new_enabled
                else "🎯 Đã khóa Deal rác — chỉ nhận theo nhu cầu bạn bật!"
            )
            await callback.answer(msg, show_alert=True)
        else:
            await callback.answer()
        await _refresh_deal_hub_message(callback.message, watch_repo, settings_repo)
        return

    if action == "preset" and len(parts) == 3:
        slug = parts[2]
        preset = PRESET_BY_SLUG.get(slug)
        if preset is None:
            await callback.answer("Không tìm thấy mẫu săn deal.")
            return

        deal_thread_id = (await settings_repo.get_all_topic_threads()).get("Deal")
        existing = await watch_repo.get_by_slug(slug)
        if existing is None:
            created = await watch_repo.create_watch(
                name=preset.name,
                description=preset.description,
                exclude_rules=preset.exclude_rules,
                status="active",
                target_thread_id=deal_thread_id,
                slug=preset.slug,
            )
            await callback.answer(f"✅ Đã bật săn: {preset.name}")
            if created.slug.lower() not in CURATED_WATCH_SLUGS and ai_processor is not None:
                await compile_and_save_watch_profile(created, watch_repo, ai_processor)
            await _refresh_deal_hub_message(callback.message, watch_repo, settings_repo)
            return
        else:
            new_status = "paused" if existing.status == "active" else "active"
            updated = await watch_repo.set_status(existing.id, new_status)
            if updated and updated.target_thread_id is None and deal_thread_id is not None:
                await watch_repo.bind_thread(updated.id, deal_thread_id)
            toast = (
                f"✅ Đã bật săn: {preset.name}"
                if new_status == "active"
                else f"⏸ Đã tạm tắt: {preset.name}"
            )
        await callback.answer(toast)
        await _refresh_deal_hub_message(callback.message, watch_repo, settings_repo)
        return

    await callback.answer()


@callback_router.callback_query(F.data.startswith("w:"))
async def cb_watch(
    callback: CallbackQuery,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "list":
        shift = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        watches = await watch_repo.list_watches()
        await _safe_edit(
            callback.message,
            render_watch_list_text(watches),
            reply_markup=build_watch_list_keyboard(watches, shift=shift),
        )
        await callback.answer()
        return

    if len(parts) < 3 or not parts[2].isdigit():
        await callback.answer()
        return
    watch_id = int(parts[2])
    deal_thread_id = (await settings_repo.get_all_topic_threads()).get("Deal")

    if action == "detail":
        item = await watch_repo.get_by_id(watch_id)
        if item is None:
            await callback.answer("Không tìm thấy mục Watchlist.", show_alert=True)
            return
        await _safe_edit(
            callback.message,
            render_watch_detail_text(item),
            reply_markup=build_watch_detail_keyboard(item, deal_thread_id=deal_thread_id),
        )
        await callback.answer()
        return

    if action == "set" and len(parts) >= 4 and parts[3] in ("active", "digest_only", "paused"):
        updated = await watch_repo.set_status(watch_id, parts[3])  # type: ignore[arg-type]
        if updated:
            await callback.answer(f"Đã chuyển '{updated.name}' sang {updated.status}")
            await _safe_edit(
                callback.message,
                render_watch_detail_text(updated),
                reply_markup=build_watch_detail_keyboard(updated, deal_thread_id=deal_thread_id),
            )
        return

    if action == "todeal":
        if deal_thread_id is None:
            await callback.answer("⚠️ Chưa tìm thấy Topic Săn Sale & Deal (/topic auto).", show_alert=True)
            return
        updated = await watch_repo.bind_thread(watch_id, deal_thread_id)
        if updated:
            await callback.answer("🔥 Đã chuyển về Topic Săn Sale & Deal!", show_alert=True)
            await _safe_edit(
                callback.message,
                render_watch_detail_text(updated),
                reply_markup=build_watch_detail_keyboard(updated, deal_thread_id=deal_thread_id),
            )
        else:
            await callback.answer("Không tìm thấy mục Watchlist.", show_alert=True)
        return

    if action == "split":
        item = await watch_repo.get_by_id(watch_id)
        if item is None:
            await callback.answer("Không tìm thấy mục Watchlist.", show_alert=True)
            return
        if not settings.target_group_id or callback.bot is None:
            await callback.answer("❌ Chưa cấu hình TARGET_GROUP_ID.", show_alert=True)
            return
        unbound = await watch_repo.bind_thread(watch_id, None)
        assert unbound is not None
        created_watch, _, _ = await ensure_watch_topic(
            callback.bot, settings.target_group_id, unbound, watch_repo
        )
        await callback.answer(
            f"🧵 Đã tách ra Topic riêng 🎯 {created_watch.name} (#{created_watch.target_thread_id})!",
            show_alert=True,
        )
        await _safe_edit(
            callback.message,
            render_watch_detail_text(created_watch),
            reply_markup=build_watch_detail_keyboard(created_watch, deal_thread_id=deal_thread_id),
        )
        return

    if action == "toggle":
        updated = await watch_repo.cycle_status(watch_id)
        if updated:
            await callback.answer(f"Đã chuyển '{updated.name}' sang {updated.status}")
        watches = await watch_repo.list_watches()
        await _safe_edit(
            callback.message,
            render_watch_list_text(watches),
            reply_markup=build_watch_list_keyboard(watches),
        )
        return

    if action == "cdel":
        item = await watch_repo.get_by_id(watch_id)
        if item:
            await _safe_edit(
                callback.message,
                render_watch_detail_text(item) + "\n\n⚠️ <b>Bạn chắc chắn muốn xóa mục này?</b>",
                reply_markup=build_watch_detail_keyboard(
                    item, confirm_delete=True, deal_thread_id=deal_thread_id
                ),
            )
        await callback.answer()
        return

    if action == "del":
        await watch_repo.delete_watch(watch_id)
        await callback.answer("🗑 Đã xóa mục Watchlist")
        watches = await watch_repo.list_watches()
        await _safe_edit(
            callback.message,
            render_watch_list_text(watches),
            reply_markup=build_watch_list_keyboard(watches),
        )


def _format_scan_result_alert(title: str, enqueued: int, err: str | None) -> str:
    if err:
        return f"⚠️ Lỗi khi quét '{title}': {err[:140]}"
    if enqueued > 0:
        return (
            f"⚡ Đã lấy {enqueued} bài MỚI từ '{title}'!\n"
            "Đang ưu tiên xếp đầu hàng đợi AI..."
        )
    return f"✅ Đã quét '{title}' — Hiện chưa có bài mới nào chưa đọc."


@callback_router.callback_query(F.data.startswith("s:"))
async def cb_source(
    callback: CallbackQuery,
    settings: Settings,
    source_repo: SourceRepository,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    feed_poller: FeedPoller,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "page":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        shift = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            render_source_list_text(sources),
            reply_markup=build_source_list_keyboard(sources, page=page, shift=shift),
        )
        await callback.answer()
        return

    if action == "qscan":
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            render_quick_scan_text(sources),
            reply_markup=build_quick_scan_keyboard(sources, page=page),
        )
        await callback.answer()
        return

    if action in ("qall", "scan_all"):
        page = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        enabled_sources = await source_repo.list_sources(enabled_only=True)
        scanned, enqueued = await feed_poller.poll_sources_batch(enabled_sources)
        await callback.answer(
            f"🚀 Đã quét {scanned} nguồn đang bật → thu được {enqueued} bài MỚI!",
            show_alert=True,
        )
        all_sources = await source_repo.list_sources()
        if action == "qall":
            await _safe_edit(
                callback.message,
                render_quick_scan_text(all_sources),
                reply_markup=build_quick_scan_keyboard(all_sources, page=page),
            )
        else:
            await _safe_edit(
                callback.message,
                render_source_list_text(all_sources),
                reply_markup=build_source_list_keyboard(all_sources, page=page, shift=0),
            )
        return

    if len(parts) < 3 or not parts[2].isdigit():
        await callback.answer()
        return

    source_id = int(parts[2])
    page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0

    if action == "detail":
        src = await source_repo.get_by_id(source_id)
        if src is None:
            await callback.answer("Không tìm thấy nguồn.", show_alert=True)
            return
        await _safe_edit(
            callback.message,
            render_source_detail_text(src),
            reply_markup=build_source_detail_keyboard(src, page=page),
        )
        await callback.answer()
        return

    if action in ("scan", "qone"):
        src = await source_repo.get_by_id(source_id)
        if src is None:
            await callback.answer("Không tìm thấy nguồn.", show_alert=True)
            return
        enqueued = await feed_poller.poll_source(src, force_scan=True)
        refreshed = await source_repo.get_by_id(source_id) or src
        await callback.answer(
            _format_scan_result_alert(refreshed.title, enqueued, refreshed.last_error),
            show_alert=True,
        )
        if action == "qone":
            all_sources = await source_repo.list_sources()
            await _safe_edit(
                callback.message,
                render_quick_scan_text(all_sources),
                reply_markup=build_quick_scan_keyboard(all_sources, page=page),
            )
        else:
            await _safe_edit(
                callback.message,
                render_source_detail_text(refreshed),
                reply_markup=build_source_detail_keyboard(refreshed, page=page),
            )
        return

    if action == "prio" and len(parts) >= 5 and parts[3].isdigit():
        prio_val = int(parts[3])
        page = int(parts[4]) if parts[4].isdigit() else 0
        interval_map = {2: 5, 1: 15, 0: 30}
        updated = await source_repo.set_priority(
            source_id, prio_val, poll_interval_min=interval_map.get(prio_val)
        )
        if updated:
            label_map = {2: "🔥 Cao (5p)", 1: "⚡ Thường (15p)", 0: "🌙 Thấp (30p)"}
            await callback.answer(
                f"Đã chỉnh '{updated.title}' → {label_map.get(updated.priority, 'Thường')}"
            )
            await _safe_edit(
                callback.message,
                render_source_detail_text(updated),
                reply_markup=build_source_detail_keyboard(updated, page=page),
            )
        else:
            await callback.answer("Không tìm thấy nguồn.")
        return

    if action == "ptopic":
        src = await source_repo.get_by_id(source_id)
        if src is None:
            await callback.answer("Không tìm thấy nguồn.", show_alert=True)
            return
        topics = await list_assignable_topics(watch_repo, settings_repo)
        await _safe_edit(
            callback.message,
            f"📌 <b>GÁN NGUỒN ƯU TIÊN CHO TOPIC</b>\n"
            f"• Nguồn: <b>{html.escape(src.title)}</b>\n\n"
            "Chọn Topic đích bạn muốn ưu tiên nhận tin từ nguồn này:",
            reply_markup=build_source_topic_picker_keyboard(
                src.id, page, topics, src.preferred_thread_id
            ),
        )
        await callback.answer()
        return

    if action == "set_t" and len(parts) >= 5:
        thread_raw = parts[3]
        page = int(parts[4]) if parts[4].isdigit() else 0
        if thread_raw == "none":
            updated = await source_repo.set_preferred_topic(source_id, None, "")
            toast = "🔄 Đã bỏ gán riêng — AI sẽ tự phân loại Topic."
        elif thread_raw.lstrip("-").isdigit():
            tid = int(thread_raw)
            topics = dict(await list_assignable_topics(watch_repo, settings_repo))
            label = topics.get(tid, f"Topic #{tid}")
            updated = await source_repo.set_preferred_topic(
                source_id, tid, label, boost_priority=True
            )
            toast = f"📌 Đã gán ưu tiên cho '{label}' (#{tid}) & nâng mức quét 🔥 Cao!"
        else:
            await callback.answer()
            return

        if updated:
            await callback.answer(toast, show_alert=True)
            await _safe_edit(
                callback.message,
                render_source_detail_text(updated),
                reply_markup=build_source_detail_keyboard(updated, page=page),
            )
        else:
            await callback.answer("Không tìm thấy nguồn.")
        return

    if action == "toggle":
        src = await source_repo.toggle_enabled(source_id)
        if src:
            await callback.answer(f"{'✅ Đã bật' if src.enabled else '⏸ Đã tạm dừng'}: {src.title}")
            await _safe_edit(
                callback.message,
                render_source_detail_text(src),
                reply_markup=build_source_detail_keyboard(src, page=page),
            )
        return

    if action == "poll":
        src = await source_repo.get_by_id(source_id)
        if src:
            notify_chat_id = (
                callback.message.chat.id
                if callback.message and callback.message.chat.type == "private"
                else callback.from_user.id
            )
            enqueued = await feed_poller.poll_source(
                src, force_latest=2, notify_chat_id=notify_chat_id
            )
            refreshed = await source_repo.get_by_id(source_id) or src
            await callback.answer(
                f"⏳ Đang dịch & gửi thử {enqueued} bài mới nhất từ '{src.title}' (chờ ~5 giây)...",
                show_alert=True,
            )
            await _safe_edit(
                callback.message,
                render_source_detail_text(refreshed),
                reply_markup=build_source_detail_keyboard(refreshed, page=page),
            )
        else:
            await callback.answer("Không tìm thấy nguồn.")
        return

    if action == "cdel":
        src = await source_repo.get_by_id(source_id)
        if src:
            await _safe_edit(
                callback.message,
                render_source_detail_text(src) + "\n\n⚠️ <b>Bạn chắc chắn muốn xóa nguồn này?</b>",
                reply_markup=build_source_detail_keyboard(src, page=page, confirm_delete=True),
            )
        await callback.answer()
        return

    if action == "del":
        await source_repo.delete_source(source_id)
        await callback.answer("🗑 Đã xóa nguồn.")
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            render_source_list_text(sources),
            reply_markup=build_source_list_keyboard(sources, page=page, shift=0),
        )


@callback_router.callback_query(F.data.startswith("tsrc:"))
async def cb_topic_sources(
    callback: CallbackQuery,
    settings: Settings,
    source_repo: SourceRepository,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    feed_poller: FeedPoller,
) -> None:
    """Handle Topic-side source priority assignment and immediate topic-scoped scan."""
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    parts = (callback.data or "").split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "pick":
        topics = await list_assignable_topics(watch_repo, settings_repo)
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            "⭐ <b>GÁN NGUỒN ƯU TIÊN THEO TOPIC</b>\n"
            "Chọn một Topic bên dưới để gắn các nguồn ưu tiên quét cho Topic đó:",
            reply_markup=build_topic_picker_for_sources_keyboard(topics, sources),
        )
        await callback.answer()
        return

    if len(parts) < 3 or not parts[2].lstrip("-").isdigit():
        await callback.answer()
        return
    tid = int(parts[2])
    topics_map = dict(await list_assignable_topics(watch_repo, settings_repo))
    topic_label = topics_map.get(tid, f"Topic #{tid}")

    if action == "list":
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            render_topic_sources_text(topic_label, tid, sources),
            reply_markup=build_topic_source_assign_keyboard(tid, sources, page=page),
        )
        await callback.answer()
        return

    if action == "tog" and len(parts) >= 5 and parts[3].isdigit():
        src_id = int(parts[3])
        page = int(parts[4]) if parts[4].isdigit() else 0
        src = await source_repo.get_by_id(src_id)
        if src is None:
            await callback.answer("Không tìm thấy nguồn.")
            return
        if src.preferred_thread_id == tid:
            await source_repo.set_preferred_topic(src_id, None, "")
            await callback.answer(f"⬜ Đã gỡ '{src.title}' khỏi ưu tiên {topic_label}")
        else:
            await source_repo.set_preferred_topic(
                src_id, tid, topic_label, boost_priority=True
            )
            await callback.answer(f"⭐ Đã gắn '{src.title}' ưu tiên cho {topic_label}!")
        sources = await source_repo.list_sources()
        await _safe_edit(
            callback.message,
            render_topic_sources_text(topic_label, tid, sources),
            reply_markup=build_topic_source_assign_keyboard(tid, sources, page=page),
        )
        return

    if action == "scan":
        bound = await source_repo.list_by_preferred_thread(tid)
        if not bound:
            await callback.answer(
                "⚠️ Topic này chưa có nguồn nào được gán ưu tiên!",
                show_alert=True,
            )
            return
        scanned, enqueued = await feed_poller.poll_sources_batch(bound)
        await callback.answer(
            f"⚡ Đã quét {scanned} nguồn ưu tiên của '{topic_label}' → thu được {enqueued} bài MỚI!",
            show_alert=True,
        )
        return

    await callback.answer()


@callback_router.callback_query(F.data.startswith("tbind:"))
async def cb_topic_bind(
    callback: CallbackQuery,
    settings: Settings,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    if callback.data == "tbind:auto:run":
        if not settings.target_group_id or callback.bot is None:
            await callback.answer("❌ Chưa cấu hình TARGET_GROUP_ID.", show_alert=True)
            return
        created_list = await auto_provision_all_topics(
            callback.bot, settings.target_group_id, watch_repo, settings_repo
        )
        msg = (
            f"🪄 Đã tạo/đồng bộ {len(created_list)} Topic trong Group!"
            if created_list
            else "✅ Toàn bộ các Topic đều đã đúng chuẩn tên & hợp lệ rồi!"
        )
        await callback.answer(msg, show_alert=True)
        await _refresh_topic_bind_message(callback.message, watch_repo, settings_repo)
        return

    if (callback.data or "").startswith("tbind:toggle:"):
        cat_arg = (callback.data or "")[len("tbind:toggle:") :]
        res = await settings_repo.toggle_category_enabled(cat_arg)
        if res is None:
            await callback.answer("❌ Chủ đề này không hỗ trợ bật/tắt.", show_alert=True)
            return
        canonical, new_enabled = res
        alert_msg = (
            f"🌐 Đã mở nhận tin chung cho '{canonical}'!"
            if new_enabled
            else f"🎯 Đã tắt lấy đại trà '{canonical}' — giờ chỉ nhận bài khớp Watchlist!"
        )
        await callback.answer(alert_msg, show_alert=True)
        await _refresh_topic_bind_message(callback.message, watch_repo, settings_repo)
        return

    parts = (callback.data or "").split(":", 3)
    if len(parts) != 4:
        await callback.answer()
        return

    kind, target, thread_raw = parts[1], parts[2], parts[3]
    thread_id: int | None = None if thread_raw == "none" else int(thread_raw)

    if kind == "w" and target.isdigit():
        updated = await watch_repo.bind_thread(int(target), thread_id)
        if updated:
            await callback.answer(f"✅ Đã gắn '{updated.name}' vào Topic này!", show_alert=True)
    elif kind == "c":
        cat = await settings_repo.bind_category_topic(target, thread_id)
        await callback.answer(f"✅ Đã gắn chủ đề '{cat}' vào Topic này!", show_alert=True)
    else:
        await callback.answer()
        return

    await _refresh_topic_bind_message(
        callback.message,
        watch_repo,
        settings_repo,
        explicit_thread_id=thread_id,
        use_message_thread=False,
    )


@callback_router.callback_query(F.data.startswith("tg_add:"))
async def cb_tg_add(
    callback: CallbackQuery,
    settings: Settings,
    source_repo: SourceRepository,
    userbot: TelegramUserbot,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    identifier = (callback.data or "")[len("tg_add:") :].strip()
    if not identifier:
        await callback.answer("Thiếu định danh kênh.")
        return

    existing = await source_repo.get_by_identifier("telegram", identifier)
    if existing is not None:
        toggled = await source_repo.toggle_enabled(existing.id)
        state = "✅ Bật theo dõi" if toggled and toggled.enabled else "⏸ Tạm tắt"
        await callback.answer(f"{state}: {existing.title}")
        return

    title = identifier
    if userbot.is_running and identifier.startswith("@"):
        ok, joined_title = await userbot.join_channel_safe(identifier)
        if ok:
            title = joined_title

    record, _ = await source_repo.add_source("telegram", identifier, title=title)
    await callback.answer(f"✅ Đã thêm kênh {record.title}!", show_alert=True)
