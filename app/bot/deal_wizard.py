"""Interactive step-by-step FSM wizard for adding and editing Deal & Watchlist rules."""

import html

from aiogram import F, Router
from aiogram.enums import ParseMode
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from loguru import logger

from app.bot.keyboards import (
    ALL_MENU_BUTTONS,
    build_watch_detail_keyboard,
    build_wizard_cancel_keyboard,
)
from app.bot.middlewares import is_admin
from app.bot.topic_provisioner import ensure_watch_topic
from app.bot.views import render_watch_detail_text
from app.config import Settings
from app.pipeline.ai_processor import AIProcessor
from app.pipeline.rule_compiler import (
    compile_and_save_watch_profile,
    format_rule_profile_summary_html,
)
from app.pipeline.rule_filter import CURATED_WATCH_SLUGS
from app.repositories.settings_repo import SettingsRepository
from app.repositories.watch_repo import WatchRepository

wizard_router = Router(name="deal_wizard")


class WatchWizardStates(StatesGroup):
    """States for guided creation and editing of Watchlist / Deal hunting rules."""

    waiting_name = State()
    waiting_description = State()
    waiting_exclude = State()
    waiting_edit_desc = State()


async def _get_deal_thread_id(settings_repo: SettingsRepository) -> int | None:
    return (await settings_repo.get_all_topic_threads()).get("Deal")


async def _finalize_wizard_creation(
    target_message: Message,
    *,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    exclude_rules: str,
    ai_processor: AIProcessor | None = None,
) -> None:
    data = await state.get_data()
    await state.clear()

    kind = str(data.get("kind") or "watch")
    name = str(data.get("name") or "").strip()
    description = str(data.get("description") or "").strip()
    origin_thread_id = data.get("origin_thread_id")
    if not name or not description:
        await target_message.answer("⚠️ Thiếu tên hoặc mô tả, vui lòng bấm nút tạo lại từ đầu.")
        return

    deal_thread_id = await _get_deal_thread_id(settings_repo)

    if kind == "deal":
        target_tid = deal_thread_id if deal_thread_id is not None else origin_thread_id
        created = await watch_repo.create_watch(
            name=name,
            description=description,
            exclude_rules=exclude_rules,
            target_thread_id=target_tid,
        )
        header = (
            "✅ <b>Đã thêm tiêu chí Săn Deal mới!</b>\n"
            f"📌 Tin khớp sẽ tự động đổ về Topic <b>🔥 Săn Sale &amp; Deal</b>"
            + (f" (<code>#{target_tid}</code>)" if target_tid is not None else "")
            + "\n\n"
        )
    elif origin_thread_id is not None:
        created = await watch_repo.create_watch(
            name=name,
            description=description,
            exclude_rules=exclude_rules,
            target_thread_id=origin_thread_id,
        )
        header = (
            "✅ <b>Đã thêm Watchlist mới!</b>\n"
            f"📌 Đã gắn thẳng vào Topic <code>#{origin_thread_id}</code>.\n\n"
        )
    else:
        created = await watch_repo.create_watch(
            name=name,
            description=description,
            exclude_rules=exclude_rules,
        )
        topic_note = ""
        if settings.target_group_id and target_message.bot is not None:
            try:
                created, topic_created, _ = await ensure_watch_topic(
                    target_message.bot, settings.target_group_id, created, watch_repo
                )
                if topic_created and created.target_thread_id is not None:
                    topic_note = (
                        f"🧵 Đã tự tạo Topic mới <b>🎯 {html.escape(created.name)}</b> "
                        f"(<code>#{created.target_thread_id}</code>).\n"
                    )
            except Exception as exc:
                logger.warning("Wizard auto-create topic failed for '{}': {}", created.slug, exc)
        header = f"✅ <b>Đã thêm Watchlist mới!</b>\n{topic_note}\n"

    rule_note = ""
    if created.slug.lower() not in CURATED_WATCH_SLUGS and ai_processor is not None:
        created, compiled_profile = await compile_and_save_watch_profile(
            created, watch_repo, ai_processor
        )
        rule_note = f"\n\n{format_rule_profile_summary_html(compiled_profile)}"

    await target_message.answer(
        header + render_watch_detail_text(created) + rule_note,
        parse_mode=ParseMode.HTML,
        reply_markup=build_watch_detail_keyboard(created, deal_thread_id=deal_thread_id),
    )


