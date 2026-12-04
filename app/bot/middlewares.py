"""Admin authorization helpers for bot commands and callback queries."""

from app.config import Settings


def is_admin(user_id: int | None, settings: Settings) -> bool:
    """Return True if the Telegram user ID is listed in ADMIN_USER_IDS."""
    if user_id is None:
        return False
    return user_id in settings.admin_user_ids
