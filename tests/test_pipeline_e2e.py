import asyncio
from pathlib import Path

import httpx

from app.collectors.feed_poller import FeedPoller
from app.config import Settings
from app.models.database import Database
from app.models.schemas import AIAnalysisResult, DealInfo, RawPost, WatchItemRecord
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository


class FakeAIProcessor:
    def __init__(self) -> None:
        self.calls = 0

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        self.calls += 1
        return AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="Deal",
            matched_watch_slugs=["free_vps"],
            relevance_score=9,
            importance_score=8,
            match_reason="Tặng free tier VPS",
            title_vi="Nhận VPS miễn phí Oracle Cloud trọn đời",
            summary_vi="• Miễn phí 4 ARM vCPU và 24GB RAM\n• Không tính phí nếu ở trong hạn mức Always Free",
            deal_info=DealInfo(
                offer="Always Free 24GB RAM",
                promo_code="",
                expires_at="Không giới hạn thời gian",
                action_url=post.url,
            ),
            tags=["#FreeVPS", "#OracleCloud"],
        )


class FakePublisher:
    def __init__(self) -> None:
        self.published: list[dict] = []

    async def publish_post(
        self,
        *,
        post_id: int,
        raw_post: RawPost,
        analysis: AIAnalysisResult,
        matched_watches: list[WatchItemRecord],
        thread_ids: list[int | None],
        is_watch_hit: bool,
    ) -> int:
        self.published.append(
            {
                "post_id": post_id,
                "title_vi": analysis.title_vi,
                "thread_ids": thread_ids,
                "is_watch_hit": is_watch_hit,
            }
        )
        return len(thread_ids)


async def test_feed_poller_cold_start_and_pipeline_e2e(tmp_path: Path):
    db = Database(str(tmp_path / "e2e.db"))
    await db.connect()
    settings = Settings(
        tmp_media_dir=str(tmp_path / "tmp_media"),
        database_path=str(tmp_path / "e2e.db"),
    )
    settings.ensure_directories()

    source_repo = SourceRepository(db)
    post_repo = PostRepository(db)
    watch_repo = WatchRepository(db)
    settings_repo = SettingsRepository(db)

    await settings_repo.set_mode("strict")
    await settings_repo.set_threshold(7)
    await watch_repo.create_watch(
        name="Free VPS",
        description="Free cloud VPS deals",
        slug="free_vps",
        target_thread_id=555,
    )
    src1, _ = await source_repo.add_source("rss", "https://example.com/feed.xml", title="Example RSS")
    src2, _ = await source_repo.add_source("reddit", "https://www.reddit.com/r/vps/new/.rss", title="r/vps")

    poll_count = 0

    def rss_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        poll_count += 1
        if poll_count == 1:
            xml = """<?xml version="1.0" encoding="UTF-8" ?>
            <rss version="2.0"><channel><title>Feed</title>
            <item><guid>old-1</guid><title>Old VPS Post</title><link>https://example.com/old-1</link>
            <description>Old entry before bot started</description></item>
            </channel></rss>"""
            return httpx.Response(200, text=xml, headers={"etag": '"v1"'})
        xml = """<?xml version="1.0" encoding="UTF-8" ?>
        <rss version="2.0"><channel><title>Feed</title>
        <item><guid>new-1</guid><title>Oracle Cloud Always Free 24GB RAM VPS</title>
        <link>https://oracle.com/free-vps?utm_source=rss</link>
        <description>Oracle Cloud Always Free VPS tier provides 4 ARM cores and 24GB RAM forever without charge.</description></item>
        <item><guid>old-1</guid><title>Old VPS Post</title><link>https://example.com/old-1</link>
        <description>Old entry before bot started</description></item>
        </channel></rss>"""
        return httpx.Response(200, text=xml, headers={"etag": '"v2"'})

    queue: asyncio.Queue[RawPost] = asyncio.Queue()
    async with httpx.AsyncClient(transport=httpx.MockTransport(rss_handler)) as client:
        poller = FeedPoller(source_repo, post_repo, queue, settings, client=client)

        # Poll 1: Cold Start -> 0 enqueued, old-1 recorded
        refreshed_src1 = await source_repo.get_by_id(src1.id)
        assert refreshed_src1 is not None
        assert await poller.poll_source(refreshed_src1) == 0
        assert await post_repo.is_seen(src1.id, "old-1")

        # Poll 2: only new-1 enqueued
        refreshed_src1 = await source_repo.get_by_id(src1.id)
        assert refreshed_src1 is not None
        assert await poller.poll_source(refreshed_src1) == 1

    fake_ai = FakeAIProcessor()
    fake_pub = FakePublisher()
    worker = PipelineWorker(
        queue=queue,
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=fake_ai,
        publisher=fake_pub,
        tmp_media_dir=settings.tmp_media_dir,
    )

    first_post = await queue.get()
    temp_img = Path(settings.tmp_media_dir) / "sample.jpg"
    temp_img.write_bytes(b"fake-jpg")
    first_post = first_post.model_copy(update={"media_paths": [str(temp_img)]})

    status1 = await worker.process_single_post(first_post)
    assert status1 == "sent"
    assert fake_ai.calls == 1
    assert len(fake_pub.published) == 1
    assert fake_pub.published[0]["thread_ids"] == [555]
    assert not temp_img.exists()  # cleaned up after processing

    # Cross-source duplicate from Reddit with tracking params must drop BEFORE calling AI
    cross_source_dup = RawPost(
        source_id=src2.id,
        source_type="reddit",
        source_name="r/vps",
        external_id="reddit-xyz",
        title="Oracle Cloud Always Free 24GB RAM VPS guide",
        content="Get free Oracle Cloud VPS with 24GB RAM and 4 cores.",
        url="https://oracle.com/free-vps?ref=reddit_vps",
    )
    status2 = await worker.process_single_post(cross_source_dup)
    assert status2 == "dropped"
    assert fake_ai.calls == 1  # AI was NOT invoked for duplicate

    await db.close()


