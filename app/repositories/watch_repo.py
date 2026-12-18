"""Repository for dynamic user interest profiles (watch_items)."""

import json
import re
from typing import Any
import unicodedata

from app.models.database import Database, utc_now_iso
from app.models.schemas import WatchItemRecord, WatchRuleProfile, WatchStatus

_STATUS_CYCLE: dict[WatchStatus, WatchStatus] = {
    "active": "digest_only",
    "digest_only": "paused",
    "paused": "active",
}


def slugify_vi(text: str) -> str:
    """Convert Vietnamese text into a clean ASCII snake_case slug."""
    normalized = text.replace("đ", "d").replace("Đ", "D")
    normalized = unicodedata.normalize("NFKD", normalized)
    ascii_text = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", ascii_text.lower()).strip("_")
    return slug[:40] or "watch_item"


def _row_to_watch(row) -> WatchItemRecord:
    try:
        neg_examples = json.loads(row["negative_examples"] or "[]")
        if not isinstance(neg_examples, list):
            neg_examples = []
    except json.JSONDecodeError:
        neg_examples = []

    rule_profile: WatchRuleProfile | None = None
    row_keys = set(row.keys())
    if "rule_profile" in row_keys:
        raw_profile = row["rule_profile"]
        if isinstance(raw_profile, str) and raw_profile.strip() and raw_profile.strip() != "{}":
            try:
                parsed = json.loads(raw_profile)
                if isinstance(parsed, dict) and parsed:
                    candidate = WatchRuleProfile.model_validate(parsed)
                    if candidate.is_usable() or candidate.exclude_terms:
                        rule_profile = candidate
            except Exception:
                rule_profile = None

    return WatchItemRecord(
        id=row["id"],
        slug=row["slug"],
        name=row["name"],
        description=row["description"],
        exclude_rules=row["exclude_rules"] or "",
        negative_examples=[str(x) for x in neg_examples],
        status=row["status"],
        target_thread_id=row["target_thread_id"],
        created_at=row["created_at"],
        rule_profile=rule_profile,
    )


