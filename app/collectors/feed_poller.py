"""Polling collector for RSS/Atom feeds, Reddit RSS, and public Telegram web previews."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import hashlib
import html
from pathlib import Path
import re
from time import monotonic
from typing import Any
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse

from bs4 import BeautifulSoup
import feedparser
import httpx
from loguru import logger

from app.collectors.content_extractor import html_to_clean_text
from app.config import Settings
from app.models.schemas import RawPost, SourceRecord
from app.pipeline.rule_filter import count_non_url_alnum_cjk
from app.repositories.post_repo import PostRepository
from app.repositories.source_repo import SourceRepository
from app.time_utils import TZ_UTC7, now_utc7, to_utc7


def _parse_entry_datetime(entry) -> datetime:
    struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if struct is not None:
        try:
            return datetime(*struct[:6], tzinfo=timezone.utc).astimezone(TZ_UTC7)
        except Exception:
            pass
    return now_utc7()


def _entry_external_id(entry) -> str:
    raw_id = entry.get("id") or entry.get("guid") or entry.get("link") or ""
    return str(raw_id).strip()[:500]


_BROWSER_RSS_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
}

_ENTRY_SKIP_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg")
_BG_IMAGE_URL_RE = re.compile(
    r"background-image\s*:\s*url\(\s*['\"]?([^'\"\)]+)['\"]?\s*\)",
    re.IGNORECASE,
)
_SKIP_HTML_IMAGE_HINTS = ("emoji", "rsrc.php", "1x1", "pixel", "spacer", "/images/emoji")
_MAX_WEB_IMAGE_BYTES = 5 * 1024 * 1024


def _extract_tg_photo_urls(node: Any, *, limit: int = 2) -> list[str]:
    """Extract photo URLs from public Telegram `.tgme_widget_message_photo_wrap` style tags."""
    if node is None or limit <= 0:
        return []
    urls: list[str] = []
    for photo_el in node.select(".tgme_widget_message_photo_wrap"):
        style = str(photo_el.get("style") or "")
        for raw_match in _BG_IMAGE_URL_RE.findall(style):
            candidate = html.unescape(raw_match).strip()
            if not candidate.startswith(("http://", "https://")):
                continue
            if candidate not in urls:
                urls.append(candidate)
                if len(urls) >= limit:
                    return urls
    return urls


def _extract_html_image_urls(
    raw_html_blocks: list[str], *, base_url: str = "", limit: int = 2
) -> list[str]:
    """Extract substantive <img src> URLs from RSSHub/HTML post bodies, skipping icons/emojis."""
    if not raw_html_blocks or limit <= 0:
        return []
    urls: list[str] = []
    for raw_html in raw_html_blocks:
        soup = BeautifulSoup(raw_html, "html.parser")
        for img in soup.find_all("img"):
            raw_src = str(img.get("src") or img.get("data-src") or "").strip()
            if not raw_src:
                continue
            candidate = html.unescape(urljoin(base_url, raw_src)) if base_url else html.unescape(raw_src)
            if not candidate.startswith(("http://", "https://")):
                continue
            lower_c = candidate.lower()
            if lower_c.endswith((".svg", ".gif", ".ico")) or any(
                h in lower_c for h in _SKIP_HTML_IMAGE_HINTS
            ):
                continue
            too_small = False
            for dim_attr in ("width", "height"):
                val = str(img.get(dim_attr) or "").strip()
                if val.isdigit() and int(val) < 80:
                    too_small = True
                    break
            if too_small:
                continue
            if candidate not in urls:
                urls.append(candidate)
                if len(urls) >= limit:
                    return urls
    return urls


def _normalize_entry_href(raw_href: str) -> str:
    """Clean outbound hrefs and unwrap l.facebook.com/l.php redirects."""
    href = (raw_href or "").strip()
    if not href.startswith(("http://", "https://")):
        return ""
    parsed = urlparse(href)
    host = (parsed.hostname or "").lower()
    if host in {"l.facebook.com", "lm.facebook.com"} and parsed.path.rstrip("/") == "/l.php":
        target = parse_qs(parsed.query).get("u", [""])[0].strip()
        if not target.startswith(("http://", "https://")):
            return ""
        href = target
        parsed = urlparse(href)
        host = (parsed.hostname or "").lower()
    path_lower = parsed.path.lower()
    if (host == "facebook.com" or host.endswith(".facebook.com")) and (
        path_lower.startswith("/hashtag") or path_lower.startswith("/photo")
    ):
        return ""
    if path_lower.endswith(_ENTRY_SKIP_IMAGE_EXTS):
        return ""
    return href


def _extract_entry_text_and_html(entry) -> tuple[str, list[str]]:
    contents = entry.get("content") or []
    raw_html_blocks: list[str] = []
    parts: list[str] = []
    for block in contents:
        val = block.get("value") if isinstance(block, dict) else getattr(block, "value", "")
        if val:
            raw_str = str(val)
            raw_html_blocks.append(raw_str)
            parts.append(html_to_clean_text(raw_str))
    if not parts and entry.get("summary"):
        raw_str = str(entry.get("summary"))
        raw_html_blocks.append(raw_str)
        parts.append(html_to_clean_text(raw_str))

    body_text = "\n\n".join(p for p in parts if p).strip()
    extra_links: list[str] = []
    for raw_html in raw_html_blocks:
        if len(extra_links) >= 5:
            break
        soup = BeautifulSoup(raw_html, "html.parser")
        for anchor in soup.find_all("a", href=True):
            href = _normalize_entry_href(str(anchor["href"]))
            if not href or href in body_text or href in extra_links:
                continue
            extra_links.append(href)
            if len(extra_links) >= 5:
                break

    if extra_links:
        link_block = "\n".join(extra_links)
        return f"{body_text}\n{link_block}".strip(), raw_html_blocks
    return body_text, raw_html_blocks


def _extract_entry_text(entry) -> str:
    return _extract_entry_text_and_html(entry)[0]


def _is_reddit_source(source: SourceRecord) -> bool:
    if source.type == "reddit":
        return True
    host = urlparse(source.identifier).netloc.lower()
    return host == "reddit.com" or host.endswith(".reddit.com")


class FeedPoller:
    """Polls enabled RSS, Reddit, and public Telegram web sources with Cold Start protection."""

    def __init__(
        self,
        source_repo: SourceRepository,
        post_repo: PostRepository,
        queue: asyncio.Queue[RawPost],
        settings: Settings,
        client: httpx.AsyncClient | None = None,
        is_userbot_running: Callable[[], bool] | None = None,
    ) -> None:
        self.source_repo = source_repo
        self.post_repo = post_repo
        self.queue = queue
        self.settings = settings
        self._client = client
        self._owns_client = client is None
        self._is_userbot_running = is_userbot_running
        self._reddit_lock = asyncio.Lock()
        self._last_reddit_fetch_mono = 0.0
        self._gnews_lock = asyncio.Lock()
        self._last_gnews_fetch_mono = 0.0

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)
            self._owns_client = True
        return self._client

    async def _download_post_images(
        self, urls: list[str], *, prefix: str, max_images: int = 2
    ) -> list[str]:
        """Download up to max_images web images (<=5MB, 10s timeout) into tmp_media_dir."""
        if not (self.settings.ocr_enabled and self.settings.ocr_download_web_images):
            return []
        if not urls or max_images <= 0:
            return []

        media_dir = Path(self.settings.tmp_media_dir).resolve()
        media_dir.mkdir(parents=True, exist_ok=True)
        safe_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "_", prefix).strip("_")[:50] or "webimg"
        client = self._get_client()
        saved_paths: list[str] = []

        for idx, url in enumerate(urls[:max_images]):
            try:
                async with client.stream(
                    "GET",
                    url,
                    headers={"User-Agent": _BROWSER_RSS_HEADERS["User-Agent"]},
                    timeout=10.0,
                ) as resp:
                    if resp.status_code != 200:
                        continue
                    ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if "svg" in ctype or "gif" in ctype:
                        continue
                    raw_cl = resp.headers.get("content-length")
                    if raw_cl and raw_cl.isdigit() and int(raw_cl) > _MAX_WEB_IMAGE_BYTES:
                        continue

                    chunks: list[bytes] = []
                    total_bytes = 0
                    oversize = False
                    async for chunk in resp.aiter_bytes():
                        total_bytes += len(chunk)
                        if total_bytes > _MAX_WEB_IMAGE_BYTES:
                            oversize = True
                            break
                        chunks.append(chunk)
                    if oversize or not chunks:
                        continue
                    data = b"".join(chunks)

                is_jpeg = data.startswith(b"\xff\xd8\xff")
                is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
                is_webp = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
                has_img_header = ctype.startswith("image/")
                if not (has_img_header or is_jpeg or is_png or is_webp):
                    continue

                if is_png or ctype == "image/png":
                    ext = ".png"
                elif is_webp or ctype == "image/webp":
                    ext = ".webp"
                else:
                    ext = ".jpg"

                digest = hashlib.sha1(url.encode("utf-8", errors="ignore")).hexdigest()[:8]
                dest = media_dir / f"{safe_prefix}_{idx}_{digest}{ext}"
                dest.write_bytes(data)
                saved_paths.append(str(dest))
            except Exception as exc:
                logger.debug("Download web image failed ({}): {}", url[:80], exc)
        return saved_paths

    async def close(self) -> None:
        """Close owned HTTP client."""
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    async def _respect_rate_limit(
        self, lock: asyncio.Lock, last_attr: str, min_interval_sec: float
    ) -> None:
        async with lock:
            now = monotonic()
            last_fetch = float(getattr(self, last_attr, 0.0))
            elapsed = now - last_fetch
            if last_fetch > 0 and elapsed < min_interval_sec:
                await asyncio.sleep(min_interval_sec - elapsed)
            setattr(self, last_attr, monotonic())

    async def _respect_reddit_rate_limit(self) -> None:
        await self._respect_rate_limit(self._reddit_lock, "_last_reddit_fetch_mono", 3.0)

    async def _respect_gnews_rate_limit(self) -> None:
        await self._respect_rate_limit(self._gnews_lock, "_last_gnews_fetch_mono", 2.5)

    async def poll_due_sources(self) -> int:
        """Poll all due RSS/Reddit sources, plus public Telegram channels if Userbot is offline."""
        now = now_utc7()
        total_enqueued = 0
        types_to_poll: list[str] = ["rss", "reddit"]
        if self._is_userbot_running is None or not self._is_userbot_running():
            types_to_poll.append("telegram")

        for src_type in types_to_poll:
            sources = await self.source_repo.list_sources(
                source_type=src_type, enabled_only=True  # type: ignore[arg-type]
            )
            sources.sort(key=lambda s: (-s.priority, s.id))
            for source in sources:
                if src_type == "telegram" and not source.identifier.startswith("@"):
                    continue
                if self._is_due(source, now):
                    total_enqueued += await self.poll_source(source)
        return total_enqueued

    async def poll_sources_batch(self, sources: list[SourceRecord]) -> tuple[int, int]:
        """Manually scan a list of pollable sources immediately (bypassing schedule & HTTP cache)."""
        scanned = 0
        enqueued = 0
        for source in sorted(sources, key=lambda s: (-s.priority, s.id)):
            if not source.enabled:
                continue
            if source.type == "telegram" and (
                not source.identifier.startswith("@")
                or (self._is_userbot_running is not None and self._is_userbot_running())
            ):
                continue
            scanned += 1
            enqueued += await self.poll_source(source, force_scan=True)
        return scanned, enqueued

    def _is_due(self, source: SourceRecord, now: datetime) -> bool:
        if not source.last_polled_at:
            return True
        last_dt = to_utc7(source.last_polled_at)
        if last_dt is None:
            return True
        return now - last_dt >= timedelta(minutes=source.poll_interval_min)

    async def poll_source(
        self,
        source: SourceRecord,
        force_latest: int = 0,
        notify_chat_id: int | None = None,
        force_scan: bool = False,
    ) -> int:
        """Fetch and enqueue new entries for one source.

        When `source.last_polled_at` is None and `force_latest == 0`, runs Cold Start
        protection: marks existing feed entries as seen without flooding Telegram.
        """
        if source.type == "telegram":
            if not source.identifier.startswith("@"):
                return 0
            return await self._poll_telegram_web(
                source,
                force_latest=force_latest,
                notify_chat_id=notify_chat_id,
                force_scan=force_scan,
            )

        lower_ident = source.identifier.lower()
        if "hn.algolia.com/api/" in lower_ident or "hnrss.org/" in lower_ident:
            return await self._poll_hn_algolia(
                source,
                force_latest=force_latest,
                notify_chat_id=notify_chat_id,
                force_scan=force_scan,
            )

        client = self._get_client()
        is_reddit = _is_reddit_source(source)
        headers: dict[str, str] = (
            {"User-Agent": self.settings.reddit_user_agent}
            if is_reddit
            else dict(_BROWSER_RSS_HEADERS)
        )
        if force_latest == 0 and not force_scan:
            if source.last_etag:
                headers["If-None-Match"] = source.last_etag
            if source.last_modified:
                headers["If-Modified-Since"] = source.last_modified

        if is_reddit:
            await self._respect_reddit_rate_limit()

        parsed_src_url = urlparse(source.identifier)
        is_gnews = (parsed_src_url.hostname or "").lower() == "news.google.com"
        if is_gnews:
            await self._respect_gnews_rate_limit()
        rsshub_base = (self.settings.rsshub_base_url or "").strip().rstrip("/").lower()
        is_rsshub = (parsed_src_url.hostname or "").lower() in {"127.0.0.1", "localhost"} or (
            bool(rsshub_base) and source.identifier.strip().lower().startswith(rsshub_base)
        )
        req_timeout = 12.0 if is_reddit else (45.0 if is_rsshub else 30.0)

        try:
            resp = await client.get(
                source.identifier,
                headers=headers,
                timeout=req_timeout,
            )
            if resp.status_code == 304:
                await self.source_repo.update_poll_state(source.id, error=None)
                return 0
            if is_reddit and resp.status_code in (403, 404, 429):
                logger.info(
                    "Reddit returned HTTP {} for '{}'; using ArcticShift fallback",
                    resp.status_code,
                    source.title,
                )
                return await self._poll_reddit_arctic_shift(
                    source,
                    force_latest=force_latest,
                    notify_chat_id=notify_chat_id,
                    force_scan=force_scan,
                )
            resp.raise_for_status()
        except Exception as exc:
            if is_reddit:
                logger.info(
                    "Reddit direct error ({}) for '{}'; trying ArcticShift fallback",
                    type(exc).__name__,
                    source.title,
                )
                return await self._poll_reddit_arctic_shift(
                    source,
                    force_latest=force_latest,
                    notify_chat_id=notify_chat_id,
                    force_scan=force_scan,
                )
            err_msg = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("Failed polling {} ({}): {}", source.title, source.identifier, err_msg)
            await self.source_repo.update_poll_state(
                source.id,
                error=err_msg,
                keep_unpolled=(source.last_polled_at is None),
            )
            return 0

        parsed = await asyncio.to_thread(feedparser.parse, resp.text)
        entries = getattr(parsed, "entries", None) or []
        new_etag = resp.headers.get("etag")
        new_modified = resp.headers.get("last-modified")

        # Cold Start guard on first poll of a newly added feed
        if source.last_polled_at is None and force_latest == 0:
            ext_ids = [_entry_external_id(e) for e in entries]
            marked = await self.post_repo.mark_seen_cold_start(source.id, ext_ids)
            await self.source_repo.update_poll_state(
                source.id, etag=new_etag, modified=new_modified, error=None
            )
            logger.info(
                "Cold-start baseline set for '{}' ({} entries marked seen)",
                source.title,
                marked,
            )
            return 0

        candidate_entries = list(entries[:force_latest]) if force_latest > 0 else list(entries[:30])
        candidate_entries.reverse()  # oldest first so posts arrive chronologically

        eff_priority = max(source.priority, 2) if (force_scan or force_latest > 0) else source.priority
        enqueued = 0
        for entry in candidate_entries:
            ext_id = _entry_external_id(entry)
            if not ext_id:
                continue
            if force_latest == 0 and await self.post_repo.is_seen(source.id, ext_id):
                continue

            title = str(entry.get("title") or "").strip()
            content, raw_html_blocks = _extract_entry_text_and_html(entry)
            link = str(entry.get("link") or "").strip()

            media_paths: list[str] = []
            if (
                is_rsshub
                and self.settings.ocr_enabled
                and self.settings.ocr_download_web_images
                and count_non_url_alnum_cjk(f"{title}\n{content}") < self.settings.ocr_trigger_max_text_chars
            ):
                img_urls = _extract_html_image_urls(
                    raw_html_blocks,
                    base_url=link or source.identifier,
                    limit=self.settings.ocr_max_images_per_post,
                )
                if img_urls:
                    media_paths = await self._download_post_images(
                        img_urls,
                        prefix=f"rss_{source.id}_{hashlib.sha1(ext_id.encode('utf-8', errors='ignore')).hexdigest()[:8]}",
                        max_images=self.settings.ocr_max_images_per_post,
                    )

            raw_post = RawPost(
                source_id=source.id,
                source_type=source.type,
                source_name=source.title or source.identifier,
                external_id=ext_id,
                title=title,
                content=content,
                url=link,
                media_paths=media_paths,
                published_at=_parse_entry_datetime(entry),
                force_reprocess=(force_latest > 0),
                notify_chat_id=notify_chat_id if force_latest > 0 else None,
                priority=eff_priority,
                preferred_thread_id=source.preferred_thread_id,
            )
            await self.queue.put(raw_post)
            enqueued += 1

        await self.source_repo.update_poll_state(
            source.id, etag=new_etag, modified=new_modified, error=None
        )
        if enqueued:
            logger.info("Polled '{}' -> {} new candidate post(s)", source.title, enqueued)
        return enqueued

    async def _poll_telegram_web(
        self,
        source: SourceRecord,
        force_latest: int = 0,
        notify_chat_id: int | None = None,
        force_scan: bool = False,
    ) -> int:
        """Poll a public Telegram channel via its https://t.me/s/<username> preview page."""
        username = source.identifier.lstrip("@").strip()
        web_url = f"https://t.me/s/{username}"
        client = self._get_client()

        try:
            resp = await client.get(
                web_url,
                headers={"User-Agent": "Mozilla/5.0 (compatible; TelegramNewsRadar/1.0)"},
                timeout=15.0,
            )
            resp.raise_for_status()
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("Failed polling Telegram web {}: {}", web_url, err_msg)
            await self.source_repo.update_poll_state(
                source.id,
                error=err_msg,
                keep_unpolled=(source.last_polled_at is None),
            )
            return 0

        soup = BeautifulSoup(resp.text, "html.parser")
        title_el = soup.select_one(".tgme_channel_info_header_title")
        channel_title = (
            title_el.get_text(" ", strip=True) if title_el else source.title
        ) or source.identifier

        msg_nodes = [
            node for node in soup.select(".tgme_widget_message") if node.get("data-post")
        ]

        if source.last_polled_at is None and force_latest == 0:
            ext_ids = [
                f"tg:{source.id}:{str(node.get('data-post')).rsplit('/', 1)[-1]}"
                for node in msg_nodes
            ]
            marked = await self.post_repo.mark_seen_cold_start(source.id, ext_ids)
            await self.source_repo.update_poll_state(source.id, error=None)
            logger.info(
                "Cold-start baseline set for Telegram web '{}' ({} posts marked seen)",
                channel_title,
                marked,
            )
            return 0

        candidates = msg_nodes[-force_latest:] if force_latest > 0 else msg_nodes
        eff_priority = max(source.priority, 2) if (force_scan or force_latest > 0) else source.priority
        enqueued = 0
        for node in candidates:
            data_post = str(node.get("data-post") or "").strip()
            msg_id = data_post.rsplit("/", 1)[-1]
            if not msg_id:
                continue

            ext_id = f"tg:{source.id}:{msg_id}"
            if force_latest == 0 and await self.post_repo.is_seen(source.id, ext_id):
                continue

            text_el = node.select_one(".tgme_widget_message_text")
            content = text_el.get_text("\n", strip=True) if text_el else ""
            if text_el:
                extra_links: list[str] = []
                for anchor in text_el.find_all("a", href=True):
                    href = str(anchor["href"]).strip()
                    if (
                        href.startswith(("http://", "https://"))
                        and not href.startswith("https://t.me/?")
                        and href not in content
                        and href not in extra_links
                    ):
                        extra_links.append(href)
                if extra_links:
                    content = f"{content}\n" + "\n".join(extra_links)

            photo_urls = _extract_tg_photo_urls(
                node, limit=self.settings.ocr_max_images_per_post
            )
            should_fetch_images = (
                bool(photo_urls)
                and self.settings.ocr_enabled
                and self.settings.ocr_download_web_images
                and count_non_url_alnum_cjk(content) < self.settings.ocr_trigger_max_text_chars
            )
            if not content.strip() and not should_fetch_images:
                continue

            media_paths: list[str] = []
            if should_fetch_images:
                media_paths = await self._download_post_images(
                    photo_urls,
                    prefix=f"tgweb_{source.id}_{msg_id}",
                    max_images=self.settings.ocr_max_images_per_post,
                )
                if not content.strip() and not media_paths:
                    continue

            time_el = node.select_one("time[datetime]")
            published = now_utc7()
            if time_el and time_el.get("datetime"):
                published = to_utc7(str(time_el["datetime"])) or now_utc7()

            first_line = (
                content.splitlines()[0].strip()[:180]
                if content.strip()
                else ""
            )
            raw_post = RawPost(
                source_id=source.id,
                source_type="telegram",
                source_name=channel_title,
                external_id=ext_id,
                title=first_line,
                content=content,
                url=f"https://t.me/{data_post}",
                media_paths=media_paths,
                published_at=published,
                force_reprocess=(force_latest > 0),
                notify_chat_id=notify_chat_id if force_latest > 0 else None,
                priority=eff_priority,
                preferred_thread_id=source.preferred_thread_id,
            )
            await self.queue.put(raw_post)
            enqueued += 1

        await self.source_repo.update_poll_state(source.id, error=None)
        if enqueued:
            logger.info("Polled Telegram web '{}' -> {} new candidate post(s)", channel_title, enqueued)
        return enqueued

    async def _poll_hn_algolia(
        self,
        source: SourceRecord,
        force_latest: int = 0,
        notify_chat_id: int | None = None,
        force_scan: bool = False,
    ) -> int:
        """Poll Hacker News via the official Algolia search API."""
        api_url = source.identifier
        if "hnrss.org/" in api_url.lower():
            parsed = urlparse(api_url)
            q_val = parse_qs(parsed.query).get(
                "q", ["free vps OR api credits OR claude pro OR chatgpt plus"]
            )[0]
            api_url = (
                "https://hn.algolia.com/api/v1/search_by_date"
                f"?query={quote_plus(q_val)}&tags=story&hitsPerPage=15"
            )

        client = self._get_client()
        try:
            resp = await client.get(
                api_url,
                headers={"User-Agent": _BROWSER_RSS_HEADERS["User-Agent"]},
                timeout=15.0,
            )
            resp.raise_for_status()
            hits = (resp.json() or {}).get("hits") or []
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {exc}"[:300]
            logger.warning("Failed polling HN Algolia ({}): {}", source.title, err_msg)
            await self.source_repo.update_poll_state(
                source.id,
                error=err_msg,
                keep_unpolled=(source.last_polled_at is None),
            )
            return 0

        if source.last_polled_at is None and force_latest == 0:
            ext_ids = [
                f"https://news.ycombinator.com/item?id={h['objectID']}"
                for h in hits
                if h.get("objectID")
            ]
            marked = await self.post_repo.mark_seen_cold_start(source.id, ext_ids)
            await self.source_repo.update_poll_state(source.id, error=None)
            logger.info("Cold-start baseline set for '{}' ({} HN hits marked)", source.title, marked)
            return 0

        candidates = list(hits[:force_latest]) if force_latest > 0 else list(hits)
        candidates.reverse()
        eff_priority = max(source.priority, 2) if (force_scan or force_latest > 0) else source.priority

        enqueued = 0
        for hit in candidates:
            obj_id = hit.get("objectID")
            if not obj_id:
                continue
            ext_id = f"https://news.ycombinator.com/item?id={obj_id}"
            if force_latest == 0 and await self.post_repo.is_seen(source.id, ext_id):
                continue

            title = str(hit.get("title") or "").strip()
            story_text = html_to_clean_text(str(hit.get("story_text") or ""))
            link = str(hit.get("url") or ext_id).strip()
            content = story_text or title
            if ext_id not in content and link != ext_id:
                content = f"{content}\nHN Discussion: {ext_id}"

            published = (
                to_utc7(str(hit["created_at"])) if hit.get("created_at") else None
            ) or now_utc7()

            raw_post = RawPost(
                source_id=source.id,
                source_type=source.type,
                source_name=source.title or "Hacker News",
                external_id=ext_id,
                title=title,
                content=content,
                url=link,
                media_paths=[],
                published_at=published,
                force_reprocess=(force_latest > 0),
                notify_chat_id=notify_chat_id if force_latest > 0 else None,
                priority=eff_priority,
                preferred_thread_id=source.preferred_thread_id,
            )
            await self.queue.put(raw_post)
            enqueued += 1

        await self.source_repo.update_poll_state(source.id, error=None)
        if enqueued:
            logger.info("Polled HN Algolia '{}' -> {} new post(s)", source.title, enqueued)
        return enqueued

    async def _poll_reddit_arctic_shift(
        self,
        source: SourceRecord,
        force_latest: int = 0,
        notify_chat_id: int | None = None,
        force_scan: bool = False,
    ) -> int:
        """Fallback Reddit polling via public ArcticShift API when Reddit blocks WARP/IP."""
        parsed = urlparse(source.identifier)
        match = re.search(r"/r/([A-Za-z0-9_+]+)", parsed.path)
        subs = [s for s in match.group(1).split("+") if s][:6] if match else []
        if not subs:
            await self.source_repo.update_poll_state(
                source.id,
                error="Khong tach duoc subreddit tu URL",
                keep_unpolled=(source.last_polled_at is None),
            )
            return 0

        raw_q = parse_qs(parsed.query).get("q", [""])[0]
        keywords = [
            part.strip().strip('"()').lower()
            for part in re.split(r"\s+OR\s+", raw_q, flags=re.IGNORECASE)
            if part.strip()
        ]

        client = self._get_client()
        seen_ids: set[str] = set()
        collected: list[dict] = []
        succeeded_subs = 0

        for sub in subs:
            api_url = (
                "https://arctic-shift.photon-reddit.com/api/posts/search"
                f"?subreddit={quote_plus(sub)}&limit=15&sort=desc"
            )
            try:
                resp = await client.get(
                    api_url,
                    headers={"User-Agent": _BROWSER_RSS_HEADERS["User-Agent"]},
                    timeout=12.0,
                )
                if resp.status_code != 200:
                    continue
                payload = resp.json() or {}
                rows = payload.get("data") or []
                succeeded_subs += 1
                for item in rows:
                    post_id = str(item.get("id") or "").strip()
                    if not post_id or post_id in seen_ids:
                        continue
                    selftext = str(item.get("selftext") or "").strip()
                    ext_url = str(item.get("url") or "").strip()
                    if selftext in ("[removed]", "[deleted]") and (
                        not ext_url or "reddit.com" in ext_url
                    ):
                        continue
                    seen_ids.add(post_id)
                    collected.append(item)
            except Exception as exc:
                logger.debug("ArcticShift fetch failed for r/{}: {}", sub, exc)

        if succeeded_subs == 0:
            await self.source_repo.update_poll_state(
                source.id,
                error="Reddit va ArcticShift fallback deu khong phan hoi",
                keep_unpolled=(source.last_polled_at is None),
            )
            return 0

        collected.sort(key=lambda it: float(it.get("created_utc") or 0))

        if source.last_polled_at is None and force_latest == 0:
            ext_ids = [f"t3_{it['id']}" for it in collected if it.get("id")]
            marked = await self.post_repo.mark_seen_cold_start(source.id, ext_ids)
            await self.source_repo.update_poll_state(source.id, error=None)
            logger.info(
                "Cold-start baseline set for Reddit mirror '{}' ({} posts marked seen)",
                source.title,
                marked,
            )
            return 0

        if force_latest == 0 and keywords:
            filtered = [
                it
                for it in collected
                if any(
                    kw in f"{it.get('title') or ''}\n{it.get('selftext') or ''}".lower()
                    for kw in keywords
                )
            ]
        else:
            filtered = collected

        candidates = filtered[-force_latest:] if force_latest > 0 else filtered
        enqueued = 0
        for item in candidates:
            ext_id = f"t3_{item['id']}"
            if force_latest == 0 and await self.post_repo.is_seen(source.id, ext_id):
                continue

            title = str(item.get("title") or "").strip()
            selftext = str(item.get("selftext") or "").strip()
            if selftext in ("[removed]", "[deleted]"):
                selftext = ""
            ext_url = str(item.get("url") or "").strip()
            permalink = str(item.get("permalink") or "").strip()
            reddit_link = f"https://www.reddit.com{permalink}" if permalink else ext_url
            post_url = ext_url if ext_url.startswith(("http://", "https://")) else reddit_link

            content = selftext or title
            if reddit_link and reddit_link not in content:
                content = f"{content}\n\nReddit thread: {reddit_link}"

            try:
                published = datetime.fromtimestamp(
                    float(item.get("created_utc") or 0), tz=TZ_UTC7
                )
            except (TypeError, ValueError, OSError):
                published = now_utc7()

            sub_name = str(item.get("subreddit") or "").strip()
            eff_priority = max(source.priority, 2) if (force_scan or force_latest > 0) else source.priority
            raw_post = RawPost(
                source_id=source.id,
                source_type="reddit",
                source_name=f"r/{sub_name}" if sub_name else source.title,
                external_id=ext_id,
                title=title,
                content=content,
                url=post_url,
                media_paths=[],
                published_at=published,
                force_reprocess=(force_latest > 0),
                notify_chat_id=notify_chat_id if force_latest > 0 else None,
                priority=eff_priority,
                preferred_thread_id=source.preferred_thread_id,
            )
            await self.queue.put(raw_post)
            enqueued += 1

        await self.source_repo.update_poll_state(source.id, error=None)
        if enqueued:
            logger.info("Polled Reddit mirror '{}' -> {} new candidate post(s)", source.title, enqueued)
        return enqueued
