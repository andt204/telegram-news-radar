"""Async SQLite connection manager, schema setup, and initial seed loader."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

import aiosqlite
import yaml
from loguru import logger

from app.time_utils import now_utc7_iso

if TYPE_CHECKING:
    from app.config import Settings

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL CHECK(type IN ('telegram', 'rss', 'reddit')),
    identifier TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    poll_interval_min INTEGER NOT NULL DEFAULT 10,
    priority INTEGER NOT NULL DEFAULT 1,
    preferred_thread_id INTEGER,
    preferred_label TEXT NOT NULL DEFAULT '',
    last_etag TEXT,
    last_modified TEXT,
    last_polled_at TEXT,
    last_error TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    UNIQUE(type, identifier)
);

CREATE TABLE IF NOT EXISTS watch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL,
    exclude_rules TEXT NOT NULL DEFAULT '',
    negative_examples TEXT NOT NULL DEFAULT '[]',
    rule_profile TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'active' CHECK(status IN ('active', 'digest_only', 'paused')),
    target_thread_id INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS topic_routes (
    category TEXT PRIMARY KEY,
    thread_id INTEGER,
    enabled INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES sources(id) ON DELETE CASCADE,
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
    rule_action TEXT NOT NULL DEFAULT '',
    rule_reason TEXT NOT NULL DEFAULT '',
    rule_stage TEXT NOT NULL DEFAULT '',
    digest_sent_at TEXT,
    created_at TEXT NOT NULL,
    UNIQUE(source_id, external_id)
);

CREATE INDEX IF NOT EXISTS idx_posts_created_at ON posts(created_at);
CREATE INDEX IF NOT EXISTS idx_posts_canonical_url ON posts(canonical_url);
CREATE INDEX IF NOT EXISTS idx_posts_digest ON posts(delivery_status, digest_sent_at);

CREATE TABLE IF NOT EXISTS blocked_keywords (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    keyword TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    day_local TEXT NOT NULL,
    source_name TEXT NOT NULL DEFAULT '',
    post_external_id TEXT NOT NULL DEFAULT '',
    provider_label TEXT NOT NULL DEFAULT '',
    host TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    response_model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    total_tokens INTEGER NOT NULL DEFAULT 0,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'ok',
    status_code INTEGER,
    error_type TEXT NOT NULL DEFAULT '',
    error_preview TEXT NOT NULL DEFAULT '',
    relevance_score INTEGER,
    matched_watch_count INTEGER NOT NULL DEFAULT 0,
    is_fallback INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_day_host ON llm_usage(day_local, host);
CREATE INDEX IF NOT EXISTS idx_llm_usage_created ON llm_usage(created_at);
"""


def utc_now_iso() -> str:
    """Return current UTC+7 timestamp in ISO-8601 format (+07:00)."""
    return now_utc7_iso()


