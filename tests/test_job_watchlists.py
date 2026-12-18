import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

import httpx

from app.collectors.feed_poller import FeedPoller
from app.collectors.source_discovery import discover_feed_url
from app.config import Settings
from app.models.database import Database
from app.models.schemas import RawPost, WatchItemRecord
from app.pipeline.ai_processor import build_system_prompt, build_triage_system_prompt
from app.pipeline.rule_filter import CURATED_WATCH_SLUGS, evaluate_rule_filter
from app.repositories.post_repo import PostRepository
from app.repositories.source_repo import SourceRepository


def _all_watches() -> list[WatchItemRecord]:
    return [
        WatchItemRecord(
            id=1,
            slug="ai_plans",
            name="Gói đăng ký & Credit AI",
            description="Khuyến mãi, gói miễn phí, tặng API credit của ChatGPT, Claude, Gemini, OpenRouter.",
            exclude_rules="Bỏ qua tin ra mắt model hay benchmark nếu không có credit/giá ưu đãi.",
            negative_examples=[],
            status="active",
            target_thread_id=5,
        ),
        WatchItemRecord(
            id=2,
            slug="free_vps",
            name="Free VPS & Cloud rẻ",
            description="VPS, cloud free, Oracle Cloud Always Free, VPS giá rẻ.",
            exclude_rules="Bỏ qua tin tuyển dụng.",
            negative_examples=[],
            status="active",
            target_thread_id=8,
        ),
        WatchItemRecord(
            id=12,
            slug="job_ai_engineer",
            name="Tuyển dụng AI / LLM Engineer",
            description="Tuyển AI Engineer, LLM/RAG Engineer, AI Agent Developer (2-4 năm), Hà Nội hoặc Remote.",
            exclude_rules="Loại Intern, Fresher, Senior >=5 năm, Lead, Manager, Onsite ngoài Hà Nội.",
            negative_examples=[],
            status="active",
            target_thread_id=101,
        ),
        WatchItemRecord(
            id=13,
            slug="job_fullstack_be",
            name="Tuyển dụng Full-Stack / Backend",
            description="Tuyển Full-Stack hoặc Backend Java Spring Boot, Python FastAPI, C# .NET Core, Angular/React (2-4 năm), Hà Nội hoặc Remote.",
            exclude_rules="Loại Intern, Fresher, Senior >=5 năm, Lead, Manager, Onsite ngoài Hà Nội, PHP/Ruby/Mobile.",
            negative_examples=[],
            status="active",
            target_thread_id=102,
        ),
    ]


def _make_job_post(
    *,
    title: str = "",
    content: str = "",
    url: str = "https://example.com/job/1",
    source_name: str = "FB Group: Tuyển dụng IT khu vực Hà Nội",
    source_type: str = "rss",
    ocr_used: bool = False,
) -> RawPost:
    return RawPost(
        source_id=99,
        source_type=source_type,  # type: ignore[arg-type]
        source_name=source_name,
        external_id=f"job-{hash((title, content, url))}",
        title=title,
        content=content,
        url=url,
        ocr_used=ocr_used,
    )


def test_job_slugs_registered_as_curated():
    assert "job_ai_engineer" in CURATED_WATCH_SLUGS
    assert "job_fullstack_be" in CURATED_WATCH_SLUGS


