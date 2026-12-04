from pathlib import Path

from app.models.database import Database
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.watch_repo import WatchRepository, slugify_vi


async def test_seed_and_repositories(tmp_path: Path):
    db_file = tmp_path / "test_radar.db"
    db = Database(str(db_file))
    await db.connect()

    seed_path = Path(__file__).resolve().parent.parent / "data" / "seed_sources.yaml"
    await db.seed_initial_data(str(seed_path))
    # Calling seed twice must stay idempotent
    await db.seed_initial_data(str(seed_path))

    watch_repo = WatchRepository(db)
    source_repo = SourceRepository(db)
    settings_repo = SettingsRepository(db)
    post_repo = PostRepository(db)

    watches = await watch_repo.list_watches()
    slugs = {w.slug for w in watches}
    assert {"ai_plans", "free_vps"}.issubset(slugs)

    assert slugify_vi("Gói AI miễn phí & Độc quyền!") == "goi_ai_mien_phi_doc_quyen"

    custom = await watch_repo.create_watch("Kèo MMO mới", "Săn kèo MMO uy tín")
    assert custom.slug == "keo_mmo_moi"
    toggled = await watch_repo.cycle_status(custom.id)
    assert toggled is not None and toggled.status == "digest_only"
    toggled2 = await watch_repo.cycle_status(custom.id)
    assert toggled2 is not None and toggled2.status == "paused"

    bound = await watch_repo.bind_thread("ai_plans", 777)
    assert bound is not None and bound.target_thread_id == 777

    assert await watch_repo.add_negative_example("ai_plans", "New GPT benchmark results")
    refreshed = await watch_repo.get_by_slug("ai_plans")
    assert refreshed is not None and "New GPT benchmark results" in refreshed.negative_examples

    # Settings & keywords
    assert await settings_repo.get_mode() == "strict"
    await settings_repo.set_mode("broad")
    assert await settings_repo.get_mode() == "broad"
    await settings_repo.set_threshold(8)
    assert await settings_repo.get_threshold() == 8

    # Per-category Watchlist-only toggle preserves thread_id across re-binds
    await settings_repo.bind_category_topic("Deal", 42)
    toggled_deal = await settings_repo.toggle_category_enabled("deal")
    assert toggled_deal == ("Deal", False)
    assert await settings_repo.get_disabled_categories() == {"Deal"}
    assert (await settings_repo.get_all_topic_threads())["Deal"] == 42
    assert "Deal" not in await settings_repo.get_topic_routes()
    await settings_repo.bind_category_topic("Deal", 42)
    assert await settings_repo.get_disabled_categories() == {"Deal"}
    assert await settings_repo.set_category_enabled("Digest", False) is None

    updated_custom = await watch_repo.update_criteria(
        custom.id,
        description="Săn kèo MMO & Bounty uy tín 2026",
        exclude_rules="Bỏ qua cờ bạc",
    )
    assert updated_custom is not None
    assert updated_custom.description == "Săn kèo MMO & Bounty uy tín 2026"
    assert updated_custom.exclude_rules == "Bỏ qua cờ bạc"

    # Cold start + digest queue
    sources = await source_repo.list_sources()
    assert len(sources) >= 4
    src_id = sources[0].id
    marked = await post_repo.mark_seen_cold_start(src_id, ["old_1", "old_2"])
    assert marked == 2
    assert await post_repo.is_seen(src_id, "old_1")

    p_id = await post_repo.save_post(
        source_id=src_id,
        external_id="new_1",
        raw_url="https://example.com/new_1",
        canonical_url="https://example.com/new_1",
        title_hash="abc",
        raw_title="Free Oracle VPS",
        title_vi="VPS Oracle miễn phí",
        summary_vi="• Chi tiết VPS",
        broad_category="Deal",
        matched_watch_slugs=["free_vps"],
        relevance_score=8,
        importance_score=7,
        delivery_status="queued_digest",
    )
    assert p_id is not None
    digest_posts = await post_repo.get_unsent_digest_posts()
    assert len(digest_posts) == 1
    await post_repo.mark_digest_sent([p_id])
    assert await post_repo.get_unsent_digest_posts() == []

    # Priority & preferred topic assignment
    prio_src = await source_repo.set_priority(src_id, 2, poll_interval_min=5)
    assert prio_src is not None and prio_src.priority == 2 and prio_src.poll_interval_min == 5

    bound_src = await source_repo.set_preferred_topic(src_id, 41, "🤖 Tin tức AI", boost_priority=True)
    assert bound_src is not None and bound_src.preferred_thread_id == 41
    assert bound_src.preferred_label == "🤖 Tin tức AI"
    assert [s.id for s in await source_repo.list_by_preferred_thread(41)] == [src_id]

    unbound_src = await source_repo.set_preferred_topic(src_id, None, "")
    assert unbound_src is not None and unbound_src.preferred_thread_id is None
    assert await source_repo.list_by_preferred_thread(41) == []

    await db.close()

    # Existing legacy DB without priority columns auto-migrates safely
    import aiosqlite

    legacy_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(str(legacy_path)) as raw_conn:
        await raw_conn.execute(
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
                created_at TEXT NOT NULL,
                UNIQUE(type, identifier)
            )
            """
        )
        await raw_conn.execute(
            "INSERT INTO sources(type, identifier, title, created_at) VALUES ('rss', 'https://a.com/rss', 'A', '2026-01-01')"
        )
        await raw_conn.commit()

    migrated_db = Database(str(legacy_path))
    await migrated_db.connect()
    migrated_repo = SourceRepository(migrated_db)
    migrated_sources = await migrated_repo.list_sources()
    assert len(migrated_sources) == 1
    assert migrated_sources[0].priority == 1
    assert migrated_sources[0].preferred_thread_id is None
    await migrated_db.close()
