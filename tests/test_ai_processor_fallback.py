from types import SimpleNamespace

import httpx
from openai import AuthenticationError
import pytest

from app.config import Settings
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord
from app.pipeline.ai_processor import (
    AIProcessor,
    OpenAIBackend,
    OpenAIEndpointSpec,
    build_openai_endpoints,
    build_system_prompt,
    clean_model_id,
    extract_json_payload,
)


def test_clean_model_id_and_extract_json():
    assert clean_model_id("gemini/gemini-4-hydrogen(medium)") == "gemini/gemini-4-hydrogen"
    assert clean_model_id("gemini/gemini-3.8-flash(XHIGH)") == "gemini/gemini-3.8-flash"
    assert clean_model_id("gemini/gemini-3.6-flash") == "gemini/gemini-3.6-flash"

    raw = (
        "<think>analyzing post</think>\n"
        "```json\n"
        '{"is_spam_or_ad": false, "broad_category": "Deal", "matched_watch_slugs": ["free_vps"], '
        '"relevance_score": 9, "importance_score": 8, "match_reason": "ok", '
        '"title_vi": "VPS Free", "summary_vi": "• Free", "deal_info": null, "tags": []}\n'
        "```"
    )
    extracted = extract_json_payload(raw)
    assert extracted.startswith("{") and extracted.endswith("}")
    assert "<think>" not in extracted

    s = Settings(openai_fallback_models="m1, m2 , m3")
    assert s.openai_fallback_models == ["m1", "m2", "m3"]


class _FakeCompletions:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def create(self, **kwargs):
        return await self._handler(**kwargs)


class _FakeClient:
    def __init__(self, handler) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


async def test_openai_backend_fallback_chain_order():
    called_models: list[str] = []

    async def handler(**kwargs):
        model = kwargs["model"]
        called_models.append(model)
        if model == "gemini/gemini-4-hydrogen":
            raise TimeoutError("Model 1 timed out")
        if model == "gemini/gemini-3.8-flash":
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="not valid json"))]
            )
        if model == "gemini/gemini-3.7-flash":
            raise RuntimeError("503 overloaded")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '```json\n{"is_spam_or_ad": false, "broad_category": "AI", '
                            '"matched_watch_slugs": ["ai_plans"], "relevance_score": 9, '
                            '"importance_score": 8, "match_reason": "Free credit", '
                            '"title_vi": "Nhận API credit miễn phí", "summary_vi": "• Tặng $20", '
                            '"deal_info": null, "tags": ["#AI"]}\n```'
                        )
                    )
                )
            ]
        )

    backend = OpenAIBackend(
        api_key="dummy",
        model="gemini/gemini-4-hydrogen(medium)",
        fallback_models=[
            "gemini/gemini-3.8-flash(medium)",
            "gemini/gemini-3.7-flash(medium)",
            "gemini/gemini-3.6-flash(medium)",
        ],
        client=_FakeClient(handler),  # type: ignore[arg-type]
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="1",
        title="Free AI credit",
        content="Get $20 API credit free.",
    )
    res = await backend.analyze(
        post,
        [WatchItemRecord(id=1, slug="ai_plans", name="AI Plans", description="AI deals", exclude_rules="")],
    )
    assert called_models == [
        "gemini/gemini-4-hydrogen",
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.7-flash",
        "gemini/gemini-3.6-flash",
    ]
    assert res.title_vi == "Nhận API credit miễn phí"


async def test_openai_backend_stops_immediately_on_auth_error():
    called: list[str] = []

    async def auth_fail(**kwargs):
        called.append(kwargs["model"])
        req = httpx.Request("POST", "https://example.com/v1/chat/completions")
        resp = httpx.Response(401, request=req)
        raise AuthenticationError("Invalid key", response=resp, body=None)

    backend = OpenAIBackend(
        api_key="bad",
        model="gemini/gemini-4-hydrogen",
        fallback_models=["gemini/gemini-3.8-flash"],
        client=_FakeClient(auth_fail),  # type: ignore[arg-type]
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="1",
        title="Test",
        content="Test content long enough",
    )
    with pytest.raises(AuthenticationError):
        await backend.analyze(post, [])
    assert called == ["gemini/gemini-4-hydrogen"]