def test_job_watchlists_pass_matching_hanoi_and_remote_roles():
    watches = _all_watches()

    # 1. FB/LinkedIn Hanoi Middle AI / LLM / RAG Engineer
    p_ai = _make_job_post(
        source_name="LinkedIn Posts: AI / LLM Engineer (HN & Remote)",
        title="We're hiring AI Engineer (2-4 years, Hanoi Hybrid)",
        content=(
            "Join our AI team building on-premise RAG & LLM Agents with Python, FastAPI, "
            "Qdrant, and Ollama. Competitive salary, apply now."
        ),
    )
    d_ai = evaluate_rule_filter(post=p_ai, watches=watches, mode="enforce")
    assert d_ai.action == "pass"
    assert d_ai.reason == "signal_match:job_ai_engineer"

    # 2. ITviec [Middle, Senior] Java Spring Boot Backend (mixed Middle+Senior allowed)
    p_mb = _make_job_post(
        source_name="ITviec: AI / Backend / Full-Stack Jobs",
        title="[Middle, Senior] BackEnd Engineer (Java, Spring Boot) at MB Bank - ITviec",
        content="[Middle, Senior] BackEnd Engineer (Java, Spring Boot) at MB Bank - Ha Noi - ITviec",
        url="https://news.google.com/rss/articles/CBMiTestMBBank",
    )
    d_mb = evaluate_rule_filter(post=p_mb, watches=watches, mode="enforce")
    assert d_mb.action == "pass"
    assert d_mb.reason == "signal_match:job_fullstack_be"

    # 3. Hanoi / Remote Full-Stack C# (.NET Core) + Angular
    p_dotnet = _make_job_post(
        title="Tuyển dụng Full-Stack Developer (C# .NET Core / Angular 17) - Hà Nội",
        content="Cần 2+ năm kinh nghiệm C# (.NET Core), RESTful API, SQL Server, Angular. Làm việc tại Hà Nội hoặc Remote.",
    )
    d_dotnet = evaluate_rule_filter(post=p_dotnet, watches=watches, mode="enforce")
    assert d_dotnet.action == "pass"
    assert d_dotnet.reason == "signal_match:job_fullstack_be"

    # 4. OCR-enriched short FB job banner
    p_ocr = _make_job_post(
        title="Tuyển Middle Python FastAPI Hà Nội",
        content="[OCR ảnh]: Tuyển dụng Middle Python FastAPI Developer\nLàm việc tại Cầu Giấy, Hà Nội - 2-4 năm kinh nghiệm",
        ocr_used=True,
    )
    d_ocr = evaluate_rule_filter(post=p_ocr, watches=watches, mode="enforce")
    assert d_ocr.action == "pass"
    assert d_ocr.reason == "signal_match:job_fullstack_be"


