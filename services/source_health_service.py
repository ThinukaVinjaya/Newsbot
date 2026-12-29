from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

from collectors.rss_collector import collect_feed
from services.category_service import (
    CANONICAL_CATEGORIES,
    CANONICAL_GENERAL_CATEGORIES,
    normalize_category,
)
from utils.date_utils import parse_date

LOG = logging.getLogger(__name__)

SOURCE_REGIONS = (
    "North America",
    "South America",
    "Europe",
    "South Asia",
    "East Asia",
    "Southeast Asia",
    "Central Asia",
    "Middle East",
    "Africa",
    "Oceania",
)

SOURCE_CATEGORIES = CANONICAL_CATEGORIES


def _metadata(source: dict) -> dict:
    return {
        "source_id": source.get("source_id") or source.get("name", "unnamed source"),
        "source_name": source.get("organization_name") or source.get("name", "unnamed source"),
        "organization_name": source.get("organization_name") or source.get("name"),
        "description": source.get("description"),
        "official_domain": source.get("official_domain"),
        "category": source.get("category"),
        "supported_categories": source.get(
            "supported_categories",
            [source.get("category")] if source.get("category") else [],
        ),
        "country": source.get("country", "Unknown"),
        "region": source.get("region", "Unknown"),
        "language": source.get("language", "Unknown"),
        "source_url": source.get("source_url"),
        "feed_url": source.get("feed_url"),
        "feed_type": source.get("feed_type"),
        "api_endpoint": source.get("api_endpoint"),
        "authentication_required": source.get("authentication_required", False),
        "source_type": source.get("source_type"),
        "source_tier": source.get("source_tier"),
        "verification_status": source.get(
            "verification_status",
            "PENDING_VERIFICATION",
        ),
        "verification_method": source.get("verification_method"),
        "enabled": source.get("enabled", True),
        "expected_interval_hours": source.get("expected_interval_hours", 24),
        "etag": source.get("etag"),
        "last_modified": source.get("last_modified"),
        "status_code": source.get("status_code"),
    }


def collect_all(sources: list[dict]) -> tuple[list[dict], list[dict]]:
    articles, health = [], []

    def collect_one(source: dict) -> tuple[list[dict], dict]:
        metadata = _metadata(source)
        started = time.perf_counter()
        try:
            if source.get("source_type") and source.get("source_type") not in {
                "rss",
                "atom",
            }:
                raise NotImplementedError(
                    f"No collector adapter is registered for {source.get('source_type')}"
                )
            found = collect_feed(source)
            publication_dates = [
                date
                for article in found
                if isinstance((date := article.get("published_at")), datetime)
            ]
            duration_seconds = round(time.perf_counter() - started, 3)
            record = {
                **metadata,
                "record_kind": "news_source",
                "status_code": source.get("status_code"),
                "etag": source.get("etag"),
                "last_modified": source.get("last_modified"),
                "last_published_article_at": (
                    max(publication_dates) if publication_dates else None
                ),
                "ok": True,
                "health_state": "HEALTHY" if found else "NO_NEW_ARTICLES",
                "fetch_duration_seconds": duration_seconds,
                "count": len(found),
                "error": None,
            }
            LOG.info(
                "[SOURCE] %s fetched %d articles in %.2fs",
                metadata["source_name"],
                len(found),
                duration_seconds,
            )
            return found, record
        except Exception as exc:
            LOG.warning(
                "[SOURCE] %s failed after %.2fs (%s)",
                metadata["source_id"],
                time.perf_counter() - started,
                type(exc).__name__,
            )
            return [], {
                **metadata,
                "record_kind": "news_source",
                "status_code": getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    source.get("status_code"),
                ),
                "ok": False,
                "health_state": "FAILED",
                "fetch_duration_seconds": round(time.perf_counter() - started, 3),
                "count": 0,
                "error": type(exc).__name__,
            }

    if not sources:
        return articles, health

    with ThreadPoolExecutor(max_workers=min(10, len(sources))) as executor:
        futures = [executor.submit(collect_one, source) for source in sources]
        for future in as_completed(futures):
            try:
                found, record = future.result(timeout=20)
            except Exception as exc:
                found, record = [], {
                    "record_kind": "news_source",
                    "ok": False,
                    "count": 0,
                    "error": type(exc).__name__,
                }
            articles.extend(found)
            health.append(record)
    return articles, health


