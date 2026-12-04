"""Background APScheduler jobs for feed polling and daily digest delivery."""

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from app.bot.formatter import format_digest_html
from app.bot.publisher import TelegramPublisher
from app.collectors.feed_poller import FeedPoller
from app.config import Settings
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository


async def run_digest_job(
    post_repo: PostRepository,
    settings_repo: SettingsRepository,
    publisher: TelegramPublisher,
    limit: int = 15,
) -> int:
    """Compile queued medium-priority posts into a daily digest message."""
    posts = await post_repo.get_unsent_digest_posts(limit=limit)
    if not posts:
        return 0

    routes = await settings_repo.get_topic_routes()
    digest_thread = routes.get("Digest")
    text_html = format_digest_html(posts)
    sent = await publisher.send_digest(text_html, digest_thread)
    if sent:
        await post_repo.mark_digest_sent([p.id for p in posts])
        logger.info("Sent daily digest with {} post(s)", len(posts))
        return len(posts)
    return 0


def create_scheduler(
    *,
    settings: Settings,
    feed_poller: FeedPoller,
    post_repo: PostRepository,
    settings_repo: SettingsRepository,
    publisher: TelegramPublisher,
) -> AsyncIOScheduler:
    """Configure periodic feed polling and daily digest cron jobs."""
    scheduler = AsyncIOScheduler(timezone=settings.timezone)

    scheduler.add_job(
        feed_poller.poll_due_sources,
        trigger="interval",
        minutes=2,
        id="poll_due_feeds",
        max_instances=1,
        coalesce=True,
    )

    scheduler.add_job(
        run_digest_job,
        trigger="cron",
        hour=settings.digest_hour,
        minute=settings.digest_minute,
        id="daily_digest",
        kwargs={
            "post_repo": post_repo,
            "settings_repo": settings_repo,
            "publisher": publisher,
        },
        max_instances=1,
        coalesce=True,
    )
    return scheduler
