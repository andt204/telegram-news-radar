import asyncio
from pathlib import Path
from types import SimpleNamespace

from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
import pytest

from app.bot.views import (
    render_budget_recent_html,
    render_budget_status_html,
    render_dashboard_text,
    render_status_text,
)
from app.config import Settings
from app.models.database import Database
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord
from app.observability import (
    AttemptRecord,
    RadarTracer,
    extract_gemini_usage,
    extract_openai_usage,
    normalize_host,
    redact_secrets,
)
from app.pipeline.ai_processor import (
    AIProcessor,
    BudgetExceededError,
    OpenAIBackend,
    OpenAIEndpointSpec,
    build_openai_endpoints,
)
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.usage_repo import (
    SETTING_BUDGET_BYPASS_DAY,
    SETTING_BUDGET_MODE,
    SETTING_BUDGET_REQUEST_LIMIT,
    SETTING_BUDGET_TOKEN_LIMIT,
    UsageRepository,
    today_utc7_str,
)
from app.repositories.watch_repo import WatchRepository


def _build_synthetic_secrets() -> list[str]:
    return [
        "sk" + "-radartest9 routersecret12345".replace(" ", ""),
        "rc" + "_live_abcdefghijklmnop123",
        "AI" + "zaSyFakeGeminiKeyValue1234567",
        "123456789:" + "AAHFakeBotTokenValue123456789012345",
        "https://alice:topsecretpass@proxy.example.com:8443/v1",
        "kado" + "_live_fakekey1234567890abcd",
    ]


def test_redact_secrets_and_normalize_host():
    secrets = _build_synthetic_secrets()
    raw = (
        f"key={secrets[0]} rc={secrets[1]} gemini={secrets[2]} "
        f"bot={secrets[3]} proxy={secrets[4]} kado={secrets[5]} "
        "Authorization: Bearer supersecrettoken999"
    )
    redacted = redact_secrets(raw)
    for secret in secrets:
        assert secret not in redacted
    assert "supersecrettoken999" not in redacted
    assert "alice:topsecretpass" not in redacted
    assert "<redacted>" in redacted
    assert "normal message text untouched" in redact_secrets("normal message text untouched")

    assert normalize_host("https://andzpro.andt.id.vn/v1") == "9router"
    assert normalize_host("http://127.0.0.1:20128/v1") == "9router"
    assert normalize_host("http://localhost:20128/v1") == "9router"
    assert normalize_host("http://host.docker.internal:20128/v1") == "9router"
    assert normalize_host("https://api.synap402.com/v1") == "api.synap402.com"
    assert normalize_host("", "OpenTyphoon-Main/1") == "opentyphoon-main"


def test_extract_openai_and_gemini_usage():
    openai_resp = SimpleNamespace(
        model="gemini-3-flash-preview",
        usage=SimpleNamespace(
            prompt_tokens=1200,
            completion_tokens=180,
            total_tokens=1380,
            prompt_tokens_details=SimpleNamespace(cached_tokens=400),
            completion_tokens_details=SimpleNamespace(reasoning_tokens=45),
        ),
    )
    o_usage = extract_openai_usage(openai_resp)
    assert o_usage == {
        "input_tokens": 1200,
        "output_tokens": 180,
        "cache_read_tokens": 400,
        "reasoning_tokens": 45,
        "total_tokens": 1380,
        "response_model": "gemini-3-flash-preview",
    }

    gemini_resp = SimpleNamespace(
        model_version="gemini-2.5-flash",
        usage_metadata=SimpleNamespace(
            prompt_token_count=900,
            candidates_token_count=110,
            cached_content_token_count=100,
            thoughts_token_count=20,
            total_token_count=1030,
        ),
    )
    g_usage = extract_gemini_usage(gemini_resp)
    assert g_usage == {
        "input_tokens": 900,
        "output_tokens": 110,
        "cache_read_tokens": 100,
        "reasoning_tokens": 20,
        "total_tokens": 1030,
        "response_model": "gemini-2.5-flash",
    }


