import httpx
import pytest

from app.collectors.content_extractor import _should_skip_fetch, maybe_enrich_full_text
from app.collectors.feed_poller import _extract_entry_text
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


def test_parse_social_sources_with_and_without_rsshub():
    base = "http://127.0.0.1:1200/"

    fb_page = parse_source_input("https://www.facebook.com/bloggiamgia.vn/", rsshub_base_url=base)
    assert fb_page.source_type == "rss"
    assert fb_page.identifier == "http://127.0.0.1:1200/facebook/page/bloggiamgia.vn"
    assert fb_page.title == "FB Page: bloggiamgia.vn"

    fb_bare = parse_source_input("m.facebook.com/lowendbox", rsshub_base_url=base)
    assert fb_bare.identifier == "http://127.0.0.1:1200/facebook/page/lowendbox"

    fb_group = parse_source_input(
        "https://www.facebook.com/groups/xomsansale.bgg/posts/12345", rsshub_base_url=base
    )
    assert fb_group.source_type == "rss"
    assert fb_group.identifier == "http://127.0.0.1:1200/facebook/group/xomsansale.bgg"
    assert fb_group.title == "FB Group: xomsansale.bgg"

    fb_profile_id = parse_source_input(
        "https://www.facebook.com/profile.php?id=100064829102931", rsshub_base_url=base
    )
    assert fb_profile_id.identifier == "http://127.0.0.1:1200/facebook/page/100064829102931"

    fb_people = parse_source_input(
        "https://www.facebook.com/people/Nguyen-Van-A/100064829102931/", rsshub_base_url=base
    )
    assert fb_people.identifier == "http://127.0.0.1:1200/facebook/page/100064829102931"
    assert fb_people.title == "FB Page: Nguyen-Van-A"

    fb_reserved = parse_source_input("https://www.facebook.com/watch", rsshub_base_url=base)
    assert fb_reserved.identifier == "https://www.facebook.com/watch"

    li_company = parse_source_input(
        "https://www.linkedin.com/company/huggingface/posts/", rsshub_base_url=base
    )
    assert li_company.source_type == "rss"
    assert li_company.identifier == "http://127.0.0.1:1200/linkedin/company/huggingface/posts"
    assert li_company.title == "LinkedIn: huggingface"

    localhost_feed = parse_source_input("http://localhost:1200/facebook/page/NASA")
    assert localhost_feed.source_type == "rss"
    assert localhost_feed.identifier == "http://localhost:1200/facebook/page/NASA"

    raw_fb = parse_source_input("https://www.facebook.com/bloggiamgia.vn", rsshub_base_url="")
    assert raw_fb.source_type == "rss"
    assert raw_fb.identifier == "https://www.facebook.com/bloggiamgia.vn"


async def test_discover_direct_feed_returns_xml_title():
    rss_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version=\"2.0\"><channel><title>LinkedIn - Hugging Face's Posts</title>"
        "<link>https://www.linkedin.com/company/huggingface</link>"
        "<item><title>Post 1</title><link>https://www.linkedin.com/feed/update/1</link></item>"
        "</channel></rss>"
    )

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=rss_xml, headers={"content-type": "application/rss+xml"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        feed_url, title = await discover_feed_url(
            "http://127.0.0.1:1200/linkedin/company/huggingface/posts", client
        )
        assert feed_url == "http://127.0.0.1:1200/linkedin/company/huggingface/posts"
        assert title == "LinkedIn - Hugging Face's Posts"


async def test_content_extractor_skips_social_hosts_without_http():
    assert _should_skip_fetch("https://www.facebook.com/groups/xomsansale.bgg")
    assert _should_skip_fetch("https://fb.me/deal123")
    assert _should_skip_fetch("https://www.linkedin.com/feed/update/urn:li:activity:123")
    assert _should_skip_fetch("https://lnkd.in/abc123")
    assert _should_skip_fetch("https://x.com/openrouterai/status/1")
    assert _should_skip_fetch("https://news.google.com/rss/articles/CBMi123")

    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, text="<html><body>Login Wall</body></html>")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out_fb = await maybe_enrich_full_text(
            "https://www.facebook.com/posts/123", "Short deal text", client=client
        )
        out_li = await maybe_enrich_full_text(
            "https://www.linkedin.com/company/openrouter", "Short AI post", client=client
        )
        assert out_fb == "Short deal text"
        assert out_li == "Short AI post"
        assert not called


def test_extract_entry_text_preserves_links_and_unwraps_facebook_redirects():
    entry = {
        "content": [
            {
                "value": (
                    "<p>Ma giam gia Shopee hom nay: giam 50% don 0d!</p>"
                    '<p><a href="https://l.facebook.com/l.php?u=https%3A%2F%2Fshopee.vn%2Fdeal%3Fcode%3DSALE50&amp;h=AT123">San ngay</a></p>'
                    '<p><a href="https://www.facebook.com/hashtag/sansale">#sansale</a> '
                    '<a href="https://www.facebook.com/photo/?fbid=999">Photo</a> '
                    '<a href="https://cdn.example.com/banner.jpg">Img</a></p>'
                    '<p><a href="https://example.org/free-credits">Claim $50</a></p>'
                )
            }
        ]
    }
    text = _extract_entry_text(entry)
    assert "Ma giam gia Shopee hom nay: giam 50% don 0d!" in text
    assert "https://shopee.vn/deal?code=SALE50" in text
    assert "https://example.org/free-credits" in text
    assert "l.facebook.com/l.php" not in text
    assert "facebook.com/hashtag" not in text
    assert "facebook.com/photo" not in text
    assert "banner.jpg" not in text
