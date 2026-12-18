"""Application entrypoint wiring collectors, AI pipeline, bot, and scheduler."""

import asyncio
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
import httpx
from loguru import logger

from app.bot.callbacks import callback_router
from app.bot.deal_wizard import wizard_router
from app.bot.handlers_admin import admin_router, setup_bot_commands
from app.bot.publisher import TelegramPublisher
from app.collectors.feed_poller import FeedPoller
from app.collectors.image_ocr import LocalImageOCR
from app.collectors.telegram_userbot import TelegramUserbot
from app.config import Settings, get_settings
from app.models.database import Database
from app.models.schemas import RawPost
from app.observability import RadarTracer
from app.pipeline.ai_processor import AIProcessor
from app.pipeline.worker import PipelineWorker
from app.repositories.post_repo import PostRepository
from app.repositories.settings_repo import SettingsRepository
from app.repositories.source_repo import SourceRepository
from app.repositories.usage_repo import UsageRepository
from app.repositories.watch_repo import WatchRepository
from app.scheduler.jobs import create_scheduler


def configure_logging(settings: Settings) -> None:
    """Configure colorized console logs and rotating daily file logs."""
    logger.remove()
    logger.add(
        sys.stdout,
        level="INFO",
        format="<green>{time:YYYY-MM-DD HH:mm:ss} UTC+7</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>: {message}",
    )
    logger.add(
        f"{settings.log_dir}/radar.log",
        level="INFO",
        rotation="1 day",
        retention="7 days",
        encoding="utf-8",
    )


async def run_app() -> None:
    """Start all async components and keep running until interrupted."""
    settings = get_settings()
    settings.ensure_directories()
    configure_logging(settings)

    if not settings.bot_token.strip():
        logger.error("BOT_TOKEN chua duoc cau hinh trong file .env. Vui long cap nhat .env roi chay lai.")
        return

    db = Database(settings.database_path)
    await db.connect()
    await db.seed_initial_data(settings.seed_file_path, settings=settings)

    settings_repo = SettingsRepository(db)
    watch_repo = WatchRepository(db)
    source_repo = SourceRepository(db)
    post_repo = PostRepository(db)
    usage_repo = UsageRepository(db)
    tracer = RadarTracer.from_settings(settings)

    queue: asyncio.Queue[RawPost] = asyncio.PriorityQueue(maxsize=500)
    http_client = httpx.AsyncClient(follow_redirects=True, timeout=30.0)

    bot = Bot(
        token=settings.bot_token.strip(),
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    publisher = TelegramPublisher(bot=bot, target_group_id=settings.target_group_id)
    ai_processor = AIProcessor(
        settings=settings,
        usage_repo=usage_repo,
        settings_repo=settings_repo,
        tracer=tracer,
    )
    userbot = TelegramUserbot(
        settings=settings,
        source_repo=source_repo,
        post_repo=post_repo,
        queue=queue,
    )
    feed_poller = FeedPoller(
        source_repo=source_repo,
        post_repo=post_repo,
        queue=queue,
        settings=settings,
        client=http_client,
        is_userbot_running=lambda: userbot.is_running,
    )

    image_ocr = LocalImageOCR.from_settings(settings)

    worker = PipelineWorker(
        queue=queue,
        post_repo=post_repo,
        watch_repo=watch_repo,
        settings_repo=settings_repo,
        ai_processor=ai_processor,
        publisher=publisher,
        tmp_media_dir=settings.tmp_media_dir,
        http_client=http_client,
        tracer=tracer,
        default_rule_mode=settings.rule_filter_mode,
        default_batch_triage_mode=settings.batch_triage_mode,
        batch_triage_size=settings.batch_triage_size,
        batch_triage_min_items=settings.batch_triage_min_items,
        batch_triage_window_sec=settings.batch_triage_window_sec,
        batch_triage_preview_chars=settings.batch_triage_preview_chars,
        image_ocr=image_ocr,
        ocr_drop_empty_image_posts=settings.ocr_drop_empty_image_posts,
    )

    dp = Dispatcher()
    dp.include_router(admin_router)
    dp.include_router(wizard_router)
    dp.include_router(callback_router)

    worker_tasks = [
        asyncio.create_task(worker.run(worker_id=i + 1))
        for i in range(settings.worker_concurrency)
    ]
    scheduler = create_scheduler(
        settings=settings,
        feed_poller=feed_poller,
        post_repo=post_repo,
        settings_repo=settings_repo,
        publisher=publisher,
    )

    try:
        await userbot.start()
        scheduler.start()

        # Run initial baseline poll immediately in background without blocking bot startup
        asyncio.create_task(feed_poller.poll_due_sources())

        try:
            await setup_bot_commands(bot)
        except Exception as exc:
            logger.warning("Could not register Telegram command menu: {}", exc)

        logger.info("Telegram News Radar is running...")
        await dp.start_polling(
            bot,
            settings=settings,
            settings_repo=settings_repo,
            watch_repo=watch_repo,
            source_repo=source_repo,
            post_repo=post_repo,
            feed_poller=feed_poller,
            userbot=userbot,
            publisher=publisher,
            http_client=http_client,
            usage_repo=usage_repo,
            ai_processor=ai_processor,
        )
    finally:
        logger.info("Shutting down Telegram News Radar...")
        scheduler.shutdown(wait=False)
        for task in worker_tasks:
            task.cancel()
        await asyncio.gather(*worker_tasks, return_exceptions=True)
        await userbot.stop()
        await feed_poller.close()
        await http_client.aclose()
        await bot.session.close()
        tracer.shutdown()
        await db.close()


def main() -> None:
    try:
        asyncio.run(run_app())
    except (KeyboardInterrupt, SystemExit):
        pass


if __name__ == "__main__":
    main()