async def test_usage_repo_schema_summary_budget_gate_and_reset(tmp_path: Path):
    db = Database(str(tmp_path / "usage.db"))
    await db.connect()
    try:
        async with db.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='llm_usage'"
        ) as cur:
            row = await cur.fetchone()
            assert row is not None

        settings_repo = SettingsRepository(db)
        usage_repo = UsageRepository(db)
        today = today_utc7_str()
        secret_tok = "sk" + "-secretshouldnotpersist123456"

        await usage_repo.record_call(
            source_name="Channel A",
            post_external_id="101",
            provider_label="9router",
            host="9router",
            model="gemini/gemini-3-flash",
            response_model="gemini-3-flash",
            input_tokens=600,
            output_tokens=200,
            cache_read_tokens=50,
            reasoning_tokens=10,
            total_tokens=800,
            duration_ms=420,
            status="ok",
            status_code=200,
            relevance_score=8,
            day_local=today,
        )
        await usage_repo.record_call(
            source_name="Channel B",
            post_external_id="102",
            provider_label="Synap402",
            host="api.synap402.com",
            model="gpt-5-mini",
            duration_ms=1100,
            status="rate_limit",
            status_code=429,
            error_type="RateLimitError",
            error_preview=f"429 throttled for key {secret_tok}",
            day_local=today,
        )

        summary = await usage_repo.get_daily_summary(today)
        assert summary["requests"] == 2
        assert summary["ok_requests"] == 1
        assert summary["error_requests"] == 1
        assert summary["rate_limit_requests"] == 1
        assert summary["total_tokens"] == 800
        assert summary["cache_read_tokens"] == 50
        assert summary["reasoning_tokens"] == 10
        assert {h["host"] for h in summary["by_host"]} == {"9router", "api.synap402.com"}

        recent = await usage_repo.get_recent_calls(limit=5)
        assert len(recent) == 2
        assert all(secret_tok not in (r["error_preview"] or "") for r in recent)
        assert any("<redacted>" in (r["error_preview"] or "") for r in recent)

        # Warning check (80% of 1000 tokens -> 800 tokens warns)
        settings = Settings(
            ai_budget_mode="block",
            ai_daily_token_limit=1000,
            ai_daily_request_limit=100,
            ai_budget_warn_ratio=0.8,
        )
        action, reason = await usage_repo.check_budget_gate(
            settings, settings_repo, day_local=today
        )
        assert action == "warn"
        assert "80%" in reason

        # Hard cap check via settings_repo override
        await settings_repo.set_setting(SETTING_BUDGET_TOKEN_LIMIT, "800")
        action, reason = await usage_repo.check_budget_gate(
            settings, settings_repo, day_local=today
        )
        assert action == "block"
        assert "/budget resume" in reason

        # Mode warn -> warns instead of blocking
        await settings_repo.set_setting(SETTING_BUDGET_MODE, "warn")
        action, _ = await usage_repo.check_budget_gate(settings, settings_repo, day_local=today)
        assert action == "warn"

        # Mode block + bypass_day today -> allow
        await settings_repo.set_setting(SETTING_BUDGET_MODE, "block")
        await settings_repo.set_setting(SETTING_BUDGET_BYPASS_DAY, today)
        action, _ = await usage_repo.check_budget_gate(settings, settings_repo, day_local=today)
        assert action == "allow"

        # Mode off -> allow
        await settings_repo.set_setting(SETTING_BUDGET_BYPASS_DAY, "")
        await settings_repo.set_setting(SETTING_BUDGET_MODE, "off")
        action, _ = await usage_repo.check_budget_gate(settings, settings_repo, day_local=today)
        assert action == "allow"

        # Reset day clears rows
        deleted = await usage_repo.reset_day(today)
        assert deleted == 2
        after = await usage_repo.get_daily_summary(today)
        assert after["requests"] == 0
    finally:
        await db.close()


class _CountingFakeBackend:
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
            match_reason="ok",
            title_vi="Free VPS",
            summary_vi="• Free tier",
            deal_info=None,
            tags=["#VPS"],
        )


class _DummyPublisher:
    def __init__(self) -> None:
        self.published: list[int] = []
        self.admin_notices: list[tuple[int, str]] = []

    async def publish_post(self, **kwargs) -> int:
        self.published.append(kwargs["post_id"])
        return 1

    async def notify_admin(self, chat_id: int, text: str) -> None:
        self.admin_notices.append((chat_id, text))