async def test_openai_backend_429_cooldown_skips_exhausted_models():
    called: list[str] = []

    async def handler(**kwargs):
        model = kwargs["model"]
        called.append(model)
        if model != "gemini/gemini-3.6-flash":
            raise RuntimeError(
                f'Error code: 503 - [{model}] [429]: {{"error": {{"code": 429, "message": "You exceeded your current quota, please check your plan and billing details."}}}}'
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "Tech", '
                            '"matched_watch_slugs": [], "relevance_score": 3, '
                            '"importance_score": 6, "match_reason": "ok", '
                            '"title_vi": "Tin công nghệ", "summary_vi": "• Tóm tắt", '
                            '"deal_info": null, "tags": ["#Tech"]}'
                        )
                    )
                )
            ]
        )

    backend = OpenAIBackend(
        api_key="dummy",
        model="gemini/gemini-4-hydrogen",
        fallback_models=[
            "gemini/gemini-3.8-flash",
            "gemini/gemini-3.7-flash",
            "gemini/gemini-3.6-flash",
        ],
        client=_FakeClient(handler),  # type: ignore[arg-type]
        quota_cooldown_sec=600.0,
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="1",
        title="Post 1",
        content="Some article body long enough",
    )

    res1 = await backend.analyze(post, [])
    assert res1.title_vi == "Tin công nghệ"
    assert called == [
        "gemini/gemini-4-hydrogen",
        "gemini/gemini-3.8-flash",
        "gemini/gemini-3.7-flash",
        "gemini/gemini-3.6-flash",
    ]

    # Second post skips all 3 cooled-down models and calls ONLY 3.6-flash
    called.clear()
    res2 = await backend.analyze(post.model_copy(update={"external_id": "2"}), [])
    assert res2.title_vi == "Tin công nghệ"
    assert called == ["gemini/gemini-3.6-flash"]


async def test_ai_processor_rate_pacing_and_single_retry():
    import time

    from app.models.schemas import AIAnalysisResult

    timestamps: list[float] = []

    class _FastOkBackend:
        async def analyze(self, post, watch_items):
            timestamps.append(time.monotonic())
            return AIAnalysisResult(
                is_spam_or_ad=False,
                broad_category="Tech",
                matched_watch_slugs=[],
                relevance_score=5,
                importance_score=6,
                match_reason="ok",
                title_vi="OK",
                summary_vi="• OK",
            )

    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="p1",
        title="Test",
        content="Body content",
    )

    paced_processor = AIProcessor(
        Settings(ai_min_interval_sec=0.06),
        backend=_FastOkBackend(),
    )
    await paced_processor.analyze(post, [])
    await paced_processor.analyze(post.model_copy(update={"external_id": "p2"}), [])
    assert len(timestamps) == 2
    assert (timestamps[1] - timestamps[0]) >= 0.05

    flaky_calls = 0

    class _FlakyThenOkBackend:
        async def analyze(self, post, watch_items):
            nonlocal flaky_calls
            flaky_calls += 1
            if flaky_calls == 1:
                raise RuntimeError("Transient error")
            return AIAnalysisResult(
                is_spam_or_ad=False,
                broad_category="Tech",
                matched_watch_slugs=[],
                relevance_score=5,
                importance_score=6,
                match_reason="ok",
                title_vi="Recovered",
                summary_vi="• OK",
            )

    flaky_processor = AIProcessor(
        Settings(ai_min_interval_sec=0.0),
        backend=_FlakyThenOkBackend(),
    )
    res = await flaky_processor.analyze(post, [])
    assert res.title_vi == "Recovered"
    assert flaky_calls == 2

    class _AlwaysFailBackend:
        def __init__(self) -> None:
            self.calls = 0

        async def analyze(self, post, watch_items):
            self.calls += 1
            raise RuntimeError("Still failing")

    fail_backend = _AlwaysFailBackend()
    fail_processor = AIProcessor(
        Settings(ai_min_interval_sec=0.0),
        backend=fail_backend,
    )
    with pytest.raises(RuntimeError):
        await fail_processor.analyze(post, [])
    assert fail_backend.calls == 2


