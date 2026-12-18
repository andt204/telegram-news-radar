"""Repository for processed posts, deduplication lookups, and daily digests."""

from datetime import timedelta
import json
from typing import Any

from app.models.database import Database, utc_now_iso
from app.models.schemas import PostRecord
from app.time_utils import now_utc7


def _row_to_post(row) -> PostRecord:
    try:
        slugs = json.loads(row["matched_watch_slugs"] or "[]")
        if not isinstance(slugs, list):
            slugs = []
    except json.JSONDecodeError:
        slugs = []

    row_keys = set(row.keys())
    source_name = row["source_name"] if "source_name" in row_keys else ""
    return PostRecord(
        id=row["id"],
        source_id=row["source_id"],
        external_id=row["external_id"],
        raw_url=row["raw_url"],
        canonical_url=row["canonical_url"],
        title_hash=row["title_hash"],
        raw_title=row["raw_title"],
        title_vi=row["title_vi"],
        summary_vi=row["summary_vi"],
        broad_category=row["broad_category"],
        matched_watch_slugs=[str(s) for s in slugs],
        relevance_score=row["relevance_score"],
        importance_score=row["importance_score"],
        delivery_status=row["delivery_status"],
        digest_sent_at=row["digest_sent_at"],
        created_at=row["created_at"],
        source_name=source_name or "",
        rule_action=row["rule_action"] if "rule_action" in row_keys else "",
        rule_reason=row["rule_reason"] if "rule_reason" in row_keys else "",
        rule_stage=row["rule_stage"] if "rule_stage" in row_keys else "",
    )