async def test_ai_processor_budget_gate_and_worker_budget_blocked(tmp_path: Path):
    db = Database(str(tmp_path / "gate.db"))
    await db.connect()
    try:
        settings = Settings(
            tmp_media_dir=str(tmp_path / "tmp_media"),
            database_path=str(tmp_path / "gate.db"),
            ai_min_interval_sec=0.0,
            ai_budget_mode="block",
            ai_daily_request_limit=1,
            ai_daily_token_limit=100_000,
        )
        settings.ensure_directories()

        settings_repo = SettingsRepository(db)
        usage_repo = UsageRepository(db)
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)
        watch_repo = WatchRepository(db)
        src, _ = await source_repo.add_source("rss", "https://example.com/feed.xml", title="Feed")
        await watch_repo.create_watch(
            name="Free VPS", description="Free VPS deals", slug="free_vps"
        )

        # Burn 1 request to hit ai_daily_request_limit=1
        await usage_repo.record_call(
            provider_label="9router",
            host="9router",
            model="m1",
            total_tokens=100,
            day_local=today_utc7_str(),
        )

        fake_backend = _CountingFakeBackend()
        ai_processor = AIProcessor(
            settings=settings,
            backend=fake_backend,  # type: ignore[arg-type]
            usage_repo=usage_repo,
            settings_repo=settings_repo,
        )
        post = RawPost(
            source_id=src.id,
            source_type="rss",
            source_name="Feed",
            external_id="post-blocked-1",
            title="Oracle Cloud Always Free VPS",
            url="https://example.com/oracle-free",
            content="Oracle Cloud Always Free provides 24GB RAM and 4 ARM cores free.",
        )

        with pytest.raises(BudgetExceededError):
            await ai_processor.analyze(post, [])
        assert fake_backend.calls == 0

        # Worker cleanly catches BudgetExceededError, avoids saving/marking seen
        pub = _DummyPublisher()
        worker = PipelineWorker(
            queue=asyncio.Queue(),
            post_repo=post_repo,
            watch_repo=watch_repo,
            settings_repo=settings_repo,
            ai_processor=ai_processor,
            publisher=pub,
            tmp_media_dir=settings.tmp_media_dir,
        )
        status = await worker.process_single_post(post)
        assert status == "budget_blocked"
        assert not await post_repo.is_seen(src.id, "post-blocked-1")
        assert pub.admin_notices == []

        # Interactive admin test post notifies chat_id
        status_interactive = await worker.process_single_post(
            post.model_copy(update={"notify_chat_id": 999})
        )
        assert status_interactive == "budget_blocked"
        assert len(pub.admin_notices) == 1
        assert "hạn mức" in pub.admin_notices[0][1]

        # Applying bypass_day (/budget resume) lets AIProcessor run again
        await settings_repo.set_setting(SETTING_BUDGET_BYPASS_DAY, today_utc7_str())
        resumed = await ai_processor.analyze(post, [])
        assert resumed.relevance_score == 9
        assert fake_backend.calls == 1
    finally:
        await db.close()


class _FakeCompletions:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def create(self, **kwargs):
        return await self._handler(**kwargs)


class _FakeOpenAIClient:
    def __init__(self, handler) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


