from app.bot.formatter import format_post_html
from app.models.schemas import AIAnalysisResult, DealInfo, RawPost, WatchItemRecord
from app.pipeline.router import decide_routing


def _make_watches() -> dict[str, WatchItemRecord]:
    return {
        "ai_plans": WatchItemRecord(
            id=1,
            slug="ai_plans",
            name="Gói đăng ký AI",
            description="ChatGPT, Claude, Gemini deals",
            exclude_rules="",
            status="active",
            target_thread_id=101,
        ),
        "free_vps": WatchItemRecord(
            id=2,
            slug="free_vps",
            name="Free VPS",
            description="Free tier cloud",
            exclude_rules="",
            status="active",
            target_thread_id=102,
        ),
        "crypto": WatchItemRecord(
            id=3,
            slug="crypto",
            name="Crypto",
            description="Airdrop",
            exclude_rules="",
            status="digest_only",
            target_thread_id=103,
        ),
    }


def test_routing_separates_watch_topics_in_strict_mode():
    watches = _make_watches()
    cat_routes = {"AI": 201, "Deal": 202, "Tech": 203}

    # Matches two separate watch items -> goes to BOTH separate topics [101, 102]
    analysis_both = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="Deal",
        matched_watch_slugs=["ai_plans", "free_vps"],
        relevance_score=9,
        importance_score=8,
        title_vi="Ưu đãi kết hợp AI & Cloud VPS",
        summary_vi="• Giảm giá VPS và tặng API credit",
    )
    decision = decide_routing(analysis_both, "strict", 7, watches, cat_routes)
    assert decision.action == "send_now"
    assert decision.is_watch_hit is True
    assert decision.target_thread_ids == [101, 102]

    # Below threshold in strict mode -> dropped
    analysis_low = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="AI",
        matched_watch_slugs=[],
        relevance_score=3,
        importance_score=7,
        title_vi="Tin AI chung chung",
        summary_vi="• Model mới ra mắt",
    )
    decision_strict = decide_routing(analysis_low, "strict", 7, watches, cat_routes)
    assert decision_strict.action == "drop"

    # Same post in broad mode -> sent to broad category topic 201
    decision_broad = decide_routing(analysis_low, "broad", 7, watches, cat_routes)
    assert decision_broad.action == "send_now"
    assert decision_broad.is_watch_hit is False
    assert decision_broad.target_thread_ids == [201]

    # Spam always dropped in automatic polling
    analysis_spam = analysis_both.model_copy(update={"is_spam_or_ad": True})
    assert decide_routing(analysis_spam, "broad", 5, watches, cat_routes).action == "drop"

    # Manual test poll (force_send=True) always sends to fallback topic even on low-score or spam
    forced_low = decide_routing(analysis_low, "strict", 7, watches, cat_routes, force_send=True)
    assert forced_low.action == "send_now"
    assert forced_low.target_thread_ids == [201]

    forced_spam = decide_routing(analysis_spam, "strict", 7, watches, cat_routes, force_send=True)
    assert forced_spam.action == "send_now"
    assert forced_spam.target_thread_ids == [202]


def test_per_category_disabled_broad_mode():
    watches = {
        "deal_watch": WatchItemRecord(
            id=10,
            slug="deal_watch",
            name="Deal riêng",
            description="Only Apple / M4 deals",
            exclude_rules="",
            status="active",
            target_thread_id=42,
        )
    }
    cat_routes = {"AI": 201, "Deal": 42}
    disabled = {"Deal"}

    unmatched_deal = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="Deal",
        matched_watch_slugs=[],
        relevance_score=3,
        importance_score=8,
        title_vi="Deal gia dụng ngẫu nhiên",
        summary_vi="• Giảm giá nồi chiên không dầu",
    )
    # Dropped in broad mode because Deal is restricted to Watchlist-only
    res_deal = decide_routing(
        unmatched_deal,
        "broad",
        7,
        watches,
        cat_routes,
        disabled_categories=disabled,
    )
    assert res_deal.action == "drop"

    # Non-disabled category (AI) still routes normally in broad mode
    unmatched_ai = unmatched_deal.model_copy(
        update={"broad_category": "AI", "title_vi": "Tin AI chung"}
    )
    res_ai = decide_routing(
        unmatched_ai,
        "broad",
        7,
        watches,
        cat_routes,
        disabled_categories=disabled,
    )
    assert res_ai.action == "send_now"
    assert res_ai.target_thread_ids == [201]

    # Matched active Watchlist post for Deal still delivers to Topic 42
    matched_deal = unmatched_deal.model_copy(
        update={
            "matched_watch_slugs": ["deal_watch"],
            "relevance_score": 8,
            "title_vi": "Deal MacBook M4 theo Watchlist",
        }
    )
    res_matched = decide_routing(
        matched_deal,
        "broad",
        7,
        watches,
        cat_routes,
        disabled_categories=disabled,
    )
    assert res_matched.action == "send_now"
    assert res_matched.is_watch_hit is True
    assert res_matched.target_thread_ids == [42]

    # Manual test poll (force_send=True) on unmatched Deal still routes to Topic 42
    res_forced = decide_routing(
        unmatched_deal,
        "broad",
        7,
        watches,
        cat_routes,
        force_send=True,
        disabled_categories=disabled,
    )
    assert res_forced.action == "send_now"
    assert res_forced.target_thread_ids == [42]


