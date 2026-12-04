from app.bot.deal_presets import DEAL_PRESETS
from app.bot.keyboards import (
    BTN_DEALS,
    build_dashboard_keyboard,
    build_deal_hub_keyboard,
    build_main_reply_keyboard,
    build_source_detail_keyboard,
    build_source_list_keyboard,
    build_topic_bind_keyboard,
    build_watch_detail_keyboard,
    build_watch_list_keyboard,
    build_wizard_cancel_keyboard,
    window_text,
)
from app.models.schemas import SourceRecord, WatchItemRecord


def _assert_valid_callbacks(markup) -> None:
    for row in markup.inline_keyboard:
        for btn in row:
            if btn.callback_data is not None:
                assert len(btn.callback_data.encode("utf-8")) <= 64, (
                    f"callback_data too long: {btn.callback_data}"
                )


def test_window_text_sliding():
    assert window_text("Ngắn gọn", width=36, shift=0) == "Ngắn gọn"

    long_text = "Kênh Chia Sẻ Gói Đăng Ký AI Miễn Phí Và Khuyến Mãi VPS Toàn Cầu 2026"
    s0 = window_text(long_text, width=36, shift=0)
    assert s0.endswith("…") and not s0.startswith("…")
    assert len(s0) <= 36

    s16 = window_text(long_text, width=36, shift=16)
    assert s16.startswith("…") and s16.endswith("…")
    assert len(s16) <= 36

    s_end = window_text(long_text, width=36, shift=999)
    assert s_end.startswith("…")
    assert s_end.endswith("Toàn Cầu 2026")
    assert len(s_end) <= 36


def test_dashboard_and_reply_keyboards():
    reply_kb = build_main_reply_keyboard()
    assert len(reply_kb.keyboard) == 3
    reply_texts = [btn.text for row in reply_kb.keyboard for btn in row]
    assert BTN_DEALS in reply_texts

    dash_kb = build_dashboard_keyboard("strict", 7)
    _assert_valid_callbacks(dash_kb)
    flat_texts = [btn.text for row in dash_kb.inline_keyboard for btn in row]
    flat_cbs = [btn.callback_data for row in dash_kb.inline_keyboard for btn in row]
    assert any("STRICT" in t for t in flat_texts)
    assert any("7/10" in t for t in flat_texts)
    assert "deal:hub" in flat_cbs


def test_source_list_keyboard_sliding_and_error_icon():
    short_sources = [
        SourceRecord(
            id=1,
            type="rss",
            identifier="https://lowendbox.com/feed/",
            title="LowEndBox",
            poll_interval_min=15,
            last_etag=None,
            last_modified=None,
            last_polled_at=None,
            last_error=None,
            enabled=True,
            created_at="",
        )
    ]
    kb_short = build_source_list_keyboard(short_sources)
    _assert_valid_callbacks(kb_short)
    short_texts = [btn.text for row in kb_short.inline_keyboard for btn in row]
    assert not any("Trượt" in t for t in short_texts)

    long_sources = [
        SourceRecord(
            id=2,
            type="reddit",
            identifier="https://reddit.com/r/vps",
            title="Reddit Free VPS & Cloud Credits Ultra Long Community Channel Name",
            poll_interval_min=10,
            last_etag=None,
            last_modified=None,
            last_polled_at=None,
            last_error="ConnectError",
            enabled=True,
            created_at="",
        )
    ]
    kb_long_0 = build_source_list_keyboard(long_sources, page=0, shift=0)
    _assert_valid_callbacks(kb_long_0)
    assert kb_long_0.inline_keyboard[0][0].text.startswith("⚠️ [RD]")
    slide_btn = next(
        btn
        for row in kb_long_0.inline_keyboard
        for btn in row
        if btn.callback_data and btn.callback_data.startswith("s:page:0:")
    )
    assert "Trượt" in slide_btn.text
    next_shift = int(slide_btn.callback_data.split(":")[-1])
    assert next_shift > 0

    kb_long_shifted = build_source_list_keyboard(long_sources, page=0, shift=999)
    _assert_valid_callbacks(kb_long_shifted)
    reset_btn = next(
        btn
        for row in kb_long_shifted.inline_keyboard
        for btn in row
        if btn.callback_data == "s:page:0:0"
    )
    assert "Quay lại đầu" in reset_btn.text

    detail_kb = build_source_detail_keyboard(long_sources[0], page=0, confirm_delete=True)
    _assert_valid_callbacks(detail_kb)


