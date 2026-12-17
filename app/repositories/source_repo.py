"""Repository and smart input parser for monitored sources (Telegram, Reddit, RSS)."""

from dataclasses import dataclass
import re
from urllib.parse import parse_qs, quote_plus, urlparse

from app.models.database import Database, utc_now_iso
from app.models.schemas import SourceRecord, SourceType

_TG_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_REDDIT_SHORTHAND_RE = re.compile(
    r"^(?:https?://(?:www\.|old\.)?reddit\.com)?/?r/([A-Za-z0-9_+]+)(?:/(?:new|hot|top))?(?:\.rss|/)?(?:\?q=([^\s]+))?$"
)
_FB_RESERVED_PATHS = frozenset(
    {
        "watch",
        "reel",
        "reels",
        "events",
        "marketplace",
        "login",
        "sharer",
        "share",
        "photo",
        "photos",
        "posts",
        "story.php",
        "permalink.php",
        "profile.php",
        "groups",
        "search",
        "gaming",
        "notifications",
        "messages",
        "friends",
        "bookmarks",
        "pages",
        "help",
        "privacy",
        "policies",
    }
)


def _map_social_url_to_rsshub(url: str, rsshub_base_url: str) -> "ParsedSource | None":
    """Translate public Facebook/LinkedIn URLs into local RSSHub feed routes when configured."""
    base = (rsshub_base_url or "").strip().rstrip("/")
    if not base:
        return None
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    for prefix in ("www.", "m.", "mobile.", "web."):
        if host.startswith(prefix):
            host = host[len(prefix) :]

    segs = [s for s in parsed.path.split("/") if s]
    if host in {"facebook.com", "fb.com"}:
        if len(segs) >= 2 and segs[0].lower() == "groups":
            group_id = segs[1]
            return ParsedSource("rss", f"{base}/facebook/group/{group_id}", f"FB Group: {group_id}")
        if segs and segs[0].lower() == "profile.php":
            uid = parse_qs(parsed.query).get("id", [""])[0].strip()
            if uid.isdigit():
                return ParsedSource("rss", f"{base}/facebook/page/{uid}", f"FB Page: {uid}")
        if len(segs) >= 3 and segs[0].lower() == "people" and segs[2].isdigit():
            return ParsedSource("rss", f"{base}/facebook/page/{segs[2]}", f"FB Page: {segs[1]}")
        if len(segs) >= 1 and segs[0].lower() not in _FB_RESERVED_PATHS:
            page_id = segs[0]
            return ParsedSource("rss", f"{base}/facebook/page/{page_id}", f"FB Page: {page_id}")

    if host == "linkedin.com":
        if len(segs) >= 2 and segs[0].lower() == "company":
            company_id = segs[1]
            return ParsedSource(
                "rss",
                f"{base}/linkedin/company/{company_id}/posts",
                f"LinkedIn: {company_id}",
            )

    return None


@dataclass(slots=True)
class ParsedSource:
    """Normalized source definition parsed from user input."""

    source_type: SourceType
    identifier: str
    title: str


