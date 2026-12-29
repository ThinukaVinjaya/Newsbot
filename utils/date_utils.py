from __future__ import annotations

from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

COLOMBO_TZ = ZoneInfo("Asia/Colombo")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_colombo(value: object) -> datetime | None:
    parsed = normalize_datetime(value)
    if parsed is None:
        return None
    return parsed.astimezone(COLOMBO_TZ)


def colombo_date(value: object) -> date | None:
    local = to_colombo(value)
    return local.date() if local is not None else None


def classify_article_recency(
    article: dict,
    now: datetime | None = None,
) -> str:
    """Classify an article into NEWLY_PUBLISHED_TODAY, IMPORTANT_UPDATE, RECENT_24H, OLDER, or UNKNOWN."""
    current_utc = normalize_datetime(now) or utc_now()
    today_local = current_utc.astimezone(COLOMBO_TZ).date()
    published = normalize_datetime(article.get("published_at"))
    updated = normalize_datetime(
        article.get("source_updated_at") or article.get("updated_at")
    )
    if published is None:
        if updated is None:
            return "UNKNOWN"
        updated_local = updated.astimezone(COLOMBO_TZ).date()
        if updated_local == today_local:
            return "NEWLY_PUBLISHED_TODAY"
        if (current_utc - updated).total_seconds() <= 24 * 3600:
            return "RECENT_24H"
        return "OLDER"

    published_local = published.astimezone(COLOMBO_TZ).date()
    if published_local == today_local:
        return "NEWLY_PUBLISHED_TODAY"

    if (
        updated is not None
        and updated > published
        and (updated - published).total_seconds() >= 1800
        and updated.astimezone(COLOMBO_TZ).date() == today_local
    ):
        return "IMPORTANT_UPDATE"

    age_seconds = (current_utc - published).total_seconds()
    if age_seconds <= 24 * 3600:
        return "RECENT_24H"
    return "OLDER"


def freshness_tier(
    article: dict,
    now: datetime | None = None,
) -> int:
    """Return freshness bucket 0 (<1h) .. 5 (24-48h) .. 6 (>48h/unknown)."""
    current_utc = normalize_datetime(now) or utc_now()
    ref, _ = freshness_reference(article)
    if ref is None:
        return 6
    age_hours = max(0.0, (current_utc - ref).total_seconds() / 3600.0)
    if age_hours <= 1.0:
        return 0
    if age_hours <= 3.0:
        return 1
    if age_hours <= 6.0:
        return 2
    if age_hours <= 12.0:
        return 3
    if age_hours <= 24.0:
        return 4
    if age_hours <= 48.0:
        return 5
    if age_hours <= 72.0:
        return 6
    if age_hours <= 168.0:
        return 7
    return 8


def evaluate_freshness_band(
    article: dict,
    now: datetime | None = None,
    *,
    fresh_hours: int = 24,
    normal_hours: int = 48,
    extended_hours: int = 72,
    max_age_hours: int = 168,
    future_tolerance_hours: int = 6,
) -> tuple[str, float | None]:
    """Classify article age into freshness-first bands without altering published_at."""
    current_utc = normalize_datetime(now) or utc_now()
    ref, _ = freshness_reference(article)
    if ref is None:
        invalid = bool(article.get("_invalid_freshness_timestamp")) or any(
            article.get(field) not in (None, "")
            for field in ("published_at", "source_updated_at", "updated_at")
        )
        return ("invalid_date" if invalid else "undated"), None
    age_hours = round((current_utc - ref).total_seconds() / 3600.0, 2)
    if age_hours < -float(future_tolerance_hours):
        return "future_dated", age_hours
    if age_hours <= fresh_hours:
        return "0_24h_priority", max(0.0, age_hours)
    if age_hours <= normal_hours:
        return "24_48h_normal", age_hours
    if age_hours <= extended_hours:
        return "48_72h_extended", age_hours
    if age_hours <= max_age_hours:
        return "72_168h_high_value", age_hours
    return "over_168h_stale", age_hours


def compute_delay_metrics(
    article: dict,
    *,
    detected_at: datetime | None = None,
    delivered_at: datetime | None = None,
) -> dict[str, float | None]:
    """Compute publication-to-detection and detection-to-delivery delays when timestamps exist."""
    ref, _ = freshness_reference(article)
    det = normalize_datetime(
        detected_at
        or article.get("first_detected_at")
        or article.get("first_seen_at")
        or article.get("collected_at")
    )
    deliv = normalize_datetime(delivered_at or article.get("delivered_at"))
    pub_to_det = (
        round(max(0.0, (det - ref).total_seconds()) / 60.0, 1)
        if ref is not None and det is not None
        else None
    )
    det_to_deliv = (
        round(max(0.0, (deliv - det).total_seconds()) / 60.0, 1)
        if det is not None and deliv is not None
        else None
    )
    total_delay = (
        round(max(0.0, (deliv - ref).total_seconds()) / 60.0, 1)
        if ref is not None and deliv is not None
        else None
    )
    return {
        "publication_to_detection_minutes": pub_to_det,
        "detection_to_delivery_minutes": det_to_deliv,
        "total_delay_minutes": total_delay,
    }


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
    """Choose the latest reliable source timestamp, never a discovery time."""
    published = normalize_datetime(article.get("published_at"))
    updates = (
        normalize_datetime(article.get("source_updated_at")),
        normalize_datetime(article.get("updated_at")),
    )
    source_update = max(
        (value for value in updates if value is not None),
        default=None,
    )
    if source_update is not None and (
        published is None or source_update > published
    ):
        return source_update, "source_update"
    if published is not None:
        return published, "publication"
    if source_update is not None:
        return source_update, "source_update"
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
