import asyncio
from pathlib import Path

import aiosqlite
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app.bot.views import render_rules_misses_html, render_rules_status_html
from app.config import Settings
from app.models.database import Database
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord
from app.observability import RadarTracer
from app.pipeline.rule_filter import evaluate_rule_filter
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository


def _core_watches() -> list[WatchItemRecord]:
    return [
        WatchItemRecord(
            id=1,
            slug="ai_plans",
            name="Gói đăng ký & Credit AI",
            description="Khuyến mãi, gói miễn phí, tặng API credit của ChatGPT, Claude, Gemini, OpenRouter.",
            exclude_rules="Bỏ qua tin ra mắt model hay benchmark nếu không có credit/giá ưu đãi.",
            negative_examples=[],
            status="active",
            target_thread_id=5,
        ),
        WatchItemRecord(
            id=2,
            slug="free_vps",
            name="Free VPS & Cloud rẻ",
            description="VPS, cloud free, Oracle Cloud Always Free, VPS giá rẻ.",
            exclude_rules="",
            negative_examples=[
                "[SoftShellWeb] BLACK FRIDAY Yearly servers from $9.95"
            ],
            status="active",
            target_thread_id=8,
        ),
        WatchItemRecord(
            id=3,
            slug="goi_gemini",
            name="Gói gemini",
            description="Tất cả gói Gemini có tips trick sử dụng miễn phí",
            exclude_rules="",
            negative_examples=[],
            status="active",
            target_thread_id=75,
        ),
        WatchItemRecord(
            id=9,
            slug="man_hinh_may_tinh",
            name="Màn hình máy tính",
            description="Màn hình máy tính 2k 27inch 120hz giá sale rẻ tất cả các hãng.",
            exclude_rules="",
            negative_examples=[],
            status="active",
            target_thread_id=42,
        ),
    ]


def _make_post(
    *,
    source_id: int = 1,
    source_type: str = "reddit",
    source_name: str = "Reddit AI Plans & Credits",
    external_id: str = "p1",
    title: str = "",
    content: str = "",
    url: str = "https://example.com/post-1",
    media_paths: list[str] | None = None,
    force_reprocess: bool = False,
    preferred_thread_id: int | None = None,
) -> RawPost:
    return RawPost(
        source_id=source_id,
        source_type=source_type,  # type: ignore[arg-type]
        source_name=source_name,
        external_id=external_id,
        title=title,
        content=content,
        url=url,
        media_paths=media_paths or [],
        force_reprocess=force_reprocess,
        preferred_thread_id=preferred_thread_id,
    )


def test_hygiene_rules_and_image_bypass():
    watches = _core_watches()

    # Chinese linuxdo periodic digest -> dropped in strict & broad
    digest = _make_post(
        source_type="telegram",
        source_name="@linuxdoit",
        title="最新话题 - 2026年12月17日00:00摘要 (近3小时)",
        content="汇总最近3小时的热门主题与讨论记录",
        url="https://t.me/linuxdoit/18647",
    )
    for fmode in ("strict", "broad"):
        d = evaluate_rule_filter(post=digest, watches=watches, mode="enforce", filter_mode=fmode)
        assert d.action == "drop"
        assert d.stage == "hygiene"

    # Forum monthly meta thread -> dropped
    meta = _make_post(
        source_type="rss",
        source_name="Hacker News AI",
        title="Ask HN: Who is hiring? (December 2026)",
        content="Monthly job thread for hiring startups.",
    )
    d_meta = evaluate_rule_filter(post=meta, watches=watches, mode="enforce", filter_mode="strict")
    assert d_meta.action == "drop"
    assert d_meta.stage == "hygiene"

    # Vietnamese text-only bump chatter -> dropped
    chatter = _make_post(
        source_type="telegram",
        source_name="@cuongtruewireless",
        title="Kèo đang còn, sếp nào cần thì lụm các sếp ơi",
        content="Kèo đang còn, sếp nào cần thì lụm các sếp ơi",
        url="https://t.me/cuongtruewireless/18623",
    )
    d_chat = evaluate_rule_filter(post=chatter, watches=watches, mode="enforce", filter_mode="strict")
    assert d_chat.action == "drop"
    assert d_chat.stage == "hygiene"

    # Image-only Telegram deal card -> bypassed straight to AI
    img_card = _make_post(
        source_type="telegram",
        source_name="@thuandeall",
        title="⚡️",
        content="⚡️",
        url="https://t.me/thuandeall/15449",
        media_paths=["data/tmp_media/deal_card.jpg"],
    )
    d_img = evaluate_rule_filter(post=img_card, watches=watches, mode="enforce", filter_mode="strict")
    assert d_img.action == "pass"
    assert d_img.reason == "bypass:image_post"