def parse_source_input(raw_input: str, rsshub_base_url: str = "") -> ParsedSource:
    """Detect Telegram channel, Reddit subreddit/search, social URL via RSSHub, or RSS/Website URL.

    Supported formats:
    - Telegram: `@channel`, `https://t.me/channel`, `t.me/channel`, `-1001234567890`
    - Reddit: `r/vps`, `r/vps+selfhosted | free OR promo`, `https://reddit.com/r/vps/`
    - Facebook / LinkedIn (when RSSHub configured): `https://www.facebook.com/<page>`, `https://www.facebook.com/groups/<id>`, `https://www.linkedin.com/company/<id>`
    - RSS / Web: `https://lowendbox.com/feed/`, `https://lowendbox.com`
    """
    text = raw_input.strip()
    if not text:
        raise ValueError("Nguon khong duoc de trong.")

    # Reddit shorthand with optional `| query` filter, e.g. `r/vps+selfhosted | free OR promo`
    if "|" in text and ("r/" in text.lower() or "reddit.com" in text.lower()):
        left, query_part = text.split("|", 1)
        left = left.strip()
        query = query_part.strip()
        match = _REDDIT_SHORTHAND_RE.match(left)
        if not match or not query:
            raise ValueError(f"Cu phap Reddit kem bo loc khong hop le: {text}")
        subs = match.group(1)
        encoded_q = quote_plus(query)
        rss_url = (
            f"https://www.reddit.com/r/{subs}/search.rss"
            f"?q={encoded_q}&restrict_sr=1&sort=new"
        )
        return ParsedSource("reddit", rss_url, f"r/{subs} (filtered)")

    # Telegram numeric channel ID (-100...)
    if re.fullmatch(r"-100\d{5,}", text):
        return ParsedSource("telegram", text, f"TG {text}")

    # Telegram @username
    if text.startswith("@"):
        username = text[1:].strip()
        if not _TG_USERNAME_RE.match(username):
            raise ValueError(f"Username Telegram khong hop le: {text}")
        return ParsedSource("telegram", f"@{username.lower()}", f"@{username}")

    # Telegram t.me link
    tg_url_match = re.match(
        r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)?/?$",
        text,
        re.IGNORECASE,
    )
    if tg_url_match:
        username = tg_url_match.group(1)
        return ParsedSource("telegram", f"@{username.lower()}", f"@{username}")

    # Direct Reddit RSS / Search URL (preserve query params if already .rss)
    parsed_url = urlparse(text if "://" in text else f"https://{text}")
    if parsed_url.netloc.lower().endswith("reddit.com"):
        full_reddit_url = text if text.startswith(("http://", "https://")) else f"https://{text}"
        if ".rss" in parsed_url.path:
            clean_url = full_reddit_url.replace("://reddit.com", "://www.reddit.com")
            title_part = parsed_url.path.strip("/").split("/")[1] if "/r/" in parsed_url.path else "Reddit"
            return ParsedSource("reddit", clean_url, f"r/{title_part}")

    # Reddit shorthand or subreddit web link
    reddit_match = _REDDIT_SHORTHAND_RE.match(text)
    if reddit_match:
        subs = reddit_match.group(1)
        raw_q = reddit_match.group(2)
        if raw_q:
            rss_url = (
                f"https://www.reddit.com/r/{subs}/search.rss"
                f"?q={raw_q}&restrict_sr=1&sort=new"
            )
            return ParsedSource("reddit", rss_url, f"r/{subs} (filtered)")
        rss_url = f"https://www.reddit.com/r/{subs}/new/.rss"
        return ParsedSource("reddit", rss_url, f"r/{subs}")

    # General HTTP(S) RSS or Website URL (mapping social URLs to RSSHub when configured)
    if text.startswith(("http://", "https://")):
        mapped = _map_social_url_to_rsshub(text, rsshub_base_url)
        if mapped is not None:
            return mapped
        parsed = urlparse(text)
        host = (parsed.hostname or "").lower()
        if not parsed.netloc or ("." not in parsed.netloc and host != "localhost"):
            raise ValueError(f"URL khong hop le: {text}")
        return ParsedSource("rss", text, parsed.netloc)

    # Bare domain without scheme (e.g., lowendbox.com/feed/ or m.facebook.com/page)
    if " " not in text and "." in text and not text.startswith("."):
        candidate = f"https://{text}"
        mapped = _map_social_url_to_rsshub(candidate, rsshub_base_url)
        if mapped is not None:
            return mapped
        parsed = urlparse(candidate)
        if parsed.netloc and "." in parsed.netloc:
            return ParsedSource("rss", candidate, parsed.netloc)

    raise ValueError(
        "Khong nhan dien duoc dinh dang nguon. Ho tro: @kenh_tg, t.me/kenh, r/subreddit, hoac URL https://..."
    )


def _row_to_source(row) -> SourceRecord:
    keys = set(row.keys())
    return SourceRecord(
        id=row["id"],
        type=row["type"],
        identifier=row["identifier"],
        title=row["title"] or row["identifier"],
        poll_interval_min=row["poll_interval_min"],
        last_etag=row["last_etag"],
        last_modified=row["last_modified"],
        last_polled_at=row["last_polled_at"],
        last_error=row["last_error"],
        enabled=bool(row["enabled"]),
        created_at=row["created_at"],
        priority=(
            int(row["priority"])
            if "priority" in keys and row["priority"] is not None
            else 1
        ),
        preferred_thread_id=(
            row["preferred_thread_id"] if "preferred_thread_id" in keys else None
        ),
        preferred_label=(
            str(row["preferred_label"] or "") if "preferred_label" in keys else ""
        ),
    )