def test_extract_json_ignores_proxy_footer_and_schema_coerces_nulls():
    from app.models.schemas import AIAnalysisResult

    raw_with_footer = (
        "```json\n"
        "{\n"
        '  "is_spam_or_ad": false,\n'
        '  "broad_category": "deal",\n'
        '  "matched_watch_slugs": null,\n'
        '  "relevance_score": 9,\n'
        '  "importance_score": 15,\n'
        '  "match_reason": null,\n'
        '  "title_vi": "OpenAI tặng $20 API credit",\n'
        '  "summary_vi": ["Tặng $20 cho tài khoản mới", "• Hạn dùng trong tuần này"],\n'
        '  "deal_info": {\n'
        '    "offer": "$20 free credit",\n'
        '    "promo_code": null,\n'
        '    "expires_at": null,\n'
        '    "action_url": "https://openai.com/credits"\n'
        "  },\n"
        '  "tags": ["#AI", "#Credit"]\n'
        "}\n"
        "```\n\n"
        "Skipped: schema validation, dynamic {meta}"
    )

    payload = extract_json_payload(raw_with_footer)
    assert payload.startswith("{") and payload.endswith("}")
    assert "Skipped:" not in payload

    parsed = AIAnalysisResult.model_validate_json(payload)
    assert parsed.broad_category == "Deal"
    assert parsed.matched_watch_slugs == []
    assert parsed.importance_score == 10
    assert parsed.match_reason == ""
    assert parsed.summary_vi == "• Tặng $20 cho tài khoản mới\n• Hạn dùng trong tuần này"
    assert parsed.deal_info is not None
    assert parsed.deal_info.promo_code == ""
    assert parsed.deal_info.expires_at == ""


def test_build_openai_endpoints_skips_unkeyed_tiers_and_deduplicates():
    s = Settings(
        _env_file=None,
        ai_provider="openai",
        llm_base_url="https://api.xkiro.com/v1/",
        llm_model="cohere/tiny-aya-global",
        llm_api_key="",
        llm_fallback_base_url="https://synap402.com/v1",
        llm_fallback_model="qwen3-coder-30b",
        llm_fallback_api_key="synap-key",
        openai_base_url="https://andzpro.andt.id.vn/v1/",
        openai_api_key="router-key",
        openai_model="",
        openai_fallback_models="oc/deepseek-v4.1-flash-free, kr/claude-sonnet-4.5, oc/deepseek-v4.1-flash-free",
    )
    endpoints = build_openai_endpoints(s)
    assert [(e.normalized_base_url, e.model, e.label) for e in endpoints] == [
        ("https://synap402.com/v1", "qwen3-coder-30b", "Synap402/fallback"),
        ("https://andzpro.andt.id.vn/v1", "oc/deepseek-v4.1-flash-free", "OpenAI/9router"),
        ("https://andzpro.andt.id.vn/v1", "kr/claude-sonnet-4.5", "OpenAI/9router"),
    ]
    assert s.describe_openai_chain() == ("qwen3-coder-30b", 2)

    s_all = Settings(
        _env_file=None,
        ai_provider="openai",
        llm_base_url="https://api.xkiro.com/v1",
        llm_model="cohere/tiny-aya-global",
        llm_api_key="xkiro-key",
        llm_fallback_base_url="https://synap402.com/v1",
        llm_fallback_model="qwen3-coder-30b",
        llm_fallback_api_key="synap-key",
        llm_fallback2_base_url="https://api.opentyphoon.ai/v1",
        llm_fallback2_model="typhoon-v2.5-30b-a3b-instruct",
        llm_fallback2_api_key="typhoon-key",
        openai_base_url="https://andzpro.andt.id.vn/v1",
        openai_api_key="router-key",
        openai_model="",
        openai_fallback_models="oc/deepseek-v4.1-flash-free,kr/claude-sonnet-4.5,oc/mimo-v2.6-flash-free,gemini/gemini-4-hydrogen,gemini/gemini-3.8-flash,gemini/gemini-3.6-flash",
    )
    all_endpoints = build_openai_endpoints(s_all)
    assert len(all_endpoints) == 9
    assert all_endpoints[0].model == "cohere/tiny-aya-global"
    assert all_endpoints[1].model == "qwen3-coder-30b"
    assert (
        all_endpoints[2].normalized_base_url,
        all_endpoints[2].model,
        all_endpoints[2].label,
    ) == (
        "https://api.opentyphoon.ai/v1",
        "typhoon-v2.5-30b-a3b-instruct",
        "OpenTyphoon/fallback2",
    )
    assert all_endpoints[3].model == "oc/deepseek-v4.1-flash-free"
    assert all_endpoints[-1].model == "gemini/gemini-3.6-flash"
    assert s_all.describe_openai_chain() == ("cohere/tiny-aya-global", 8)


