"""Telethon Userbot listener for realtime Telegram channel monitoring."""

import asyncio
from datetime import datetime
from pathlib import Path

from loguru import logger
from telethon import TelegramClient, events
from telethon.errors import UserAlreadyParticipantError
from telethon.tl.functions.channels import JoinChannelRequest
from telethon.tl.types import Message

from app.config import Settings
from app.models.schemas import RawPost, SourceRecord
from app.repositories.post_repo import PostRepository
from app.repositories.source_repo import SourceRepository
from app.time_utils import now_utc7, to_utc7


def _format_channel_peer_id(raw_id: int) -> str:
    """Normalize a Telethon channel_id into Bot-API style -100... string."""
    s = str(raw_id)
    if s.startswith("-100"):
        return s
    return f"-100{abs(raw_id)}"


class TelegramUserbot:
    """Listens passively to monitored Telegram channels and buffers media albums."""

    def __init__(
        self,
        settings: Settings,
        source_repo: SourceRepository,
        post_repo: PostRepository,
        queue: asyncio.Queue[RawPost],
    ) -> None:
        self.settings = settings
        self.source_repo = source_repo
        self.post_repo = post_repo
        self.queue = queue
        self.client: TelegramClient | None = None
        self._running = False
        self._album_messages: dict[tuple[int, int], list[Message]] = {}
        self._album_tasks: dict[tuple[int, int], asyncio.Task] = {}

    @property
    def is_running(self) -> bool:
        return self._running and self.client is not None

    async def start(self) -> bool:
        """Connect using an existing Telethon session without blocking on stdin."""
        if not self.settings.has_userbot_credentials:
            logger.info("Telethon credentials not set; running in RSS/Reddit-only mode.")
            return False

        session_file = Path(self.settings.telegram_session_path)
        if not session_file.exists():
            logger.warning(
                "Telethon session '{}' not found. Run `python scripts/auth_telethon.py` first to enable Telegram channel listening.",
                session_file,
            )
            return False

        client = TelegramClient(
            str(session_file),
            self.settings.telegram_api_id,
            self.settings.telegram_api_hash,
        )
        await client.connect()
        if not await client.is_user_authorized():
            logger.warning(
                "Telethon session is not authorized. Run `python scripts/auth_telethon.py` to sign in."
            )
            await client.disconnect()
            return False

        self.client = client
        self.client.add_event_handler(self._on_new_message, events.NewMessage())
        self._running = True
        me = await self.client.get_me()
        logger.info("Telethon Userbot connected as {} ({})", me.first_name, me.id)
        return True

    async def stop(self) -> None:
        """Cancel pending album timers and disconnect Telethon client."""
        self._running = False
        for task in list(self._album_tasks.values()):
            task.cancel()
        self._album_tasks.clear()
        self._album_messages.clear()
        if self.client is not None:
            await self.client.disconnect()
            self.client = None

    async def _find_matching_source(self, event) -> SourceRecord | None:
        """Match an incoming Telethon message against enabled Telegram sources in DB."""
        sources = await self.source_repo.list_sources(
            source_type="telegram", enabled_only=True
        )
        if not sources:
            return None

        chat = await event.get_chat()
        username = getattr(chat, "username", None)
        chat_id = getattr(chat, "id", None)
        norm_username = f"@{username.lower()}" if username else None
        norm_peer_id = _format_channel_peer_id(chat_id) if chat_id is not None else None

        for src in sources:
            ident = src.identifier.strip().lower()
            if norm_username and ident == norm_username:
                return src
            if norm_peer_id and ident == norm_peer_id:
                return src
        return None

    async def _on_new_message(self, event: events.NewMessage.Event) -> None:
        try:
            source = await self._find_matching_source(event)
            if source is None:
                return

            message: Message = event.message
            if message.grouped_id:
                key = (event.chat_id, message.grouped_id)
                self._album_messages.setdefault(key, []).append(message)
                if key not in self._album_tasks:
                    self._album_tasks[key] = asyncio.create_task(
                        self._flush_album_later(key, source)
                    )
            else:
                await self._emit_messages([message], source)
        except Exception as exc:
            logger.exception("Error handling Telethon message: {}", exc)

    async def _flush_album_later(
        self, key: tuple[int, int], source: SourceRecord
    ) -> None:
        try:
            await asyncio.sleep(self.settings.album_buffer_seconds)
            messages = self._album_messages.pop(key, [])
            self._album_tasks.pop(key, None)
            if messages:
                messages.sort(key=lambda m: m.id)
                await self._emit_messages(messages, source)
        except asyncio.CancelledError:
            self._album_messages.pop(key, None)
            self._album_tasks.pop(key, None)

    async def _emit_messages(
        self, messages: list[Message], source: SourceRecord
    ) -> None:
        primary = messages[0]
        ext_id = f"tg:{source.id}:{primary.id}"
        if await self.post_repo.is_seen(source.id, ext_id):
            return

        texts = [m.message.strip() for m in messages if m.message and m.message.strip()]
        full_text = "\n\n".join(texts).strip()

        chat = await primary.get_chat()
        username = getattr(chat, "username", None)
        chat_title = getattr(chat, "title", None) or source.title
        if username:
            post_url = f"https://t.me/{username}/{primary.id}"
        else:
            raw_cid = str(getattr(chat, "id", "")).lstrip("-")
            if raw_cid.startswith("100"):
                raw_cid = raw_cid[3:]
            post_url = f"https://t.me/c/{raw_cid}/{primary.id}" if raw_cid else ""

        media_paths: list[str] = []
        media_dir = Path(self.settings.tmp_media_dir)
        media_dir.mkdir(parents=True, exist_ok=True)
        for idx, msg in enumerate(messages):
            if len(media_paths) >= 4:
                break
            if msg.photo:
                out_path = media_dir / f"tg_{source.id}_{primary.id}_{idx}.jpg"
                try:
                    downloaded = await self.client.download_media(msg.photo, file=str(out_path))
                    if downloaded:
                        media_paths.append(str(downloaded))
                except Exception as exc:
                    logger.debug("Failed downloading Telegram media: {}", exc)

        first_line = full_text.splitlines()[0][:180] if full_text else f"Bai dang tu {chat_title}"
        published = to_utc7(primary.date) or now_utc7()

        raw_post = RawPost(
            source_id=source.id,
            source_type="telegram",
            source_name=chat_title,
            external_id=ext_id,
            title=first_line,
            content=full_text,
            url=post_url,
            media_paths=media_paths,
            published_at=published,
            priority=source.priority,
            preferred_thread_id=source.preferred_thread_id,
        )
        await self.queue.put(raw_post)

    async def list_joined_channels(self, limit: int = 50) -> list[dict[str, str]]:
        """List channels/megagroups the Userbot account has already joined."""
        if not self.is_running or self.client is None:
            return []

        results: list[dict[str, str]] = []
        async for dialog in self.client.iter_dialogs(limit=150):
            if not dialog.is_channel:
                continue
            entity = dialog.entity
            username = getattr(entity, "username", None)
            peer_id = _format_channel_peer_id(entity.id)
            identifier = f"@{username.lower()}" if username else peer_id
            results.append(
                {
                    "identifier": identifier,
                    "title": dialog.name or identifier,
                    "kind": "public" if username else "private",
                }
            )
            if len(results) >= limit:
                break
        return results

    async def join_channel_safe(self, identifier: str) -> tuple[bool, str]:
        """Join a public Telegram channel safely if Userbot is connected."""
        if not self.is_running or self.client is None:
            return False, "Userbot chua bat hoac chua dang nhap session."
        if identifier.startswith("-100"):
            return True, identifier
        try:
            entity = await self.client.get_entity(identifier)
            try:
                await self.client(JoinChannelRequest(entity))
            except UserAlreadyParticipantError:
                pass
            title = getattr(entity, "title", None) or identifier
            return True, title
        except Exception as exc:
            return False, f"Khong the join {identifier}: {exc}"
