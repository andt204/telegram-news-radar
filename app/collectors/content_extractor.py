"""HTML cleanup and optional full-text article extraction via trafilatura."""

import asyncio
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup
import httpx
from loguru import logger
import trafilatura

_SKIP_EXTENSIONS = (
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".pdf",
    ".zip",
    ".mp4",
    ".mp3",
)
_SKIP_HOSTS = (
    "t.me",
    "telegram.me",
    "i.redd.it",
    "v.redd.it",
    "imgur.com",
    "facebook.com",
    "fb.com",
    "fb.me",
    "linkedin.com",
    "lnkd.in",
    "x.com",
    "twitter.com",
    "news.google.com",
)


def html_to_clean_text(raw_html: str) -> str:
    """Strip HTML tags and normalize whitespace cleanly."""
    if not raw_html:
        return ""
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(separator="\n")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def _should_skip_fetch(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return True
    parsed = urlparse(url)
    host = parsed.netloc.lower()
    if any(host == skip or host.endswith(f".{skip}") for skip in _SKIP_HOSTS):
        return True
    if parsed.path.lower().endswith(_SKIP_EXTENSIONS):
        return True
    return False


async def maybe_enrich_full_text(
    url: str,
    current_text: str,
    client: httpx.AsyncClient | None = None,
    min_length: int = 160,
    max_length: int = 4000,
) -> str:
    """Fetch and extract article body when RSS/Telegram text is too short."""
    cleaned = current_text.strip()
    if len(cleaned) >= min_length or _should_skip_fetch(url):
        return cleaned[:max_length]

    own_client = client is None
    active_client = client or httpx.AsyncClient(
        headers={"User-Agent": "Mozilla/5.0 (compatible; NewsRadarBot/1.0)"},
        follow_redirects=True,
    )
    try:
        resp = await active_client.get(url, timeout=10.0)
        if resp.status_code >= 400 or "html" not in resp.headers.get("content-type", "").lower():
            return cleaned[:max_length]

        extracted = await asyncio.to_thread(
            trafilatura.extract,
            resp.text,
            include_comments=False,
            include_tables=True,
        )
        if not extracted:
            extracted = html_to_clean_text(resp.text)

        extracted = (extracted or "").strip()
        if len(extracted) > len(cleaned):
            return extracted[:max_length]
        return cleaned[:max_length]
    except Exception as exc:
        logger.debug("Full-text extraction skipped for {}: {}", url, exc)
        return cleaned[:max_length]
    finally:
        if own_client:
            await active_client.aclose()
