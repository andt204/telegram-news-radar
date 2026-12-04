"""Inline and Reply keyboards with horizontal text sliding for long labels."""

import math

from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
)

from app.bot.deal_presets import DEAL_PRESETS, PRESET_BY_SLUG, is_deal_watch
from app.models.schemas import SourceRecord, WatchItemRecord

BTN_DASHBOARD = "🎛 Bảng điều khiển"
BTN_DEALS = "🔥 Săn Deal"
BTN_STATUS = "📊 Trạng thái"
BTN_WATCHLIST = "🎯 Watchlist"
BTN_SOURCES = "📡 Nguồn tin"
BTN_TOPICS = "🧵 Topics"
BTN_DIGEST = "🌙 Gửi Digest"

ALL_MENU_BUTTONS = {
    BTN_DASHBOARD,
    BTN_DEALS,
    BTN_STATUS,
    BTN_WATCHLIST,
    BTN_SOURCES,
    BTN_TOPICS,
    BTN_DIGEST,
}

_WATCH_STATUS_ICON = {
    "active": "✅ Bật",
    "digest_only": "🌙 Digest",
    "paused": "⏸ Tắt",
}


def window_text(text: str, width: int = 36, shift: int = 0) -> str:
    """Return a sliding horizontal slice of a long label with ellipses."""
    cleaned = " ".join(text.split())
    if len(cleaned) <= width:
        return cleaned

    max_offset = len(cleaned) - (width - 1)
    if shift <= 0:
        return cleaned[: width - 1].rstrip() + "…"
    if shift >= max_offset:
        return "…" + cleaned[-(width - 1) :].lstrip()
    inner_width = max(4, width - 2)
    return "…" + cleaned[shift : shift + inner_width] + "…"


def _next_slide_shift(labels: list[str], width: int, current_shift: int) -> int | None:
    """Return next slide offset if any label exceeds width, else None."""
    max_overflow = max(
        (len(" ".join(label.split())) - (width - 1) for label in labels if len(" ".join(label.split())) > width),
        default=0,
    )
    if max_overflow <= 0:
        return None
    if current_shift >= max_overflow:
        return 0
    return min(max_overflow, current_shift + 16)