async def test_selective_tracer_and_openai_fallback_telemetry(tmp_path: Path):
    exporter = InMemorySpanExporter()
    tracer = RadarTracer(
        enabled=True,
        low_value_sample_rate=0.0,
        preview_max_chars=250,
        span_processor=SimpleSpanProcessor(exporter),
    )
    try:
        low_post = RawPost(
            source_id=1,
            source_type="rss",
            source_name="Noise",
            external_id="low-1",
            title="Routine company note",
            content="Nothing related to deals or AI.",
        )
        low_res = AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="Other",
            matched_watch_slugs=[],
            relevance_score=3,
            importance_score=3,
            match_reason="Irrelevant",
            title_vi="Tin khác",
            summary_vi="• Không liên quan",
            deal_info=None,
            tags=[],
        )
        assert (
            tracer.emit_post_trace(
                low_post,
                [AttemptRecord(provider_label="9router", host="9router", model="m1", total_tokens=50)],
                result=low_res,
            )
            is False
        )
        assert exporter.get_finished_spans() == ()

        # Relevant / watch hit emits span and redacts secrets in post content
        secret = "sk" + "-liveleaktest987654321"
        hit_post = RawPost(
            source_id=1,
            source_type="rss",
            source_name="Hot",
            external_id="hit-1",
            title="Free AI credit",
            content=f"Use API key {secret} at demo.",
        )
        hit_res = AIAnalysisResult(
            is_spam_or_ad=False,
            broad_category="AI",
            matched_watch_slugs=["ai_plans"],
            relevance_score=8,
            importance_score=7,
            match_reason="Watch match",
            title_vi="Tặng credit AI",
            summary_vi="• Credit",
            deal_info=None,
            tags=["#AI"],
        )
        assert (
            tracer.emit_post_trace(
                hit_post,
                [
                    AttemptRecord(
                        provider_label="9router",
                        host="9router",
                        model="m1",
                        input_tokens=100,
                        output_tokens=20,
                        total_tokens=120,
                    )
                ],
                result=hit_res,
            )
            is True
        )
        spans = exporter.get_finished_spans()
        assert len(spans) == 2
        assert all(secret not in str(dict(sp.attributes or {})) for sp in spans)
        root = [sp for sp in spans if sp.name == "radar.analyze_post"][0]
        assert root.attributes["radar.trace_reason"] == "watch_or_relevant"
        assert "<redacted>" in str(root.attributes["input.value"])
        exporter.clear()

        # End-to-end OpenAIBackend fallback: attempt 1 returns bad JSON WITH usage, attempt 2 succeeds
        db = Database(str(tmp_path / "fallback_telemetry.db"))
        await db.connect()
        try:
            usage_repo = UsageRepository(db)
            ep1 = OpenAIEndpointSpec(
                label="9router-Main",
                api_key="dummy-k1",
                base_url="http://127.0.0.1:20128/v1",
                model="gemini/gemini-3-flash",
            )
            ep2 = OpenAIEndpointSpec(
                label="Synap402",
                api_key="dummy-k2",
                base_url="https://api.synap402.com/v1",
                model="gpt-5-mini",
            )

            async def handler(**kwargs):
                if kwargs["model"] == "gemini/gemini-3-flash":
                    return SimpleNamespace(
                        model="gemini-3-flash",
                        usage=SimpleNamespace(prompt_tokens=300, completion_tokens=15, total_tokens=315),
                        choices=[SimpleNamespace(message=SimpleNamespace(content="not valid json"))],
                    )
                return SimpleNamespace(
                    model="gpt-5-mini-served",
                    usage=SimpleNamespace(prompt_tokens=400, completion_tokens=90, total_tokens=490),
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=(
                                    '{"is_spam_or_ad": false, "broad_category": "Other", '
                                    '"matched_watch_slugs": [], "relevance_score": 4, '
                                    '"importance_score": 4, "match_reason": "Low", '
                                    '"title_vi": "Tin thường", "summary_vi": "• Bình thường", '
                                    '"deal_info": null, "tags": []}'
                                )
                            )
                        )
                    ],
                )

            fake_client = _FakeOpenAIClient(handler)
            backend = OpenAIBackend(
                endpoints=[ep1, ep2],
                client=fake_client,  # type: ignore[arg-type]
                usage_repo=usage_repo,
                tracer=tracer,
            )
            res = await backend.analyze(low_post, [])
            assert res.relevance_score == 4

            recent = await usage_repo.get_recent_calls(limit=5)
            assert len(recent) == 2
            assert any(r["host"] == "9router" and r["total_tokens"] == 315 and r["status"] == "error" for r in recent)
            assert any(
                r["host"] == "api.synap402.com"
                and r["total_tokens"] == 490
                and r["is_fallback"] == 1
                for r in recent
            )

            # Even though relevance_score=4, fallback forces 100% tracing!
            fb_spans = exporter.get_finished_spans()
            assert len(fb_spans) == 3  # 1 root + 2 LLM attempt spans
            fb_root = [sp for sp in fb_spans if sp.name == "radar.analyze_post"][0]
            assert fb_root.attributes["radar.trace_reason"] == "error_or_fallback"
            assert fb_root.attributes["radar.attempt_count"] == 2
        finally:
            await db.close()
    finally:
        tracer.shutdown()