def source_health_status(
    source: dict,
    now: datetime | None = None,
) -> str:
    if source.get("enabled") is False:
        return "DISABLED"
    if str(source.get("verification_status", "")).upper() == "PENDING_VERIFICATION":
        return "PENDING_VERIFICATION"

    try:
        failures = max(0, int(source.get("consecutive_failures", 0) or 0))
    except (TypeError, ValueError):
        failures = 0
    if failures >= 3:
        return "UNAVAILABLE"
    if failures:
        return "DEGRADED"

    freshness_timestamp = (
        source.get("last_published_article_at")
        or source.get("last_successful_fetch_at")
        or source.get("last_successful_fetch")
    )
    if isinstance(freshness_timestamp, str):
        freshness_timestamp = parse_date(freshness_timestamp)
    if not isinstance(freshness_timestamp, datetime):
        return "DEGRADED"
    if freshness_timestamp.tzinfo is None:
        freshness_timestamp = freshness_timestamp.replace(tzinfo=timezone.utc)

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    try:
        interval = max(1, int(source.get("expected_interval_hours", 24)))
    except (TypeError, ValueError):
        interval = 24
    age = now.astimezone(timezone.utc) - freshness_timestamp.astimezone(timezone.utc)
    if age > timedelta(hours=interval * 3):
        return "STALE"
    return "HEALTHY"


def source_coverage_report(
    sources: list[dict],
    *,
    last_global_collection=None,
    new_articles: int = 0,
    duplicates_rejected: int = 0,
    now: datetime | None = None,
) -> dict:
    if now is None and isinstance(last_global_collection, str):
        now = parse_date(last_global_collection)
    statuses = {
        "HEALTHY": 0,
        "DEGRADED": 0,
        "UNAVAILABLE": 0,
        "STALE": 0,
        "DISABLED": 0,
        "PENDING_VERIFICATION": 0,
    }
    categories = {category: 0 for category in SOURCE_CATEGORIES}
    countries: dict[str, int] = {}
    regions: dict[str, int] = {}
    languages: dict[str, int] = {}
    active_categories = set()
    verified_active = 0

    for source in sources:
        status = source_health_status(source, now)
        statuses[status] += 1
        is_verified_active = (
            source.get("enabled") is True
            and source.get("verification_status") == "VERIFIED"
        )
        if not is_verified_active:
            continue
        verified_active += 1
        source_categories = source.get("supported_categories") or (
            [source["category"]] if source.get("category") else []
        )
        for category in source_categories:
            normalized_category = normalize_category(category)
            if normalized_category is None:
                continue
            categories[normalized_category] = (
                categories.get(normalized_category, 0) + 1
            )
            active_categories.add(normalized_category)
        for field, counts in (
            ("country", countries),
            ("region", regions),
            ("language", languages),
        ):
            value = source.get(field) or "Unknown"
            counts[value] = counts.get(value, 0) + 1

    source_regions = {
        source.get("region")
        for source in sources
        if source.get("enabled") is True
        and source.get("verification_status") == "VERIFIED"
    }
    gaps = [
        f"No verified active source is registered for {region}."
        for region in SOURCE_REGIONS
        if region not in source_regions
    ]
    gaps.extend(
        f"No source is registered for {category}."
        for category in CANONICAL_GENERAL_CATEGORIES
        if category not in active_categories
    )
    return {
        "total_registered": len(sources),
        "enabled": sum(source.get("enabled") is True for source in sources),
        "verified": sum(
            source.get("verification_status") == "VERIFIED"
            for source in sources
        ),
        "verified_active": verified_active,
        "statuses": statuses,
        "by_category": categories,
        "by_country": dict(sorted(countries.items())),
        "by_region": dict(sorted(regions.items())),
        "by_language": dict(sorted(languages.items())),
        "last_global_collection": last_global_collection,
        "new_articles_collected": new_articles,
        "duplicate_articles_rejected": duplicates_rejected,
        "coverage_gaps": gaps,
    }
