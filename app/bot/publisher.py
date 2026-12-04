"""Telegram Bot API publisher with flood-limit handling and topic routing."""

import asyncio
from pathlib import Path

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InlineKeyboardMarkup
from loguru import logger

from app.bot.formatter import format_post_html
from app.bot.keyboards import build_post_keyboard
from app.models.schemas import AIAnalysisResult, RawPost, WatchItemRecord


class TelegramPublisher:
    """Sends formatted news items and digests into Telegram Supergroup Topics."""

    def __init__(self, bot: Bot, target_group_id: int | None) -> None:
        self.bot = bot
        self.target_group_id = target_group_id
        self._send_lock = asyncio.Lock()

    async def publish_post(
        self,
        *,
        post_id: int,
        raw_post: RawPost,
        analysis: AIAnalysisResult,
        matched_watches: list[WatchItemRecord],
        thread_ids: list[int | None],
        is_watch_hit: bool,
    ) -> int:
        """Deliver post to each target thread_id and return count of successful deliveries."""
        if not self.target_group_id:
            logger.warning("TARGET_GROUP_ID is not set; skipping publish for post #{}", post_id)
            return 0

        targets = thread_ids or [None]
        action_url = analysis.deal_info.action_url if analysis.deal_info else ""
        keyboard = build_post_keyboard(post_id, raw_post.url, action_url)

        first_image = next(
            (p for p in raw_post.media_paths if Path(p).exists()),
            None,
        )
        full_html = format_post_html(raw_post, analysis, matched_watches, is_watch_hit, max_len=3800)
        caption_html = format_post_html(raw_post, analysis, matched_watches, is_watch_hit, max_len=980)

        sent_count = 0
        for thread_id in targets:
            use_photo = first_image is not None and len(full_html) <= 980
            ok = await self._send_one(
                thread_id=thread_id,
                text_html=caption_html if use_photo else full_html,
                photo_path=first_image if use_photo else None,
                reply_markup=keyboard,
            )
            if ok:
                sent_count += 1
        return sent_count

    async def send_digest(self, text_html: str, thread_id: int | None) -> bool:
        """Send a daily digest summary into the Digest topic (or General fallback)."""
        if not self.target_group_id:
            logger.warning("TARGET_GROUP_ID is not set; cannot send daily digest.")
            return False
        return await self._send_one(
            thread_id=thread_id,
            text_html=text_html,
            photo_path=None,
            reply_markup=None,
        )

    async def notify_admin(self, chat_id: int, text_html: str) -> None:
        """Send a short status feedback message to the triggering admin chat."""
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=text_html,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            logger.debug("Failed notifying admin {}: {}", chat_id, exc)

    async def _send_one(
        self,
        *,
        thread_id: int | None,
        text_html: str,
        photo_path: str | None,
        reply_markup: InlineKeyboardMarkup | None,
    ) -> bool:
        async with self._send_lock:
            for attempt in range(2):
                try:
                    await self._dispatch(
                        thread_id=thread_id,
                        text_html=text_html,
                        photo_path=photo_path,
                        reply_markup=reply_markup,
                    )
                    await asyncio.sleep(0.3)
                    return True
                except TelegramRetryAfter as exc:
                    wait_sec = float(exc.retry_after) + 1.0
                    logger.warning("Telegram FloodWait: sleeping {}s", wait_sec)
                    await asyncio.sleep(wait_sec)
                except TelegramBadRequest as exc:
                    msg = str(exc).lower()
                    if "message thread not found" in msg and thread_id is not None:
                        logger.warning(
                            "Topic thread_id={} not found in group; falling back to General",
                            thread_id,
                        )
                        thread_id = None
                        continue
                    if photo_path is not None and attempt == 0:
                        logger.warning("Photo send failed ({}), falling back to text", exc)
                        photo_path = None
                        continue
                    logger.error("TelegramBadRequest while publishing: {}", exc)
                    return False
                except Exception as exc:
                    logger.exception("Unexpected error publishing Telegram message: {}", exc)
                    return False
        return False

    async def _dispatch(
        self,
        *,
        thread_id: int | None,
        text_html: str,
        photo_path: str | None,
        reply_markup: InlineKeyboardMarkup | None,
    ) -> None:
        assert self.target_group_id is not None
        if photo_path is not None:
            await self.bot.send_photo(
                chat_id=self.target_group_id,
                message_thread_id=thread_id,
                photo=FSInputFile(photo_path),
                caption=text_html,
                parse_mode=ParseMode.HTML,
                reply_markup=reply_markup,
            )
        else:
            await self.bot.send_message(
                chat_id=self.target_group_id,
                message_thread_id=thread_id,
                text=text_html,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=reply_markup,
            )