class WatchRepository:
    """CRUD and feedback learning operations for watch_items."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def list_watches(
        self, statuses: tuple[WatchStatus, ...] | None = None
    ) -> list[WatchItemRecord]:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            query = f"SELECT * FROM watch_items WHERE status IN ({placeholders}) ORDER BY id ASC"
            cursor = await self.db.conn.execute(query, statuses)
        else:
            cursor = await self.db.conn.execute("SELECT * FROM watch_items ORDER BY id ASC")
        rows = await cursor.fetchall()
        return [_row_to_watch(row) for row in rows]

    async def get_by_id(self, watch_id: int) -> WatchItemRecord | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM watch_items WHERE id = ?", (watch_id,)
        )
        row = await cursor.fetchone()
        return _row_to_watch(row) if row else None

    async def get_by_slug(self, slug: str) -> WatchItemRecord | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM watch_items WHERE LOWER(slug) = LOWER(?)", (slug.strip(),)
        )
        row = await cursor.fetchone()
        return _row_to_watch(row) if row else None

    async def _unique_slug(self, base_slug: str) -> str:
        candidate = base_slug
        suffix = 2
        while await self.get_by_slug(candidate) is not None:
            candidate = f"{base_slug}_{suffix}"
            suffix += 1
        return candidate

    async def create_watch(
        self,
        name: str,
        description: str,
        exclude_rules: str = "",
        status: WatchStatus = "active",
        target_thread_id: int | None = None,
        slug: str | None = None,
    ) -> WatchItemRecord:
        base_slug = slugify_vi(slug or name)
        final_slug = await self._unique_slug(base_slug)
        now = utc_now_iso()
        cursor = await self.db.conn.execute(
            """
            INSERT INTO watch_items
                (slug, name, description, exclude_rules, negative_examples, status, target_thread_id, created_at)
            VALUES (?, ?, ?, ?, '[]', ?, ?, ?)
            """,
            (
                final_slug,
                name.strip(),
                description.strip(),
                exclude_rules.strip(),
                status,
                target_thread_id,
                now,
            ),
        )
        await self.db.conn.commit()
        created = await self.get_by_id(cursor.lastrowid)
        assert created is not None
        return created

    async def set_status(self, watch_id: int, status: WatchStatus) -> WatchItemRecord | None:
        await self.db.conn.execute(
            "UPDATE watch_items SET status = ? WHERE id = ?",
            (status, watch_id),
        )
        await self.db.conn.commit()
        return await self.get_by_id(watch_id)

    async def update_criteria(
        self,
        watch_id: int,
        *,
        description: str,
        exclude_rules: str | None = None,
    ) -> WatchItemRecord | None:
        """Update Watchlist matching description and optional exclude rules."""
        item = await self.get_by_id(watch_id)
        if item is None:
            return None
        new_exclude = item.exclude_rules if exclude_rules is None else exclude_rules.strip()
        await self.db.conn.execute(
            "UPDATE watch_items SET description = ?, exclude_rules = ? WHERE id = ?",
            (description.strip(), new_exclude, watch_id),
        )
        await self.db.conn.commit()
        return await self.get_by_id(watch_id)

    async def cycle_status(self, watch_id: int) -> WatchItemRecord | None:
        item = await self.get_by_id(watch_id)
        if item is None:
            return None
        next_status = _STATUS_CYCLE.get(item.status, "active")
        return await self.set_status(watch_id, next_status)

    async def bind_thread(
        self, target: str | int, thread_id: int | None
    ) -> WatchItemRecord | None:
        item: WatchItemRecord | None = None
        if isinstance(target, int) or (isinstance(target, str) and target.isdigit()):
            item = await self.get_by_id(int(target))
        if item is None and isinstance(target, str):
            clean = target.strip()
            item = await self.get_by_slug(clean)
            if item is None:
                item = await self.get_by_slug(f"{clean}s")
            if item is None and clean.endswith("s"):
                item = await self.get_by_slug(clean[:-1])
        if item is None:
            return None

        await self.db.conn.execute(
            "UPDATE watch_items SET target_thread_id = ? WHERE id = ?",
            (thread_id, item.id),
        )
        await self.db.conn.commit()
        return await self.get_by_id(item.id)

    async def delete_watch(self, watch_id: int) -> bool:
        cursor = await self.db.conn.execute(
            "DELETE FROM watch_items WHERE id = ?", (watch_id,)
        )
        await self.db.conn.commit()
        return cursor.rowcount > 0

    async def add_negative_example(
        self, slug: str, example_title: str, max_items: int = 15
    ) -> bool:
        cleaned = example_title.strip()
        if not cleaned:
            return False
        item = await self.get_by_slug(slug)
        if item is None:
            return False

        examples = list(item.negative_examples)
        if cleaned in examples:
            return False
        examples.append(cleaned)
        examples = examples[-max_items:]

        await self.db.conn.execute(
            "UPDATE watch_items SET negative_examples = ? WHERE id = ?",
            (json.dumps(examples, ensure_ascii=False), item.id),
        )
        await self.db.conn.commit()
        return True

    async def update_rule_profile(
        self,
        watch_id: int,
        profile_dict: dict[str, Any] | WatchRuleProfile | None,
    ) -> WatchItemRecord | None:
        """Persist compiled rule profile JSON for a Watchlist item."""
        if profile_dict is None:
            payload: dict[str, Any] = {}
        elif isinstance(profile_dict, WatchRuleProfile):
            payload = profile_dict.model_dump()
        elif isinstance(profile_dict, dict):
            payload = WatchRuleProfile.model_validate(profile_dict).model_dump() if profile_dict else {}
        else:
            payload = {}

        await self.db.conn.execute(
            "UPDATE watch_items SET rule_profile = ? WHERE id = ?",
            (json.dumps(payload, ensure_ascii=False), watch_id),
        )
        await self.db.conn.commit()
        return await self.get_by_id(watch_id)
