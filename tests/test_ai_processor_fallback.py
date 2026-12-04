from types import SimpleNamespace

import httpx
from openai import AuthenticationError
import pytest

from app.config import Settings
from app.models.schemas import RawPost, WatchItemRecord
from app.pipeline.ai_processor import AIProcessor, OpenAIBackend, clean_model_id, extract_json_payload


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
