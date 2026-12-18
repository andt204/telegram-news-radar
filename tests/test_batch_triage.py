import asyncio
from pathlib import Path
from types import SimpleNamespace

from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from app.bot.views import render_rules_status_html
from app.config import Settings
from app.models.database import Database
from app.models.schemas import (
    AIAnalysisResult,
    BatchTriageResult,
    RawPost,
    TriageKeepItem,
    WatchItemRecord,
)
from app.observability import AttemptRecord, RadarTracer
from app.pipeline.ai_processor import AIProcessor, BudgetExceededError, OpenAIBackend
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository

_DISTINCT_TOPICS = (
    "Rust compiler performance benchmarks and memory profiling",
    "Quantum network fiber switching architecture update",
    "Lithium iron solar battery storage grid deployment",
    "Kubernetes eBPF service mesh observability overhead",
    "NVMe SSD thermal throttling under sustained writes",
    "Linux kernel scheduler latency tuning guide",
    "Docker Compose multi-stage container layer caching",
    "Python asyncio event loop backpressure internals",
    "PostgreSQL B-tree index bloat vacuum strategies",
    "GraphQL schema federation gateway telemetry",
)


def _ai_watch() -> WatchItemRecord:
    return WatchItemRecord(
        id=1,
        slug="ai_plans",
        name="Gói đăng ký & Credit AI",
        description="Khuyến mãi, gói miễn phí, tặng API credit OpenRouter, Gemini, Claude.",
        exclude_rules="Bỏ qua benchmark hoặc thảo luận model chung.",
        status="active",
        target_thread_id=5,
    )


class _FakeBatchAI:
    def __init__(
        self,
        *,
        keep_indices: list[int] | None = None,
        triage_error: Exception | None = None,
        detail_rel_score: int = 9,
    ) -> None:
        self.keep_indices = keep_indices if keep_indices is not None else []
        self.triage_error = triage_error
        self.detail_rel_score = detail_rel_score
        self.triage_batches: list[list[RawPost]] = []
        self.detail_calls: list[RawPost] = []

    async def triage_batch(
        self, posts: list[RawPost], watch_items: list[WatchItemRecord], *, preview_chars: int = 240
    ) -> BatchTriageResult:
        del watch_items, preview_chars
        self.triage_batches.append(list(posts))
        if self.triage_error is not None:
            raise self.triage_error
        kept = {
            i: TriageKeepItem(index=i, slugs=["ai_plans"], reason="has promo signal")
            for i in self.keep_indices
            if 0 <= i < len(posts)
        }
        attempt = AttemptRecord(
            provider_label="OpenAI/9router",
            host="9router",
            model="test/triage-model",
            response_model="test/triage-model",
            duration_ms=42,
            input_tokens=450,
            output_tokens=60,
            total_tokens=510,
            status="ok",
            status_code=200,
        )
        return BatchTriageResult(
            kept=kept,
            attempts=[attempt],
            model="test/triage-model",
        )

    async def analyze(
        self, post: RawPost, watch_items: list[WatchItemRecord]
    ) -> AIAnalysisResult:
        del watch_items
        self.detail_calls.append(post)
        return AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="AI",
            matched_watch_slugs=["ai_plans"],
            relevance_score=self.detail_rel_score,
            importance_score=8,
            match_reason="Khớp deal AI",
            title_vi=f"Dịch: {post.title[:45]}",
            summary_vi="• Chi tiết deal",
        )


class _FakePublisher:
    def __init__(self) -> None:
        self.published: list[dict] = []

    async def publish_post(self, **kwargs) -> int:
        self.published.append(kwargs)
        return len(kwargs.get("thread_ids") or [None])


class _FakeCompletions:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def create(self, **kwargs):
        return await self._handler(**kwargs)


class _FakeClient:
    def __init__(self, handler) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


async def _setup_env(tmp_path: Path, name: str, *, tracer: RadarTracer | None = None):
    db = Database(str(tmp_path / name))
    await db.connect()
    settings = Settings(
        _env_file=None,
        database_path=str(tmp_path / name),
        tmp_media_dir=str(tmp_path / "tmp_media"),
        rule_filter_mode="off",
        batch_triage_mode="enforce",
        batch_triage_size=15,
        batch_triage_min_items=3,
        batch_triage_window_sec=0.0,
    )
    settings.ensure_directories()
    source_repo = SourceRepository(db)
    post_repo = PostRepository(db)
    watch_repo = WatchRepository(db)
    settings_repo = SettingsRepository(db)

    await settings_repo.set_mode("strict")
    await settings_repo.set_threshold(7)
    await settings_repo.set_rule_mode("off")
    await settings_repo.set_batch_triage_mode("enforce")
    w = _ai_watch()
    await watch_repo.create_watch(
        name=w.name,
        description=w.description,
        exclude_rules=w.exclude_rules,
        target_thread_id=w.target_thread_id,
        slug=w.slug,
    )
    src, _ = await source_repo.add_source("rss", "https://example.com/feed.xml", title="AI Feed")
    return db, settings, source_repo, post_repo, watch_repo, settings_repo, src, tracer