async def test_views_budget_and_dashboard_html(tmp_path: Path):
    db = Database(str(tmp_path / "views.db"))
    await db.connect()
    try:
        settings = Settings(database_path=str(tmp_path / "views.db"))
        settings_repo = SettingsRepository(db)
        watch_repo = WatchRepository(db)
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)
        usage_repo = UsageRepository(db)

        await usage_repo.record_call(
            source_name="<Channel & Co>",
            provider_label="9router",
            host="9router",
            model="gemini-3-flash",
            input_tokens=500,
            output_tokens=150,
            total_tokens=650,
            duration_ms=330,
            status="ok",
            relevance_score=8,
            day_local=today_utc7_str(),
        )
        await settings_repo.set_setting(SETTING_BUDGET_REQUEST_LIMIT, "500")

        fake_userbot = SimpleNamespace(is_running=False)
        dash = await render_dashboard_text(
            settings=settings,
            settings_repo=settings_repo,
            watch_repo=watch_repo,
            source_repo=source_repo,
            post_repo=post_repo,
            userbot=fake_userbot,  # type: ignore[arg-type]
            usage_repo=usage_repo,
        )
        assert "AI hôm nay" in dash
        assert "650" in dash
        assert "/500 req" in dash

        status_txt = await render_status_text(
            settings=settings,
            settings_repo=settings_repo,
            watch_repo=watch_repo,
            source_repo=source_repo,
            post_repo=post_repo,
            userbot=fake_userbot,  # type: ignore[arg-type]
            usage_repo=usage_repo,
        )
        assert "AI Providers hôm nay" in status_txt
        assert "9router" in status_txt

        budget_html = await render_budget_status_html(
            settings=settings,
            settings_repo=settings_repo,
            usage_repo=usage_repo,
        )
        assert "AI BUDGET" in budget_html
        assert "gemini-3-flash" in budget_html
        assert "/budget resume" in budget_html

        recent_html = await render_budget_recent_html(usage_repo=usage_repo, limit=10)
        assert "&lt;Channel &amp; Co&gt;" in recent_html
        assert "650" in recent_html
    finally:
        await db.close()


async def test_kado_endpoint_labels_and_safety_identifier():
    settings = Settings(
        _env_file=None,
        llm_base_url="https://api.xkiro.com/v1",
        llm_model="cohere/command-a",
        llm_api_key="xkiro-key",
        llm_fallback_base_url="https://api.kado.so/v1",
        llm_fallback_model="kado,kado-overflow",
        llm_fallback_api_key="kado" + "_live_fakekey1234567890abcd",
        openai_api_key="",
    )
    endpoints = build_openai_endpoints(settings)
    assert [(ep.label, ep.model) for ep in endpoints] == [
        ("xKiro/primary", "cohere/command-a"),
        ("Kado/fallback", "kado"),
        ("Kado/fallback", "kado-overflow"),
    ]
    assert endpoints[0].safety_identifier == ""
    assert len(endpoints[1].safety_identifier) == 64
    assert endpoints[1].safety_identifier == endpoints[2].safety_identifier

    captured_calls: list[dict] = []

    async def handler(**kwargs):
        captured_calls.append(kwargs)
        if kwargs["model"] == "cohere/command-a":
            raise RuntimeError("503 upstream overloaded")
        return SimpleNamespace(
            model="kado",
            usage=SimpleNamespace(prompt_tokens=210, completion_tokens=40, total_tokens=250),
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "AI", '
                            '"matched_watch_slugs": ["ai_plans"], "relevance_score": 8, '
                            '"importance_score": 7, "match_reason": "Free quota", '
                            '"title_vi": "API AI miễn phí", "summary_vi": "• Free 2M token", '
                            '"deal_info": null, "tags": ["#AI"]}'
                        )
                    )
                )
            ],
        )

    backend = OpenAIBackend(
        endpoints=endpoints,
        client=_FakeOpenAIClient(handler),  # type: ignore[arg-type]
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Feed",
        external_id="kado-test-1",
        title="Free AI API",
        content="2M tokens per day",
    )
    res = await backend.analyze(post, [])
    assert res.relevance_score == 8
    assert len(captured_calls) == 2
    assert "extra_body" not in captured_calls[0]
    assert captured_calls[1]["model"] == "kado"
    assert captured_calls[1]["extra_body"] == {
        "safety_identifier": endpoints[1].safety_identifier
    }

    custom_settings = Settings(
        _env_file=None,
        llm_base_url="https://api.kado.so/v1",
        llm_model="kado",
        llm_api_key="kado" + "_live_fakekey1234567890abcd",
        llm_safety_identifier="custom-stable-hash-001",
    )
    custom_eps = build_openai_endpoints(custom_settings)
    assert custom_eps[0].label == "Kado/primary"
    assert custom_eps[0].safety_identifier == "custom-stable-hash-001"