def build_main_reply_keyboard() -> ReplyKeyboardMarkup:
    """Persistent bottom menu keyboard for private admin chats."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text=BTN_DASHBOARD), KeyboardButton(text=BTN_DEALS)],
            [KeyboardButton(text=BTN_WATCHLIST), KeyboardButton(text=BTN_SOURCES)],
            [
                KeyboardButton(text=BTN_TOPICS),
                KeyboardButton(text=BTN_STATUS),
                KeyboardButton(text=BTN_DIGEST),
            ],
        ],
        resize_keyboard=True,
        is_persistent=True,
    )


def build_dashboard_keyboard(mode: str, threshold: int) -> InlineKeyboardMarkup:
    """Central visual control panel keyboard."""
    mode_label = "🎯 Lọc: STRICT (Bấm đổi)" if mode == "strict" else "🌐 Lọc: BROAD (Bấm đổi)"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=mode_label, callback_data="dash:mode:toggle")],
            [
                InlineKeyboardButton(text="➖ Giảm", callback_data="dash:thresh:down"),
                InlineKeyboardButton(text=f"🎚 Ngưỡng {threshold}/10", callback_data="ui:noop"),
                InlineKeyboardButton(text="➕ Tăng", callback_data="dash:thresh:up"),
            ],
            [
                InlineKeyboardButton(text="🔥 Trung tâm Săn Deal & Sale", callback_data="deal:hub")
            ],
            [
                InlineKeyboardButton(text="🎯 Watchlist", callback_data="dash:nav:watch"),
                InlineKeyboardButton(text="📡 Nguồn tin", callback_data="dash:nav:source"),
            ],
            [
                InlineKeyboardButton(text="🧵 Topics", callback_data="dash:nav:topic"),
                InlineKeyboardButton(text="🚫 Từ chặn", callback_data="dash:nav:block"),
            ],
            [
                InlineKeyboardButton(text="⚡ Quét nguồn ngay", callback_data="s:qscan:0"),
                InlineKeyboardButton(text="🌙 Gửi Digest ngay", callback_data="dash:act:digest"),
            ],
            [
                InlineKeyboardButton(text="🔄 Làm mới", callback_data="dash:nav:home"),
            ],
        ]
    )


def build_post_keyboard(
    post_id: int,
    raw_url: str,
    action_url: str = "",
) -> InlineKeyboardMarkup:
    """Build feedback and source link buttons under each delivered post."""
    rows: list[list[InlineKeyboardButton]] = []

    url_row: list[InlineKeyboardButton] = []
    if raw_url.startswith(("http://", "https://")):
        url_row.append(InlineKeyboardButton(text="🔗 Bài gốc", url=raw_url))
    if (
        action_url.startswith(("http://", "https://"))
        and action_url.strip() != raw_url.strip()
    ):
        url_row.append(InlineKeyboardButton(text="🎁 Link ưu đãi", url=action_url))
    if url_row:
        rows.append(url_row)

    rows.append(
        [
            InlineKeyboardButton(text="👍 Chuẩn", callback_data=f"fb:up:{post_id}"),
            InlineKeyboardButton(text="👎 Sai nhu cầu", callback_data=f"fb:down:{post_id}"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_watch_list_keyboard(
    watches: list[WatchItemRecord],
    shift: int = 0,
) -> InlineKeyboardMarkup:
    """Build full-width buttons for Watchlist items with horizontal text sliding."""
    width = 36
    raw_labels: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []

    for item in watches:
        badge = _WATCH_STATUS_ICON.get(item.status, item.status)
        topic_tag = f"T{item.target_thread_id}" if item.target_thread_id is not None else "Chưa bind"
        full_label = f"{badge} | {item.name} ({topic_tag})"
        raw_labels.append(full_label)
        rows.append(
            [
                InlineKeyboardButton(
                    text=window_text(full_label, width=width, shift=shift),
                    callback_data=f"w:detail:{item.id}",
                )
            ]
        )

    next_shift = _next_slide_shift(raw_labels, width, shift)
    if next_shift is not None:
        slide_label = "⏮ Quay lại đầu tên" if next_shift == 0 else "↔️ Trượt xem tiếp tên dài"
        rows.append([InlineKeyboardButton(text=slide_label, callback_data=f"w:list:{next_shift}")])

    rows.append(
        [
            InlineKeyboardButton(text="➕ Thêm mục mới (Từng bước)", callback_data="wiz:start:watch"),
            InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_watch_detail_keyboard(
    item: WatchItemRecord,
    confirm_delete: bool = False,
    deal_thread_id: int | None = None,
) -> InlineKeyboardMarkup:
    """Build full action buttons inside a single Watchlist detail view."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=("● ✅ Đang Bật" if item.status == "active" else "✅ Bật ngay"),
                callback_data=f"w:set:{item.id}:active",
            ),
            InlineKeyboardButton(
                text=("● 🌙 Chỉ Digest" if item.status == "digest_only" else "🌙 Chỉ Digest"),
                callback_data=f"w:set:{item.id}:digest_only",
            ),
            InlineKeyboardButton(
                text=("● ⏸ Đang Tắt" if item.status == "paused" else "⏸ Tạm tắt"),
                callback_data=f"w:set:{item.id}:paused",
            ),
        ]
    ]

    if confirm_delete:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚠️ Xác nhận xóa vĩnh viễn",
                    callback_data=f"w:del:{item.id}",
                ),
                InlineKeyboardButton(text="↩️ Hủy", callback_data=f"w:detail:{item.id}"),
            ]
        )
    else:
        rows.append(
            [InlineKeyboardButton(text="✏️ Sửa mô tả săn tin", callback_data=f"w:edit:{item.id}")]
        )
        if deal_thread_id is not None and item.target_thread_id != deal_thread_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🔥 Đổ chung vào Topic Săn Deal",
                        callback_data=f"w:todeal:{item.id}",
                    )
                ]
            )
        elif deal_thread_id is not None and item.target_thread_id == deal_thread_id:
            rows.append(
                [
                    InlineKeyboardButton(
                        text="🧵 Tách ra Topic 🎯 riêng mới",
                        callback_data=f"w:split:{item.id}",
                    )
                ]
            )
            rows.append(
                [InlineKeyboardButton(text="🔥 Về Trung tâm Săn Deal", callback_data="deal:hub")]
            )
        rows.append(
            [
                InlineKeyboardButton(text="🗑 Xóa mục này", callback_data=f"w:cdel:{item.id}"),
                InlineKeyboardButton(text="⬅️ Quay lại Watchlist", callback_data="w:list:0"),
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _build_page_nav_row(
    safe_page: int,
    total_pages: int,
    cb_builder,
) -> list[InlineKeyboardButton]:
    """Build reusable previous/current/next pagination buttons."""
    nav_row: list[InlineKeyboardButton] = []
    if safe_page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️ Trang trước", callback_data=cb_builder(safe_page - 1)
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text=f"Trang {safe_page + 1}/{total_pages}",
            callback_data="ui:noop",
        )
    )
    if safe_page + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(
                text="Trang sau ➡️", callback_data=cb_builder(safe_page + 1)
            )
        )
    return nav_row