async def test_openai_backend_multi_endpoint_failover_auth_and_cooldown():
    calls: list[tuple[str | None, str, str]] = []

    def make_client(api_key: str, base_url: str | None):
        async def handler(**kwargs):
            model = kwargs["model"]
            calls.append((base_url, api_key, model))
            if base_url == "https://api.xkiro.com/v1":
                req = httpx.Request("POST", f"{base_url}/chat/completions")
                resp = httpx.Response(401, request=req)
                raise AuthenticationError("Bad xKiro key", response=resp, body=None)
            if base_url == "https://synap402.com/v1":
                raise RuntimeError(
                    'Error code: 429 - {"error": {"code": 429, "message": "You exceeded your current quota"}}'
                )
            if model == "oc/deepseek-v4.1-flash-free":
                raise TimeoutError("9router primary timed out")
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=(
                                '{"is_spam_or_ad": false, "broad_category": "Tech", '
                                '"matched_watch_slugs": [], "relevance_score": 5, '
                                '"importance_score": 7, "match_reason": "ok", '
                                '"title_vi": "Tin từ 9router", "summary_vi": "• OK", '
                                '"deal_info": null, "tags": ["#Tech"]}'
                            )
                        )
                    )
                ]
            )

        return _FakeClient(handler)

    endpoints = [
        OpenAIEndpointSpec(
            base_url="https://api.xkiro.com/v1",
            api_key="key-xkiro",
            model="cohere/tiny-aya-global",
            label="xKiro/primary",
        ),
        OpenAIEndpointSpec(
            base_url="https://api.xkiro.com/v1",
            api_key="key-xkiro",
            model="cohere/secondary-on-same-key",
            label="xKiro/primary",
        ),
        OpenAIEndpointSpec(
            base_url="https://synap402.com/v1",
            api_key="key-synap",
            model="qwen3-coder-30b",
            label="Synap402/fallback",
        ),
        OpenAIEndpointSpec(
            base_url="https://andzpro.andt.id.vn/v1",
            api_key="key-router",
            model="oc/deepseek-v4.1-flash-free",
            label="OpenAI/9router",
        ),
        OpenAIEndpointSpec(
            base_url="https://andzpro.andt.id.vn/v1",
            api_key="key-router",
            model="kr/claude-sonnet-4.5",
            label="OpenAI/9router",
        ),
    ]

    backend = OpenAIBackend(
        endpoints=endpoints,
        client_factory=make_client,  # type: ignore[arg-type]
        quota_cooldown_sec=600.0,
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="m1",
        title="Multi-endpoint",
        content="Body content for failover test",
    )

    res1 = await backend.analyze(post, [])
    assert res1.title_vi == "Tin từ 9router"
    # Second model on xKiro sharing same auth scope was skipped immediately on 401
    assert calls == [
        ("https://api.xkiro.com/v1", "key-xkiro", "cohere/tiny-aya-global"),
        ("https://synap402.com/v1", "key-synap", "qwen3-coder-30b"),
        ("https://andzpro.andt.id.vn/v1", "key-router", "oc/deepseek-v4.1-flash-free"),
        ("https://andzpro.andt.id.vn/v1", "key-router", "kr/claude-sonnet-4.5"),
    ]

    # Subsequent call skips xKiro (auth cooldown) and Synap402 (429 cooldown), starts at 9router
    calls.clear()
    res2 = await backend.analyze(post.model_copy(update={"external_id": "m2"}), [])
    assert res2.title_vi == "Tin từ 9router"
    assert calls == [
        ("https://andzpro.andt.id.vn/v1", "key-router", "oc/deepseek-v4.1-flash-free"),
        ("https://andzpro.andt.id.vn/v1", "key-router", "kr/claude-sonnet-4.5"),
    ]


