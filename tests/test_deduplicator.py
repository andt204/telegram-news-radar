from app.models.schemas import RawPost
from app.pipeline.deduplicator import canonicalize_url, check_post_filter


def test_canonicalize_url_strips_tracking():
    url = "https://www.LowEndBox.com/blog/free-vps/?utm_source=tg&utm_medium=post&id=42&ref=abc/"
    # Note trailing slash before query isn't stripped; test path slash + tracking params
    url2 = "https://www.Example.com/deals/oracle-free/?fbclid=xyz&b=2&a=1&utm_campaign=fall"
    assert canonicalize_url(url2) == "https://example.com/deals/oracle-free?a=1&b=2"
    assert "utm_source" not in canonicalize_url(url)
    assert "ref" not in canonicalize_url(url)


def test_check_post_filter_blocks_noise_keywords_and_duplicates():
    short_post = RawPost(
        source_id=1, source_type="telegram", source_name="Test", external_id="1", title="Hi", content=""
    )
    assert not check_post_filter(short_post, [], []).passed

    spam_post = RawPost(
        source_id=1,
        source_type="rss",
        source_name="Test",
        external_id="2",
        title="Best online Casino bonus 500%",
        content="Join our slot game right now for huge rewards!",
        url="https://example.com/1",
    )
    res_spam = check_post_filter(spam_post, ["casino"], [])
    assert not res_spam.passed
    assert "tu khoa chan" in res_spam.reason

    dup_url_post = RawPost(
        source_id=2,
        source_type="reddit",
        source_name="r/vps",
        external_id="3",
        title="Completely different reddit headline about cloud",
        content="Oracle Cloud free tier gives 4 ARM cores and 24GB RAM forever.",
        url="https://example.com/oracle-free?utm_source=reddit",
    )
    recent = [("https://example.com/oracle-free", "Some earlier title")]
    res_url = check_post_filter(dup_url_post, [], recent)
    assert not res_url.passed
    assert "URL" in res_url.reason

    dup_title_post = RawPost(
        source_id=3,
        source_type="telegram",
        source_name="@deals",
        external_id="4",
        title="Perplexity Pro 1 year free offer for students worldwide",
        content="Full details on how to claim Perplexity Pro free for 12 months.",
        url="https://other-site.com/perplexity",
    )
    recent_titles = [
        ("https://first-site.com/p", "Perplexity Pro 1 year free offer for students worldwide today")
    ]
    res_title = check_post_filter(dup_title_post, [], recent_titles)
    assert not res_title.passed
    assert "trung tieu de" in res_title.reason

    fresh_post = RawPost(
        source_id=3,
        source_type="rss",
        source_name="LowEndBox",
        external_id="5",
        title="RackNerd 2GB KVM VPS for $10.99/year in Los Angeles",
        content="New promo deal for KVM VPS with SSD storage and 3TB bandwidth.",
        url="https://lowendbox.com/racknerd-10-99",
    )
    assert check_post_filter(fresh_post, ["casino"], recent_titles).passed
