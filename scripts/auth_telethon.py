"""One-time interactive script to sign in your secondary Telegram account for Telethon."""

import asyncio
from pathlib import Path
import sys

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from telethon import TelegramClient

from app.config import get_settings


async def main() -> None:
    settings = get_settings()
    settings.ensure_directories()

    if not settings.has_userbot_credentials:
        print(
            "LOI: Ban chua dien TELEGRAM_API_ID va TELEGRAM_API_HASH trong file .env.\n"
            "Hay lay tai https://my.telegram.org va cap nhat vao .env truoc khi chay script nay."
        )
        sys.exit(1)

    print(f"Dang khoi tao phien dang nhap Telethon tai: {settings.telegram_session_path}")
    print("Luu y: Nen dung tai khoan Telegram PHU (khong dung nick chinh).")

    client = TelegramClient(
        settings.telegram_session_path,
        settings.telegram_api_id,
        settings.telegram_api_hash,
    )
    await client.start()
    me = await client.get_me()
    print(f"Dang nhap thanh cong! Tai khoan: {me.first_name} (ID: {me.id})")
    print("Bay gio ban co the dong script va chay bot chinh.")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