async def test_batch_triage_enforce_drops_noise_before_scrape_and_emits_phoenix_span(
    monkeypatch, tmp_path: Path
):
    exporter = InMemorySpanExporter()
    tracer = RadarTracer(
        enabled=True,
        low_value_sample_rate=1.0,
        span_processor=SimpleSpanProcessor(exporter),
    )
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "enforce.db", tracer=tracer
    )
    scrape_calls: list[str] = []

    async def fake_enrich(url: str, existing: str, *, client=None) -> str:
        del client
        scrape_calls.append(url)
        return existing + "\n[scraped]"

    monkeypatch.setattr("app.pipeline.worker.maybe_enrich_full_text", fake_enrich)

    ai = _FakeBatchAI(keep_indices=[2, 7])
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
        default_rule_mode="off",
        default_batch_triage_mode="enforce",
        batch_triage_size=15,
        batch_triage_min_items=3,
        batch_triage_window_sec=0.0,
    )

    posts = [
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id=f"batch-{i}",
            title=_DISTINCT_TOPICS[i],
            content=f"Paragraph body discussing {_DISTINCT_TOPICS[i]}.",
            url=f"https://example.com/p/{i}",
        )
        for i in range(10)
    ]

    try:
        statuses = await worker.process_batch(posts)
        assert len(statuses) == 10
        assert len(ai.triage_batches) == 1
        assert len(ai.triage_batches[0]) == 10
        assert len(scrape_calls) == 2
        assert len(ai.detail_calls) == 2
        assert len(pub.published) == 2
        assert {statuses[i] for i in (2, 7)} == {"sent"}
        assert all(statuses[i] == "dropped" for i in range(10) if i not in (2, 7))

        cur = await db.conn.execute(
            "SELECT external_id, delivery_status, rule_action, rule_stage, rule_reason FROM posts"
        )
        rows = {r["external_id"]: dict(r) for r in await cur.fetchall()}
        assert rows["batch-0"]["delivery_status"] == "dropped"
        assert rows["batch-0"]["rule_action"] == "drop"
        assert rows["batch-0"]["rule_stage"] == "batch_triage"
        assert rows["batch-0"]["rule_reason"] == "triage:no_match"
        assert rows["batch-2"]["delivery_status"] == "sent"

        triage_stats = await post_repo.get_triage_stats(hours=24, min_score=7)
        assert triage_stats["dropped"] == 8

        rules_html = await render_rules_status_html(
            settings=settings, settings_repo=settings_repo, post_repo=post_repo
        )
        assert "BATCH TRIAGE" in rules_html
        assert "ENFORCE" in rules_html

        spans = exporter.get_finished_spans()
        triage_spans = [s for s in spans if s.name == "radar.batch_triage"]
        assert len(triage_spans) == 1
        attrs = triage_spans[0].attributes
        assert attrs["radar.batch_size"] == 10
        assert attrs["radar.batch_kept_count"] == 2
        assert attrs["radar.batch_dropped_count"] == 8
        assert attrs["radar.batch_mode"] == "enforce"
    finally:
        tracer.shutdown()
        await db.close()


async def test_batch_triage_skips_when_below_min_items(tmp_path: Path):
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "min_items.db"
    )
    ai = _FakeBatchAI(keep_indices=[])
    pub = _FakePublisher()
    worker = PipelineWorker(
        queue=asyncio.Queue(),
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=ai,
        publisher=pub,
        tmp_media_dir=settings.tmp_media_dir,
        default_rule_mode="off",
        default_batch_triage_mode="enforce",
        batch_triage_min_items=3,
        batch_triage_window_sec=0.0,
    )
    posts = [
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id=f"small-{i}",
            title=_DISTINCT_TOPICS[i],
            content=f"Sufficient body content for {_DISTINCT_TOPICS[i]}.",
            url=f"https://example.com/small/{i}",
        )
        for i in range(2)
    ]
    try:
        statuses = await worker.process_batch(posts)
        assert statuses == ["sent", "sent"]
        assert len(ai.triage_batches) == 0
        assert len(ai.detail_calls) == 2
    finally:
        await db.close()


