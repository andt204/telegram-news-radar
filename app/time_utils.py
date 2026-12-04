"""Centralized UTC+7 (Vietnam timezone) helpers for storage, scheduling, and UI formatting."""

from datetime import datetime, timedelta, timezone

TZ_UTC7 = timezone(timedelta(hours=7), name="UTC+7")


def now_utc7() -> datetime:
    """Return timezone-aware current datetime in UTC+7."""
    return datetime.now(TZ_UTC7)


def now_utc7_iso() -> str:
    """Return current ISO-8601 timestamp string in UTC+7 (+07:00)."""
    return datetime.now(TZ_UTC7).isoformat()


def to_utc7(value: datetime | str | None) -> datetime | None:
    """Convert a datetime or ISO-8601 string (naive assumed UTC) into UTC+7."""
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        dt = value

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TZ_UTC7)


def format_utc7(
    value: datetime | str | None,
    fmt: str = "%H:%M:%S %d/%m/%Y (UTC+7)",
    fallback: str = "Chưa có",
) -> str:
    """Format a datetime or ISO timestamp into a human-readable UTC+7 string."""
    dt = to_utc7(value)
    if dt is None:
        return fallback
    return dt.strftime(fmt)