async def test_unified_9router_kado_safety_id_and_scoped_auth_fallback():
    import httpx
    from openai import AuthenticationError

    settings = Settings(
        _env_file=None,
        openai_base_url="http://127.0.0.1:20128/v1",
        openai_api_key="nr-test-key",
        openai_model="xkiro/cohere/command-a",
        openai_fallback_models="xkiro/qwen/qwen3.7-plus:free,kado/kado,kado/kado-overflow,opentyphoon/typhoon-v2.5-30b-a3b-instruct",
    )
    endpoints = build_openai_endpoints(settings)
    assert [ep.model for ep in endpoints] == [
        "xkiro/cohere/command-a",
        "xkiro/qwen/qwen3.7-plus:free",
        "kado/kado",
        "kado/kado-overflow",
        "opentyphoon/typhoon-v2.5-30b-a3b-instruct",
    ]
    assert endpoints[0].safety_identifier == ""
    assert endpoints[1].safety_identifier == ""
    assert len(endpoints[2].safety_identifier) == 64
    assert len(endpoints[3].safety_identifier) == 64
    assert endpoints[4].safety_identifier == ""

    # xkiro/* shares one prefix scope; kado/* has its own scope on the same 9router URL/key
    assert endpoints[0].auth_scope == endpoints[1].auth_scope
    assert endpoints[0].auth_scope != endpoints[2].auth_scope

    seen_calls: list[dict] = []

    async def handler(**kwargs):
        seen_calls.append(kwargs)
        if kwargs["model"].startswith("xkiro/"):
            req = httpx.Request("POST", "http://127.0.0.1:20128/v1/chat/completions")
            resp = httpx.Response(401, request=req)
            raise AuthenticationError("Bad upstream xKiro key", response=resp, body=None)
        return SimpleNamespace(
            model="kado",
            usage=SimpleNamespace(prompt_tokens=180, completion_tokens=30, total_tokens=210),
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "AI", '
                            '"matched_watch_slugs": ["ai_plans"], "relevance_score": 8, '
                            '"importance_score": 7, "match_reason": "9router kado fallback", '
                            '"title_vi": "Tin qua 9router Kado", "summary_vi": "• OK", '
                            '"deal_info": null, "tags": []}'
                        )
                    )
                )
            ],
        )

    backend = OpenAIBackend(
        endpoints=endpoints,
        client=_FakeOpenAIClient(handler),  # type: ignore[arg-type]
        quota_cooldown_sec=600.0,
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Feed",
        external_id="nr-kado-1",
        title="Unified 9router test",
        content="Testing scoped 401 skip and Kado extra_body through 9router.",
    )
    res = await backend.analyze(post, [])
    assert res.title_vi == "Tin qua 9router Kado"
    # Skipped xkiro/qwen/qwen3.7-plus:free after xkiro/cohere/command-a returned 401
    assert [c["model"] for c in seen_calls] == ["xkiro/cohere/command-a", "kado/kado"]
    assert "extra_body" not in seen_calls[0]
    assert seen_calls[1]["extra_body"] == {
        "safety_identifier": endpoints[2].safety_identifier
    }


def test_radar_tracer_otlp_auth_header_and_jwt_redaction(monkeypatch):
    calls: list[dict] = []

    class _FakeExporter:
        def __init__(self, *, endpoint, headers=None, timeout=5):
            calls.append({"endpoint": endpoint, "headers": headers, "timeout": timeout})

        def export(self, spans):
            return None

        def force_flush(self, timeout_millis=30000):
            return True

        def shutdown(self):
            return None

    monkeypatch.setattr("app.observability.OTLPSpanExporter", _FakeExporter)

    tr_auth = RadarTracer(
        enabled=True,
        endpoint="http://127.0.0.1:6006/v1/traces",
        api_key="  phx-test-token  ",
    )
    tr_auth.shutdown()

    tr_anon = RadarTracer(
        enabled=True,
        endpoint="http://127.0.0.1:6006/v1/traces",
        api_key="",
    )
    tr_anon.shutdown()

    tr_cfg = RadarTracer.from_settings(
        Settings(_env_file=None, otel_phoenix_api_key="tok123")
    )
    tr_cfg.shutdown()

    assert calls == [
        {
            "endpoint": "http://127.0.0.1:6006/v1/traces",
            "headers": {"Authorization": "Bearer phx-test-token"},
            "timeout": 5,
        },
        {
            "endpoint": "http://127.0.0.1:6006/v1/traces",
            "headers": None,
            "timeout": 5,
        },
        {
            "endpoint": "http://127.0.0.1:6006/v1/traces",
            "headers": {"Authorization": "Bearer tok123"},
            "timeout": 5,
        },
    ]

    synthetic_jwt = (
        "ey" + "JhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
        "eyJzdWIiOiIxMjM0NTY3ODkwIiwicm9sZSI6IlNZU1RFTSJ9."
        "dGVzdHNpZ25hdHVyZTEyMzQ1Njc4OTAxMg"
    )
    redacted = redact_secrets(f"Authorization: Bearer {synthetic_jwt} token={synthetic_jwt}")
    assert synthetic_jwt not in redacted
    assert "<redacted>" in redacted