def test_job_watchlists_drop_wrong_level_location_stack_or_chatter():
    watches = _all_watches()

    drop_cases = [
        # Pure Senior without Junior/Middle override (even with AI/AWS + team/offer noise)
        _make_job_post(
            source_name="LinkedIn Jobs: AI / Full-Stack / Backend (HN & Remote)",
            title="Senior Full Stack Engineer tại Astek Vietnam — Hanoi Capital Region - LinkedIn",
            content="Join our AWS cloud engineering team. Competitive offer for Senior Python/Java engineer.",
        ),
        _make_job_post(
            source_name="Python Vietnam",
            title="TUYỂN DỤNG SENIOR PYTHON ENGINEER | UP TO 50M VND",
            content="Tuyển dụng Senior Python Backend tại Hà Nội, tối thiểu 4 năm.",
        ),
        # Intern / Fresher
        _make_job_post(
            source_name="LinkedIn Jobs: AI / Full-Stack / Backend (HN & Remote)",
            title="Software Engineering Intern, Cosmos Engineering - 2027 tại NVIDIA — Hanoi - LinkedIn",
            content="Internship program in Hanoi for Python/AI students.",
        ),
        _make_job_post(
            title="Tuyển Fresher Java Spring Boot Developer - Hà Nội",
            content="Tuyển dụng lập trình viên Fresher Java Spring Boot tại Hà Nội.",
        ),
        # Tech Lead / Leader / Engineering Manager / 5+ years
        _make_job_post(
            title="[HÀ NỘI] TECH LEADER - TRƯỞNG NHÓM CHUYỂN ĐỔI SỐ",
            content="Tuyển dụng Tech Leader Java Spring Boot & Angular tại Hà Nội, 5+ năm kinh nghiệm.",
        ),
        _make_job_post(
            title="Hiring Engineering Manager (AI Platform, Remote)",
            content="Hiring an Engineering Manager for our LLM platform.",
        ),
        # Onsite TP.HCM / Đà Nẵng (no Hanoi, no Remote)
        _make_job_post(
            title="Tuyển Middle Backend Java Spring Boot tại TP.HCM",
            content="Công ty tuyển dụng lập trình viên Java Spring Boot Middle làm việc onsite Quận 1, TP.HCM.",
        ),
        _make_job_post(
            title="Mid-level AI Engineer (Python/RAG) - Onsite Đà Nẵng",
            content="Tuyển dụng AI Engineer làm việc tại văn phòng Đà Nẵng.",
        ),
        # Geo-locked foreign remote (India LPA / US only / Poland)
        _make_job_post(
            source_name="LinkedIn Posts: AI / LLM Engineer (HN & Remote)",
            title="Hiring : AI Engineer | Remote | Upto 80 LPA",
            content="We're hiring an AI Engineer (LLM, RAG) joining our AI team with competitive offer.",
        ),
        _make_job_post(
            title="Remote Python FastAPI Backend Developer (US Only)",
            content="We are hiring a Mid-level Python FastAPI engineer. Must reside in the US / W2 only.",
        ),
        _make_job_post(
            source_name="Jobicy: Remote Dev Jobs",
            title="Mid-level Agentic AI Engineer (Poland, Remote, B2B)",
            content="Hiring Python LLM/RAG Engineer for Poland B2B remote contract.",
        ),
        # Non-dev roles with AI keywords
        _make_job_post(
            source_name="ITviec: AI / Backend / Full-Stack Jobs",
            title="Business Analyst (Figma, AI) at MobiFone - ITviec",
            content="Tuyển Business Analyst tại Hà Nội làm dự án AI.",
        ),
        # Unrelated stacks (PHP / Flutter + domain .net URL anti-false-positive)
        _make_job_post(
            title="Tuyển Middle PHP Laravel Developer tại Hà Nội",
            content="Cần tuyển lập trình viên PHP Laravel 2 năm kinh nghiệm tại Cầu Giấy, Hà Nội. Apply tại https://jobs.example.net/php",
            url="https://jobs.example.net/php",
        ),
        _make_job_post(
            title="Tuyển Junior Flutter Mobile Developer - Hà Nội",
            content="Tuyển dụng lập trình viên Flutter Android/iOS tại Hà Nội.",
        ),
        # Non-job technical article/benchmark (including homonyms like hybrid search / background job / chất lượng)
        _make_job_post(
            source_name="Hacker News",
            title="Python FastAPI vs Java Spring Boot benchmark 2026",
            content="Latency comparison for FastAPI background job queues, RAG hybrid search with Qdrant, and Spring Boot.",
            url="https://example.com/fastapi-benchmark",
        ),
        _make_job_post(
            source_name="FB Group: J2TEAM Community",
            title="Tối ưu chất lượng RAG hybrid search với Python FastAPI và Qdrant",
            content="Chia sẻ kinh nghiệm cải thiện số lượng và chất lượng câu trả lời RAG, apply reranker cục bộ với Ollama.",
            url="https://facebook.com/groups/j2team.community/posts/12345",
        ),
    ]

    for idx, post in enumerate(drop_cases):
        decision = evaluate_rule_filter(post=post, watches=watches, mode="enforce")
        assert decision.action == "drop", f"Case #{idx} unexpectedly passed ({post.title}): {decision}"


def test_ai_prompts_cover_job_watchlists():
    watches = _all_watches()
    sys_prompt = build_system_prompt(watches)
    triage_prompt = build_triage_system_prompt(watches)

    assert "việc làm IT" in sys_prompt or "tuyển dụng" in sys_prompt
    assert "Junior–Middle" in sys_prompt
    assert "Hà Nội" in sys_prompt
    assert "job_ai_engineer" in sys_prompt
    assert "job_fullstack_be" in sys_prompt

    assert "Tuyển dụng IT" in triage_prompt
    assert "job_ai_engineer" in triage_prompt
    assert "job_fullstack_be" in triage_prompt


async def test_feed_poller_paces_google_news_requests(tmp_path: Path):
    db = Database(str(tmp_path / "gnews_pace.db"))
    await db.connect()
    try:
        settings = Settings(_env_file=None, database_path=str(tmp_path / "gnews_pace.db"))
        source_repo = SourceRepository(db)
        post_repo = PostRepository(db)
        src, _ = await source_repo.add_source(
            "rss",
            "https://news.google.com/rss/search?q=test",
            title="LinkedIn Jobs Test",
        )
        rss_xml = '<?xml version="1.0"?><rss version="2.0"><channel><title>T</title></channel></rss>'
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text=rss_xml))
        ) as client:
            poller = FeedPoller(source_repo, post_repo, asyncio.Queue(), settings, client=client)
            poller._respect_gnews_rate_limit = AsyncMock()  # type: ignore[method-assign]
            await poller.poll_source(src)
            poller._respect_gnews_rate_limit.assert_awaited_once()
    finally:
        await db.close()


