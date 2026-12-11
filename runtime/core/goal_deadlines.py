"""Shared Goal deadline policy without importing Goal services or persistence."""

import re
from datetime import datetime, timezone


def deadline_state(note: str | None, now: datetime) -> str:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("timezone-aware deadline comparison required")
    text = (note or "").strip()
    if not text:
        return "unset"
    if text == "无期限":
        return "unlimited"
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:\d{2})", text):
        return "unconfirmed"
    try:
        deadline = datetime.fromisoformat(text)
    except ValueError:
        return "unconfirmed"
    return "expired" if now.astimezone(timezone.utc) >= deadline.astimezone(timezone.utc) else "future"
