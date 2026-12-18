import asyncio
from pathlib import Path
from types import SimpleNamespace

from bs4 import BeautifulSoup
import httpx
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from PIL import Image

from app.collectors.feed_poller import (
    FeedPoller,
    _extract_html_image_urls,
    _extract_tg_photo_urls,
)
from app.collectors.image_ocr import LocalImageOCR, select_ocr_lang
from app.config import Settings
from app.models.database import Database
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord
from app.observability import AttemptRecord, RadarTracer
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository


class _FakeAI:
    def __init__(
        self,
        *,
        score: int = 9,
        slugs: list[str] | None = None,
        tracer: RadarTracer | None = None,
    ) -> None:
        self.score = score
        self.slugs = slugs if slugs is not None else ["ban_chai_dien"]
        self.tracer = tracer
        self.calls: list[RawPost] = []

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        del watch_items
        self.calls.append(post)
        res = AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="Deal",
            matched_watch_slugs=list(self.slugs),
            relevance_score=self.score,
            importance_score=8,
            match_reason="Đúng nhu cầu săn deal",
            title_vi=f"Deal: {post.title[:50]}",
            summary_vi="• Chi tiết từ ảnh banner",
        )
        if self.tracer is not None:
            self.tracer.emit_post_trace(
                post,
                [AttemptRecord(provider_label="OpenAI/9router", host="9router", model="fake", status="ok")],
                result=res,
            )
        return res


class _FakePublisher:
    def __init__(self) -> None:
        self.published: list[dict] = []

    async def publish_post(self, **kwargs) -> int:
        self.published.append(kwargs)
        return len(kwargs.get("thread_ids") or [None])


def _make_sample_png(path: Path, size: tuple[int, int] = (2400, 1200)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=(255, 255, 255))
    img.save(path, format="PNG")
    return path


def test_select_ocr_lang_routes_latin_vs_chinese():
    assert select_ocr_lang("@thuandeall", "Deal hot hôm nay", "https://t.me/thuandeall/1") == "latin"
    assert select_ocr_lang("@cuongtruewireless", "Tai nghe giảm giá") == "latin"
    assert select_ocr_lang("FB Group: Xóm Săn Sale", "Săn mã Shopee") == "latin"
    assert select_ocr_lang("Reddit AI Plans & Credits", "OpenRouter free credit") == "latin"

    assert select_ocr_lang("@linuxdoit", "Share code") == "ch"
    assert select_ocr_lang("GeekWo AI & Free API Deals", "Deal", "https://t.me/geekwo_deals/9") == "ch"
    assert select_ocr_lang("V2EX Deals & AI Freebies", "Promo") == "ch"
    assert select_ocr_lang("Unknown Channel", "阿里云免费额度优惠券") == "ch"


async def test_local_image_ocr_downscales_filters_confidence_and_fails_open(tmp_path: Path):
    big_img = _make_sample_png(tmp_path / "big.png", size=(2400, 1200))
    corrupt_img = tmp_path / "corrupt.jpg"
    corrupt_img.write_bytes(b"not-a-valid-image-stream")

    seen_sizes: list[tuple[int, int]] = []
    langs_used: list[str] = []

    def fake_factory(lang: str):
        langs_used.append(lang)

        def _run(pil_img):
            seen_sizes.append(pil_img.size)
            return SimpleNamespace(
                txts=("Oral-B Pro 3 giảm 50%", "noise watermark", "Chỉ còn 599K hôm nay"),
                scores=(0.94, 0.30, 0.88),
            )

        return _run

    ocr = LocalImageOCR(
        enabled=True,
        trigger_max_text_chars=80,
        max_images_per_post=2,
        min_confidence=0.55,
        max_image_side=1280,
        engine_factory=fake_factory,
    )

    res = await ocr.extract_text_from_paths([str(big_img)], lang="latin")
    assert res.attempted is True
    assert res.error == ""
    assert langs_used == ["latin"]
    assert seen_sizes == [(1280, 640)]  # downscaled preserving 2:1 aspect ratio
    assert "Oral-B Pro 3 giảm 50%" in res.text
    assert "Chỉ còn 599K hôm nay" in res.text
    assert "noise watermark" not in res.text

    # Corrupt image fails open cleanly with non-empty error string
    res_bad = await ocr.extract_text_from_paths([str(corrupt_img)], lang="latin")
    assert res_bad.attempted is True
    assert res_bad.error != ""
    assert res_bad.text == ""