def build_source_list_keyboard(
    sources: list[SourceRecord],
    page: int = 0,
    page_size: int = 6,
    shift: int = 0,
) -> InlineKeyboardMarkup:
    """Build full-width paginated source buttons with priority/error icon and sliding."""
    total_pages = max(1, math.ceil(len(sources) / page_size))
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    chunk = sources[start : start + page_size]

    width = 38
    raw_labels: list[str] = []
    rows: list[list[InlineKeyboardButton]] = []

    for src in chunk:
        if not src.enabled:
            icon = "⏸"
        elif src.last_error:
            icon = "⚠️"
        elif src.priority >= 2:
            icon = "🔥"
        elif src.priority <= 0:
            icon = "🌙"
        else:
            icon = "✅"
        kind = {"telegram": "TG", "reddit": "RD", "rss": "RSS"}.get(src.type, src.type)
        topic_tag = (
            f" 📌#{src.preferred_thread_id}" if src.preferred_thread_id is not None else ""
        )
        full_label = f"{icon} [{kind}] {src.title}{topic_tag}"
        raw_labels.append(full_label)
        rows.append(
            [
                InlineKeyboardButton(
                    text=window_text(full_label, width=width, shift=shift),
                    callback_data=f"s:detail:{src.id}:{safe_page}",
                )
            ]
        )

    next_shift = _next_slide_shift(raw_labels, width, shift)
    if next_shift is not None:
        slide_label = "⏮ Quay lại đầu tên" if next_shift == 0 else "↔️ Trượt xem tiếp tên dài"
        rows.append(
            [
                InlineKeyboardButton(
                    text=slide_label,
                    callback_data=f"s:page:{safe_page}:{next_shift}",
                )
            ]
        )

    if total_pages > 1:
        rows.append(
            _build_page_nav_row(safe_page, total_pages, lambda p: f"s:page:{p}:0")
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="⚡ Quét nhanh từng nguồn",
                callback_data=f"s:qscan:{safe_page}",
            ),
            InlineKeyboardButton(
                text="🚀 Quét tất cả",
                callback_data=f"s:scan_all:{safe_page}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="📲 Đồng bộ kênh TG", callback_data="dash:act:sync_tg"),
            InlineKeyboardButton(text="➕ Cách thêm nguồn", callback_data="dash:help:source_add"),
        ]
    )
    rows.append([InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_source_detail_keyboard(
    src: SourceRecord,
    page: int = 0,
    confirm_delete: bool = False,
) -> InlineKeyboardMarkup:
    """Build full action buttons for scanning, priority tuning, and Topic assignment."""
    toggle_text = "⏸ Tạm dừng nguồn" if src.enabled else "▶️ Bật lại nguồn"
    rows: list[list[InlineKeyboardButton]] = []

    if confirm_delete:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚠️ Xác nhận xóa nguồn",
                    callback_data=f"s:del:{src.id}:{page}",
                ),
                InlineKeyboardButton(
                    text="↩️ Hủy",
                    callback_data=f"s:detail:{src.id}:{page}",
                ),
            ]
        )
        return InlineKeyboardMarkup(inline_keyboard=rows)

    if src.type in ("rss", "reddit") or (
        src.type == "telegram" and src.identifier.startswith("@")
    ):
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚡ Quét tin MỚI ngay",
                    callback_data=f"s:scan:{src.id}:{page}",
                ),
                InlineKeyboardButton(
                    text="🧪 Dịch thử 2 bài",
                    callback_data=f"s:poll:{src.id}:{page}",
                ),
            ]
        )

    prio_defs = (
        (2, "🔥 Cao (5p)"),
        (1, "⚡ Thường (15p)"),
        (0, "🌙 Thấp (30p)"),
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=("● " + label if src.priority == pval else label),
                callback_data=f"s:prio:{src.id}:{pval}:{page}",
            )
            for pval, label in prio_defs
        ]
    )

    topic_label = (
        f"📌 Topic: {window_text(src.preferred_label or f'#{src.preferred_thread_id}', width=20)} (Đổi)"
        if src.preferred_thread_id is not None
        else "📌 Gán ưu tiên cho Topic..."
    )
    rows.append(
        [
            InlineKeyboardButton(
                text=topic_label,
                callback_data=f"s:ptopic:{src.id}:{page}",
            )
        ]
    )

    rows.append(
        [
            InlineKeyboardButton(
                text=toggle_text,
                callback_data=f"s:toggle:{src.id}:{page}",
            ),
            InlineKeyboardButton(
                text="🗑 Xóa nguồn",
                callback_data=f"s:cdel:{src.id}:{page}",
            ),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Quay lại danh sách",
                callback_data=f"s:page:{page}:0",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_topic_bind_keyboard(
    watches: list[WatchItemRecord],
    categories: list[str],
    current_thread_id: int | None,
    in_group: bool,
    disabled_categories: set[str] | None = None,
) -> InlineKeyboardMarkup:
    """Build 1-tap Topic binding buttons, per-category mode toggles, and source priority links."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🪄 Tự tạo & đồng bộ chuẩn tên Topics",
                callback_data="tbind:auto:run",
            )
        ]
    ]
    if in_group:
        thread_raw = "none" if current_thread_id is None else str(current_thread_id)
        for item in watches:
            is_here = item.target_thread_id == current_thread_id
            mark = "✅ Đang gắn ở đây: " if is_here else "📌 Gắn vào đây: "
            label = window_text(f"{mark}{item.name}", width=40)
            cb = f"tbind:w:{item.id}:{thread_raw}"
            if len(cb.encode("utf-8")) <= 64:
                rows.append([InlineKeyboardButton(text=label, callback_data=cb)])

        cat_row: list[InlineKeyboardButton] = []
        for cat in categories:
            cb = f"tbind:c:{cat}:{thread_raw}"
            if len(cb.encode("utf-8")) <= 64:
                cat_row.append(InlineKeyboardButton(text=f"📌 {cat}", callback_data=cb))
            if len(cat_row) == 3:
                rows.append(cat_row)
                cat_row = []
        if cat_row:
            rows.append(cat_row)

    disabled_set = disabled_categories or set()
    toggle_row: list[InlineKeyboardButton] = []
    for cat in categories:
        if cat == "Digest":
            continue
        cb = f"tbind:toggle:{cat}"
        if len(cb.encode("utf-8")) <= 64:
            label = (
                f"🎯 {cat}: Chỉ Watchlist"
                if cat in disabled_set
                else f"🌐 {cat}: Nhận chung"
            )
            toggle_row.append(InlineKeyboardButton(text=label, callback_data=cb))
        if len(toggle_row) == 2:
            rows.append(toggle_row)
            toggle_row = []
    if toggle_row:
        rows.append(toggle_row)

    if in_group and current_thread_id is not None:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⭐ Chọn nguồn ưu tiên cho Topic này",
                    callback_data=f"tsrc:list:{current_thread_id}:0",
                )
            ]
        )
        rows.append(
            [
                InlineKeyboardButton(
                    text="⚡ Quét ngay nguồn của Topic này",
                    callback_data=f"tsrc:scan:{current_thread_id}",
                )
            ]
        )
    else:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⭐ Gán nguồn ưu tiên theo từng Topic",
                    callback_data="tsrc:pick",
                )
            ]
        )

    rows.append([InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_sync_tg_keyboard(
    channels: list[dict[str, str]],
    existing_identifiers: set[str],
) -> InlineKeyboardMarkup:
    """Build 1-tap toggle buttons for channels the Telethon account has already joined."""
    rows: list[list[InlineKeyboardButton]] = []
    for ch in channels[:15]:
        ident = ch["identifier"]
        if len(f"tg_add:{ident}".encode("utf-8")) > 64:
            continue
        is_tracked = ident.lower() in existing_identifiers
        prefix = "✅ Đang đọc" if is_tracked else "➕ Theo dõi"
        title = window_text(f"{prefix}: {ch['title']}", width=38)
        rows.append(
            [
                InlineKeyboardButton(
                    text=title,
                    callback_data=f"tg_add:{ident}",
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Nguồn tin", callback_data="dash:nav:source"),
            InlineKeyboardButton(text="✖️ Đóng", callback_data="ui:close"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_forward_confirm_keyboard(identifier: str) -> InlineKeyboardMarkup:
    """Build 1-tap confirm keyboard when admin forwards a Telegram channel message."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Theo dõi kênh này",
                    callback_data=f"tg_add:{identifier}",
                ),
                InlineKeyboardButton(text="✖️ Bỏ qua", callback_data="ui:close"),
            ]
        ]
    )