async def test_telegram_web_poller_and_force_reprocess(tmp_path: Path):
    db = Database(str(tmp_path / "tg_web.db"))
    await db.connect()
    settings = Settings(
        tmp_media_dir=str(tmp_path / "tmp_media"),
        database_path=str(tmp_path / "tg_web.db"),
    )
    settings.ensure_directories()

    source_repo = SourceRepository(db)
    post_repo = PostRepository(db)
    watch_repo = WatchRepository(db)
    settings_repo = SettingsRepository(db)

    await settings_repo.set_mode("strict")
    await settings_repo.set_threshold(7)
    await watch_repo.create_watch(
        name="Free VPS",
        description="Free cloud VPS deals",
        slug="free_vps",
        target_thread_id=888,
    )
    tg_src, _ = await source_repo.add_source("telegram", "@linuxdoit", title="@linuxdoit")

    tg_html = """
    <html><body>
      <div class="tgme_channel_info_header_title">LINUX DO Channel</div>
      <div class="tgme_widget_message" data-post="linuxdoit/101">
        <div class="tgme_widget_message_text">Old post about something else entirely</div>
        <time datetime="2026-11-25T01:00:00+00:00"></time>
      </div>
      <div class="tgme_widget_message" data-post="linuxdoit/102">
        <div class="tgme_widget_message_text">Free Oracle VPS promo <a href="https://oracle.com/cloud">Register here</a></div>
        <time datetime="2026-11-25T04:00:00+00:00"></time>
      </div>
    </body></html>
    """

    def tg_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://t.me/s/linuxdoit"
        return httpx.Response(200, text=tg_html)

    queue: asyncio.Queue[RawPost] = asyncio.Queue()
    async with httpx.AsyncClient(transport=httpx.MockTransport(tg_handler)) as client:
        poller = FeedPoller(
            source_repo,
            post_repo,
            queue,
            settings,
            client=client,
            is_userbot_running=lambda: False,
        )
        # First poll: Cold start marks 101 and 102 seen
        assert await poller.poll_due_sources() == 0
        assert await post_repo.is_seen(tg_src.id, f"tg:{tg_src.id}:102")

        # Force poll latest 1 post (simulating the 🔄 button) -> enqueues 102 with force_reprocess=True
        src_refreshed = await source_repo.get_by_id(tg_src.id)
        assert src_refreshed is not None
        assert await poller.poll_source(src_refreshed, force_latest=1) == 1

    queued_post = await queue.get()
    assert queued_post.force_reprocess is True
    assert "https://oracle.com/cloud" in queued_post.content
    assert queued_post.url == "https://t.me/linuxdoit/102"

    fake_ai = FakeAIProcessor()
    fake_pub = FakePublisher()
    worker = PipelineWorker(
        queue=queue,
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=fake_ai,
        publisher=fake_pub,
        tmp_media_dir=settings.tmp_media_dir,
    )
    status = await worker.process_single_post(queued_post)
    assert status == "sent"
    assert fake_pub.published[0]["thread_ids"] == [888]

    await db.close()