async def test_worker_ocr_deal_match_offtopic_drop_empty_drop_and_fail_open(tmp_path: Path):
    db_path = tmp_path / "ocr_worker.db"
    db = Database(str(db_path))
    await db.connect()
    exporter = InMemorySpanExporter()
    tracer = RadarTracer(
        enabled=True,
        low_value_sample_rate=1.0,
        span_processor=SimpleSpanProcessor(exporter),
    )

    try:
        settings = Settings(
            _env_file=None,
            database_path=str(db_path),
            tmp_media_dir=str(tmp_path / "tmp_media"),
            rule_filter_mode="enforce",
            batch_triage_mode="off",
        )
        settings.ensure_directories()
        settings_repo = SettingsRepository(db)
        watch_repo = WatchRepository(db)
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)

        await settings_repo.set_mode("strict")
        await settings_repo.set_threshold(7)
        await settings_repo.set_rule_mode("enforce")
        await settings_repo.set_batch_triage_mode("off")

        await watch_repo.create_watch(
            name="Bàn chải điện",
            description="Bàn chải điện Oral-B, Xiaomi, Philips giá sale rẻ.",
            slug="ban_chai_dien",
            target_thread_id=42,
        )
        src, _ = await source_repo.add_source("telegram", "@thuandeall", title="@thuandeall")

        # Map filename stem -> mocked OCR output (or raise)
        ocr_outputs: dict[str, tuple[tuple[str, ...], tuple[float, ...]] | Exception] = {}

        def fake_engine_factory(lang: str):
            def _run(pil_img):
                del pil_img
                raise RuntimeError("unused")

            return _run

        class _DispatchOCR(LocalImageOCR):
            def _extract_sync(self, paths, lang):
                p = Path(paths[0])
                payload = ocr_outputs[p.stem]
                if isinstance(payload, Exception):
                    ocr = LocalImageOCR(
                        enabled=True,
                        engine_factory=lambda _l: (_ for _ in ()).throw(payload),
                    )
                    return ocr._extract_sync(paths, lang)
                txts, scores = payload
                ocr = LocalImageOCR(
                    enabled=True,
                    min_confidence=0.55,
                    engine_factory=lambda _l: (lambda _img: SimpleNamespace(txts=txts, scores=scores)),
                )
                return ocr._extract_sync(paths, lang)

        ocr_service = _DispatchOCR(enabled=True, trigger_max_text_chars=80, engine_factory=fake_engine_factory)
        ai = _FakeAI(score=9, slugs=["ban_chai_dien"], tracer=tracer)
        pub = _FakePublisher()
        worker = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai,
            publisher=pub,
            tmp_media_dir=settings.tmp_media_dir,
            tracer=tracer,
            default_rule_mode="enforce",
            default_batch_triage_mode="off",
            image_ocr=ocr_service,
            ocr_drop_empty_image_posts=True,
        )

        # 1) Blank caption + VN deal banner -> OCR injects [OCR ảnh] + title -> passes Layer 0 -> Detail AI -> sent + Phoenix ocr attrs
        deal_img = _make_sample_png(Path(settings.tmp_media_dir) / "deal_oralb.png", size=(600, 400))
        ocr_outputs["deal_oralb"] = (
            ("Bàn chải điện Oral-B Vitality", "Flash sale Shopee chỉ còn 399K"),
            (0.95, 0.91),
        )
        p_deal = RawPost(
            source_id=src.id,
            source_type="telegram",
            source_name="@thuandeall",
            external_id="tg:24:1001",
            title="",
            content="",
            url="https://t.me/thuandeall/1001",
            media_paths=[str(deal_img)],
        )
        st1 = await worker.process_single_post(p_deal)
        assert st1 == "sent"
        assert len(ai.calls) == 1
        assert "[OCR ảnh]:" in ai.calls[0].content
        assert "Bàn chải điện Oral-B Vitality" in ai.calls[0].title
        assert ai.calls[0].ocr_used is True
        assert ai.calls[0].ocr_lang == "latin"

        spans1 = exporter.get_finished_spans()
        post_spans = [s for s in spans1 if s.name == "radar.analyze_post"]
        assert len(post_spans) == 1
        assert post_spans[0].attributes["radar.ocr_used"] is True
        assert post_spans[0].attributes["radar.ocr_lang"] == "latin"
        assert post_spans[0].attributes["radar.ocr_chars"] > 10

        exporter.clear()

        # 2) Off-topic banner (tủ lạnh) -> OCR extracts text -> Layer 0 Rule Filter drops before AI (0 AI calls)
        noise_img = _make_sample_png(Path(settings.tmp_media_dir) / "noise_fridge.png", size=(600, 400))
        ocr_outputs["noise_fridge"] = (
            ("Tủ lạnh Samsung Inverter 400L", "Giảm sốc Điện Máy Xanh hôm nay"),
            (0.92, 0.89),
        )
        p_noise = RawPost(
            source_id=src.id,
            source_type="telegram",
            source_name="@thuandeall",
            external_id="tg:24:1002",
            title="Deal hot",
            content="Deal hot\nhttps://t.me/thuandeall/1002",
            url="https://t.me/thuandeall/1002",
            media_paths=[str(noise_img)],
        )
        st2 = await worker.process_single_post(p_noise)
        assert st2 == "dropped"
        assert len(ai.calls) == 1  # NO new AI call!
        drop_spans = [s for s in exporter.get_finished_spans() if s.name == "radar.rule_drop"]
        assert len(drop_spans) == 1
        assert drop_spans[0].attributes["radar.ocr_used"] is True

        exporter.clear()

        # 3) Empty/decorative image + empty caption -> hygiene:ocr_empty_image (0 AI calls)
        empty_img = _make_sample_png(Path(settings.tmp_media_dir) / "empty_sticker.png", size=(400, 400))
        ocr_outputs["empty_sticker"] = ((), ())
        p_empty = RawPost(
            source_id=src.id,
            source_type="telegram",
            source_name="@thuandeall",
            external_id="tg:24:1003",
            title="",
            content="",
            url="https://t.me/thuandeall/1003",
            media_paths=[str(empty_img)],
        )
        st3 = await worker.process_single_post(p_empty)
        assert st3 == "dropped"
        assert len(ai.calls) == 1
        cur = await db.conn.execute(
            "SELECT rule_reason, rule_stage FROM posts WHERE external_id='tg:24:1003'"
        )
        row = await cur.fetchone()
        assert row is not None
        assert row["rule_stage"] == "hygiene"
        assert row["rule_reason"] == "hygiene:ocr_empty_image"

        # 4) Corrupt/failed OCR -> fail-open via bypass:image_post so deal isn't lost
        corrupt_img = _make_sample_png(Path(settings.tmp_media_dir) / "broken_img.png", size=(400, 400))
        ocr_outputs["broken_img"] = RuntimeError("corrupt ONNX read")
        p_failopen = RawPost(
            source_id=src.id,
            source_type="telegram",
            source_name="@thuandeall",
            external_id="tg:24:1004",
            title="",
            content="",
            url="https://t.me/thuandeall/1004",
            media_paths=[str(corrupt_img)],
        )
        st4 = await worker.process_single_post(p_failopen)
        assert st4 == "sent"
        assert len(ai.calls) == 2
        assert ai.calls[1].ocr_used is False
        assert ai.calls[1].rule_reason == "bypass:image_post"
    finally:
        tracer.shutdown()
        await db.close()