def build_deal_hub_keyboard(
    watches: list[WatchItemRecord],
    deal_broad_enabled: bool,
    deal_thread_id: int | None,
) -> InlineKeyboardMarkup:
    """Build 1-tap Deal & Sale Hub keyboard with filter mode, presets, and custom items."""
    mode_text = (
        "🌐 Chế độ: Lấy TẤT CẢ Deal (Bấm đổi)"
        if deal_broad_enabled
        else "🎯 Chế độ: CHỈ SĂN THEO NHU CẦU (Bấm đổi)"
    )
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(text=mode_text, callback_data="deal:mode:toggle")]
    ]

    watch_by_slug = {w.slug.lower(): w for w in watches}
    for preset in DEAL_PRESETS:
        item = watch_by_slug.get(preset.slug.lower())
        is_on = item is not None and item.status == "active"
        prefix = "✅" if is_on else "⬜"
        rows.append(
            [
                InlineKeyboardButton(
                    text=window_text(f"{prefix} {preset.button_label}", width=44),
                    callback_data=f"deal:preset:{preset.slug}",
                )
            ]
        )

    for w in watches:
        if w.slug in PRESET_BY_SLUG or not is_deal_watch(w, deal_thread_id):
            continue
        icon = _WATCH_STATUS_ICON.get(w.status, w.status)
        rows.append(
            [
                InlineKeyboardButton(
                    text=window_text(f"{icon} | 🛍 {w.name}", width=38),
                    callback_data=f"w:detail:{w.id}",
                )
            ]
        )

    rows.append(
        [
            InlineKeyboardButton(
                text="✍️ Tự thêm món muốn săn riêng",
                callback_data="wiz:start:deal",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(text="🎯 Tất cả Watchlist", callback_data="dash:nav:watch"),
            InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_wizard_cancel_keyboard(include_skip_exclude: bool = False) -> InlineKeyboardMarkup:
    """Build cancel / optional-skip keyboard for the step-by-step Watchlist wizard."""
    rows: list[list[InlineKeyboardButton]] = []
    if include_skip_exclude:
        rows.append(
            [
                InlineKeyboardButton(
                    text="⏭ Không cần loại trừ (Lưu ngay)",
                    callback_data="wiz:skip_exclude",
                )
            ]
        )
    rows.append([InlineKeyboardButton(text="❌ Hủy bỏ", callback_data="wiz:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _source_kind_tag(source_type: str) -> str:
    return {"telegram": "TG", "reddit": "RD", "rss": "RSS"}.get(source_type, source_type)


def _is_pollable_source(src: SourceRecord) -> bool:
    return src.type in ("rss", "reddit") or (
        src.type == "telegram" and src.identifier.startswith("@")
    )


def build_quick_scan_keyboard(
    sources: list[SourceRecord],
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    """Build 1-tap manual per-source scanner keyboard with scan-all shortcut."""
    pollable = [s for s in sources if _is_pollable_source(s)]
    total_pages = max(1, math.ceil(len(pollable) / page_size))
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    chunk = pollable[start : start + page_size]

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="🚀 Quét TẤT CẢ nguồn đang bật ngay",
                callback_data=f"s:qall:{safe_page}",
            )
        ]
    ]
    for src in chunk:
        icon = "⏸" if not src.enabled else ("🔥" if src.priority >= 2 else "⚡")
        kind = _source_kind_tag(src.type)
        label = window_text(f"{icon} [{kind}] {src.title} ({src.poll_interval_min}p)", width=40)
        rows.append(
            [
                InlineKeyboardButton(
                    text=label,
                    callback_data=f"s:qone:{src.id}:{safe_page}",
                )
            ]
        )

    if total_pages > 1:
        rows.append(
            _build_page_nav_row(safe_page, total_pages, lambda p: f"s:qscan:{p}")
        )

    rows.append(
        [
            InlineKeyboardButton(text="📡 Quản lý nguồn", callback_data="dash:nav:source"),
            InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_source_topic_picker_keyboard(
    source_id: int,
    page: int,
    topics: list[tuple[int, str]],
    current_thread_id: int | None,
) -> InlineKeyboardMarkup:
    """Build Topic picker buttons for prioritizing a source into a specific Topic."""
    rows: list[list[InlineKeyboardButton]] = []
    for tid, label in topics:
        mark = "✅" if tid == current_thread_id else "📌"
        cb = f"s:set_t:{source_id}:{tid}:{page}"
        if len(cb.encode("utf-8")) <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=window_text(f"{mark} {label} (#{tid})", width=40),
                        callback_data=cb,
                    )
                ]
            )

    rows.append(
        [
            InlineKeyboardButton(
                text="🔄 Bỏ gán riêng (Để AI tự phân loại)",
                callback_data=f"s:set_t:{source_id}:none:{page}",
            )
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(
                text="⬅️ Quay lại chi tiết nguồn",
                callback_data=f"s:detail:{source_id}:{page}",
            )
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_topic_picker_for_sources_keyboard(
    topics: list[tuple[int, str]],
    sources: list[SourceRecord],
) -> InlineKeyboardMarkup:
    """List Topics with assigned priority source counts for 1-tap management."""
    rows: list[list[InlineKeyboardButton]] = []
    for tid, label in topics:
        cnt = sum(1 for s in sources if s.preferred_thread_id == tid)
        cb = f"tsrc:list:{tid}:0"
        if len(cb.encode("utf-8")) <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=window_text(f"⭐ {label} ({cnt} nguồn)", width=40),
                        callback_data=cb,
                    )
                ]
            )

    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Quay lại Topics", callback_data="dash:nav:topic"),
            InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_topic_source_assign_keyboard(
    thread_id: int,
    sources: list[SourceRecord],
    page: int = 0,
    page_size: int = 8,
) -> InlineKeyboardMarkup:
    """Build multi-source toggle checklist assigning priority sources to one Topic."""
    total_pages = max(1, math.ceil(len(sources) / page_size))
    safe_page = max(0, min(page, total_pages - 1))
    start = safe_page * page_size
    chunk = sources[start : start + page_size]

    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text="⚡ Quét ngay các nguồn của Topic này",
                callback_data=f"tsrc:scan:{thread_id}",
            )
        ]
    ]
    for src in chunk:
        is_bound = src.preferred_thread_id == thread_id
        kind = _source_kind_tag(src.type)
        prefix = "⭐" if is_bound else "⬜"
        cb = f"tsrc:tog:{thread_id}:{src.id}:{safe_page}"
        if len(cb.encode("utf-8")) <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=window_text(f"{prefix} [{kind}] {src.title}", width=40),
                        callback_data=cb,
                    )
                ]
            )

    if total_pages > 1:
        rows.append(
            _build_page_nav_row(
                safe_page, total_pages, lambda p: f"tsrc:list:{thread_id}:{p}"
            )
        )

    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Chọn Topic khác", callback_data="tsrc:pick"),
            InlineKeyboardButton(text="🏠 Bảng điều khiển", callback_data="dash:nav:home"),
        ]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)