def test_extract_json_payload_handles_trailing_json_and_control_chars():
    raw_trailing_and_newline = (
        '{"is_spam_or_ad": false, "broad_category": "AI", '
        '"matched_watch_slugs": ["ai_plans"], "relevance_score": 9, '
        '"importance_score": 8, "match_reason": "Tặng credit miễn phí", '
        '"title_vi": "Asari AI tặng $100 API credit", '
        '"summary_vi": "• Ý 1\n• Ý 2", '
        '"deal_info": null, "tags": ["#AI"]}'
        '{"extra": "trailing object"} note after json'
    )
    payload = extract_json_payload(raw_trailing_and_newline)
    parsed = AIAnalysisResult.model_validate_json(payload)
    assert parsed.title_vi == "Asari AI tặng $100 API credit"
    assert parsed.summary_vi == "• Ý 1\n• Ý 2"
    assert parsed.matched_watch_slugs == ["ai_plans"]


async def test_openai_backend_402_daily_limit_triggers_cooldown():
    called: list[str] = []

    async def handler(**kwargs):
        model = kwargs["model"]
        called.append(model)
        if model == "qwen3-coder-30b":
            raise RuntimeError(
                "Error code: 402 - Free tier daily limit reached for this account on qwen3-coder-30b: 50 requests per day."
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "AI", '
                            '"matched_watch_slugs": [], "relevance_score": 2, '
                            '"importance_score": 5, "match_reason": "ok", '
                            '"title_vi": "Tin AI", "summary_vi": "• Nội dung", '
                            '"deal_info": null, "tags": ["#AI"]}'
                        )
                    )
                )
            ]
        )

    backend = OpenAIBackend(
        api_key="dummy",
        model="qwen3-coder-30b",
        fallback_models=["cohere/command-a"],
        client=_FakeClient(handler),  # type: ignore[arg-type]
        quota_cooldown_sec=600.0,
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="402-1",
        title="Post",
        content="Body content",
    )

    res1 = await backend.analyze(post, [])
    assert res1.title_vi == "Tin AI"
    assert called == ["qwen3-coder-30b", "cohere/command-a"]

    called.clear()
    res2 = await backend.analyze(post.model_copy(update={"external_id": "402-2"}), [])
    assert res2.title_vi == "Tin AI"
    assert called == ["cohere/command-a"]


async def test_openai_backend_transient_cooldown_after_two_consecutive_timeouts():
    called: list[str] = []

    async def handler(**kwargs):
        model = kwargs["model"]
        called.append(model)
        if model == "primary-flaky":
            raise TimeoutError("Request timed out.")
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "Tech", '
                            '"matched_watch_slugs": [], "relevance_score": 2, '
                            '"importance_score": 4, "match_reason": "ok", '
                            '"title_vi": "Dự phòng", "summary_vi": "• OK", '
                            '"deal_info": null, "tags": ["#Tech"]}'
                        )
                    )
                )
            ]
        )

    backend = OpenAIBackend(
        api_key="dummy",
        model="primary-flaky",
        fallback_models=["backup-stable"],
        client=_FakeClient(handler),  # type: ignore[arg-type]
        quota_cooldown_sec=600.0,
    )
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="to-1",
        title="Post",
        content="Body content",
    )

    # First timeout does NOT put primary into cooldown yet
    await backend.analyze(post, [])
    assert called == ["primary-flaky", "backup-stable"]

    # Second consecutive timeout triggers transient cooldown
    called.clear()
    await backend.analyze(post.model_copy(update={"external_id": "to-2"}), [])
    assert called == ["primary-flaky", "backup-stable"]

    # Third call skips primary-flaky directly
    called.clear()
    await backend.analyze(post.model_copy(update={"external_id": "to-3"}), [])
    assert called == ["backup-stable"]