async def test_job_bac_ninh_fb_unicode_and_share_link_resolution():
    watches = _all_watches()

    # 1. Bắc Ninh Middle Backend/AI jobs pass Layer 0
    p_bn_fs = _make_job_post(
        source_name="FB Group: Việc làm IT Bắc Ninh",
        title="Tuyển Middle Java Spring Boot Developer tại KCN Quế Võ, Bắc Ninh",
        content="Cần 2-4 năm kinh nghiệm Java Spring Boot, Angular, SQL. Làm việc onsite tại Bắc Ninh.",
    )
    d_bn_fs = evaluate_rule_filter(post=p_bn_fs, watches=watches, mode="enforce")
    assert d_bn_fs.action == "pass"
    assert d_bn_fs.reason == "signal_match:job_fullstack_be"

    p_bn_ai = _make_job_post(
        source_name="FB Group: Việc làm IT Bắc Ninh",
        title="Tuyển dụng AI Engineer (Python, RAG, LLM) - Bắc Ninh",
        content="Phát triển hệ thống AI Agent và LLM với Python, FastAPI tại Bắc Ninh (2+ năm kinh nghiệm).",
    )
    d_bn_ai = evaluate_rule_filter(post=p_bn_ai, watches=watches, mode="enforce")
    assert d_bn_ai.action == "pass"
    assert d_bn_ai.reason == "signal_match:job_ai_engineer"

    # 2. Sell-laptop / contest spam inside FB Group Việc làm IT Bắc Ninh drops at Layer 0
    for spam_title, spam_body in [
        ("💻 CẦN BÁN LAPTOP LENOVO LOQ 15IRX9 – RTX 4050", "Bán máy tại Bắc Ninh, cấu hình Python AI mượt, liên hệ."),
        ("BÀI DỰ THI #03 – CUỘC THI SÁNG TẠO VIDEO “SUNGWOO TRONG TÔI”", "Bình chọn cho bài dự thi tại Bắc Ninh."),
    ]:
        p_spam = _make_job_post(
            source_name="FB Group: Việc làm IT Bắc Ninh",
            title=spam_title,
            content=spam_body,
            url="https://facebook.com/groups/2045206355954531/posts/999",
        )
        d_spam = evaluate_rule_filter(post=p_spam, watches=watches, mode="enforce")
        assert d_spam.action == "drop"

    # 3. Mathematical Bold Unicode FB hiring post passes Layer 0 via NFKD folding
    p_bold = _make_job_post(
        source_name="FB Group: Tuyển dụng Lập Trình Viên - ActiveStudy",
        title="🔥 SETA INTERNATIONAL tuyển 𝟬𝟮 𝗣𝗬𝗧𝗛𝗢𝗡 𝗕𝗔𝗖𝗞𝗘𝗡𝗗 𝗗𝗘𝗩𝗘𝗟𝗢𝗣𝗘𝗥",
        content="Địa điểm: Hà Nội (2-4 năm kinh nghiệm Python, FastAPI).",
    )
    d_bold = evaluate_rule_filter(post=p_bold, watches=watches, mode="enforce")
    assert d_bold.action == "pass"
    assert d_bold.reason == "signal_match:job_fullstack_be"

    # 4. discover_feed_url resolves facebook.com/share/g/... 302 redirect -> RSSHub URL + feed title
    rss_xml = '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Việc làm IT Bắc Ninh</title></channel></rss>'

    def handler(req: httpx.Request) -> httpx.Response:
        if str(req.url) == "https://www.facebook.com/share/g/1FBd3RsE9y/":
            return httpx.Response(
                302,
                headers={"Location": "https://www.facebook.com/groups/2045206355954531/?ref=share"},
            )
        if str(req.url) == "http://127.0.0.1:1200/facebook/group/2045206355954531":
            return httpx.Response(200, text=rss_xml, headers={"content-type": "application/rss+xml"})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        feed_url, site_title = await discover_feed_url(
            "https://www.facebook.com/share/g/1FBd3RsE9y/",
            client,
            rsshub_base_url="http://127.0.0.1:1200",
        )
        assert feed_url == "http://127.0.0.1:1200/facebook/group/2045206355954531"
        assert site_title == "Việc làm IT Bắc Ninh"
