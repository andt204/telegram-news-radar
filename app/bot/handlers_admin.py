"""Admin command handlers, Telegram slash menu, and reply-keyboard shortcuts."""

import html

from aiogram import Bot, F, Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeDefault,
    Message,
    MessageOriginChannel,
)
import httpx
from loguru import logger

from app.bot.keyboards import (
    BTN_DASHBOARD,
    BTN_DEALS,
    BTN_DIGEST,
    BTN_SOURCES,
    BTN_STATUS,
    BTN_TOPICS,
    BTN_WATCHLIST,
    build_dashboard_keyboard,
    build_deal_hub_keyboard,
    build_forward_confirm_keyboard,
    build_main_reply_keyboard,
    build_source_list_keyboard,
    build_sync_tg_keyboard,
    build_topic_bind_keyboard,
    build_watch_list_keyboard,
)
from app.bot.middlewares import is_admin
from app.bot.publisher import TelegramPublisher
from app.bot.topic_provisioner import auto_provision_all_topics, ensure_watch_topic
from app.bot.views import (
    render_budget_recent_html,
    render_budget_status_html,
    render_dashboard_text,
    render_deal_hub_text,
    render_rules_misses_html,
    render_rules_status_html,
    render_source_list_text,
    render_status_text,
    render_topic_list_text,
    render_watch_list_text,
)
from app.collectors.feed_poller import FeedPoller
from app.collectors.source_discovery import discover_feed_url
from app.collectors.telegram_userbot import TelegramUserbot
from app.config import Settings
from app.pipeline.ai_processor import AIProcessor
from app.pipeline.rule_compiler import (
    compile_and_save_watch_profile,
    format_rule_profile_summary_html,
)
from app.pipeline.rule_filter import CURATED_WATCH_SLUGS
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import (
    VALID_RULE_MODES,
    SettingsRepository,
)
from app.repositories.source_repo import SourceRepository, parse_source_input
from app.repositories.usage_repo import (
    SETTING_BUDGET_BYPASS_DAY,
    SETTING_BUDGET_MODE,
    SETTING_BUDGET_REQUEST_LIMIT,
    SETTING_BUDGET_TOKEN_LIMIT,
    VALID_BUDGET_MODES,
    UsageRepository,
    today_utc7_str,
)
from app.repositories.watch_repo import WatchRepository
from app.scheduler.jobs import run_digest_job

admin_router = Router(name="admin_commands")

BOT_COMMANDS = [
    BotCommand(command="menu", description="Mở Bảng điều khiển nút bấm trực quan"),
    BotCommand(command="deal", description="Mở Trung tâm Săn Sale & Deal trực quan"),
    BotCommand(command="status", description="Xem trạng thái hệ thống & thống kê 24h"),
    BotCommand(command="budget", description="Xem & chỉnh giới hạn token/request AI trong ngày"),
    BotCommand(command="rules", description="Xem & chỉnh bộ lọc rule trước AI (shadow | enforce | off)"),
    BotCommand(command="watch", description="Quản lý nhu cầu săn tin (list | add Tên|Mô tả | del)"),
    BotCommand(command="source", description="Quản lý nguồn tin (list | add @kênh/URL | import | sync_tg)"),
    BotCommand(command="mode", description="Đổi chế độ lọc: /mode strict hoặc /mode broad"),
    BotCommand(command="threshold", description="Chỉnh ngưỡng điểm AI 1-10 (VD: /threshold 8)"),
    BotCommand(command="topic", description="Xem hoặc gán Topic nhận tin 1 chạm"),
    BotCommand(command="digest", description="Gửi ngay bản tin tổng hợp cuối ngày"),
    BotCommand(command="block", description="Quản lý từ khóa chặn (list | add <từ> | del <từ>)"),
    BotCommand(command="id", description="Lấy User ID, Chat ID và Topic Thread ID"),
    BotCommand(command="help", description="Xem bảng hướng dẫn đầy đủ các lệnh"),
]


async def setup_bot_commands(bot: Bot) -> None:
    """Register Telegram `/` slash-command suggestions for private & group chats."""
    for scope in (
        BotCommandScopeDefault(),
        BotCommandScopeAllPrivateChats(),
        BotCommandScopeAllGroupChats(),
    ):
        await bot.set_my_commands(commands=BOT_COMMANDS, scope=scope)
    logger.info("Registered Telegram command menu ({} commands)", len(BOT_COMMANDS))


async def _require_admin(message: Message, settings: Settings) -> bool:
    user_id = message.from_user.id if message.from_user else None
    if is_admin(user_id, settings):
        return True
    await message.reply(
        "⛔ Bạn chưa có quyền Admin. Dùng lệnh /id để lấy User ID rồi thêm vào ADMIN_USER_IDS trong .env."
    )
    return False


@admin_router.message(Command("id"))
async def cmd_id(message: Message) -> None:
    """Return User ID, Chat ID, and Topic Thread ID for quick setup."""
    user_id = message.from_user.id if message.from_user else "N/A"
    chat_id = message.chat.id
    thread_id = message.message_thread_id
    lines = [
        f"👤 <b>User ID:</b> <code>{user_id}</code>",
        f"💬 <b>Chat ID:</b> <code>{chat_id}</code>",
    ]
    if thread_id is not None:
        lines.append(f"🧵 <b>Topic Thread ID:</b> <code>{thread_id}</code>")
    await message.reply("\n".join(lines), parse_mode=ParseMode.HTML)