async def test_csv_tier_models_and_max_tokens_passed():
    s = Settings(
        _env_file=None,
        ai_provider="openai",
        llm_base_url="https://api.xkiro.com/v1",
        llm_model="cohere/command-a, qwen/qwen3.7-plus:free",
        llm_api_key="xkiro-key",
        llm_fallback_base_url="https://synap402.com/v1",
        llm_fallback_model="",
        llm_fallback_api_key="synap-key",
        openai_base_url="https://andzpro.andt.id.vn/v1",
        openai_api_key="router-key",
        openai_model="",
        openai_fallback_models="gemini/gemini-3.6-flash",
    )
    endpoints = build_openai_endpoints(s)
    assert [(e.model, e.label) for e in endpoints] == [
        ("cohere/command-a", "xKiro/primary"),
        ("qwen/qwen3.7-plus:free", "xKiro/primary"),
        ("gemini/gemini-3.6-flash", "OpenAI/9router"),
    ]
    assert s.describe_openai_chain() == ("cohere/command-a", 2)

    captured_kwargs: dict = {}

    async def handler(**kwargs):
        captured_kwargs.update(kwargs)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=(
                            '{"is_spam_or_ad": false, "broad_category": "Tech", '
                            '"matched_watch_slugs": [], "relevance_score": 1, '
                            '"importance_score": 2, "match_reason": "ok", '
                            '"title_vi": "Tiêu đề", "summary_vi": "• OK", '
                            '"deal_info": null, "tags": []}'
                        )
                    )
                )
            ]
        )

    backend = OpenAIBackend(endpoints=endpoints, client=_FakeClient(handler))  # type: ignore[arg-type]
    post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="csv-1",
        title="Test",
        content="Body content",
    )
    await backend.analyze(post, [])
    assert captured_kwargs["model"] == "cohere/command-a"
    assert captured_kwargs["max_tokens"] == 1536


def test_build_system_prompt_accented_vietnamese_and_deal_not_spam():
    prompt = build_system_prompt(
        [
            WatchItemRecord(
                id=1,
                slug="ai_plans",
                name="Gói đăng ký & Credit AI",
                description="Ưu đãi gói AI và tặng API credit",
                exclude_rules="Bỏ qua tin ra mắt model",
            )
        ]
    )
    assert "Bạn là trợ lý săn tin công nghệ" in prompt
    assert "KHÔNG phải spam/quảng cáo rác" in prompt
    assert "is_spam_or_ad = false" in prompt


def test_extract_json_payload_repairs_unquoted_hashtags_without_breaking_valid_json():
    from app.models.schemas import AIAnalysisResult

    raw_missing_open = (
        '{"is_spam_or_ad": false, "broad_category": "AI", '
        '"matched_watch_slugs": [], "relevance_score": 3, "importance_score": 5, '
        '"match_reason": "Không khớp", "title_vi": "Tin cộng đồng", '
        '"summary_vi": "• Ý 1", "deal_info": null, '
        '"tags": ["#AI", #OpenAI", "#Rant"]}'
    )
    parsed1 = AIAnalysisResult.model_validate_json(extract_json_payload(raw_missing_open))
    assert parsed1.tags == ["#AI", "#OpenAI", "#Rant"]

    raw_missing_both = (
        '{"is_spam_or_ad": false, "broad_category": "Tech", '
        '"matched_watch_slugs": [], "relevance_score": 4, "importance_score": 6, '
        '"match_reason": "Không khớp", "title_vi": "Video showcase", '
        '"summary_vi": "• Ý 1", "deal_info": null, '
        '"tags": ["#VideoGen", #Showcase, #Demo]}'
    )
    parsed2 = AIAnalysisResult.model_validate_json(extract_json_payload(raw_missing_both))
    assert parsed2.tags == ["#VideoGen", "#Showcase", "#Demo"]

    raw_valid_with_hash_in_prose = (
        '{"is_spam_or_ad": false, "broad_category": "AI", '
        '"matched_watch_slugs": [], "relevance_score": 4, "importance_score": 5, '
        '"match_reason": "Ghi chú #OpenAI, vẫn hợp lệ", '
        '"title_vi": "Bài viết có #Tag", "summary_vi": "• Ý 1", '
        '"deal_info": null, "tags": ["#OpenAI", "#AI"]}'
    )
    parsed3 = AIAnalysisResult.model_validate_json(extract_json_payload(raw_valid_with_hash_in_prose))
    assert parsed3.match_reason == "Ghi chú #OpenAI, vẫn hợp lệ"
    assert parsed3.tags == ["#OpenAI", "#AI"]
