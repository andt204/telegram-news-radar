"""Auto-provision, bind, and rename Telegram Forum Topics for Watchlist and categories."""

import asyncio
from typing import Literal

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from loguru import logger

from app.models.schemas import WatchItemRecord
from app.repositories.settings_repo import SettingsRepository
from app.repositories.watch_repo import WatchRepository

GENERAL_TOPIC_NAME = "⚙️ Hệ thống & Chung"

CATEGORY_TOPIC_NAMES: dict[str, str] = {
    "AI": "🤖 Tin tức AI",
    "Tech": "💻 Công nghệ",
    "Deal": "🔥 Săn Sale & Deal",
    "Crypto": "🪙 Tiền ảo & Crypto",
    "MMO": "💰 Kiếm tiền MMO",
    "Other": "📌 Tin tổng hợp khác",
    "Digest": "🌙 Bản tin cuối ngày",
}


async def _topic_exists(bot: Bot, chat_id: int, thread_id: int) -> bool:
    """Probe whether an existing forum thread_id is still alive without posting a message."""
    try:
        await bot.send_chat_action(
            chat_id=chat_id,
            action="typing",
            message_thread_id=thread_id,
        )
        return True
    except TelegramBadRequest as exc:
        msg = str(exc).lower()
        if "thread not found" in msg or "topic_deleted" in msg or "topic_closed" in msg:
            return False
        return True
    except Exception:
        return True


async def _create_topic_with_retry(bot: Bot, chat_id: int, name: str):
    """Create a forum topic safely, sleeping once if FloodWait occurs."""
    clean_name = name.strip()[:120] or "Topic mới"
    try:
        return await bot.create_forum_topic(chat_id=chat_id, name=clean_name)
    except TelegramRetryAfter as exc:
        await asyncio.sleep(float(exc.retry_after) + 1.0)
        return await bot.create_forum_topic(chat_id=chat_id, name=clean_name)


async def _rename_topic_safe(
    bot: Bot, chat_id: int, thread_id: int, name: str
) -> Literal["renamed", "unchanged", "invalid"]:
    """Rename a forum topic safely; return 'renamed', 'unchanged', or 'invalid'."""
    clean_name = name.strip()[:120]
    if not clean_name:
        return "unchanged"
    for attempt in range(2):
        try:
            await bot.edit_forum_topic(
                chat_id=chat_id,
                message_thread_id=thread_id,
                name=clean_name,
            )
            await asyncio.sleep(0.35)
            return "renamed"
        except TelegramRetryAfter as exc:
            if attempt == 0:
                await asyncio.sleep(float(exc.retry_after) + 1.0)
                continue
            return "unchanged"
        except TelegramBadRequest as exc:
            msg = str(exc).lower()
            if "not modified" in msg or "topic_not_modified" in msg:
                return "unchanged"
            if "topic_id_invalid" in msg or "thread not found" in msg or "topic_deleted" in msg:
                return "invalid"
            logger.warning("Could not rename topic #{}: {}", thread_id, exc)
            return "unchanged"
        except Exception as exc:
            logger.warning("Unexpected error renaming topic #{}: {}", thread_id, exc)
            return "unchanged"
    return "unchanged"


async def _rename_general_topic_safe(bot: Bot, chat_id: int, name: str) -> bool:
    """Rename the group's General topic safely; return True if updated."""
    clean_name = name.strip()[:120]
    if not clean_name:
        return False
    try:
        await bot.edit_general_forum_topic(chat_id=chat_id, name=clean_name)
        await asyncio.sleep(0.35)
        return True
    except TelegramBadRequest as exc:
        if "not modified" in str(exc).lower():
            return False
        logger.warning("Could not rename General topic: {}", exc)
        return False
    except Exception as exc:
        logger.warning("Unexpected error renaming General topic: {}", exc)
        return False


async def ensure_watch_topic(
    bot: Bot,
    target_group_id: int,
    item: WatchItemRecord,
    watch_repo: WatchRepository,
    sync_name: bool = False,
) -> tuple[WatchItemRecord, bool, bool]:
    """Ensure a Watchlist item has a live Forum Topic, creating/renaming if needed.

    Returns (updated_watch_item, created_new_bool, renamed_bool).
    """
    target_name = f"🎯 {item.name}"[:120]
    if item.target_thread_id is not None:
        if await _topic_exists(bot, target_group_id, item.target_thread_id):
            renamed = False
            recreate = False
            if sync_name:
                status = await _rename_topic_safe(
                    bot, target_group_id, item.target_thread_id, target_name
                )
                renamed = status == "renamed"
                recreate = status == "invalid"
            if not recreate:
                return item, False, renamed
        logger.warning(
            "Topic thread_id={} for watch '{}' no longer exists; recreating...",
            item.target_thread_id,
            item.slug,
        )

    topic = await _create_topic_with_retry(bot, target_group_id, target_name)
    updated = await watch_repo.bind_thread(item.id, topic.message_thread_id)
    await asyncio.sleep(0.4)
    assert updated is not None
    logger.info(
        "Created & bound topic '{}' (thread_id={}) for watch '{}'",
        target_name,
        topic.message_thread_id,
        item.slug,
    )
    return updated, True, False


async def auto_provision_all_topics(
    bot: Bot,
    target_group_id: int,
    watch_repo: WatchRepository,
    settings_repo: SettingsRepository,
    sync_names: bool = True,
) -> list[str]:
    """Create missing Forum Topics and synchronize existing topic names."""
    changes: list[str] = []

    if sync_names:
        if await _rename_general_topic_safe(bot, target_group_id, GENERAL_TOPIC_NAME):
            changes.append(f"✏️ Đổi tên General -> {GENERAL_TOPIC_NAME}")

    watches = await watch_repo.list_watches()
    for item in watches:
        updated, created, renamed = await ensure_watch_topic(
            bot, target_group_id, item, watch_repo, sync_name=sync_names
        )
        if created:
            changes.append(f"➕ 🎯 {updated.name} (Topic #{updated.target_thread_id})")
        elif renamed:
            changes.append(f"✏️ 🎯 {updated.name} (Topic #{updated.target_thread_id})")

    routes = await settings_repo.list_topic_routes()
    for cat, thread_id, enabled in routes:
        if not enabled:
            continue
        topic_name = CATEGORY_TOPIC_NAMES.get(cat, f"📂 {cat}")
        if thread_id is not None and await _topic_exists(bot, target_group_id, thread_id):
            if not sync_names:
                continue
            status = await _rename_topic_safe(bot, target_group_id, thread_id, topic_name)
            if status == "renamed":
                changes.append(f"✏️ {topic_name} (Topic #{thread_id})")
                continue
            if status == "unchanged":
                continue
            logger.warning("Topic #{} for category '{}' is invalid; recreating...", thread_id, cat)

        topic = await _create_topic_with_retry(bot, target_group_id, topic_name)
        await settings_repo.bind_category_topic(cat, topic.message_thread_id)
        changes.append(f"➕ {topic_name} (Topic #{topic.message_thread_id})")
        logger.info(
            "Created & bound topic '{}' (thread_id={}) for category '{}'",
            topic_name,
            topic.message_thread_id,
            cat,
        )
        await asyncio.sleep(0.4)

    return changes