def test_watch_and_topic_bind_keyboards():
    watches = [
        WatchItemRecord(
            id=1,
            slug="ai_plans",
            name="Gói đăng ký & Credit AI siêu dài để kiểm tra trượt ngang trên nút Telegram",
            description="desc",
            exclude_rules="",
            status="active",
            target_thread_id=5,
        ),
        WatchItemRecord(
            id=2,
            slug="free_vps",
            name="Free VPS",
            description="desc",
            exclude_rules="",
            status="paused",
            target_thread_id=None,
        ),
    ]
    w_kb = build_watch_list_keyboard(watches, shift=0)
    _assert_valid_callbacks(w_kb)
    assert any(
        btn.callback_data and btn.callback_data.startswith("w:list:")
        for row in w_kb.inline_keyboard
        for btn in row
    )

    w_detail = build_watch_detail_keyboard(watches[0], confirm_delete=True)
    _assert_valid_callbacks(w_detail)

    t_kb_group = build_topic_bind_keyboard(
        watches, ["AI", "Tech", "Deal", "Digest"], current_thread_id=5, in_group=True
    )
    _assert_valid_callbacks(t_kb_group)
    assert t_kb_group.inline_keyboard[0][0].callback_data == "tbind:auto:run"
    assert t_kb_group.inline_keyboard[1][0].text.startswith("✅ Đang gắn ở đây:")

    t_kb_general = build_topic_bind_keyboard(
        watches, ["Digest"], current_thread_id=None, in_group=True
    )
    _assert_valid_callbacks(t_kb_general)
    assert any(
        btn.callback_data == "tbind:c:Digest:none"
        for row in t_kb_general.inline_keyboard
        for btn in row
    )

    t_kb_toggle = build_topic_bind_keyboard(
        watches,
        ["AI", "Deal", "Digest"],
        current_thread_id=None,
        in_group=False,
        disabled_categories={"Deal"},
    )
    _assert_valid_callbacks(t_kb_toggle)
    toggle_texts = {
        btn.callback_data: btn.text
        for row in t_kb_toggle.inline_keyboard
        for btn in row
        if btn.callback_data and btn.callback_data.startswith("tbind:toggle:")
    }
    assert toggle_texts == {
        "tbind:toggle:AI": "🌐 AI: Nhận chung",
        "tbind:toggle:Deal": "🎯 Deal: Chỉ Watchlist",
    }


def test_deal_hub_and_wizard_keyboards():
    watches = [
        WatchItemRecord(
            id=1,
            slug="deal_software",
            name="Deal App & Phần mềm Bản quyền",
            description="Apps & SaaS",
            exclude_rules="",
            status="active",
            target_thread_id=42,
        ),
        WatchItemRecord(
            id=2,
            slug="deal_man_hinh_4k",
            name="Deal Màn hình 4K",
            description="Dell/LG 4K monitor discounts",
            exclude_rules="",
            status="active",
            target_thread_id=42,
        ),
        WatchItemRecord(
            id=3,
            slug="free_vps",
            name="Free VPS",
            description="Cloud free tier",
            exclude_rules="",
            status="active",
            target_thread_id=8,
        ),
    ]

    hub_kb = build_deal_hub_keyboard(watches, deal_broad_enabled=False, deal_thread_id=42)
    _assert_valid_callbacks(hub_kb)
    hub_cbs = [btn.callback_data for row in hub_kb.inline_keyboard for btn in row]
    hub_texts = [btn.text for row in hub_kb.inline_keyboard for btn in row]

    assert "deal:mode:toggle" in hub_cbs
    assert any("CHỈ SĂN THEO NHU CẦU" in t for t in hub_texts)
    for preset in DEAL_PRESETS:
        assert f"deal:preset:{preset.slug}" in hub_cbs
    assert any(t.startswith("✅ ") and "App & SaaS" in t for t in hub_texts)
    assert "w:detail:2" in hub_cbs
    assert "w:detail:3" not in hub_cbs  # Non-deal VPS watch stays out of custom deal list
    assert "wiz:start:deal" in hub_cbs

    detail_in_deal = build_watch_detail_keyboard(watches[1], deal_thread_id=42)
    _assert_valid_callbacks(detail_in_deal)
    in_deal_cbs = [btn.callback_data for row in detail_in_deal.inline_keyboard for btn in row]
    assert "w:edit:2" in in_deal_cbs
    assert "w:split:2" in in_deal_cbs
    assert "deal:hub" in in_deal_cbs

    detail_outside = build_watch_detail_keyboard(watches[2], deal_thread_id=42)
    _assert_valid_callbacks(detail_outside)
    outside_cbs = [btn.callback_data for row in detail_outside.inline_keyboard for btn in row]
    assert "w:edit:3" in outside_cbs
    assert "w:todeal:3" in outside_cbs

    wiz_kb = build_wizard_cancel_keyboard(include_skip_exclude=True)
    _assert_valid_callbacks(wiz_kb)
    wiz_cbs = [btn.callback_data for row in wiz_kb.inline_keyboard for btn in row]
    assert wiz_cbs == ["wiz:skip_exclude", "wiz:cancel"]