class PostRepository:
    """Stores post history, deduplication keys, and digest queue."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def is_seen(self, source_id: int, external_id: str) -> bool:
        cursor = await self.db.conn.execute(
            "SELECT 1 FROM posts WHERE source_id = ? AND external_id = ? LIMIT 1",
            (source_id, external_id),
        )
        row = await cursor.fetchone()
        return row is not None

    async def mark_seen_cold_start(self, source_id: int, external_ids: list[str]) -> int:
        if not external_ids:
            return 0
        now = utc_now_iso()
        rows = [(source_id, ext_id, now) for ext_id in external_ids if ext_id]
        cursor = await self.db.conn.executemany(
            """
            INSERT OR IGNORE INTO posts(source_id, external_id, delivery_status, created_at)
            VALUES (?, ?, 'cold_start', ?)
            """,
            rows,
        )
        await self.db.conn.commit()
        return cursor.rowcount

    async def get_recent_for_dedup(self, hours: int = 48) -> list[tuple[str, str]]:
        cutoff = (now_utc7() - timedelta(hours=hours)).isoformat()
        cursor = await self.db.conn.execute(
            """
            SELECT canonical_url, raw_title
            FROM posts
            WHERE datetime(created_at) >= datetime(?)
              AND delivery_status != 'cold_start'
              AND (canonical_url != '' OR raw_title != '')
            ORDER BY id DESC
            LIMIT 500
            """,
            (cutoff,),
        )
        rows = await cursor.fetchall()
        return [(row["canonical_url"], row["raw_title"]) for row in rows]

    async def save_post(
        self,
        *,
        source_id: int,
        external_id: str,
        raw_url: str,
        canonical_url: str,
        title_hash: str,
        raw_title: str,
        title_vi: str,
        summary_vi: str,
        broad_category: str,
        matched_watch_slugs: list[str],
        relevance_score: int,
        importance_score: int,
        delivery_status: str,
        rule_action: str = "",
        rule_reason: str = "",
        rule_stage: str = "",
        upsert: bool = False,
    ) -> int | None:
        """Insert a post record (or update on conflict when upsert=True) and return its id."""
        sql = """
            INSERT OR IGNORE INTO posts(
                source_id, external_id, raw_url, canonical_url, title_hash, raw_title,
                title_vi, summary_vi, broad_category, matched_watch_slugs,
                relevance_score, importance_score, delivery_status,
                rule_action, rule_reason, rule_stage, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if upsert:
            sql = """
                INSERT INTO posts(
                    source_id, external_id, raw_url, canonical_url, title_hash, raw_title,
                    title_vi, summary_vi, broad_category, matched_watch_slugs,
                    relevance_score, importance_score, delivery_status,
                    rule_action, rule_reason, rule_stage, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id, external_id) DO UPDATE SET
                    raw_url = excluded.raw_url,
                    canonical_url = excluded.canonical_url,
                    title_hash = excluded.title_hash,
                    raw_title = excluded.raw_title,
                    title_vi = excluded.title_vi,
                    summary_vi = excluded.summary_vi,
                    broad_category = excluded.broad_category,
                    matched_watch_slugs = excluded.matched_watch_slugs,
                    relevance_score = excluded.relevance_score,
                    importance_score = excluded.importance_score,
                    delivery_status = excluded.delivery_status,
                    rule_action = excluded.rule_action,
                    rule_reason = excluded.rule_reason,
                    rule_stage = excluded.rule_stage
            """
        cursor = await self.db.conn.execute(
            sql,
            (
                source_id,
                external_id,
                raw_url,
                canonical_url,
                title_hash,
                raw_title,
                title_vi,
                summary_vi,
                broad_category,
                json.dumps(matched_watch_slugs, ensure_ascii=False),
                relevance_score,
                importance_score,
                delivery_status,
                rule_action,
                rule_reason,
                rule_stage,
                utc_now_iso(),
            ),
        )
        await self.db.conn.commit()
        if upsert:
            row_cur = await self.db.conn.execute(
                "SELECT id FROM posts WHERE source_id = ? AND external_id = ?",
                (source_id, external_id),
            )
            row = await row_cur.fetchone()
            return int(row["id"]) if row else None
        if cursor.rowcount == 0:
            return None
        return cursor.lastrowid

    async def update_delivery(self, post_id: int, delivery_status: str) -> None:
        await self.db.conn.execute(
            "UPDATE posts SET delivery_status = ? WHERE id = ?",
            (delivery_status, post_id),
        )
        await self.db.conn.commit()

    async def get_by_id(self, post_id: int) -> PostRecord | None:
        cursor = await self.db.conn.execute(
            """
            SELECT p.*, COALESCE(NULLIF(s.title, ''), s.identifier) AS source_name
            FROM posts p
            LEFT JOIN sources s ON s.id = p.source_id
            WHERE p.id = ?
            """,
            (post_id,),
        )
        row = await cursor.fetchone()
        return _row_to_post(row) if row else None

    async def get_unsent_digest_posts(self, limit: int = 15) -> list[PostRecord]:
        cursor = await self.db.conn.execute(
            """
            SELECT p.*, COALESCE(NULLIF(s.title, ''), s.identifier) AS source_name
            FROM posts p
            LEFT JOIN sources s ON s.id = p.source_id
            WHERE p.delivery_status = 'queued_digest' AND p.digest_sent_at IS NULL
            ORDER BY p.relevance_score DESC, p.importance_score DESC, p.id DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = await cursor.fetchall()
        return [_row_to_post(row) for row in rows]

    async def mark_digest_sent(self, post_ids: list[int]) -> None:
        if not post_ids:
            return
        placeholders = ",".join("?" for _ in post_ids)
        now = utc_now_iso()
        await self.db.conn.execute(
            f"""
            UPDATE posts
            SET delivery_status = 'sent', digest_sent_at = ?
            WHERE id IN ({placeholders})
            """,
            [now, *post_ids],
        )
        await self.db.conn.commit()

    async def get_stats_24h(self) -> dict[str, int]:
        cutoff = (now_utc7() - timedelta(hours=24)).isoformat()
        cursor = await self.db.conn.execute(
            """
            SELECT delivery_status, COUNT(*) AS cnt
            FROM posts
            WHERE datetime(created_at) >= datetime(?) AND delivery_status != 'cold_start'
            GROUP BY delivery_status
            """,
            (cutoff,),
        )
        rows = await cursor.fetchall()
        return {row["delivery_status"]: row["cnt"] for row in rows}

    async def get_rule_stats(
        self, *, hours: int = 24, min_score: int = 7
    ) -> dict[str, Any]:
        """Summarize pre-AI rule-filter decisions and shadow-mode misses."""
        cutoff = (now_utc7() - timedelta(hours=hours)).isoformat()
        cur = await self.db.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN rule_action = 'pass' THEN 1 ELSE 0 END) AS passed,
                SUM(CASE WHEN rule_action = 'drop' THEN 1 ELSE 0 END) AS dropped,
                SUM(CASE WHEN rule_action = 'shadow_drop' THEN 1 ELSE 0 END) AS shadow_dropped,
                SUM(
                    CASE WHEN rule_action = 'shadow_drop'
                          AND (delivery_status IN ('sent', 'queued_digest') OR relevance_score >= ?)
                    THEN 1 ELSE 0 END
                ) AS shadow_misses,
                SUM(
                    CASE WHEN delivery_status IN ('sent', 'queued_digest') OR relevance_score >= ?
                    THEN 1 ELSE 0 END
                ) AS high_value_total
            FROM posts
            WHERE datetime(created_at) >= datetime(?)
              AND delivery_status != 'cold_start'
              AND rule_action != ''
              AND rule_stage != 'batch_triage'
            """,
            (min_score, min_score, cutoff),
        )
        agg = await cur.fetchone()
        reason_cur = await self.db.conn.execute(
            """
            SELECT rule_action, rule_reason, COUNT(*) AS cnt
            FROM posts
            WHERE datetime(created_at) >= datetime(?)
              AND delivery_status != 'cold_start'
              AND rule_action IN ('drop', 'shadow_drop')
              AND rule_stage != 'batch_triage'
            GROUP BY rule_action, rule_reason
            ORDER BY cnt DESC
            LIMIT 8
            """,
            (cutoff,),
        )
        reasons = [dict(r) for r in await reason_cur.fetchall()]
        return {
            "total": int((agg["total"] if agg else 0) or 0),
            "passed": int((agg["passed"] if agg else 0) or 0),
            "dropped": int((agg["dropped"] if agg else 0) or 0),
            "shadow_dropped": int((agg["shadow_dropped"] if agg else 0) or 0),
            "shadow_misses": int((agg["shadow_misses"] if agg else 0) or 0),
            "high_value_total": int((agg["high_value_total"] if agg else 0) or 0),
            "by_reason": reasons,
        }

    async def get_triage_stats(
        self, *, hours: int = 24, min_score: int = 7
    ) -> dict[str, int]:
        """Summarize Stage-1 batch triage drops and shadow disagreements."""
        cutoff = (now_utc7() - timedelta(hours=hours)).isoformat()
        cur = await self.db.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN rule_action = 'drop' THEN 1 ELSE 0 END) AS dropped,
                SUM(CASE WHEN rule_action = 'shadow_drop' THEN 1 ELSE 0 END) AS shadow_dropped,
                SUM(
                    CASE WHEN rule_action = 'shadow_drop'
                          AND (delivery_status IN ('sent', 'queued_digest') OR relevance_score >= ?)
                    THEN 1 ELSE 0 END
                ) AS shadow_misses
            FROM posts
            WHERE datetime(created_at) >= datetime(?)
              AND delivery_status != 'cold_start'
              AND rule_stage = 'batch_triage'
            """,
            (min_score, cutoff),
        )
        row = await cur.fetchone()
        return {
            "total": int((row["total"] if row else 0) or 0),
            "dropped": int((row["dropped"] if row else 0) or 0),
            "shadow_dropped": int((row["shadow_dropped"] if row else 0) or 0),
            "shadow_misses": int((row["shadow_misses"] if row else 0) or 0),
        }

    async def get_shadow_misses(
        self, *, hours: int = 168, limit: int = 10, min_score: int = 7
    ) -> list[dict[str, Any]]:
        """Return recent posts flagged `shadow_drop` that AI scored high or delivered."""
        cutoff = (now_utc7() - timedelta(hours=hours)).isoformat()
        cur = await self.db.conn.execute(
            """
            SELECT
                p.id,
                COALESCE(NULLIF(s.title, ''), s.identifier, '-') AS source_name,
                p.raw_title,
                p.title_vi,
                p.relevance_score,
                p.delivery_status,
                p.matched_watch_slugs,
                p.rule_reason,
                p.created_at
            FROM posts p
            LEFT JOIN sources s ON s.id = p.source_id
            WHERE datetime(p.created_at) >= datetime(?)
              AND p.rule_action = 'shadow_drop'
              AND (p.delivery_status IN ('sent', 'queued_digest') OR p.relevance_score >= ?)
            ORDER BY p.id DESC
            LIMIT ?
            """,
            (cutoff, min_score, max(1, min(30, limit))),
        )
        return [dict(r) for r in await cur.fetchall()]
