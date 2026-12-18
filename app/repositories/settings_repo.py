"""Repository for runtime settings, topic bindings, and blocked keywords."""

import json

from app.models.database import Database, utc_now_iso
from app.models.schemas import FilterMode, RuleMode

SETTING_RULE_FILTER_MODE = "rule_filter_mode"
SETTING_RULE_ALLOW_SOURCES = "rule_allow_sources"
SETTING_BATCH_TRIAGE_MODE = "batch_triage_mode"
VALID_RULE_MODES: tuple[RuleMode, ...] = ("off", "shadow", "enforce")


class SettingsRepository:
    """Manages app_settings, topic_routes, and blocked_keywords tables."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def get_setting(self, key: str, default: str = "") -> str:
        cursor = await self.db.conn.execute(
            "SELECT value FROM app_settings WHERE key = ?", (key,)
        )
        row = await cursor.fetchone()
        return row["value"] if row else default

    async def set_setting(self, key: str, value: str) -> None:
        await self.db.conn.execute(
            """
            INSERT INTO app_settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await self.db.conn.commit()

    async def get_mode(self) -> FilterMode:
        value = await self.get_setting("filter_mode", "strict")
        return "broad" if value == "broad" else "strict"

    async def set_mode(self, mode: FilterMode) -> None:
        await self.set_setting("filter_mode", mode)

    async def get_threshold(self) -> int:
        raw = await self.get_setting("relevance_threshold", "7")
        try:
            score = int(raw)
        except ValueError:
            return 7
        return max(1, min(10, score))

    async def set_threshold(self, score: int) -> None:
        clamped = max(1, min(10, int(score)))
        await self.set_setting("relevance_threshold", str(clamped))

    async def get_rule_mode(self, default: RuleMode = "shadow") -> RuleMode:
        value = (await self.get_setting(SETTING_RULE_FILTER_MODE, default)).strip().lower()
        if value == "off":
            return "off"
        if value == "enforce":
            return "enforce"
        if value == "shadow":
            return "shadow"
        return default

    async def set_rule_mode(self, mode: RuleMode) -> None:
        if mode not in VALID_RULE_MODES:
            raise ValueError(f"Unsupported rule mode: {mode}")
        await self.set_setting(SETTING_RULE_FILTER_MODE, mode)

    async def get_batch_triage_mode(self, default: RuleMode = "shadow") -> RuleMode:
        value = (await self.get_setting(SETTING_BATCH_TRIAGE_MODE, default)).strip().lower()
        if value in VALID_RULE_MODES:
            return value  # type: ignore[return-value]
        return default

    async def set_batch_triage_mode(self, mode: RuleMode) -> None:
        if mode not in VALID_RULE_MODES:
            raise ValueError(f"Unsupported batch triage mode: {mode}")
        await self.set_setting(SETTING_BATCH_TRIAGE_MODE, mode)

    async def list_rule_allow_sources(self) -> list[str]:
        raw = await self.get_setting(SETTING_RULE_ALLOW_SOURCES, "[]")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(parsed, list):
            return []
        return [str(item).strip().lower() for item in parsed if str(item).strip()]

    async def add_rule_allow_source(self, pattern: str) -> bool:
        cleaned = pattern.strip().lower()
        if not cleaned:
            return False
        current = await self.list_rule_allow_sources()
        if cleaned in current:
            return False
        current.append(cleaned)
        current.sort()
        await self.set_setting(
            SETTING_RULE_ALLOW_SOURCES, json.dumps(current, ensure_ascii=False)
        )
        return True

    async def remove_rule_allow_source(self, pattern: str) -> bool:
        cleaned = pattern.strip().lower()
        if not cleaned:
            return False
        current = await self.list_rule_allow_sources()
        if cleaned not in current:
            return False
        updated = [item for item in current if item != cleaned]
        await self.set_setting(
            SETTING_RULE_ALLOW_SOURCES, json.dumps(updated, ensure_ascii=False)
        )
        return True

    async def get_topic_routes(self) -> dict[str, int | None]:
        cursor = await self.db.conn.execute(
            "SELECT category, thread_id, enabled FROM topic_routes WHERE enabled = 1"
        )
        rows = await cursor.fetchall()
        return {row["category"]: row["thread_id"] for row in rows}

    async def list_topic_routes(self) -> list[tuple[str, int | None, bool]]:
        cursor = await self.db.conn.execute(
            "SELECT category, thread_id, enabled FROM topic_routes ORDER BY category"
        )
        rows = await cursor.fetchall()
        return [(row["category"], row["thread_id"], bool(row["enabled"])) for row in rows]

    async def find_category_case_insensitive(self, name: str) -> str | None:
        cursor = await self.db.conn.execute(
            "SELECT category FROM topic_routes WHERE LOWER(category) = LOWER(?)",
            (name.strip(),),
        )
        row = await cursor.fetchone()
        return row["category"] if row else None

    async def bind_category_topic(self, category: str, thread_id: int | None) -> str:
        existing = await self.find_category_case_insensitive(category)
        canonical_name = existing or category.strip()
        await self.db.conn.execute(
            """
            INSERT INTO topic_routes(category, thread_id, enabled) VALUES (?, ?, 1)
            ON CONFLICT(category) DO UPDATE SET thread_id = excluded.thread_id
            """,
            (canonical_name, thread_id),
        )
        await self.db.conn.commit()
        return canonical_name

    async def get_all_topic_threads(self) -> dict[str, int | None]:
        """Return all configured category thread IDs regardless of broad-mode status."""
        cursor = await self.db.conn.execute(
            "SELECT category, thread_id FROM topic_routes"
        )
        rows = await cursor.fetchall()
        return {row["category"]: row["thread_id"] for row in rows}

    async def get_disabled_categories(self) -> set[str]:
        """Return categories restricted to Watchlist-only (STRICT) filtering."""
        cursor = await self.db.conn.execute(
            "SELECT category FROM topic_routes WHERE enabled = 0"
        )
        rows = await cursor.fetchall()
        return {row["category"] for row in rows if row["category"] != "Digest"}

    async def set_category_enabled(self, category: str, enabled: bool) -> str | None:
        """Enable or disable broad-mode delivery for a non-Digest category."""
        canonical = await self.find_category_case_insensitive(category)
        if canonical is None or canonical == "Digest":
            return None
        await self.db.conn.execute(
            "UPDATE topic_routes SET enabled = ? WHERE category = ?",
            (1 if enabled else 0, canonical),
        )
        await self.db.conn.commit()
        return canonical

    async def toggle_category_enabled(self, category: str) -> tuple[str, bool] | None:
        """Toggle broad-mode delivery for a non-Digest category and return new state."""
        canonical = await self.find_category_case_insensitive(category)
        if canonical is None or canonical == "Digest":
            return None
        await self.db.conn.execute(
            "UPDATE topic_routes SET enabled = CASE WHEN enabled = 1 THEN 0 ELSE 1 END WHERE category = ?",
            (canonical,),
        )
        await self.db.conn.commit()
        cursor = await self.db.conn.execute(
            "SELECT enabled FROM topic_routes WHERE category = ?",
            (canonical,),
        )
        row = await cursor.fetchone()
        assert row is not None
        return canonical, bool(row["enabled"])

    async def list_blocked_keywords(self) -> list[str]:
        cursor = await self.db.conn.execute(
            "SELECT keyword FROM blocked_keywords ORDER BY keyword ASC"
        )
        rows = await cursor.fetchall()
        return [row["keyword"] for row in rows]

    async def add_blocked_keyword(self, keyword: str) -> bool:
        cleaned = keyword.strip().lower()
        if not cleaned:
            return False
        cursor = await self.db.conn.execute(
            "INSERT OR IGNORE INTO blocked_keywords(keyword, created_at) VALUES (?, ?)",
            (cleaned, utc_now_iso()),
        )
        await self.db.conn.commit()
        return cursor.rowcount > 0

    async def remove_blocked_keyword(self, keyword: str) -> bool:
        cleaned = keyword.strip().lower()
        cursor = await self.db.conn.execute(
            "DELETE FROM blocked_keywords WHERE keyword = ?",
            (cleaned,),
        )
        await self.db.conn.commit()
        return cursor.rowcount > 0
