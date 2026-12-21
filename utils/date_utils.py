from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def parse_date(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def normalize_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        return parse_date(value)
    elif isinstance(value, tuple) and len(value) >= 6:
        try:
            parsed = datetime(*value[:6], tzinfo=timezone.utc)
        except (TypeError, ValueError, OverflowError):
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def freshness_reference(article: dict) -> tuple[datetime | None, str | None]:
    """Choose an original timestamp without inventing a publication date."""
    candidates = (
        ("published_at", "publication"),
        ("updated_at", "source_update"),
        ("source_updated_at", "source_update"),
        ("first_seen_at", "first_seen"),
        ("collected_at", "collection"),
        ("created_at", "collection"),
    )
    for field, reference_type in candidates:
        parsed = normalize_datetime(article.get(field))
        if parsed is not None:
            return parsed, reference_type
    return None, None

