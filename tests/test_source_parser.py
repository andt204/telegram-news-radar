import httpx
import pytest

from app.collectors.source_discovery import discover_feed_url
from app.repositories.source_repo import parse_source_input


def test_parse_telegram_sources():
    p1 = parse_source_input("@OpenAI_News")
    assert p1.source_type == "telegram"
    assert p1.identifier == "@openai_news"

    p2 = parse_source_input("https://t.me/s/DealsSharing/42")
    assert p2.source_type == "telegram"
    assert p2.identifier == "@dealssharing"

    p3 = parse_source_input("-1001987654321")
    assert p3.source_type == "telegram"
    assert p3.identifier == "-1001987654321"


def test_parse_reddit_sources():
    p1 = parse_source_input("r/vps")
    assert p1.source_type == "reddit"
    assert p1.identifier == "https://www.reddit.com/r/vps/new/.rss"

    p2 = parse_source_input("r/vps+selfhosted | free OR promo")
    assert p2.source_type == "reddit"
    assert "r/vps+selfhosted/search.rss" in p2.identifier
    assert "free+OR+promo" in p2.identifier

    p3 = parse_source_input("https://reddit.com/r/LocalLLaMA/")
    assert p3.source_type == "reddit"
    assert p3.identifier == "https://www.reddit.com/r/LocalLLaMA/new/.rss"


def test_parse_rss_and_invalid_inputs():
    p1 = parse_source_input("https://lowendbox.com/feed/")
    assert p1.source_type == "rss"
    assert p1.identifier == "https://lowendbox.com/feed/"

    p2 = parse_source_input("lowendbox.com/feed")
    assert p2.source_type == "rss"
    assert p2.identifier == "https://lowendbox.com/feed"

    with pytest.raises(ValueError):
        parse_source_input("not a valid source string")

    with pytest.raises(ValueError):
        parse_source_input("@ab")


async def test_discover_feed_url_from_html_link():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/":
            html_body = (
                "<html><head><title>VPS Deals</title>"
                '<link rel="alternate" type="application/rss+xml" href="/custom/rss.xml">'
                "</head><body>Home</body></html>"
            )
            return httpx.Response(200, text=html_body, headers={"content-type": "text/html"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        feed_url, title = await discover_feed_url("https://example.com/", client)
        assert feed_url == "https://example.com/custom/rss.xml"
        assert title == "VPS Deals"