def test_multilanguage_signal_gate_and_dynamic_watch():
    watches = _core_watches()

    positives = [
        _make_post(title="We're a free DeepSeek API with $50 free credits"),
        _make_post(
            source_type="telegram",
            source_name="@linuxdoit",
            title="AI福利，公益Chat站。Opus轻享站",
            content="免费公益API额度，支持Claude与DeepSeek模型",
        ),
        _make_post(
            source_type="telegram",
            source_name="@linuxdoit",
            title="【抽奖】送4个GPT business一个月席位",
            content="公益抽奖送GPT Business账号席位，回帖参与",
        ),
        _make_post(
            source_type="telegram",
            source_name="@linuxdoit",
            title="【送小鸡】【16C 2G小鸡】免费v6台湾家宽",
            content="免费领取一台IPv6小鸡VPS",
        ),
        _make_post(
            source_name="Reddit Free AI APIs",
            title="关于榨干gemini pro订阅的一些心得 + Google Antigravity bypass",
            content="Tips using Gemini Pro free tier and AI Studio",
        ),
        _make_post(
            source_type="telegram",
            source_name="@thuandeall",
            title="Deal màn hình máy tính LG 27 inch 2K 144Hz giảm sâu chỉ 4tr",
            content="Màn hình LG UltraGear QHD IPS đang sale mạnh",
        ),
    ]
    for p in positives:
        dec = evaluate_rule_filter(post=p, watches=watches, mode="enforce", filter_mode="strict")
        assert dec.action == "pass", f"Expected pass for {p.title}, got {dec}"

    negatives = [
        _make_post(
            source_name="Reddit MMO & Side Hustle",
            title="I made the canvas bigger in my Android animation app",
            content="Looking for UI feedback on my side project.",
        ),
        _make_post(
            source_name="CoinDesk Crypto",
            title="Bitcoin ETF inflows surge as Senate debates stablecoin rules",
            content="Crypto market capitalization climbed 3% today.",
        ),
        _make_post(
            source_name="Product Hunt Launches",
            title="Willow Notetaker",
            content="A minimal markdown notebook for Mac users.",
        ),
        _make_post(
            source_name="LowEndTalk Offers",
            title="[SoftShellWeb] BLACK FRIDAY Yearly servers from $9.95",
            content="Yearly KVM VPS deals from $9.95",
        ),
    ]
    for p in negatives:
        dec = evaluate_rule_filter(post=p, watches=watches, mode="enforce", filter_mode="strict")
        assert dec.action == "drop", f"Expected drop for {p.title}, got {dec}"

    # Source fast-pass bypasses keyword gating for curated sources
    geekwo = _make_post(
        source_type="telegram",
        source_name="GeekWo AI & Free API Deals",
        title="New endpoint sharing thread by @alpha_dev",
        content="Full details inside the attached setup guide for subscribers.",
    )
    d_fast = evaluate_rule_filter(post=geekwo, watches=watches, mode="enforce", filter_mode="strict")
    assert d_fast.action == "pass"
    assert d_fast.stage == "source_fast_pass"

    # free-for-dev is no longer fast-passed; off-topic repo changelog commits drop at Layer 0
    free_for_dev_noise = _make_post(
        source_type="rss",
        source_name="free-for-dev Updates",
        title="chore: fix broken link in README",
        content="Updated formatting and fixed a typo in markdown table.",
        url="https://github.com/ripienaar/free-for-dev/commit/abc123",
    )
    d_ffd = evaluate_rule_filter(
        post=free_for_dev_noise, watches=watches, mode="enforce", filter_mode="strict"
    )
    assert d_ffd.action == "drop"
    assert d_ffd.stage == "signal_gate"

    # Dynamic Watchlist fallback works automatically for newly added watches without code edits
    dyn_watches = [
        WatchItemRecord(
            id=99,
            slug="laptop_rtx_4060",
            name="Laptop Gaming RTX 4060",
            description="Săn laptop gaming card RTX 4060 giá dưới 22 triệu",
            exclude_rules="",
            status="active",
        )
    ]
    dyn_hit = _make_post(
        source_type="telegram",
        source_name="@thuandeall",
        title="Lenovo LOQ RTX 4060 sale còn 20.5tr trên Shopee Mall",
        content="Laptop gaming cấu hình RTX 4060 16GB RAM",
    )
    d_dyn = evaluate_rule_filter(post=dyn_hit, watches=dyn_watches, mode="enforce", filter_mode="strict")
    assert d_dyn.action == "pass"
    assert d_dyn.reason == "signal_match:laptop_rtx_4060"


