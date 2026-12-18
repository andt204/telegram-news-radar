"""Auto-discover RSS/Atom feed URLs from homepage HTML links."""

from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import feedparser
import httpx

from app.repositories.source_repo import _map_social_url_to_rsshub

_FEED_CONTENT_TYPES = (
    "application/rss+xml",
    "application/atom+xml",
    "application/xml",
    "text/xml",
)

_COMMON_FEED_PATHS = (
    "/feed/",
    "/feed",
    "/rss",
    "/rss.xml",
    "/feed.xml",
    "/atom.xml",
)


def _looks_like_feed(content_type: str, body: str) -> bool:
    ctype = content_type.lower()
    if any(t in ctype for t in _FEED_CONTENT_TYPES):
        return True
    head = body.lstrip()[:300].lower()
    return "<rss" in head or "<feed" in head or "<rdf:rdf" in head


def _extract_feed_title(body: str) -> str | None:
    parsed = feedparser.parse(body)
    feed = getattr(parsed, "feed", None)
    title = (feed.get("title") if isinstance(feed, dict) else getattr(feed, "title", "")) or ""
    cleaned = str(title).strip()
    return cleaned or None


_SHARE_RESOLVE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "vi-VN,vi;q=0.9,en-US;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}


async def _resolve_facebook_share_to_rsshub(
    url: str,
    client: httpx.AsyncClient,
    *,
    rsshub_base_url: str,
    timeout: float,
) -> str:
    """Resolve facebook.com/share/... 302 redirects into local RSSHub routes when possible."""
    base = (rsshub_base_url or "").strip().rstrip("/")
    if not base:
        return url
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    for prefix in ("www.", "m.", "mobile.", "web."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
    if host not in {"facebook.com", "fb.com"} or not parsed.path.lower().startswith("/share/"):
        return url

    try:
        resp = await client.get(
            url,
            follow_redirects=False,
            headers=_SHARE_RESOLVE_HEADERS,
            timeout=timeout,
        )
    except httpx.HTTPError:
        return url

    if 300 <= resp.status_code < 400:
        location = (resp.headers.get("location") or "").strip()
        if location:
            resolved_url = urljoin(url, location)
            mapped = _map_social_url_to_rsshub(resolved_url, base)
            if mapped is not None:
                return mapped.identifier
    return url


async def discover_feed_url(
    url: str,
    client: httpx.AsyncClient,
    timeout: float = 12.0,
    rsshub_base_url: str = "",
) -> tuple[str, str | None]:
    """Resolve an RSS/Atom feed URL from a direct feed or website homepage URL.

    Returns (feed_url, optional_site_title). Raises ValueError if no feed is found.
    """
    if rsshub_base_url:
        url = await _resolve_facebook_share_to_rsshub(
            url, client, rsshub_base_url=rsshub_base_url, timeout=timeout
        )

    parsed_input = urlparse(url)
    eff_timeout = (
        max(timeout, 35.0)
        if (parsed_input.hostname or "").lower() in {"127.0.0.1", "localhost"}
        else timeout
    )
    resp = await client.get(url, follow_redirects=True, timeout=eff_timeout)
    resp.raise_for_status()
    final_url = str(resp.url)
    content_type = resp.headers.get("content-type", "")

    if _looks_like_feed(content_type, resp.text):
        return final_url, _extract_feed_title(resp.text)

    soup = BeautifulSoup(resp.text, "html.parser")
    site_title = soup.title.string.strip() if soup.title and soup.title.string else None

    for link in soup.find_all("link", rel=lambda r: r and "alternate" in r):
        link_type = (link.get("type") or "").lower()
        href = link.get("href")
        if href and any(t in link_type for t in ("rss", "atom", "xml")):
            return urljoin(final_url, str(href)), site_title

    parsed = urlparse(final_url)
    base_origin = f"{parsed.scheme}://{parsed.netloc}"
    for suffix in _COMMON_FEED_PATHS:
        candidate = f"{base_origin}{suffix}"
        try:
            probe = await client.get(candidate, follow_redirects=True, timeout=8.0)
            if probe.status_code < 400 and _looks_like_feed(
                probe.headers.get("content-type", ""), probe.text
            ):
                return str(probe.url), site_title
        except httpx.HTTPError:
            continue

    raise ValueError(f"Khong tim thay link RSS/Atom nao tai {final_url}")