class Database:
    """Manages an async SQLite connection in WAL mode."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not connected. Call connect() first.")
        return self._conn

    async def connect(self) -> None:
        """Open SQLite connection, apply pragmas, and ensure schema exists."""
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")
        await self._conn.executescript(SCHEMA_SQL)
        cursor = await self._conn.execute("PRAGMA table_info(sources)")
        cols = {row["name"] for row in await cursor.fetchall()}
        migrations = {
            "priority": "ALTER TABLE sources ADD COLUMN priority INTEGER NOT NULL DEFAULT 1",
            "preferred_thread_id": "ALTER TABLE sources ADD COLUMN preferred_thread_id INTEGER",
            "preferred_label": "ALTER TABLE sources ADD COLUMN preferred_label TEXT NOT NULL DEFAULT ''",
        }
        for col_name, ddl in migrations.items():
            if col_name not in cols:
                await self._conn.execute(ddl)

        post_cursor = await self._conn.execute("PRAGMA table_info(posts)")
        post_cols = {row["name"] for row in await post_cursor.fetchall()}
        post_migrations = {
            "rule_action": "ALTER TABLE posts ADD COLUMN rule_action TEXT NOT NULL DEFAULT ''",
            "rule_reason": "ALTER TABLE posts ADD COLUMN rule_reason TEXT NOT NULL DEFAULT ''",
            "rule_stage": "ALTER TABLE posts ADD COLUMN rule_stage TEXT NOT NULL DEFAULT ''",
        }
        for col_name, ddl in post_migrations.items():
            if col_name not in post_cols:
                await self._conn.execute(ddl)
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_rule_action ON posts(rule_action, created_at);"
        )

        watch_cursor = await self._conn.execute("PRAGMA table_info(watch_items)")
        watch_cols = {row["name"] for row in await watch_cursor.fetchall()}
        if "rule_profile" not in watch_cols:
            await self._conn.execute(
                "ALTER TABLE watch_items ADD COLUMN rule_profile TEXT NOT NULL DEFAULT '{}'"
            )
        await self._conn.commit()

    async def close(self) -> None:
        """Close SQLite connection if open."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def seed_initial_data(
        self,
        seed_file_path: str,
        settings: Settings | None = None,
    ) -> None:
        """Load initial watch items, sources, categories, and settings when DB is empty."""
        default_mode = settings.default_filter_mode if settings else "strict"
        default_threshold = str(settings.default_relevance_threshold if settings else 7)
        default_rule_mode = settings.rule_filter_mode if settings else "shadow"
        default_batch_triage_mode = settings.batch_triage_mode if settings else "shadow"
        digest_hour = str(settings.digest_hour if settings else 21)
        digest_minute = str(settings.digest_minute if settings else 0)

        await self.conn.executemany(
            "INSERT OR IGNORE INTO app_settings(key, value) VALUES (?, ?)",
            [
                ("filter_mode", default_mode),
                ("relevance_threshold", default_threshold),
                ("rule_filter_mode", default_rule_mode),
                ("batch_triage_mode", default_batch_triage_mode),
                ("digest_hour", digest_hour),
                ("digest_minute", digest_minute),
            ],
        )

        seed_path = Path(seed_file_path)
        seed_data: dict = {}
        if seed_path.exists():
            with seed_path.open("r", encoding="utf-8") as handle:
                seed_data = yaml.safe_load(handle) or {}
        else:
            logger.warning("Seed file not found at {}", seed_path)

        categories = seed_data.get(
            "topic_categories",
            ["AI", "Tech", "Deal", "Crypto", "MMO", "Other", "Digest"],
        )
        await self.conn.executemany(
            "INSERT OR IGNORE INTO topic_routes(category, thread_id, enabled) VALUES (?, NULL, 1)",
            [(cat,) for cat in categories],
        )

        now = utc_now_iso()

        # Seed watch_items only if table is completely empty
        cursor = await self.conn.execute("SELECT COUNT(*) FROM watch_items")
        (watch_count,) = await cursor.fetchone()
        if watch_count == 0:
            for item in seed_data.get("watch_items", []):
                await self.conn.execute(
                    """
                    INSERT OR IGNORE INTO watch_items
                        (slug, name, description, exclude_rules, negative_examples, status, target_thread_id, created_at)
                    VALUES (?, ?, ?, ?, '[]', ?, NULL, ?)
                    """,
                    (
                        item["slug"].strip(),
                        item["name"].strip(),
                        item["description"].strip(),
                        item.get("exclude_rules", "").strip(),
                        item.get("status", "active"),
                        now,
                    ),
                )

        # Seed sources only if table is completely empty
        cursor = await self.conn.execute("SELECT COUNT(*) FROM sources")
        (source_count,) = await cursor.fetchone()
        if source_count == 0:
            for src in seed_data.get("sources", []):
                await self.conn.execute(
                    """
                    INSERT OR IGNORE INTO sources
                        (type, identifier, title, poll_interval_min, enabled, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        src["type"],
                        src["identifier"].strip(),
                        src.get("title", "").strip(),
                        int(src.get("poll_interval_min", 10)),
                        1 if src.get("enabled", True) else 0,
                        now,
                    ),
                )

        # Seed blocked_keywords only if table is completely empty
        cursor = await self.conn.execute("SELECT COUNT(*) FROM blocked_keywords")
        (kw_count,) = await cursor.fetchone()
        if kw_count == 0:
            for kw in seed_data.get("blocked_keywords", []):
                cleaned = str(kw).strip().lower()
                if cleaned:
                    await self.conn.execute(
                        "INSERT OR IGNORE INTO blocked_keywords(keyword, created_at) VALUES (?, ?)",
                        (cleaned, now),
                    )

        await self.conn.commit()