async def test_feed_poller_extracts_and_downloads_tg_web_and_rsshub_images(tmp_path: Path):
    db_path = tmp_path / "poller_ocr.db"
    db = Database(str(db_path))
    await db.connect()

    try:
        settings = Settings(
            _env_file=None,
            database_path=str(db_path),
            tmp_media_dir=str(tmp_path / "tmp_media"),
            ocr_enabled=True,
            ocr_download_web_images=True,
            ocr_trigger_max_text_chars=80,
            ocr_max_images_per_post=2,
        )
        settings.ensure_directories()
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)

        tg_src, _ = await source_repo.add_source("telegram", "@thuandeall", title="@thuandeall")
        fb_src, _ = await source_repo.add_source(
            "rss", "http://127.0.0.1:1200/facebook/page/bloggiamgia.vn", title="FB: Blog Giảm Giá"
        )

        # Unit test regex + HTML image extraction
        tg_soup = BeautifulSoup(
            """
            <div class="tgme_widget_message" data-post="thuandeall/901">
              <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.com/banner1.jpg?a=1&amp;b=2')"></a>
              <a class="tgme_widget_message_photo_wrap" style="background-image:url(&quot;https://cdn.example.com/banner2.png&quot;)"></a>
            </div>
            """,
            "html.parser",
        )
        assert _extract_tg_photo_urls(tg_soup, limit=2) == [
            "https://cdn.example.com/banner1.jpg?a=1&b=2",
            "https://cdn.example.com/banner2.png",
        ]

        fb_urls = _extract_html_image_urls(
            [
                '<img src="https://static.xx.fbcdn.net/images/emoji.php/v9/t1.png" width="16" height="16">'
                '<img src="https://scontent.xx.fbcdn.net/poster_sale.jpg?oe=123&amp;oh=456" width="800" height="800">'
                '<img src="https://example.com/icon.svg">'
            ],
            limit=2,
        )
        assert fb_urls == ["https://scontent.xx.fbcdn.net/poster_sale.jpg?oe=123&oh=456"]

        tg_page = """
        <html><body>
          <div class="tgme_channel_info_header_title">Thuần Deal</div>
          <div class="tgme_widget_message" data-post="thuandeall/901">
            <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.com/deal901.jpg')"></a>
            <time datetime="2026-12-18T03:00:00+00:00"></time>
          </div>
          <div class="tgme_widget_message" data-post="thuandeall/902">
            <a class="tgme_widget_message_photo_wrap" style="background-image:url('https://cdn.example.com/deal902.jpg')"></a>
            <div class="tgme_widget_message_text">Đây là bài chữ rất dài mô tả chi tiết màn hình máy tính 2K 27 inch 180Hz đang giảm giá sâu trên Shopee hôm nay nên không cần tải ảnh OCR nữa.</div>
            <time datetime="2026-12-18T03:05:00+00:00"></time>
          </div>
        </body></html>
        """
        fb_rss = """<?xml version="1.0" encoding="UTF-8" ?>
        <rss version="2.0"><channel><title>FB Page</title>
        <item>
          <guid>fb-item-1</guid>
          <title>Ảnh từ bài viết</title>
          <link>https://facebook.com/post/1</link>
          <description><![CDATA[<img src="http://127.0.0.1:1200/img/fb_banner.png" /><img src="https://example.com/emoji.png" width="16" height="16" />]]></description>
        </item>
        </channel></rss>"""

        img_requests: list[str] = []
        fake_jpeg = b"\xff\xd8\xff\xe0" + b"0" * 32
        fake_png = b"\x89PNG\r\n\x1a\n" + b"0" * 32

        def handler(request: httpx.Request) -> httpx.Response:
            u = str(request.url)
            if u == "https://t.me/s/thuandeall":
                return httpx.Response(200, text=tg_page)
            if u.startswith("http://127.0.0.1:1200/facebook/"):
                return httpx.Response(200, text=fb_rss)
            if u.startswith("https://cdn.example.com/deal"):
                img_requests.append(u)
                return httpx.Response(200, content=fake_jpeg, headers={"content-type": "image/jpeg"})
            if u == "http://127.0.0.1:1200/img/fb_banner.png":
                img_requests.append(u)
                return httpx.Response(200, content=fake_png, headers={"content-type": "image/png"})
            return httpx.Response(404)

        queue: asyncio.Queue[RawPost] = asyncio.Queue()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            poller = FeedPoller(source_repo, post_repo, queue, settings, client=client)

            # Force scan 2 TG posts: 901 (photo-only) downloads image; 902 (long caption >= 80 chars) skips download!
            tg_ref = await source_repo.get_by_id(tg_src.id)
            assert tg_ref is not None
            await poller.poll_source(tg_ref, force_latest=2)

            p901 = await queue.get()
            p902 = await queue.get()
            assert len(p901.media_paths) == 1 and Path(p901.media_paths[0]).exists()
            assert p902.media_paths == []
            assert "https://cdn.example.com/deal902.jpg" not in img_requests

            # Force scan FB RSSHub item with short text -> downloads poster image
            fb_ref = await source_repo.get_by_id(fb_src.id)
            assert fb_ref is not None
            await poller.poll_source(fb_ref, force_latest=1)
            p_fb = await queue.get()
            assert len(p_fb.media_paths) == 1 and Path(p_fb.media_paths[0]).exists()

            # Verify no images are downloaded when ocr_enabled=False
            img_requests.clear()
            poller.settings.ocr_enabled = False
            await poller.poll_source(tg_ref, force_latest=1)
            p_no_ocr = await queue.get()
            assert p_no_ocr.media_paths == []
            assert img_requests == []
    finally:
        await db.close()
