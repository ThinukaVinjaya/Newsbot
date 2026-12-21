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
    """Choose a publication or source-update timestamp, never a discovery time."""
    candidates = (
        ("published_at", "publication"),
        ("source_updated_at", "source_update"),
        ("updated_at", "source_update"),
    )
    for field, reference_type in candidates:
        parsed = normalize_datetime(article.get(field))
        if parsed is not None:
            return parsed, reference_type
    return None, None


def normalize_freshness_fields(article: dict) -> None:
    """Normalize publication/source-update timestamps in place, tracking malformed values."""
    invalid = bool(article.get("_invalid_freshness_timestamp"))
    for field in ("published_at", "source_updated_at", "updated_at"):
        if field not in article:
            continue
        raw_value = article[field]
        normalized = normalize_datetime(raw_value)
        if raw_value not in (None, "") and normalized is None:
            invalid = True
        article[field] = normalized
    if invalid:
        article["_invalid_freshness_timestamp"] = True
    else:
        article.pop("_invalid_freshness_timestamp", None)


def evaluate_freshness(
    article: dict,
    max_age_hours: int = 48,
    now: datetime | None = None,
    *,
    future_tolerance_hours: int = 6,
) -> tuple[str, datetime | None, str]:
    """Single shared freshness rule across every pipeline stage.

    Returns (status, reference_datetime, reference_type) where status is one of:
    'fresh', 'stale', 'future_dated', 'undated', 'invalid_date'.
    Never uses collected_at, first_seen_at, discovered_at, or current time.
    """
    freshness_date, reference_type = freshness_reference(article)
    if freshness_date is None:
        invalid = bool(article.get("_invalid_freshness_timestamp")) or any(
            article.get(field) not in (None, "")
            and normalize_datetime(article.get(field)) is None
            for field in ("published_at", "source_updated_at", "updated_at")
        )
        status = "invalid_date" if invalid else "undated"
        return status, None, status

    reference_time = normalize_datetime(now) or utc_now()
    age_seconds = (reference_time - freshness_date).total_seconds()
    if age_seconds < -future_tolerance_hours * 3600:
        return "future_dated", freshness_date, reference_type or "publication"
    status = "fresh" if age_seconds <= max_age_hours * 3600 else "stale"
    return status, freshness_date, reference_type or "publication"