@admin_router.message(Command("cancel"))
async def cmd_cancel(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    await message.reply("❎ Đã hủy thao tác nhập liệu hiện tại.")


@admin_router.message(Command("start"))
async def cmd_start(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
    usage_repo: UsageRepository | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()

    if message.chat.type == "private":
        await message.answer(
            "👋 <b>Telegram News Radar</b> đã sẵn sàng!\n"
            "Thanh nút điều khiển nhanh (đã bổ sung <b>🔥 Săn Deal</b>) được ghim ở dưới đáy màn hình.",
            parse_mode=ParseMode.HTML,
            reply_markup=build_main_reply_keyboard(),
        )

    await cmd_menu(
        message=message,
        state=state,
        settings=settings,
        settings_repo=settings_repo,
        watch_repo=watch_repo,
        source_repo=source_repo,
        post_repo=post_repo,
        userbot=userbot,
        usage_repo=usage_repo,
    )


@admin_router.message(Command("menu"))
@admin_router.message(F.chat.type == "private", F.text == BTN_DASHBOARD)
async def cmd_menu(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
    usage_repo: UsageRepository | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()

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
    await message.reply(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=build_dashboard_keyboard(mode, threshold),
    )


@admin_router.message(Command("deal"))
@admin_router.message(F.chat.type == "private", F.text == BTN_DEALS)
async def cmd_deal(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()

    watches = await watch_repo.list_watches()
    deal_thread_id = (await settings_repo.get_all_topic_threads()).get("Deal")
    disabled_cats = await settings_repo.get_disabled_categories()
    deal_broad_enabled = "Deal" not in disabled_cats
    await message.reply(
        render_deal_hub_text(watches, deal_broad_enabled, deal_thread_id),
        parse_mode=ParseMode.HTML,
        reply_markup=build_deal_hub_keyboard(watches, deal_broad_enabled, deal_thread_id),
    )


@admin_router.message(Command("help"))
async def cmd_help(message: Message, settings: Settings) -> None:
    if not await _require_admin(message, settings):
        return
    help_text = (
        "<b>📡 Telegram News Radar — Lệnh quản trị</b>\n\n"
        "<b>0. Giao diện nút bấm trực quan:</b>\n"
        "• /menu — Mở Bảng điều khiển nút bấm (hoặc /start để cập nhật thanh nút đáy)\n"
        "• /deal — Mở Trung tâm Săn Sale &amp; Deal (bật mẫu săn 1 chạm / thêm từng bước)\n\n"
        "<b>1. Phạm vi lọc & Watchlist (Nhu cầu hiện tại):</b>\n"
        "• /status — Xem trạng thái tổng quan & thống kê 24h\n"
        "• /mode [strict|broad] — Đổi chế độ lọc hẹp / mở rộng\n"
        "• /threshold [1-10] — Ngưỡng điểm khớp nhu cầu\n"
        "• /watch — Mở danh sách nút bấm quản lý từng mục\n"
        "• /watch add Tên | Mô tả | Loại trừ (tùy chọn)\n"
        "• /watch del &lt;id_hoặc_slug&gt;\n\n"
        "<b>2. Gán Topic riêng trong Group:</b>\n"
        "• Vào đúng Topic muốn nhận tin và gõ <code>/topic</code> để bấm nút gán 1 chạm\n"
        "• Hoặc gõ: <code>/topic bind &lt;slug_hoặc_AI/Tech/Digest&gt;</code>\n\n"
        "<b>3. Quản lý nguồn tin:</b>\n"
        "• /source — Danh sách nguồn kèm nút chi tiết, bật/tắt & quét thử\n"
        "• /source add &lt;@kênh | r/sub | URL&gt;\n"
        "• /source import (xuống dòng dán nhiều nguồn)\n"
        "• /source sync_tg — Chọn nhanh từ các kênh Userbot đã tham gia\n"
        "• <i>Mẹo:</i> Forward 1 bài từ kênh bất kỳ vào đây để theo dõi 1 chạm!\n\n"
        "<b>4. Khác:</b>\n"
        "• /rules — Xem thống kê &amp; chỉnh Pre-AI Rule Filter (shadow | enforce | off)\n"
        "• /budget — Xem/chỉnh giới hạn token/request AI trong ngày\n"
        "• /block list | add &lt;từ&gt; | del &lt;từ&gt;\n"
        "• /digest — Gửi ngay bản tin tổng hợp cuối ngày"
    )
    await message.reply(help_text, parse_mode=ParseMode.HTML)


@admin_router.message(Command("status"))
@admin_router.message(F.chat.type == "private", F.text == BTN_STATUS)
async def cmd_status(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
    source_repo: SourceRepository,
    post_repo: PostRepository,
    userbot: TelegramUserbot,
    usage_repo: UsageRepository | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()

    text = await render_status_text(
        settings=settings,
        settings_repo=settings_repo,
        watch_repo=watch_repo,
        source_repo=source_repo,
        post_repo=post_repo,
        userbot=userbot,
        usage_repo=usage_repo,
    )
    await message.reply(text, parse_mode=ParseMode.HTML)


@admin_router.message(Command("budget"))
async def cmd_budget(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    usage_repo: UsageRepository | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    if usage_repo is None:
        await message.reply("⚠️ UsageRepository chưa sẵn sàng.")
        return

    raw_args = (message.text or "").split()[1:]
    sub = raw_args[0].lower() if raw_args else "status"

    if sub in ("", "status"):
        text = await render_budget_status_html(
            settings=settings,
            settings_repo=settings_repo,
            usage_repo=usage_repo,
        )
        await message.reply(text, parse_mode=ParseMode.HTML)
        return

    if sub == "recent":
        limit = 10
        if len(raw_args) >= 2:
            try:
                limit = max(1, min(30, int(raw_args[1])))
            except ValueError:
                await message.reply(
                    "❌ Số dòng phải là số nguyên (1-30). VD: <code>/budget recent 10</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
        text = await render_budget_recent_html(usage_repo=usage_repo, limit=limit)
        await message.reply(text, parse_mode=ParseMode.HTML)
        return

    if sub == "set" and len(raw_args) >= 3:
        target = raw_args[1].lower()
        try:
            value = int(raw_args[2])
        except ValueError:
            await message.reply("❌ Giá trị phải là số nguyên >= 0.", parse_mode=ParseMode.HTML)
            return
        if value < 0:
            await message.reply(
                "❌ Giá trị phải >= 0 (0 = không giới hạn).",
                parse_mode=ParseMode.HTML,
            )
            return
        if target in ("tokens", "token"):
            await settings_repo.set_setting(SETTING_BUDGET_TOKEN_LIMIT, str(value))
            label = f"{value:,}" if value > 0 else "không giới hạn"
            await message.reply(
                f"✅ Đã đặt giới hạn token/ngày: <b>{label}</b>",
                parse_mode=ParseMode.HTML,
            )
            return
        if target in ("requests", "request", "req"):
            await settings_repo.set_setting(SETTING_BUDGET_REQUEST_LIMIT, str(value))
            label = f"{value:,}" if value > 0 else "không giới hạn"
            await message.reply(
                f"✅ Đã đặt giới hạn request/ngày: <b>{label}</b>",
                parse_mode=ParseMode.HTML,
            )
            return

    if sub == "mode" and len(raw_args) >= 2:
        new_mode = raw_args[1].lower()
        if new_mode not in VALID_BUDGET_MODES:
            await message.reply(
                "❌ Mode hợp lệ: <code>block</code> | <code>warn</code> | <code>off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await settings_repo.set_setting(SETTING_BUDGET_MODE, new_mode)
        await message.reply(
            f"✅ Đã chuyển chế độ AI budget sang <code>{new_mode.upper()}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    if sub == "resume":
        day = today_utc7_str()
        await settings_repo.set_setting(SETTING_BUDGET_BYPASS_DAY, day)
        await message.reply(
            f"✅ Đã tạm mở chặn budget cho hết ngày <code>{day}</code> (UTC+7).",
            parse_mode=ParseMode.HTML,
        )
        return

    if sub == "reset":
        deleted = await usage_repo.reset_day()
        await settings_repo.set_setting(SETTING_BUDGET_BYPASS_DAY, "")
        await message.reply(
            f"✅ Đã xóa <b>{deleted}</b> bản ghi usage AI của ngày <code>{today_utc7_str()}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply(
        "❓ Cú pháp:\n"
        "• <code>/budget</code> hoặc <code>/budget status</code>\n"
        "• <code>/budget recent [N]</code>\n"
        "• <code>/budget set tokens &lt;N&gt;</code> | <code>requests &lt;N&gt;</code>\n"
        "• <code>/budget mode block|warn|off</code>\n"
        "• <code>/budget resume</code> | <code>/budget reset</code>",
        parse_mode=ParseMode.HTML,
    )


@admin_router.message(Command("rules"))
async def cmd_rules(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    post_repo: PostRepository,
    watch_repo: WatchRepository | None = None,
    ai_processor: AIProcessor | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()

    raw_args = (message.text or "").split()[1:]
    sub = raw_args[0].lower() if raw_args else "status"

    if sub in ("", "status"):
        text = await render_rules_status_html(
            settings=settings,
            settings_repo=settings_repo,
            post_repo=post_repo,
        )
        await message.reply(text, parse_mode=ParseMode.HTML)
        return

    if sub == "mode" and len(raw_args) >= 2:
        new_mode = raw_args[1].lower()
        if new_mode not in VALID_RULE_MODES:
            await message.reply(
                "❌ Mode hợp lệ: <code>shadow</code> | <code>enforce</code> | <code>off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await settings_repo.set_rule_mode(new_mode)  # type: ignore[arg-type]
        await message.reply(
            f"✅ Đã chuyển Pre-AI Rule Filter sang <code>{new_mode.upper()}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if sub == "triage":
        if len(raw_args) < 2:
            cur_triage = await settings_repo.get_batch_triage_mode(
                default=settings.batch_triage_mode
            )
            await message.reply(
                f"🧺 Batch Triage hiện tại: <code>{cur_triage.upper()}</code>\n"
                f"• Gom lô: tối đa <code>{settings.batch_triage_size}</code> bài | "
                f"tối thiểu <code>{settings.batch_triage_min_items}</code> | "
                f"cửa sổ <code>{settings.batch_triage_window_sec:.0f}s</code>\n"
                "Dùng <code>/rules triage shadow|enforce|off</code> để đổi.",
                parse_mode=ParseMode.HTML,
            )
            return
        new_triage = raw_args[1].lower()
        if new_triage not in VALID_RULE_MODES:
            await message.reply(
                "❌ Mode Batch Triage hợp lệ: <code>shadow</code> | <code>enforce</code> | <code>off</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        await settings_repo.set_batch_triage_mode(new_triage)  # type: ignore[arg-type]
        await message.reply(
            f"✅ Đã chuyển Batch Triage sang <code>{new_triage.upper()}</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    if sub == "recompile":
        if watch_repo is None or ai_processor is None:
            await message.reply("⚠️ Thiếu WatchRepository hoặc AIProcessor để biên dịch rule.")
            return
        target = raw_args[1].strip() if len(raw_args) >= 2 else "all"
        if target.lower() == "all":
            watches = await watch_repo.list_watches()
            compilable = [w for w in watches if w.slug.lower() not in CURATED_WATCH_SLUGS]
            if not compilable:
                await message.reply("ℹ️ Chỉ có các Watchlist mặc định (đang dùng bộ rule tinh chỉnh sẵn).")
                return
            status_msg = await message.reply(
                f"⏳ Đang biên dịch rule AI cho <b>{len(compilable)}</b> Watchlist...",
                parse_mode=ParseMode.HTML,
            )
            ok_cnt = 0
            report_lines = ["🧠 <b>KẾT QUẢ BIÊN DỊCH RULE AI:</b>"]
            for w in compilable:
                _, prof = await compile_and_save_watch_profile(w, watch_repo, ai_processor)
                if prof is not None:
                    ok_cnt += 1
                    report_lines.append(
                        f"• ✅ <code>{html.escape(w.slug)}</code>: "
                        f"{len(prof.strong_phrases)} cụm, {len(prof.entities)} thực thể, {len(prof.signals)} tín hiệu"
                    )
                else:
                    report_lines.append(
                        f"• ⚠️ <code>{html.escape(w.slug)}</code>: lỗi biên dịch (giữ fallback)"
                    )
            curated_str = ", ".join(f"<code>{s}</code>" for s in sorted(CURATED_WATCH_SLUGS))
            report_lines.append(
                f"\nHoàn tất: <b>{ok_cnt}/{len(compilable)}</b>. "
                f"<i>(Nhóm mặc định {curated_str} giữ matcher chuyên biệt.)</i>"
            )
            await status_msg.edit_text("\n".join(report_lines), parse_mode=ParseMode.HTML)
            return

        item = (
            await watch_repo.get_by_id(int(target))
            if target.isdigit()
            else await watch_repo.get_by_slug(target)
        )
        if item is None:
            await message.reply(f"❌ Không tìm thấy Watchlist <code>{html.escape(target)}</code>.", parse_mode=ParseMode.HTML)
            return
        _, compiled = await compile_and_save_watch_profile(item, watch_repo, ai_processor)
        curated_note = (
            "\n<i>Lưu ý: slug mặc định này đang ưu tiên bộ matcher tinh chỉnh sẵn ở runtime.</i>"
            if item.slug.lower() in CURATED_WATCH_SLUGS
            else ""
        )
        await message.reply(
            f"🎯 <b>{html.escape(item.name)}</b> (<code>{html.escape(item.slug)}</code>)\n\n"
            f"{format_rule_profile_summary_html(compiled)}{curated_note}",
            parse_mode=ParseMode.HTML,
        )
        return

    if sub == "misses":
        limit = 10
        if len(raw_args) >= 2:
            try:
                limit = max(1, min(30, int(raw_args[1])))
            except ValueError:
                await message.reply(
                    "❌ Số lượng phải là số nguyên (1-30). VD: <code>/rules misses 10</code>",
                    parse_mode=ParseMode.HTML,
                )
                return
        threshold = await settings_repo.get_threshold()
        text = await render_rules_misses_html(
            post_repo=post_repo, limit=limit, min_score=threshold
        )
        await message.reply(text, parse_mode=ParseMode.HTML)
        return

    if sub == "allow":
        allow_sub = raw_args[1].lower() if len(raw_args) >= 2 else "list"
        if allow_sub == "list":
            items = await settings_repo.list_rule_allow_sources()
            if not items:
                await message.reply("Allowlist nguồn rule filter đang trống.")
                return
            rows = "\n".join(f"• <code>{html.escape(x)}</code>" for x in items)
            await message.reply(
                f"✅ <b>ALLOWLIST NGUỒN RULE FILTER:</b>\n{rows}",
                parse_mode=ParseMode.HTML,
            )
            return
        pattern = " ".join(raw_args[2:]).strip()
        if allow_sub == "add" and pattern:
            added = await settings_repo.add_rule_allow_source(pattern)
            await message.reply(
                "✅ Đã thêm pattern nguồn fast-pass."
                if added
                else "ℹ️ Pattern đã tồn tại hoặc không hợp lệ."
            )
            return
        if allow_sub == "del" and pattern:
            removed = await settings_repo.remove_rule_allow_source(pattern)
            await message.reply(
                "🗑 Đã xóa pattern khỏi allowlist."
                if removed
                else "❌ Không tìm thấy pattern đó trong allowlist."
            )
            return

    await message.reply(
        "❓ Cú pháp:\n"
        "• <code>/rules</code> hoặc <code>/rules status</code>\n"
        "• <code>/rules mode shadow|enforce|off</code>\n"
        "• <code>/rules triage shadow|enforce|off</code>\n"
        "• <code>/rules recompile [slug|all]</code>\n"
        "• <code>/rules misses [N]</code>\n"
        "• <code>/rules allow list|add &lt;pattern&gt;|del &lt;pattern&gt;</code>",
        parse_mode=ParseMode.HTML,
    )


@admin_router.message(Command("mode"))
async def cmd_mode(
    message: Message,
    command: CommandObject,
    settings: Settings,
    settings_repo: SettingsRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    arg = (command.args or "").strip().lower()
    if not arg:
        current = await settings_repo.get_mode()
        await message.reply(
            f"🎛 Chế độ hiện tại: <code>{current.upper()}</code>\nDùng <code>/mode strict</code> hoặc <code>/mode broad</code> để đổi.",
            parse_mode=ParseMode.HTML,
        )
        return
    if arg not in ("strict", "broad"):
        await message.reply("❌ Chỉ hỗ trợ `strict` hoặc `broad`.")
        return
    await settings_repo.set_mode(arg)  # type: ignore[arg-type]
    desc = (
        "Chỉ gửi các tin khớp Watchlist đang bật (tách riêng từng Topic)."
        if arg == "strict"
        else "Gửi cả tin khớp Watchlist và các tin AI/Tech/Deal quan trọng."
    )
    await message.reply(
        f"✅ Đã chuyển sang chế độ <code>{arg.upper()}</code>.\n{desc}",
        parse_mode=ParseMode.HTML,
    )


@admin_router.message(Command("threshold"))
async def cmd_threshold(
    message: Message,
    command: CommandObject,
    settings: Settings,
    settings_repo: SettingsRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    arg = (command.args or "").strip()
    if not arg:
        current = await settings_repo.get_threshold()
        await message.reply(
            f"🎚 Ngưỡng điểm hiện tại: <code>{current}/10</code>\nDùng <code>/threshold 8</code> để lọc gắt hơn.",
            parse_mode=ParseMode.HTML,
        )
        return
    if not arg.isdigit() or not (1 <= int(arg) <= 10):
        await message.reply("❌ Ngưỡng điểm phải là số nguyên từ 1 đến 10.")
        return
    val = int(arg)
    await settings_repo.set_threshold(val)
    await message.reply(f"✅ Đã đặt ngưỡng điểm khớp nhu cầu: <code>{val}/10</code>", parse_mode=ParseMode.HTML)


@admin_router.message(F.chat.type == "private", F.text == BTN_WATCHLIST)
async def btn_watch(
    message: Message,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    watches = await watch_repo.list_watches()
    await message.reply(
        render_watch_list_text(watches),
        parse_mode=ParseMode.HTML,
        reply_markup=build_watch_list_keyboard(watches),
    )


@admin_router.message(Command("watch"))
async def cmd_watch(
    message: Message,
    command: CommandObject,
    settings: Settings,
    watch_repo: WatchRepository,
    ai_processor: AIProcessor | None = None,
) -> None:
    if not await _require_admin(message, settings):
        return

    raw = (command.args or "").strip()
    if not raw or raw.lower() == "list":
        watches = await watch_repo.list_watches()
        await message.reply(
            render_watch_list_text(watches),
            parse_mode=ParseMode.HTML,
            reply_markup=build_watch_list_keyboard(watches),
        )
        return

    if raw.lower().startswith("add "):
        payload = raw[4:].strip()
        parts = [p.strip() for p in payload.split("|")]
        if len(parts) < 2 or not parts[0] or not parts[1]:
            await message.reply(
                "❌ Cú pháp: <code>/watch add Tên mục | Mô tả chi tiết cần săn | Điều kiện loại trừ (tùy chọn)</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        name = parts[0]
        description = parts[1]
        exclude = parts[2] if len(parts) >= 3 else ""
        in_target_topic = bool(
            settings.target_group_id
            and message.chat.id == settings.target_group_id
            and message.message_thread_id is not None
        )
        if in_target_topic:
            created = await watch_repo.create_watch(
                name=name,
                description=description,
                exclude_rules=exclude,
                target_thread_id=message.message_thread_id,
            )
            topic_msg = (
                f"📌 Đã gắn thẳng vào Topic hiện tại (<code>#{message.message_thread_id}</code>) "
                "— chỉ các bài khớp tiêu chí này mới đổ về đây!"
            )
        else:
            created = await watch_repo.create_watch(
                name=name, description=description, exclude_rules=exclude
            )
            topic_msg = (
                f"👉 Hãy vào Topic bạn muốn nhận tin trong Group và gõ <code>/topic</code> để bấm nút gắn nhanh, hoặc gõ:\n"
                f"<code>/topic bind {html.escape(created.slug)}</code>"
            )
            if settings.target_group_id and message.bot is not None:
                try:
                    created, topic_created, _ = await ensure_watch_topic(
                        message.bot, settings.target_group_id, created, watch_repo
                    )
                    if topic_created and created.target_thread_id is not None:
                        topic_msg = (
                            f"🧵 Đã tự động tạo Topic mới <b>🎯 {html.escape(created.name)}</b> "
                            f"(<code>#{created.target_thread_id}</code>) và gắn sẵn trong Group!"
                        )
                except Exception as exc:
                    logger.warning("Auto-create topic failed for watch '{}': {}", created.slug, exc)

        rule_note = ""
        if created.slug.lower() not in CURATED_WATCH_SLUGS and ai_processor is not None:
            created, compiled_profile = await compile_and_save_watch_profile(
                created, watch_repo, ai_processor
            )
            rule_note = f"\n\n{format_rule_profile_summary_html(compiled_profile)}"

        await message.reply(
            f"✅ Đã thêm Watchlist <b>{html.escape(created.name)}</b> (slug: <code>{html.escape(created.slug)}</code>).\n"
            f"{topic_msg}{rule_note}",
            parse_mode=ParseMode.HTML,
        )
        return

    if raw.lower().startswith("del "):
        target = raw[4:].strip()
        item = (
            await watch_repo.get_by_id(int(target))
            if target.isdigit()
            else await watch_repo.get_by_slug(target)
        )
        if item is None:
            await message.reply("❌ Không tìm thấy mục Watchlist cần xóa.")
            return
        await watch_repo.delete_watch(item.id)
        await message.reply(f"🗑 Đã xóa Watchlist <b>{html.escape(item.name)}</b>.", parse_mode=ParseMode.HTML)
        return

    await message.reply("❌ Lệnh không hợp lệ. Dùng `/watch list`, `/watch add ...`, hoặc `/watch del ...`.")


@admin_router.message(F.chat.type == "private", F.text == BTN_TOPICS)
async def btn_topic(
    message: Message,
    state: FSMContext,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    watches = await watch_repo.list_watches()
    routes = await settings_repo.list_topic_routes()
    text = await render_topic_list_text(
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        current_thread_id=None,
        in_group=False,
    )
    await message.reply(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=build_topic_bind_keyboard(
            watches,
            [c for c, _, _ in routes],
            None,
            in_group=False,
            disabled_categories={c for c, _, en in routes if not en},
        ),
    )


@admin_router.message(Command("topic"))
async def cmd_topic(
    message: Message,
    command: CommandObject,
    settings: Settings,
    settings_repo: SettingsRepository,
    watch_repo: WatchRepository,
) -> None:
    if not await _require_admin(message, settings):
        return

    raw = (command.args or "").strip()
    if not raw or raw.lower() == "list":
        in_group = message.chat.type in ("group", "supergroup")
        watches = await watch_repo.list_watches()
        routes = await settings_repo.list_topic_routes()
        text = await render_topic_list_text(
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            current_thread_id=message.message_thread_id,
            in_group=in_group,
        )
        await message.reply(
            text,
            parse_mode=ParseMode.HTML,
            reply_markup=build_topic_bind_keyboard(
                watches,
                [c for c, _, _ in routes],
                message.message_thread_id,
                in_group=in_group,
                disabled_categories={c for c, _, en in routes if not en},
            ),
        )
        return

    if raw.lower() == "auto":
        if not settings.target_group_id or message.bot is None:
            await message.reply("❌ Chưa cấu hình TARGET_GROUP_ID trong .env.")
            return
        created_list = await auto_provision_all_topics(
            message.bot, settings.target_group_id, watch_repo, settings_repo
        )
        if not created_list:
            await message.reply("✅ Tất cả Watchlist và Chủ đề đều đã có Topic đúng chuẩn trong Group rồi.")
        else:
            joined = "\n".join(f"• {html.escape(line)}" for line in created_list)
            await message.reply(
                f"🪄 <b>Đã tạo/đồng bộ {len(created_list)} Topic trong Group:</b>\n{joined}",
                parse_mode=ParseMode.HTML,
            )
        return

    if raw.lower().startswith(("strict ", "broad ", "toggle ")):
        subcmd, _, cat_arg = raw.partition(" ")
        sub_lower = subcmd.lower()
        cat_arg = cat_arg.strip()
        if not cat_arg:
            await message.reply(
                "❌ Thiếu tên chủ đề (ví dụ: <code>/topic strict Deal</code>).",
                parse_mode=ParseMode.HTML,
            )
            return
        if sub_lower == "toggle":
            res = await settings_repo.toggle_category_enabled(cat_arg)
            canonical, new_enabled = res if res else (None, False)
        else:
            new_enabled = sub_lower == "broad"
            canonical = await settings_repo.set_category_enabled(cat_arg, new_enabled)

        if canonical is None:
            await message.reply(
                "❌ Chủ đề không hợp lệ (chỉ áp dụng cho <code>AI, Tech, Deal, Crypto, MMO, Other</code>).",
                parse_mode=ParseMode.HTML,
            )
            return

        state_msg = (
            f"🌐 Đã bật lại nhận tin chung (Broad) cho chủ đề <b>{html.escape(canonical)}</b>."
            if new_enabled
            else f"🎯 Đã chuyển chủ đề <b>{html.escape(canonical)}</b> sang chế độ <b>Chỉ theo Watchlist</b> (đã tắt lấy tràn lan)."
        )
        await message.reply(state_msg, parse_mode=ParseMode.HTML)
        return

    if raw.lower().startswith("bind "):
        target = raw[5:].strip()
        thread_id = message.message_thread_id
        if not target:
            await message.reply("❌ Thiếu tên Watchlist slug hoặc Category.")
            return

        updated_watch = await watch_repo.bind_thread(target, thread_id)
        if updated_watch is not None:
            await message.reply(
                f"✅ Đã gán Topic (thread_id=<code>{thread_id}</code>) cho Watchlist "
                f"<b>{html.escape(updated_watch.name)}</b> (<code>{html.escape(updated_watch.slug)}</code>).",
                parse_mode=ParseMode.HTML,
            )
            return

        canonical_cat = await settings_repo.find_category_case_insensitive(target)
        if canonical_cat is None:
            watches = await watch_repo.list_watches()
            routes = await settings_repo.list_topic_routes()
            slugs_str = ", ".join(f"<code>{html.escape(w.slug)}</code>" for w in watches)
            cats_str = ", ".join(f"<code>{html.escape(c)}</code>" for c, _, _ in routes)
            await message.reply(
                f"❌ Không tìm thấy mục <code>{html.escape(target)}</code>.\n"
                f"• Watchlist hợp lệ: {slugs_str or 'Trống'}\n"
                f"• Chủ đề chung: {cats_str}",
                parse_mode=ParseMode.HTML,
            )
            return

        await settings_repo.bind_category_topic(canonical_cat, thread_id)
        await message.reply(
            f"✅ Đã gán Topic (thread_id=<code>{thread_id}</code>) cho chủ đề chung "
            f"<b>{html.escape(canonical_cat)}</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply(
        "❌ Dùng <code>/topic</code>, <code>/topic strict Deal</code>, "
        "<code>/topic broad Deal</code> hoặc <code>/topic bind &lt;slug_hoặc_category&gt;</code>.",
        parse_mode=ParseMode.HTML,
    )


@admin_router.message(F.chat.type == "private", F.text == BTN_SOURCES)
async def btn_source(
    message: Message,
    state: FSMContext,
    settings: Settings,
    source_repo: SourceRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    sources = await source_repo.list_sources()
    await message.reply(
        render_source_list_text(sources),
        parse_mode=ParseMode.HTML,
        reply_markup=build_source_list_keyboard(sources, page=0, shift=0),
    )


@admin_router.message(Command("source"))
async def cmd_source(
    message: Message,
    command: CommandObject,
    settings: Settings,
    source_repo: SourceRepository,
    userbot: TelegramUserbot,
    http_client: httpx.AsyncClient,
    feed_poller: FeedPoller,
) -> None:
    if not await _require_admin(message, settings):
        return

    raw = (command.args or "").strip()
    if not raw or raw.lower() == "list":
        sources = await source_repo.list_sources()
        await message.reply(
            render_source_list_text(sources),
            parse_mode=ParseMode.HTML,
            reply_markup=build_source_list_keyboard(sources, page=0, shift=0),
        )
        return

    if raw.lower() == "scan" or raw.lower().startswith("scan "):
        arg = raw[4:].strip()
        if not arg or arg.lower() == "all":
            sources = await source_repo.list_sources(enabled_only=True)
            scanned, enqueued = await feed_poller.poll_sources_batch(sources)
            await message.reply(
                f"🚀 Đã quét <b>{scanned}</b> nguồn đang bật → phát hiện <b>{enqueued}</b> bài mới đưa vào hàng đợi AI!",
                parse_mode=ParseMode.HTML,
            )
            return
        if arg.isdigit():
            src = await source_repo.get_by_id(int(arg))
            if src is None:
                await message.reply("❌ Không tìm thấy nguồn có ID đó.")
                return
            enqueued = await feed_poller.poll_source(src, force_scan=True)
            await message.reply(
                f"⚡ Đã quét nguồn <b>{html.escape(src.title)}</b> → phát hiện <b>{enqueued}</b> bài mới!",
                parse_mode=ParseMode.HTML,
            )
            return
        await message.reply("❌ Dùng <code>/source scan</code> hoặc <code>/source scan &lt;id&gt;</code>.", parse_mode=ParseMode.HTML)
        return

    if raw.lower() == "sync_tg":
        if not userbot.is_running:
            await message.reply(
                "⚠️ Telethon Userbot chưa chạy hoặc chưa đăng nhập session.\n"
                "Hãy cấu hình <code>TELEGRAM_API_ID</code>/<code>TELEGRAM_API_HASH</code> và chạy <code>scripts/auth_telethon.py</code> trước.",
                parse_mode=ParseMode.HTML,
            )
            return
        channels = await userbot.list_joined_channels(limit=30)
        if not channels:
            await message.reply("Tài khoản Userbot chưa tham gia kênh Telegram nào.")
            return
        existing = {
            s.identifier.lower()
            for s in await source_repo.list_sources(source_type="telegram")
        }
        await message.reply(
            "📲 <b>Chọn kênh Telegram Userbot đã tham gia để bật/tắt theo dõi:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=build_sync_tg_keyboard(channels, existing),
        )
        return

    if raw.lower().startswith("import"):
        body = raw[6:].strip()
        if not body:
            await message.reply(
                "📥 Dán danh sách mỗi nguồn 1 dòng ngay sau lệnh:\n"
                "<code>/source import\n@kenh_ai\nr/vps+selfhosted | free OR coupon\nhttps://lowendbox.com/feed/</code>",
                parse_mode=ParseMode.HTML,
            )
            return
        added, existing_cnt, errors = 0, 0, []
        for line in body.splitlines():
            clean_line = line.strip()
            if not clean_line or clean_line.startswith("#"):
                continue
            try:
                parsed = parse_source_input(
                    clean_line, rsshub_base_url=settings.rsshub_base_url
                )
                ident, title = parsed.identifier, parsed.title
                if parsed.source_type == "rss":
                    ident, site_title = await discover_feed_url(
                        ident, http_client, rsshub_base_url=settings.rsshub_base_url
                    )
                    title = site_title or title
                poll_interval = (
                    30
                    if "/facebook/" in ident
                    else (60 if "/linkedin/" in ident else settings.default_poll_interval_min)
                )
                _, created = await source_repo.add_source(
                    parsed.source_type,
                    ident,
                    title=title,
                    poll_interval_min=poll_interval,
                )
                if created:
                    added += 1
                else:
                    existing_cnt += 1
            except Exception as exc:
                errors.append(f"{clean_line}: {exc}")

        summary = [f"📥 <b>Kết quả Import:</b> Thêm mới <b>{added}</b> | Đã có <b>{existing_cnt}</b>"]
        if errors:
            summary.append("❌ Lỗi:\n" + "\n".join(html.escape(e) for e in errors[:10]))
        await message.reply("\n".join(summary), parse_mode=ParseMode.HTML)
        return

    if raw.lower().startswith("add "):
        arg = raw[4:].strip()
        try:
            parsed = parse_source_input(
                arg, rsshub_base_url=settings.rsshub_base_url
            )
        except ValueError as exc:
            await message.reply(f"❌ {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
            return

        ident = parsed.identifier
        title = parsed.title
        extra_note = ""

        if parsed.source_type == "rss":
            try:
                ident, site_title = await discover_feed_url(
                    ident, http_client, rsshub_base_url=settings.rsshub_base_url
                )
                if site_title:
                    title = site_title
            except Exception as exc:
                await message.reply(f"❌ Không dò được RSS feed hợp lệ: {html.escape(str(exc))}", parse_mode=ParseMode.HTML)
                return
        elif parsed.source_type == "telegram" and userbot.is_running:
            ok, joined_title = await userbot.join_channel_safe(ident)
            if ok:
                title = joined_title
            else:
                extra_note = f"\n⚠️ <i>{html.escape(joined_title)}</i>"

        poll_interval = (
            30
            if "/facebook/" in ident
            else (60 if "/linkedin/" in ident else settings.default_poll_interval_min)
        )
        record, created = await source_repo.add_source(
            parsed.source_type, ident, title=title, poll_interval_min=poll_interval
        )
        status_msg = "Đã thêm nguồn mới" if created else "Nguồn này đã tồn tại (đã bật lại)"
        cold_note = (
            "\n🛡 Lần quét đầu sẽ tự động đánh dấu mốc bài cũ để tránh spam."
            if created
            else ""
        )
        await message.reply(
            f"✅ <b>{status_msg}:</b> [{record.type.upper()}] <b>{html.escape(record.title)}</b>\n"
            f"<code>{html.escape(record.identifier)}</code>{cold_note}{extra_note}",
            parse_mode=ParseMode.HTML,
        )
        return

    await message.reply("❌ Dùng `/source list`, `/source add <nguồn>`, `/source import`, hoặc `/source sync_tg`.")


@admin_router.message(Command("block"))
async def cmd_block(
    message: Message,
    command: CommandObject,
    settings: Settings,
    settings_repo: SettingsRepository,
) -> None:
    if not await _require_admin(message, settings):
        return
    raw = (command.args or "").strip()
    if not raw or raw.lower() == "list":
        kws = await settings_repo.list_blocked_keywords()
        if not kws:
            await message.reply("Danh sách từ khóa chặn đang trống.")
            return
        kw_str = "\n".join(f"• <code>{html.escape(k)}</code>" for k in kws)
        await message.reply(f"🚫 <b>TỪ KHÓA CHẶN:</b>\n{kw_str}", parse_mode=ParseMode.HTML)
        return
    if raw.lower().startswith("add "):
        kw = raw[4:].strip()
        added = await settings_repo.add_blocked_keyword(kw)
        await message.reply("✅ Đã thêm từ khóa chặn." if added else "ℹ️ Từ khóa đã tồn tại hoặc rỗng.")
        return
    if raw.lower().startswith("del "):
        kw = raw[4:].strip()
        removed = await settings_repo.remove_blocked_keyword(kw)
        await message.reply("🗑 Đã xóa từ khóa chặn." if removed else "❌ Không tìm thấy từ khóa.")
        return
    await message.reply("❌ Dùng `/block list`, `/block add <từ>`, hoặc `/block del <từ>`.")


@admin_router.message(Command("digest"))
@admin_router.message(F.chat.type == "private", F.text == BTN_DIGEST)
async def cmd_digest(
    message: Message,
    state: FSMContext,
    settings: Settings,
    post_repo: PostRepository,
    settings_repo: SettingsRepository,
    publisher: TelegramPublisher,
) -> None:
    if not await _require_admin(message, settings):
        return
    await state.clear()
    count = await run_digest_job(post_repo, settings_repo, publisher)
    if count == 0:
        await message.reply("📭 Hiện chưa có bài nào trong hàng đợi Digest.")
    else:
        await message.reply(
            f"✅ Đã gửi bản tin tổng hợp gồm <b>{count}</b> bài vào Topic Digest.",
            parse_mode=ParseMode.HTML,
        )


@admin_router.message(F.chat.type == "private", F.forward_origin)
async def handle_forwarded_channel_post(
    message: Message,
    settings: Settings,
) -> None:
    """Allow admin to 1-tap subscribe to a channel by forwarding any post from it."""
    user_id = message.from_user.id if message.from_user else None
    if not is_admin(user_id, settings):
        return

    origin = message.forward_origin
    if not isinstance(origin, MessageOriginChannel):
        await message.reply("ℹ️ Tính năng Forward theo dõi nhanh chỉ hỗ trợ tin nhắn chuyển tiếp từ Channel Telegram.")
        return

    chat = origin.chat
    identifier = f"@{chat.username.lower()}" if chat.username else str(chat.id)
    title = chat.title or identifier
    await message.reply(
        f"📣 Phát hiện kênh <b>{html.escape(title)}</b> (<code>{html.escape(identifier)}</code>).\n"
        "Bạn muốn thêm kênh này vào danh sách theo dõi không?",
        parse_mode=ParseMode.HTML,
        reply_markup=build_forward_confirm_keyboard(identifier),
    )