async def test_batch_triage_bypasses_image_force_notify_and_broad(tmp_path: Path):
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "bypass.db"
    )
    img_path = Path(settings.tmp_media_dir) / "card.jpg"
    img_path.write_bytes(b"img")

    ai = _FakeBatchAI(keep_indices=[0])
    pub = _FakePublisher()
    worker = PipelineWorker(
        queue=asyncio.Queue(),
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=ai,
        publisher=pub,
        tmp_media_dir=settings.tmp_media_dir,
        default_rule_mode="off",
        default_batch_triage_mode="enforce",
        batch_triage_min_items=3,
        batch_triage_window_sec=0.0,
    )

    posts = [
        RawPost(
            source_id=src.id,
            source_type="telegram",
            source_name="Deal Card",
            external_id="img-1",
            title="Flash sale",
            content="https://t.me/deal/1",
            media_paths=[str(img_path)],
        ),
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id="force-1",
            title="Forced OpenRouter API giveaway announcement",
            content="Forced post body text long enough.",
            url="https://example.com/force-1",
            force_reprocess=True,
        ),
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id="notify-1",
            title="Oracle Always Free ARM cloud benchmark story",
            content="Admin test post body text long enough.",
            url="https://example.com/notify-1",
            notify_chat_id=12345,
        ),
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id="cand-0",
            title=_DISTINCT_TOPICS[0],
            content="Zero candidate long detailed review.",
            url="https://example.com/cand-0",
        ),
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id="cand-1",
            title=_DISTINCT_TOPICS[1],
            content="First unrelated article text.",
            url="https://example.com/cand-1",
        ),
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id="cand-2",
            title=_DISTINCT_TOPICS[2],
            content="Second unrelated article text.",
            url="https://example.com/cand-2",
        ),
    ]
    try:
        statuses = await worker.process_batch(posts)
        assert len(ai.triage_batches) == 1
        assert [p.external_id for p in ai.triage_batches[0]] == ["cand-0", "cand-1", "cand-2"]
        assert [p.external_id for p in ai.detail_calls] == ["img-1", "force-1", "notify-1", "cand-0"]
        assert statuses[4] == "dropped" and statuses[5] == "dropped"

        # Broad mode skips Stage-1 batch triage completely
        await settings_repo.set_mode("broad")
        ai.triage_batches.clear()
        ai.detail_calls.clear()
        broad_posts = [
            RawPost(
                source_id=src.id,
                source_type="rss",
                source_name="AI Feed",
                external_id=f"broad-{i}",
                title=_DISTINCT_TOPICS[5 + i],
                content=f"Broad mode article body text for topic {i}.",
                url=f"https://example.com/broad/{i}",
            )
            for i in range(3)
        ]
        await worker.process_batch(broad_posts)
        assert len(ai.triage_batches) == 0
        assert len(ai.detail_calls) == 3
    finally:
        await db.close()


async def test_batch_triage_fail_open_and_budget_block(tmp_path: Path):
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "failopen.db"
    )
    try:
        async def bad_json_handler(**kwargs):
            return SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=100, completion_tokens=20, total_tokens=120),
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"wrong_key": []}'))],
            )

        backend = OpenAIBackend(
            api_key="dummy",
            model="test/m",
            client=_FakeClient(bad_json_handler),  # type: ignore[arg-type]
        )
        real_proc = AIProcessor(Settings(_env_file=None, ai_provider="openai", ai_min_interval_sec=0.0), backend=backend)
        with pytest.raises(ValueError, match="keep"):
            await real_proc.triage_batch(
                [
                    RawPost(
                        source_id=src.id,
                        source_type="rss",
                        source_name="S",
                        external_id="x1",
                        title="X1",
                        content="Body",
                    )
                ],
                [_ai_watch()],
            )

        exporter = InMemorySpanExporter()
        tracer = RadarTracer(
            enabled=True,
            low_value_sample_rate=1.0,
            span_processor=SimpleSpanProcessor(exporter),
        )
        ai_fail = _FakeBatchAI(triage_error=RuntimeError("Malformed JSON or network error"))
        pub = _FakePublisher()
        worker_fail_open = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai_fail,
            publisher=pub,
            tmp_media_dir=settings.tmp_media_dir,
            tracer=tracer,
            default_rule_mode="off",
            default_batch_triage_mode="enforce",
            batch_triage_min_items=3,
            batch_triage_window_sec=0.0,
        )
        batch1 = [
            RawPost(
                source_id=src.id,
                source_type="rss",
                source_name="AI Feed",
                external_id=f"fo-{i}",
                title=_DISTINCT_TOPICS[i],
                content=f"Sufficient post body for {_DISTINCT_TOPICS[i]}.",
                url=f"https://example.com/fo/{i}",
            )
            for i in range(3)
        ]
        st1 = await worker_fail_open.process_batch(batch1)
        assert st1 == ["sent", "sent", "sent"]
        assert len(ai_fail.detail_calls) == 3

        err_spans = [s for s in exporter.get_finished_spans() if s.name == "radar.batch_triage"]
        assert len(err_spans) == 1
        assert err_spans[0].attributes["radar.batch_dropped_count"] == 0
        tracer.shutdown()

        ai_budget = _FakeBatchAI(triage_error=BudgetExceededError("Daily limit reached"))
        worker_budget = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai_budget,
            publisher=pub,
            tmp_media_dir=settings.tmp_media_dir,
            default_rule_mode="off",
            default_batch_triage_mode="enforce",
            batch_triage_min_items=3,
            batch_triage_window_sec=0.0,
        )
        batch2 = [
            RawPost(
                source_id=src.id,
                source_type="rss",
                source_name="AI Feed",
                external_id=f"bg-{i}",
                title=_DISTINCT_TOPICS[4 + i],
                content=f"Sufficient post body for {_DISTINCT_TOPICS[4 + i]}.",
                url=f"https://example.com/bg/{i}",
            )
            for i in range(3)
        ]
        st2 = await worker_budget.process_batch(batch2)
        assert st2 == ["budget_blocked", "budget_blocked", "budget_blocked"]
        assert len(ai_budget.detail_calls) == 0
    finally:
        await db.close()