async def test_hn_algolia_and_reddit_arcticshift_fallback(tmp_path: Path):
    db = Database(str(tmp_path / "fallback.db"))
    await db.connect()
    settings = Settings(
        tmp_media_dir=str(tmp_path / "tmp_media"),
        database_path=str(tmp_path / "fallback.db"),
    )
    settings.ensure_directories()

    source_repo = SourceRepository(db)
    post_repo = PostRepository(db)

    hn_src, _ = await source_repo.add_source(
        "rss",
        "https://hn.algolia.com/api/v1/search_by_date?query=free+vps&tags=story&hitsPerPage=15",
        title="HN Algolia",
    )
    rd_src, _ = await source_repo.add_source(
        "reddit",
        "https://www.reddit.com/r/selfhosted+freebies/search.rss?q=free+OR+credit&restrict_sr=1&sort=new",
        title="Reddit Mirror",
    )

    def mock_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "hn.algolia.com" in url:
            return httpx.Response(
                200,
                json={
                    "hits": [
                        {
                            "objectID": "9991",
                            "title": "Free Oracle Cloud VPS guide",
                            "url": "https://example.com/hn-vps",
                            "story_text": "",
                            "created_at": "2026-11-25T05:00:00Z",
                        }
                    ]
                },
            )
        if "www.reddit.com" in url:
            return httpx.Response(429, text="Too Many Requests")
        if "arctic-shift.photon-reddit.com" in url:
            if "subreddit=selfhosted" in url:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "abc123",
                                "subreddit": "selfhosted",
                                "title": "Get $300 free cloud credit",
                                "selftext": "Use promo link for $300 free credit.",
                                "url": "https://www.reddit.com/r/selfhosted/comments/abc123/",
                                "permalink": "/r/selfhosted/comments/abc123/",
                                "created_utc": 1795590000,
                            },
                            {
                                "id": "nomatch1",
                                "subreddit": "selfhosted",
                                "title": "My homelab rack photo",
                                "selftext": "Just sharing cables.",
                                "url": "https://www.reddit.com/r/selfhosted/comments/nomatch1/",
                                "permalink": "/r/selfhosted/comments/nomatch1/",
                                "created_utc": 1795590100,
                            },
                        ]
                    },
                )
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    queue: asyncio.Queue[RawPost] = asyncio.Queue()
    async with httpx.AsyncClient(transport=httpx.MockTransport(mock_handler)) as client:
        poller = FeedPoller(source_repo, post_repo, queue, settings, client=client)

        # First poll: Cold Start for both HN Algolia and Reddit ArcticShift fallback
        hn_ref = await source_repo.get_by_id(hn_src.id)
        rd_ref = await source_repo.get_by_id(rd_src.id)
        assert hn_ref is not None and rd_ref is not None
        assert await poller.poll_source(hn_ref) == 0
        assert await poller.poll_source(rd_ref) == 0
        assert await post_repo.is_seen(hn_src.id, "https://news.ycombinator.com/item?id=9991")
        assert await post_repo.is_seen(rd_src.id, "t3_abc123")

        # Force poll 1 latest matching post from both
        hn_ref = await source_repo.get_by_id(hn_src.id)
        rd_ref = await source_repo.get_by_id(rd_src.id)
        assert hn_ref is not None and rd_ref is not None
        assert hn_ref.last_error is None and rd_ref.last_error is None
        assert await poller.poll_source(hn_ref, force_latest=1) == 1
        assert await poller.poll_source(rd_ref, force_latest=1) == 1

    p_hn = await queue.get()
    p_rd = await queue.get()
    assert p_hn.url == "https://example.com/hn-vps"
    assert p_rd.source_name == "r/selfhosted"

    await db.close()