def test_bypasses_broad_open_topic_and_force_reprocess():
    watches = _core_watches()
    noise_post = _make_post(
        source_name="Product Hunt Launches",
        title="Just a cool productivity timer app",
        content="Pomodoro timer built with SwiftUI",
        preferred_thread_id=45,
    )

    assert (
        evaluate_rule_filter(
            post=noise_post, watches=watches, mode="off", filter_mode="strict"
        ).action
        == "pass"
    )
    assert (
        evaluate_rule_filter(
            post=noise_post.model_copy(update={"force_reprocess": True}),
            watches=watches,
            mode="enforce",
            filter_mode="strict",
        ).action
        == "pass"
    )
    assert (
        evaluate_rule_filter(
            post=noise_post, watches=watches, mode="enforce", filter_mode="broad"
        ).action
        == "pass"
    )
    assert (
        evaluate_rule_filter(
            post=noise_post,
            watches=watches,
            mode="enforce",
            filter_mode="strict",
            is_open_preferred_topic=True,
        ).action
        == "pass"
    )


class _RecordingAI:
    def __init__(self, *, score: int = 9, slugs: list[str] | None = None) -> None:
        self.calls: list[RawPost] = []
        self._score = score
        self._slugs = slugs if slugs is not None else ["ai_plans"]

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        self.calls.append(post)
        return AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="AI",
            matched_watch_slugs=list(self._slugs),
            relevance_score=self._score,
            importance_score=8,
            match_reason="Test match",
            title_vi="Tin phù hợp Watchlist",
            summary_vi="• Chi tiết thử nghiệm",
            deal_info=None,
            tags=["#Test"],
        )


class _RecordingPublisher:
    def __init__(self) -> None:
        self.published: list[int] = []
        self.notices: list[str] = []

    async def publish_post(self, **kwargs) -> int:
        self.published.append(kwargs["post_id"])
        return 1

    async def notify_admin(self, chat_id: int, text: str) -> None:
        self.notices.append(text)