async def test_batch_triage_shadow_mode_marks_disagreements_and_runs_detail(tmp_path: Path):
    exporter = InMemorySpanExporter()
    tracer = RadarTracer(
        enabled=True,
        low_value_sample_rate=1.0,
        span_processor=SimpleSpanProcessor(exporter),
    )
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "shadow.db", tracer=tracer
    )
    await settings_repo.set_batch_triage_mode("shadow")

    ai = _FakeBatchAI(keep_indices=[0], detail_rel_score=9)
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
        default_rule_mode="off",
        default_batch_triage_mode="shadow",
        batch_triage_min_items=3,
        batch_triage_window_sec=0.0,
    )
    posts = [
        RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="AI Feed",
            external_id=f"sh-{i}",
            title=_DISTINCT_TOPICS[i],
            content=f"Shadow mode article body content for {_DISTINCT_TOPICS[i]}.",
            url=f"https://example.com/sh/{i}",
        )
        for i in range(4)
    ]
    try:
        statuses = await worker.process_batch(posts)
        assert statuses == ["sent", "sent", "sent", "sent"]
        assert len(ai.triage_batches) == 1
        assert len(ai.detail_calls) == 4
        assert ai.detail_calls[0].rule_action == "pass"
        for i in (1, 2, 3):
            assert ai.detail_calls[i].rule_action == "shadow_drop"
            assert ai.detail_calls[i].rule_stage == "batch_triage"
            assert ai.detail_calls[i].rule_reason == "triage:no_match"

        triage_stats = await post_repo.get_triage_stats(hours=24, min_score=7)
        assert triage_stats["shadow_dropped"] == 3
        assert triage_stats["shadow_misses"] == 3

        misses = await post_repo.get_shadow_misses(hours=24, limit=10, min_score=7)
        assert len(misses) == 3
        assert all(m["rule_reason"] == "triage:no_match" for m in misses)
    finally:
        tracer.shutdown()
        await db.close()


async def test_worker_run_gathers_queue_batch_and_completes_queue_join(tmp_path: Path):
    db, settings, _, post_repo, watch_repo, settings_repo, src, _ = await _setup_env(
        tmp_path, "queue_run.db"
    )
    queue: asyncio.Queue[RawPost] = asyncio.PriorityQueue()
    ai = _FakeBatchAI(keep_indices=[1, 3])
    pub = _FakePublisher()
    worker = PipelineWorker(
        queue=queue,
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=ai,
        publisher=pub,
        tmp_media_dir=settings.tmp_media_dir,
        default_rule_mode="off",
        default_batch_triage_mode="enforce",
        batch_triage_size=10,
        batch_triage_min_items=3,
        batch_triage_window_sec=0.05,
    )

    for i in range(5):
        await queue.put(
            RawPost(
                source_id=src.id,
                source_type="rss",
                source_name="AI Feed",
                external_id=f"q-{i}",
                title=_DISTINCT_TOPICS[i],
                content=f"Queued body content for {_DISTINCT_TOPICS[i]}.",
                url=f"https://example.com/q/{i}",
            )
        )

    worker_task = asyncio.create_task(worker.run(worker_id=1))
    try:
        await asyncio.wait_for(queue.join(), timeout=5.0)
        assert len(ai.triage_batches) == 1
        assert len(ai.triage_batches[0]) == 5
        assert len(ai.detail_calls) == 2
        assert len(pub.published) == 2
    finally:
        worker_task.cancel()
        await asyncio.gather(worker_task, return_exceptions=True)
        await db.close()