async def test_priority_queue_ordering_and_preferred_topic_routing():
    import asyncio

    pq: asyncio.PriorityQueue[RawPost] = asyncio.PriorityQueue()
    p_low = RawPost(source_id=1, source_type="rss", source_name="S", external_id="low", priority=0)
    p_normal = RawPost(source_id=1, source_type="rss", source_name="S", external_id="normal", priority=1)
    p_high = RawPost(source_id=1, source_type="rss", source_name="S", external_id="high", priority=2)
    p_manual = RawPost(
        source_id=1,
        source_type="rss",
        source_name="S",
        external_id="manual",
        priority=0,
        force_reprocess=True,
    )

    for item in (p_low, p_normal, p_high, p_manual):
        await pq.put(item)

    popped = [(await pq.get()).external_id for _ in range(4)]
    assert popped == ["manual", "high", "normal", "low"]

    # Source assigned preferentially to open Category topic #41 routes directly even in strict mode
    watches = _make_watches()
    cat_routes = {"AI": 41, "Deal": 42}
    unmatched = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="Tech",
        matched_watch_slugs=[],
        relevance_score=2,
        importance_score=4,
        title_vi="OpenAI cập nhật API",
        summary_vi="• Chi tiết",
    )
    pref_ai = decide_routing(
        unmatched,
        "strict",
        7,
        watches,
        cat_routes,
        disabled_categories={"Deal"},
        preferred_thread_id=41,
    )
    assert pref_ai.action == "send_now"
    assert pref_ai.target_thread_ids == [41]

    # Restricted Deal topic #42 stays protected even when preferred_thread_id=42
    pref_restricted_deal = decide_routing(
        unmatched.model_copy(update={"broad_category": "Deal"}),
        "broad",
        7,
        watches,
        cat_routes,
        disabled_categories={"Deal"},
        preferred_thread_id=42,
    )
    assert pref_restricted_deal.action == "drop"


def test_utc7_time_formatting_and_conversion():
    from app.bot.views import render_source_detail_text
    from app.models.schemas import SourceRecord
    from app.time_utils import format_utc7

    assert format_utc7("2026-11-25T13:00:00+00:00") == "20:00:00 25/11/2026 (UTC+7)"
    assert format_utc7("2026-11-25T13:00:00Z") == "20:00:00 25/11/2026 (UTC+7)"

    src = SourceRecord(
        id=1,
        type="rss",
        identifier="https://example.com/rss",
        title="Test RSS",
        poll_interval_min=15,
        last_etag=None,
        last_modified=None,
        last_polled_at="2026-11-25T13:30:00+00:00",
        last_error=None,
        enabled=True,
        created_at="2026-11-25T10:00:00+07:00",
    )
    detail_html = render_source_detail_text(src)
    assert "20:30:00 25/11/2026 (UTC+7)" in detail_html
    assert " UTC<" not in detail_html

    from datetime import datetime, timezone

    raw_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Example",
        external_id="t-1",
        title="Title",
        content="Body",
        published_at=datetime(2026, 11, 25, 13, 0, tzinfo=timezone.utc),
    )
    assert raw_post.published_at.utcoffset().total_seconds() == 7 * 3600
    analysis = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="Tech",
        matched_watch_slugs=[],
        relevance_score=3,
        importance_score=6,
        title_vi="Tiêu đề",
        summary_vi="• Tóm tắt",
    )
    rendered = format_post_html(raw_post, analysis, [], is_watch_hit=False, max_len=980)
    assert len(rendered) <= 980
    assert "20:00 25/11 (UTC+7)" in rendered


def test_formatter_escapes_html_special_chars():
    raw_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="LowEndBox <Deals & Offers>",
        external_id="10",
        title="VPS < $3/mo",
        content="Get VPS < $3/mo & free IPv6",
        url="https://lowendbox.com/deal",
    )
    analysis = AIAnalysisResult(
        is_spam_or_ad=False,
        broad_category="Deal",
        matched_watch_slugs=["free_vps"],
        relevance_score=9,
        importance_score=8,
        title_vi="VPS giá < $3/tháng & miễn phí IPv6",
        summary_vi="• Giá chỉ < $3/tháng\n• Băng thông 2TB & SSD NVMe",
        deal_info=DealInfo(
            offer="< $3/month",
            promo_code="SAVE<50>&NOW",
            expires_at="Hết 30/11",
            action_url="https://lowendbox.com/go",
        ),
        tags=["#FreeVPS", "#Cloud"],
    )
    watches = [_make_watches()["free_vps"]]
    rendered = format_post_html(raw_post, analysis, watches, is_watch_hit=True, max_len=980)

    assert len(rendered) <= 980
    assert "&lt; $3/tháng &amp; miễn phí" in rendered
    assert "<code>SAVE&lt;50&gt;&amp;NOW</code>" in rendered
    assert "LowEndBox &lt;Deals &amp; Offers&gt;" in rendered