class SourceRepository:
    """CRUD and polling state management for sources."""

    def __init__(self, db: Database) -> None:
        self.db = db

    async def list_sources(
        self,
        source_type: SourceType | None = None,
        enabled_only: bool = False,
    ) -> list[SourceRecord]:
        clauses: list[str] = []
        params: list = []
        if source_type is not None:
            clauses.append("type = ?")
            params.append(source_type)
        if enabled_only:
            clauses.append("enabled = 1")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cursor = await self.db.conn.execute(
            f"SELECT * FROM sources {where} ORDER BY id ASC",
            params,
        )
        rows = await cursor.fetchall()
        return [_row_to_source(row) for row in rows]

    async def get_by_id(self, source_id: int) -> SourceRecord | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM sources WHERE id = ?", (source_id,)
        )
        row = await cursor.fetchone()
        return _row_to_source(row) if row else None

    async def get_by_identifier(
        self, source_type: SourceType, identifier: str
    ) -> SourceRecord | None:
        cursor = await self.db.conn.execute(
            "SELECT * FROM sources WHERE type = ? AND LOWER(identifier) = LOWER(?)",
            (source_type, identifier.strip()),
        )
        row = await cursor.fetchone()
        return _row_to_source(row) if row else None

    async def add_source(
        self,
        source_type: SourceType,
        identifier: str,
        title: str = "",
        poll_interval_min: int = 10,
        enabled: bool = True,
    ) -> tuple[SourceRecord, bool]:
        """Insert a source or return existing one. Returns (record, created_bool)."""
        clean_id = identifier.strip()
        if source_type == "telegram" and clean_id.startswith("@"):
            clean_id = clean_id.lower()

        existing = await self.get_by_identifier(source_type, clean_id)
        if existing is not None:
            if not existing.enabled and enabled:
                await self.set_enabled(existing.id, True)
                refreshed = await self.get_by_id(existing.id)
                assert refreshed is not None
                return refreshed, False
            return existing, False

        cursor = await self.db.conn.execute(
            """
            INSERT INTO sources(type, identifier, title, poll_interval_min, enabled, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                source_type,
                clean_id,
                title.strip() or clean_id,
                poll_interval_min,
                1 if enabled else 0,
                utc_now_iso(),
            ),
        )
        await self.db.conn.commit()
        created = await self.get_by_id(cursor.lastrowid)
        assert created is not None
        return created, True

    async def toggle_enabled(self, source_id: int) -> SourceRecord | None:
        source = await self.get_by_id(source_id)
        if source is None:
            return None
        return await self.set_enabled(source_id, not source.enabled)

    async def set_enabled(self, source_id: int, enabled: bool) -> SourceRecord | None:
        await self.db.conn.execute(
            "UPDATE sources SET enabled = ? WHERE id = ?",
            (1 if enabled else 0, source_id),
        )
        await self.db.conn.commit()
        return await self.get_by_id(source_id)

    async def delete_source(self, source_id: int) -> bool:
        cursor = await self.db.conn.execute(
            "DELETE FROM sources WHERE id = ?", (source_id,)
        )
        await self.db.conn.commit()
        return cursor.rowcount > 0

    async def update_poll_state(
        self,
        source_id: int,
        etag: str | None = None,
        modified: str | None = None,
        error: str | None = None,
        polled_at: str | None = None,
        keep_unpolled: bool = False,
    ) -> None:
        if keep_unpolled:
            await self.db.conn.execute(
                "UPDATE sources SET last_error = ? WHERE id = ?",
                (error, source_id),
            )
            await self.db.conn.commit()
            return

        timestamp = polled_at or utc_now_iso()
        await self.db.conn.execute(
            """
            UPDATE sources
            SET last_etag = COALESCE(?, last_etag),
                last_modified = COALESCE(?, last_modified),
                last_polled_at = ?,
                last_error = ?
            WHERE id = ?
            """,
            (etag, modified, timestamp, error, source_id),
        )
        await self.db.conn.commit()

    async def set_priority(
        self,
        source_id: int,
        priority: int,
        poll_interval_min: int | None = None,
    ) -> SourceRecord | None:
        """Update scan priority (0=low, 1=normal, 2=high) and optional interval."""
        clamped = max(0, min(2, int(priority)))
        if poll_interval_min is not None:
            await self.db.conn.execute(
                "UPDATE sources SET priority = ?, poll_interval_min = ? WHERE id = ?",
                (clamped, max(1, int(poll_interval_min)), source_id),
            )
        else:
            await self.db.conn.execute(
                "UPDATE sources SET priority = ? WHERE id = ?",
                (clamped, source_id),
            )
        await self.db.conn.commit()
        return await self.get_by_id(source_id)

    async def set_preferred_topic(
        self,
        source_id: int,
        thread_id: int | None,
        label: str = "",
        boost_priority: bool = True,
    ) -> SourceRecord | None:
        """Bind or unbind a source's preferred destination Topic thread_id."""
        src = await self.get_by_id(source_id)
        if src is None:
            return None
        if thread_id is None:
            await self.db.conn.execute(
                "UPDATE sources SET preferred_thread_id = NULL, preferred_label = '' WHERE id = ?",
                (source_id,),
            )
        else:
            new_priority = 2 if (boost_priority and src.priority < 2) else src.priority
            new_interval = min(src.poll_interval_min, 10) if boost_priority else src.poll_interval_min
            await self.db.conn.execute(
                """
                UPDATE sources
                SET preferred_thread_id = ?, preferred_label = ?, priority = ?, poll_interval_min = ?
                WHERE id = ?
                """,
                (thread_id, label.strip(), new_priority, new_interval, source_id),
            )
        await self.db.conn.commit()
        return await self.get_by_id(source_id)

    async def list_by_preferred_thread(self, thread_id: int) -> list[SourceRecord]:
        """Return all sources currently assigned preferentially to a Topic thread."""
        cursor = await self.db.conn.execute(
            "SELECT * FROM sources WHERE preferred_thread_id = ? ORDER BY id ASC",
            (thread_id,),
        )
        rows = await cursor.fetchall()
        return [_row_to_source(row) for row in rows]