@wizard_router.callback_query(F.data == "wiz:cancel")
async def cb_wizard_cancel(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return
    await state.clear()
    await callback.answer("Đã hủy thao tác.")
    if callback.message is not None:
        try:
            await callback.message.edit_text("❎ Đã hủy thao tác nhập liệu.")
        except Exception:
            pass


@wizard_router.callback_query(F.data.startswith("wiz:start:"))
async def cb_wizard_start(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    kind = (callback.data or "").split(":", 2)[2]
    origin_thread_id: int | None = None
    if (
        callback.message is not None
        and settings.target_group_id
        and callback.message.chat.id == settings.target_group_id
        and callback.message.message_thread_id is not None
    ):
        origin_thread_id = callback.message.message_thread_id

    await state.set_state(WatchWizardStates.waiting_name)
    await state.update_data(kind=kind, origin_thread_id=origin_thread_id)
    await callback.answer()

    if kind == "deal":
        prompt = (
            "✍️ <b>THÊM MÓN SĂN DEAL RIÊNG (Bước 1/3)</b>\n\n"
            "Hãy nhắn <b>Tên ngắn gọn</b> cho nhóm Deal bạn muốn săn.\n"
            "<i>Ví dụ: Deal Màn hình 4K, Deal SSD &amp; RAM, Deal App MacBook, Deal Shopee Tech...</i>"
        )
    else:
        prompt = (
            "✍️ <b>THÊM WATCHLIST MỚI (Bước 1/3)</b>\n\n"
            "Hãy nhắn <b>Tên ngắn gọn</b> cho chủ đề cần săn.\n"
            "<i>Ví dụ: Săn Job Python Remote, Deal Phần mềm Free...</i>"
        )

    if callback.message is not None:
        await callback.message.reply(
            prompt,
            parse_mode=ParseMode.HTML,
            reply_markup=build_wizard_cancel_keyboard(),
        )


@wizard_router.message(
    WatchWizardStates.waiting_name,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(ALL_MENU_BUTTONS),
)
async def wiz_receive_name(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, settings):
        return
    name = (message.text or "").strip()[:80]
    if not name:
        await message.reply("⚠️ Tên không được để trống, bạn nhập lại nhé.")
        return

    await state.update_data(name=name)
    await state.set_state(WatchWizardStates.waiting_description)
    await message.reply(
        f"📝 <b>Bước 2/3 — Mô tả chi tiết cần săn cho:</b> <b>{html.escape(name)}</b>\n\n"
        "Hãy nhắn rõ sản phẩm/thương hiệu/mức giảm giá bạn muốn AI lọc giúp.\n"
        "<i>Ví dụ: Ổ cứng SSD NVMe 1TB-2TB hãng Samsung/WD/Crucial hoặc RAM DDR5 giảm giá từ 30% trở lên.</i>",
        parse_mode=ParseMode.HTML,
        reply_markup=build_wizard_cancel_keyboard(),
    )


@wizard_router.message(
    WatchWizardStates.waiting_description,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(ALL_MENU_BUTTONS),
)
async def wiz_receive_description(
    message: Message,
    state: FSMContext,
    settings: Settings,
) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, settings):
        return
    description = (message.text or "").strip()
    if not description:
        await message.reply("⚠️ Mô tả không được để trống, bạn nhập lại nhé.")
        return

    await state.update_data(description=description)
    await state.set_state(WatchWizardStates.waiting_exclude)
    await message.reply(
        "🚫 <b>Bước 3/3 — Những thứ muốn LOẠI TRỪ (tùy chọn)</b>\n\n"
        "Nhắn những thứ bạn không muốn nhận (ví dụ: <i>Bỏ qua hàng cũ ref, ốp lưng, giảm dưới 20%</i>)\n"
        "Hoặc bấm nút bên dưới để <b>Lưu ngay</b>:",
        parse_mode=ParseMode.HTML,
        reply_markup=build_wizard_cancel_keyboard(include_skip_exclude=True),
    )


@wizard_router.callback_query(WatchWizardStates.waiting_exclude, F.data == "wiz:skip_exclude")
async def cb_wizard_skip_exclude(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    ai_processor: AIProcessor | None = None,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return
    await callback.answer("✅ Đang lưu mục mới...")
    if callback.message is not None:
        await _finalize_wizard_creation(
            callback.message,
            state=state,
            settings=settings,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            exclude_rules="",
            ai_processor=ai_processor,
        )


@wizard_router.message(
    WatchWizardStates.waiting_exclude,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(ALL_MENU_BUTTONS),
)
async def wiz_receive_exclude(
    message: Message,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    ai_processor: AIProcessor | None = None,
) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, settings):
        return
    exclude = (message.text or "").strip()
    await _finalize_wizard_creation(
        message,
        state=state,
        settings=settings,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        exclude_rules=exclude,
        ai_processor=ai_processor,
    )


@wizard_router.callback_query(F.data.startswith("w:edit:"))
async def cb_watch_edit_start(
    callback: CallbackQuery,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
) -> None:
    if not is_admin(callback.from_user.id, settings):
        await callback.answer("⛔ Chỉ Admin mới thao tác được.", show_alert=True)
        return

    raw_id = (callback.data or "").split(":", 2)[2]
    if not raw_id.isdigit():
        await callback.answer("ID không hợp lệ.")
        return

    item = await watch_repo.get_by_id(int(raw_id))
    if item is None:
        await callback.answer("Không tìm thấy mục Watchlist.", show_alert=True)
        return

    await state.set_state(WatchWizardStates.waiting_edit_desc)
    await state.update_data(watch_id=item.id)
    await callback.answer()
    if callback.message is not None:
        exclude_preview = (
            html.escape(item.exclude_rules) if item.exclude_rules else "(chưa có)"
        )
        await callback.message.reply(
            f"✏️ <b>CẬP NHẬT TIÊU CHÍ CHO:</b> <b>{html.escape(item.name)}</b>\n\n"
            f"• <b>Mô tả hiện tại:</b> {html.escape(item.description)}\n"
            f"• <b>Loại trừ hiện tại:</b> {exclude_preview}\n\n"
            "Hãy nhắn <b>Mô tả mới</b> (hoặc <code>Mô tả mới | Loại trừ mới</code> nếu muốn đổi cả phần loại trừ):",
            parse_mode=ParseMode.HTML,
            reply_markup=build_wizard_cancel_keyboard(),
        )


@wizard_router.message(
    WatchWizardStates.waiting_edit_desc,
    F.text,
    ~F.text.startswith("/"),
    ~F.text.in_(ALL_MENU_BUTTONS),
)
async def wiz_receive_edit_desc(
    message: Message,
    state: FSMContext,
    settings: Settings,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    ai_processor: AIProcessor | None = None,
) -> None:
    if not is_admin(message.from_user.id if message.from_user else None, settings):
        return
    raw_text = (message.text or "").strip()
    if not raw_text:
        await message.reply("⚠️ Nội dung không được để trống.")
        return

    data = await state.get_data()
    watch_id = data.get("watch_id")
    await state.clear()
    if not isinstance(watch_id, int):
        await message.reply("⚠️ Phiên chỉnh sửa đã hết hạn.")
        return

    if "|" in raw_text:
        desc_part, excl_part = raw_text.split("|", 1)
        new_desc = desc_part.strip()
        new_exclude: str | None = excl_part.strip()
    else:
        new_desc = raw_text
        new_exclude = None

    if not new_desc:
        await message.reply("⚠️ Mô tả mới không được để trống.")
        return

    updated = await watch_repo.update_criteria(
        watch_id,
        description=new_desc,
        exclude_rules=new_exclude,
    )
    if updated is None:
        await message.reply("❌ Không tìm thấy mục Watchlist cần sửa.")
        return

    rule_note = ""
    if updated.slug.lower() not in CURATED_WATCH_SLUGS and ai_processor is not None:
        updated, compiled_profile = await compile_and_save_watch_profile(
            updated, watch_repo, ai_processor
        )
        rule_note = f"\n\n{format_rule_profile_summary_html(compiled_profile)}"

    deal_thread_id = await _get_deal_thread_id(settings_repo)
    await message.reply(
        "✅ <b>Đã cập nhật tiêu chí săn tin!</b>\n\n" + render_watch_detail_text(updated) + rule_note,
        parse_mode=ParseMode.HTML,
        reply_markup=build_watch_detail_keyboard(updated, deal_thread_id=deal_thread_id),
    )
