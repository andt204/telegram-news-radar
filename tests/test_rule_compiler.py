from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from app.bot.views import render_watch_detail_text
from app.config import Settings
from app.models.database import Database
from app.models.schemas import RawPost, WatchItemRecord, WatchRuleProfile
from app.pipeline.ai_processor import AIProcessor, OpenAIBackend
from app.pipeline.rule_compiler import (
    compile_and_save_watch_profile,
    compile_watch_rule_profile,
    format_rule_profile_summary_html,
    sanitize_rule_profile,
)
from app.pipeline.rule_filter import evaluate_rule_filter
from app.repositories.settings_repo import SettingsRepository
from app.repositories.usage_repo import UsageRepository
from app.repositories.watch_repo import WatchRepository


class _FakeCompletions:
    def __init__(self, handler) -> None:
        self._handler = handler

    async def create(self, **kwargs):
        return await self._handler(**kwargs)


class _FakeClient:
    def __init__(self, handler) -> None:
        self.chat = SimpleNamespace(completions=_FakeCompletions(handler))


async def test_legacy_watch_items_migration_and_rule_profile_roundtrip(tmp_path: Path):
    legacy_db = tmp_path / "legacy_watches.db"
    async with aiosqlite.connect(str(legacy_db)) as conn:
        await conn.executescript(
            """
            CREATE TABLE watch_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                slug TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                description TEXT NOT NULL,
                exclude_rules TEXT NOT NULL DEFAULT '',
                negative_examples TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'active',
                target_thread_id INTEGER,
                created_at TEXT NOT NULL
            );
            INSERT INTO watch_items (slug, name, description, exclude_rules, negative_examples, status, target_thread_id, created_at)
            VALUES ('ban_phim_co', 'Bàn phím cơ', 'Bàn phím cơ custom hot-swap giảm giá', 'bỏ màng nhựa', '[]', 'active', 99, '2026-12-01T00:00:00+07:00');
            """
        )
        await conn.commit()

    db = Database(str(legacy_db))
    await db.connect()
    try:
        cur = await db.conn.execute("PRAGMA table_info(watch_items)")
        cols = {row["name"] for row in await cur.fetchall()}
        assert "rule_profile" in cols

        settings = Settings(_env_file=None, database_path=str(legacy_db))
        await db.seed_initial_data(str(tmp_path / "missing_seed.yaml"), settings=settings)

        settings_repo = SettingsRepository(db)
        assert await settings_repo.get_batch_triage_mode() == "shadow"
        await settings_repo.set_batch_triage_mode("enforce")
        assert await settings_repo.get_batch_triage_mode() == "enforce"

        watch_repo = WatchRepository(db)
        loaded = await watch_repo.get_by_slug("ban_phim_co")
        assert loaded is not None
        assert loaded.rule_profile is None

        profile = WatchRuleProfile(
            strong_phrases=["ban phim co", "mechanical keyboard", "机械键盘"],
            entities=["keychron", "akko"],
            signals=["hot-swap", "giam", "sale"],
            exclude_terms=["mang nhua"],
            generated_by="test-model",
        )
        saved = await watch_repo.update_rule_profile(loaded.id, profile)
        assert saved is not None
        assert saved.rule_profile is not None
        assert saved.rule_profile.strong_phrases == ["ban phim co", "mechanical keyboard", "机械键盘"]
        assert saved.rule_profile.exclude_terms == ["mang nhua"]
        assert saved.rule_profile.generated_by == "test-model"

        detail_html = render_watch_detail_text(saved)
        assert "Rule AI" in detail_html
        assert "test-model" in detail_html
    finally:
        await db.close()