async def test_worker_shadow_enforce_off_and_phoenix_traces(monkeypatch, tmp_path: Path):
    db_path = tmp_path / "worker_rules.db"
    db = Database(str(db_path))
    await db.connect()
    exporter = InMemorySpanExporter()
    tracer = RadarTracer(
        enabled=True,
        low_value_sample_rate=1.0,
        span_processor=SimpleSpanProcessor(exporter),
    )

    scrape_calls = 0

    async def _fake_enrich(url: str, content: str, client=None) -> str:
        nonlocal scrape_calls
        scrape_calls += 1
        return content

    monkeypatch.setattr("app.pipeline.worker.maybe_enrich_full_text", _fake_enrich)

    try:
        settings = Settings(_env_file=None, database_path=str(db_path), tmp_media_dir=str(tmp_path / "tmp"))
        settings.ensure_directories()

        settings_repo = SettingsRepository(db)
        watch_repo = WatchRepository(db)
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)

        await settings_repo.set_mode("strict")
        await settings_repo.set_threshold(7)
        await watch_repo.create_watch(
            name="Gói đăng ký & Credit AI",
            description="Credit AI miễn phí",
            slug="ai_plans",
            target_thread_id=5,
        )
        src, _ = await source_repo.add_source("rss", "https://example.com/feed.xml", title="Noise Feed")

        # 1) SHADOW mode: flagged shadow_drop, still scrapes & calls AI, saves rule metadata, triggers shadow_disagreement
        await settings_repo.set_rule_mode("shadow")
        ai_shadow = _RecordingAI(score=9, slugs=["ai_plans"])
        pub_shadow = _RecordingPublisher()
        worker_shadow = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai_shadow,
            publisher=pub_shadow,
            tmp_media_dir=settings.tmp_media_dir,
            tracer=tracer,
            default_rule_mode="shadow",
        )
        shadow_post = RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="Noise Feed",
            external_id="shadow-1",
            title="Routine company update without deal words",
            content="General newsletter announcement with enough body length.",
            url="https://example.com/shadow-1",
        )
        st_shadow = await worker_shadow.process_single_post(shadow_post)
        assert st_shadow == "sent"
        assert scrape_calls == 1
        assert len(ai_shadow.calls) == 1
        assert ai_shadow.calls[0].rule_action == "shadow_drop"
        assert ai_shadow.calls[0].rule_mode == "shadow"

        fake_res = await ai_shadow.analyze(ai_shadow.calls[0], [])
        should_tr, tr_reason = tracer.should_trace(ai_shadow.calls[0], [], result=fake_res)
        assert should_tr is True
        assert tr_reason == "shadow_disagreement"
        assert tracer.emit_post_trace(ai_shadow.calls[0], [], result=fake_res) is True
        spans = exporter.get_finished_spans()
        assert spans[-1].attributes["radar.rule_action"] == "shadow_drop"
        assert spans[-1].attributes["radar.rule_stage"] == "signal_gate"
        exporter.clear()

        stats_24h = await post_repo.get_rule_stats(hours=24, min_score=7)
        assert stats_24h["shadow_dropped"] == 1
        assert stats_24h["shadow_misses"] == 1

        misses = await post_repo.get_shadow_misses(hours=24, limit=10, min_score=7)
        assert len(misses) == 1
        assert misses[0]["rule_reason"] == "no_signal:strict_gate"

        misses_html = await render_rules_misses_html(post_repo=post_repo, limit=10, min_score=7)
        assert "no_signal:strict_gate" in misses_html

        # 2) ENFORCE mode: drops BEFORE scraping and BEFORE calling AI, emits radar.rule_drop span
        await settings_repo.set_rule_mode("enforce")
        ai_enforce = _RecordingAI()
        pub_enforce = _RecordingPublisher()
        worker_enforce = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai_enforce,
            publisher=pub_enforce,
            tmp_media_dir=settings.tmp_media_dir,
            tracer=tracer,
            default_rule_mode="shadow",
        )
        enforce_post = RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="Noise Feed",
            external_id="enforce-1",
            title="Another unrelated opinion blog post",
            content="Long non-matching opinion piece on software craft.",
            url="https://example.com/enforce-1",
        )
        st_enforce = await worker_enforce.process_single_post(enforce_post)
        assert st_enforce == "dropped"
        assert scrape_calls == 1  # did NOT increment!
        assert len(ai_enforce.calls) == 0
        assert pub_enforce.published == []

        drop_spans = exporter.get_finished_spans()
        assert len(drop_spans) == 1
        assert drop_spans[0].name == "radar.rule_drop"
        assert drop_spans[0].attributes["radar.rule_action"] == "drop"
        assert drop_spans[0].attributes["radar.rule_mode"] == "enforce"

        # 3) /rules status view & allowlist repo
        assert await settings_repo.add_rule_allow_source("Noise Feed") is True
        assert await settings_repo.add_rule_allow_source("Noise Feed") is False
        status_html = await render_rules_status_html(
            settings=settings, settings_repo=settings_repo, post_repo=post_repo
        )
        assert "ENFORCE" in status_html
        assert "noise feed" in status_html
        assert await settings_repo.remove_rule_allow_source("noise feed") is True

        # 4) OFF mode: passes everything to AI
        await settings_repo.set_rule_mode("off")
        off_post = RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="Noise Feed",
            external_id="off-1",
            title="Completely off-topic post processed because rules off",
            content="General chatter with sufficient length.",
            url="https://example.com/off-1",
        )
        st_off = await worker_enforce.process_single_post(off_post)
        assert st_off == "sent"
        assert scrape_calls == 2
        assert len(ai_enforce.calls) == 1
        assert ai_enforce.calls[0].rule_action == "pass"
        assert ai_enforce.calls[0].rule_reason == "rules_off"
    finally:
        tracer.shutdown()
        await db.close()


async def test_legacy_posts_table_migration_adds_rule_columns(tmp_path: Path):
    legacy_db = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(legacy_db)) as conn:
        await conn.executescript(
            """
            CREATE TABLE sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                identifier TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                poll_interval_min INTEGER NOT NULL DEFAULT 10,
                last_etag TEXT,
                last_modified TEXT,
                last_polled_at TEXT,
                last_error TEXT,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER NOT NULL,
                external_id TEXT NOT NULL,
                raw_url TEXT NOT NULL DEFAULT '',
                canonical_url TEXT NOT NULL DEFAULT '',
                title_hash TEXT NOT NULL DEFAULT '',
                raw_title TEXT NOT NULL DEFAULT '',
                title_vi TEXT NOT NULL DEFAULT '',
                summary_vi TEXT NOT NULL DEFAULT '',
                broad_category TEXT NOT NULL DEFAULT 'Other',
                matched_watch_slugs TEXT NOT NULL DEFAULT '[]',
                relevance_score INTEGER NOT NULL DEFAULT 0,
                importance_score INTEGER NOT NULL DEFAULT 0,
                delivery_status TEXT NOT NULL DEFAULT 'dropped',
                digest_sent_at TEXT,
                created_at TEXT NOT NULL
            );
            """
        )
        await conn.commit()

    db = Database(str(legacy_db))
    await db.connect()
    try:
        cur = await db.conn.execute("PRAGMA table_info(posts)")
        cols = {row["name"] for row in await cur.fetchall()}
        assert {"rule_action", "rule_reason", "rule_stage"}.issubset(cols)
    finally:
        await db.close()
