from pathlib import Path
from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest

from app.bot.topic_provisioner import GENERAL_TOPIC_NAME, auto_provision_all_topics
from app.models.database import Database
from app.repositories.settings_repo import SettingsRepository
from app.repositories.watch_repo import WatchRepository


class FakeBot:
    def __init__(self, existing_names: dict[int, str]) -> None:
        self.topic_names: dict[int, str] = dict(existing_names)
        self.general_name: str = "General"
        self.created_topics: list[tuple[int, str, int]] = []
        self._next_id = 100

    async def send_chat_action(self, *, chat_id: int, action: str, message_thread_id: int):
        if message_thread_id not in self.topic_names:
            raise TelegramBadRequest(method=None, message="Bad Request: message thread not found")
        return True

    async def create_forum_topic(self, *, chat_id: int, name: str):
        tid = self._next_id
        self._next_id += 1
        self.topic_names[tid] = name
        self.created_topics.append((chat_id, name, tid))
        return SimpleNamespace(message_thread_id=tid, name=name)

    async def edit_forum_topic(self, *, chat_id: int, message_thread_id: int, name: str):
        if message_thread_id not in self.topic_names:
            raise TelegramBadRequest(method=None, message="Bad Request: TOPIC_ID_INVALID")
        if self.topic_names.get(message_thread_id) == name:
            raise TelegramBadRequest(method=None, message="Bad Request: TOPIC_NOT_MODIFIED")
        self.topic_names[message_thread_id] = name
        return True

    async def edit_general_forum_topic(self, *, chat_id: int, name: str):
        if self.general_name == name:
            raise TelegramBadRequest(method=None, message="Bad Request: TOPIC_NOT_MODIFIED")
        self.general_name = name
        return True


async def test_auto_provision_topics_creates_missing_and_renames_existing(tmp_path: Path):
    db = Database(str(tmp_path / "topics.db"))
    await db.connect()

    watch_repo = WatchRepository(db)
    settings_repo = SettingsRepository(db)

    # One alive watch topic with old informal name (thread 5), one deleted (thread 99)
    await watch_repo.create_watch("Gói AI", "AI credits", slug="ai_plans", target_thread_id=5)
    await watch_repo.create_watch("Free VPS", "VPS deals", slug="free_vps", target_thread_id=99)

    await settings_repo.bind_category_topic("Digest", 11)
    await settings_repo.bind_category_topic("AI", None)
    await settings_repo.bind_category_topic("Tech", None)

    fake_bot = FakeBot(existing_names={5: "ai_old", 11: "digest"})
    changes = await auto_provision_all_topics(
        fake_bot,  # type: ignore[arg-type]
        -100999,
        watch_repo,
        settings_repo,
        sync_names=True,
    )

    assert fake_bot.general_name == GENERAL_TOPIC_NAME
    assert fake_bot.topic_names[5] == "🎯 Gói AI"
    assert fake_bot.topic_names[11] == "🌙 Bản tin cuối ngày"

    w_ai = await watch_repo.get_by_slug("ai_plans")
    w_vps = await watch_repo.get_by_slug("free_vps")
    assert w_ai is not None and w_ai.target_thread_id == 5
    assert w_vps is not None and w_vps.target_thread_id == 100

    routes = await settings_repo.get_topic_routes()
    assert routes["Digest"] == 11
    assert routes["AI"] == 101
    assert routes["Tech"] == 102
    assert len(changes) == 6  # General + #5 + #11 + 3 created (#100, #101, #102)

    # Second run sees all names already synced -> no changes
    changes_again = await auto_provision_all_topics(
        fake_bot,  # type: ignore[arg-type]
        -100999,
        watch_repo,
        settings_repo,
        sync_names=True,
    )
    assert changes_again == []

    await db.close()