async def test_compile_watch_rule_profile_sanitizes_and_logs_usage(tmp_path: Path):
    db = Database(str(tmp_path / "compile.db"))
    await db.connect()
    try:
        usage_repo = UsageRepository(db)
        watch_repo = WatchRepository(db)
        watch = await watch_repo.create_watch(
            name="Bàn phím cơ",
            description="Săn deal bàn phím cơ Keychron/Akko hot-swap giảm giá",
            exclude_rules="Bỏ qua bàn phím giả cơ màng nhựa",
        )

        noisy_json = """
        <think>preparing terms</think>
        ```json
        {
          "strong_phrases": [
            "", "a", "x", "free", "sale", "giam gia", "AI", "for",
            "Bàn phím cơ", "ban phim co", "mechanical keyboard", "机械键盘",
            "this phrase is definitely much longer than sixty characters total and must be stripped"
          ],
          "entities": [
            "Keychron", "keychron", "Akko", "NuPhy", "a", "free", "sale",
            "e1","e2","e3","e4","e5","e6","e7","e8","e9","e10",
            "e11","e12","e13","e14","e15","e16","e17","e18","e19","e20",
            "e21","e22","e23","e24","e25","e26"
          ],
          "signals": ["hot-swap", "gasket", "sale", "优惠", "z", "cho"],
          "exclude_terms": ["keychron", "màng nhựa", "gia co", ""]
        }
        ```
        """

        async def fake_handler(**kwargs):
            return SimpleNamespace(
                model="test/compiler-model",
                usage=SimpleNamespace(prompt_tokens=210, completion_tokens=95, total_tokens=305),
                choices=[SimpleNamespace(message=SimpleNamespace(content=noisy_json))],
            )

        settings = Settings(_env_file=None, ai_provider="openai", ai_min_interval_sec=0.0)
        backend = OpenAIBackend(
            api_key="dummy",
            model="test/compiler-model",
            client=_FakeClient(fake_handler),  # type: ignore[arg-type]
            usage_repo=usage_repo,
        )
        ai = AIProcessor(settings, backend=backend, usage_repo=usage_repo)

        updated_watch, profile = await compile_and_save_watch_profile(watch, watch_repo, ai)
        assert profile is not None
        assert updated_watch.rule_profile is not None
        assert "free" not in profile.strong_phrases
        assert "sale" not in profile.strong_phrases
        assert "giam gia" not in profile.strong_phrases
        assert "ai" not in profile.strong_phrases
        # Dedup preserves accented Vietnamese once and keeps English & Chinese
        assert profile.strong_phrases == ["bàn phím cơ", "mechanical keyboard", "机械键盘"]
        assert len(profile.entities) == 25  # capped
        assert "keychron" not in profile.exclude_terms  # stripped collision with entity
        assert "màng nhựa" in profile.exclude_terms
        assert profile.generated_by == "test/compiler-model"

        summary_html = format_rule_profile_summary_html(profile)
        assert "Rule Filter" in summary_html
        assert "mechanical keyboard" in summary_html

        recent = await usage_repo.get_recent_calls(limit=5)
        assert len(recent) == 1
        assert recent[0]["source_name"] == "watch_rule_compiler"
        assert recent[0]["total_tokens"] == 305
        row = await (
            await db.conn.execute("SELECT source_name, post_external_id FROM llm_usage")
        ).fetchone()
        assert row is not None and row["post_external_id"] == f"watch:{watch.slug}"
    finally:
        await db.close()


async def test_compiled_profile_matcher_vi_en_zh_exclude_curated_and_fallback():
    compiled = sanitize_rule_profile(
        {
            "strong_phrases": ["bàn phím cơ", "mechanical keyboard", "机械键盘"],
            "entities": ["keychron", "akko"],
            "signals": ["hot-swap", "sale", "giảm", "优惠"],
            "exclude_terms": ["màng nhựa", "bàn phím giả cơ"],
        },
        generated_by="test",
    )
    watch_compiled = WatchItemRecord(
        id=10,
        slug="ban_phim_co",
        name="Bàn phím cơ",
        description="Săn deal bàn phím cơ",
        exclude_rules="Bỏ qua bàn phím giả cơ màng nhựa",
        status="active",
        rule_profile=compiled,
    )

    for ext_id, title in (
        ("vi-1", "Săn deal Keychron K2 hot-swap giảm 35%"),
        ("en-1", "Great Mechanical Keyboard promo code"),
        ("zh-1", "京东 机械键盘 特价优惠活动"),
    ):
        post = RawPost(
            source_id=1,
            source_type="rss",
            source_name="Deal Feed",
            external_id=ext_id,
            title=title,
            content=title,
            url=f"https://example.com/{ext_id}",
        )
        d = evaluate_rule_filter(post=post, watches=[watch_compiled], mode="enforce")
        assert d.action == "pass", f"Expected pass for {title}, got {d}"

    excluded_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Deal Feed",
        external_id="excl-1",
        title="Bàn phím cơ cảm giác gõ hay nhưng là bàn phím giả cơ màng nhựa",
        content="Sale Keychron phong cách màng nhựa giá rẻ.",
        url="https://example.com/excl-1",
    )
    d_excl = evaluate_rule_filter(post=excluded_post, watches=[watch_compiled], mode="enforce")
    assert d_excl.action == "drop"

    # Curated watch keeps curated matcher even if rule_profile is set
    curated_with_fake_profile = WatchItemRecord(
        id=1,
        slug="ai_plans",
        name="Gói đăng ký & Credit AI",
        description="AI promo",
        exclude_rules="",
        status="active",
        rule_profile=WatchRuleProfile(strong_phrases=["unrelated magic phrase only"]),
    )
    curated_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="AI Feed",
        external_id="ai-1",
        title="OpenRouter gives $20 free API credits",
        content="Claim free OpenRouter credits today.",
        url="https://openrouter.ai/credits",
    )
    d_cur = evaluate_rule_filter(
        post=curated_post, watches=[curated_with_fake_profile], mode="enforce"
    )
    assert d_cur.action == "pass"

    # Compile failure returns None gracefully and falls back to _match_dynamic_watch
    class _BrokenAI:
        async def complete_json(self, **kwargs):
            raise RuntimeError("Upstream 503 timeout")

    fallback_watch = WatchItemRecord(
        id=20,
        slug="ban_phim_custom",
        name="Bàn phím Keychron",
        description="Săn deal bàn phím Keychron wireless",
        exclude_rules="",
        status="active",
    )
    failed_profile = await compile_watch_rule_profile(fallback_watch, _BrokenAI())
    assert failed_profile is None

    fb_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Deal Feed",
        external_id="fb-1",
        title="Keychron K6 wireless sale off",
        content="Good discount for Ban phim Keychron.",
        url="https://example.com/fb-1",
    )
    d_fb = evaluate_rule_filter(post=fb_post, watches=[fallback_watch], mode="enforce")
    assert d_fb.action == "pass"
    assert d_fb.stage == "signal_gate"