def test_quick_scan_and_topic_source_priority_keyboards():
    from app.bot.keyboards import (
        build_quick_scan_keyboard,
        build_source_topic_picker_keyboard,
        build_topic_picker_for_sources_keyboard,
        build_topic_source_assign_keyboard,
    )

    sources = [
        SourceRecord(
            id=1,
            type="rss",
            identifier="https://openai.com/news/rss.xml",
            title="OpenAI Official News",
            poll_interval_min=5,
            last_etag=None,
            last_modified=None,
            last_polled_at=None,
            last_error=None,
            enabled=True,
            created_at="",
            priority=2,
            preferred_thread_id=41,
            preferred_label="🤖 Tin tức AI",
        ),
        SourceRecord(
            id=2,
            type="telegram",
            identifier="-1001234567890",
            title="Private Userbot Channel",
            poll_interval_min=10,
            last_etag=None,
            last_modified=None,
            last_polled_at=None,
            last_error=None,
            enabled=True,
            created_at="",
            priority=1,
        ),
    ]

    q_kb = build_quick_scan_keyboard(sources, page=0)
    _assert_valid_callbacks(q_kb)
    q_cbs = [btn.callback_data for row in q_kb.inline_keyboard for btn in row]
    assert "s:qall:0" in q_cbs
    assert "s:qone:1:0" in q_cbs
    assert "s:qone:2:0" not in q_cbs  # Numeric -100 TG source needs userbot, skipped in web quick scan

    d_kb = build_source_detail_keyboard(sources[0], page=0)
    _assert_valid_callbacks(d_kb)
    d_cbs = [btn.callback_data for row in d_kb.inline_keyboard for btn in row]
    assert "s:scan:1:0" in d_cbs
    assert "s:prio:1:2:0" in d_cbs
    assert "s:ptopic:1:0" in d_cbs

    tp_kb = build_source_topic_picker_keyboard(1, 0, [(41, "🤖 Tin tức AI"), (8, "🎯 Free VPS")], 41)
    _assert_valid_callbacks(tp_kb)
    tp_cbs = [btn.callback_data for row in tp_kb.inline_keyboard for btn in row]
    assert "s:set_t:1:41:0" in tp_cbs
    assert "s:set_t:1:none:0" in tp_cbs

    t_pick = build_topic_picker_for_sources_keyboard([(41, "🤖 Tin tức AI")], sources)
    _assert_valid_callbacks(t_pick)
    assert t_pick.inline_keyboard[0][0].callback_data == "tsrc:list:41:0"

    t_assign = build_topic_source_assign_keyboard(41, sources, page=0)
    _assert_valid_callbacks(t_assign)
    t_assign_cbs = [btn.callback_data for row in t_assign.inline_keyboard for btn in row]
    assert "tsrc:scan:41" in t_assign_cbs
    assert "tsrc:tog:41:1:0" in t_assign_cbs
    assert "tsrc:tog:41:2:0" in t_assign_cbs
