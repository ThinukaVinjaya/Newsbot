from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import math
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import yaml

from collectors.arxiv_collector import collect_arxiv
from collectors.article_extractor import extract_article
from collectors.github_collector import collect_releases
from collectors.google_news_collector import (
    SEARCH_TERMS,
    collect_google_news,
    extract_embedded_publisher_url,
    is_google_news_url,
)
from config.source_registry import normalize_sources
from config.settings import Settings
from reports.digests import digest_period
from reports.daily_digest_formatter import format_daily_digest
from reports.weekly_digest_formatter import format_weekly_digest
from services.category_service import (
    CANONICAL_GENERAL_CATEGORIES,
    CANONICAL_CATEGORIES,
    category_subject_match,
    infer_primary_category,
    normalize_category,
)
from services.deduplication_service import (
    content_hash,
    find_duplicate,
    url_fingerprint,
)
from services.gemini_service import GeminiService
from services.general_news_classifier import (
    classify_general_news,
    normalize_general_decision,
)
from services.mongodb_service import MongoDBService, QUEUE_CATEGORY_ORDER
from services.mongodb_cleanup_service import MongoDBCleanupService
from services.database_reset_service import DatabaseResetService
from services.source_health_service import collect_all, source_health_status
from services.security_monitor_service import SecurityMonitorService
from services.security_monitor_service import (
    SecurityCancellation,
    SecurityPipelineCancelled,
)
from services.telegram_service import TelegramService
from services.verification_service import verification_status
from utils.date_utils import (
    classify_article_recency,
    compute_delay_metrics,
    evaluate_freshness,
    evaluate_freshness_band,
    freshness_reference,
    freshness_tier,
    normalize_datetime,
    normalize_freshness_fields,
    to_colombo,
    utc_now,
)
from utils.logging_utils import configure_logging
from utils.url_utils import is_usable_source_url, normalize_url


LOG = logging.getLogger(__name__)

SOURCE_CONFIG = Path(__file__).parent / "config" / "sources.yaml"


def _record_health(
    db: MongoDBService,
    source_id: str,
    source_name: str,
    ok: bool,
    count: int = 0,
    error: str | None = None,
    processed: bool = False,
) -> None:

    recorder = getattr(db, "record_source_health", None)

    if not recorder:
        return

    recorder({
        "source_id": source_id,
        "source_name": source_name,
        "ok": ok,
        "count": count,
        "error": error,
        "source_type": source_id,
        "processed": processed,
    })


def _metric_category(category: object) -> str:
    return normalize_category(category) or str(category or "unknown")


def _article_subject_category(article: dict) -> str:
    return infer_primary_category(
        article.get("title"),
        article.get("description"),
        article.get("content"),
        article.get("category"),
    ) or "Uncategorized"


def _terminal_state(fatal_failure: bool, partial_failure: bool) -> str:
    if fatal_failure:
        return "FAILED"
    if partial_failure:
        return "PARTIAL_FAILURE"
    return "SUCCESS"


def _general_pipeline_status(
    *,
    general_error: Exception | None,
    general_status: str,
    delivered: int,
    processed: int,
    processing_failed: int,
    notification_failed: int,
    source_failed: int,
    candidates_claimed: int,
    newly_selected: int,
) -> str:
    if general_error is not None or general_status == "failed":
        return "FAILED"
    if notification_failed:
        return "DELIVERY_FAILURE"
    if processing_failed:
        return "PROCESSING_FAILURE" if processed == 0 else "PARTIAL_SUCCESS"
    if source_failed:
        return "PARTIAL_SUCCESS" if delivered or processed or newly_selected else "COLLECTION_PARTIAL_FAILURE"
    if delivered:
        return "SUCCESS"
    if processed:
        return "PARTIAL_SUCCESS"
    if candidates_claimed or newly_selected:
        return "PROCESSING_FAILURE"
    return "NO_FRESH_ARTICLES"


def _security_pipeline_status(
    *,
    security_error: Exception | None,
    security_status: str,
    delivered: int,
    failed_alerts: int,
    source_failed: int,
) -> str:
    if security_error is not None or security_status in {"failed", "FAILED"}:
        return "FAILED"
    if security_status == "disabled":
        return "DISABLED"
    if failed_alerts:
        return "DELIVERY_FAILURE"
    if source_failed:
        return "PARTIAL_SUCCESS" if delivered else "COLLECTION_PARTIAL_FAILURE"
    if delivered:
        return "SUCCESS"
    return "NO_ACTIONABLE_ALERTS"


def _telegram_delivery_totals(
    *,
    general_notifications_sent: int,
    general_messages_sent: int,
    general_message_parts_sent: int,
    general_notifications_failed: int,
    security_incidents_sent: int,
    security_incidents_failed: int,
    security_batches_sent: int,
    security_messages_sent: int,
    security_message_parts_sent: int,
) -> dict[str, int]:
    return {
        "telegram_notifications_sent": (
            general_notifications_sent + security_incidents_sent
        ),
        "telegram_messages_sent": general_messages_sent + security_messages_sent,
        "telegram_message_parts_sent": (
            general_message_parts_sent + security_message_parts_sent
        ),
        "telegram_notifications_failed": (
            general_notifications_failed + security_incidents_failed
        ),
        "general_article_notifications_sent": general_notifications_sent,
        "general_article_telegram_messages_sent": general_messages_sent,
        "security_incidents_delivered": security_incidents_sent,
        "security_telegram_messages_sent": security_messages_sent,
        "security_notification_batches_sent": security_batches_sent,
        "general_article_notifications_failed": general_notifications_failed,
        "security_incidents_failed": security_incidents_failed,
    }


def _acquire_monitor_lock(
    db: MongoDBService,
    execution_id: str,
    settings: Settings,
) -> tuple[str | None, float, int]:
    max_wait = int(getattr(settings, "monitor_lock_max_wait_seconds", 180))
    initial_delay = float(
        getattr(settings, "monitor_lock_retry_initial_delay_seconds", 5)
    )
    max_delay = float(
        getattr(settings, "monitor_lock_retry_max_delay_seconds", 20)
    )
    if (
        max_wait < 0
        or not math.isfinite(initial_delay)
        or not math.isfinite(max_delay)
        or initial_delay <= 0
        or max_delay < initial_delay
    ):
        raise ValueError("Monitor lock retry settings are invalid")

    started = time.monotonic()
    deadline = started + max_wait
    delay = initial_delay
    attempts = 0
    while True:
        attempts += 1
        token = db.acquire_execution_lock(
            "monitor",
            owner_id=execution_id,
        )
        elapsed = time.monotonic() - started
        if token:
            LOG.info(
                "Monitor lock acquired execution_id=%s attempts=%d "
                "wait_seconds=%.2f",
                execution_id,
                attempts,
                elapsed,
            )
            return token, elapsed, attempts

        remaining_wait = max(0.0, deadline - time.monotonic())
        lock_status_reader = getattr(db, "get_execution_lock_status", None)
        lock_status = (
            lock_status_reader("monitor")
            if lock_status_reader
            else {}
        )
        remaining_lease = float(
            lock_status.get("remaining_lease_seconds", 0.0)
        )
        if remaining_wait <= 0:
            LOG.warning(
                "Monitor skipped execution_id=%s reason=lock_unavailable "
                "attempts=%d wait_seconds=%.2f remaining_lease_seconds=%.1f",
                execution_id,
                attempts,
                elapsed,
                remaining_lease,
            )
            return None, elapsed, attempts

        jitter = random.uniform(0.0, min(1.0, delay * 0.1))
        sleep_seconds = min(delay + jitter, max_delay, remaining_wait)
        LOG.warning(
            "Monitor lock retry execution_id=%s attempt=%d "
            "retry_in_seconds=%.2f remaining_wait_seconds=%.2f "
            "remaining_lease_seconds=%.1f owner_id=%s",
            execution_id,
            attempts,
            sleep_seconds,
            remaining_wait,
            remaining_lease,
            lock_status.get("owner_id"),
        )
        time.sleep(sleep_seconds)
        delay = min(delay * 2, max_delay)


def _shutdown_pipeline_workers(
    executor,
    futures,
    cancellation: SecurityCancellation | None,
) -> None:
    active = [
        future
        for future in futures
        if future is not None and not future.done()
    ]
    if active and cancellation is not None:
        cancellation.request("monitor_shutdown")
    for future in active:
        future.cancel()
    executor.shutdown(wait=True)
    if any(
        future is not None and not future.done()
        for future in futures
    ):
        raise RuntimeError(
            "Monitor workers are still active; refusing to release the execution lock"
        )


def load_source_config(path: Path = SOURCE_CONFIG) -> dict:

    with path.open(encoding="utf-8") as file:
        data = yaml.safe_load(file) or {}

    if not isinstance(data.get("sources", []), list):
        raise ValueError(
            "config/sources.yaml must contain a sources list"
        )

    data["sources"] = normalize_sources(data.get("sources", []))
    return data


def _candidate_order(article: dict) -> tuple:
    reference, _reference_type = freshness_reference(article)
    timestamp = reference.timestamp() if reference else 0
    band, _age = evaluate_freshness_band(article)
    band_rank = {
        "0_24h_priority": 0,
        "24_48h_normal": 1,
        "48_72h_extended": 2,
        "72_168h_high_value": 3,
    }.get(band, 4)
    recency = classify_article_recency(article)
    recency_rank = {
        "NEWLY_PUBLISHED_TODAY": 0,
        "IMPORTANT_UPDATE": 1,
        "RECENT_24H": 2,
        "OLDER": 3,
        "UNKNOWN": 4,
    }.get(recency, 4)
    return (
        band_rank,
        recency_rank,
        freshness_tier(article),
        int(article.get("source_tier", 4)),
        -timestamp,
    )


def _select_diverse_candidates(
    articles: list[dict],
    limit: int,
) -> list[dict]:
    if limit < 1:
        return []
    canonical_categories = CANONICAL_GENERAL_CATEGORIES

    categories: dict[str, dict[str, list[dict]]] = {}

    for article in articles:
        category = normalize_category(article.get("category"))
        if category not in canonical_categories:
            continue

        publisher = (
            article.get("publisher")
            or article.get("source_type", "unknown")
        )

        categories.setdefault(
            category,
            {},
        ).setdefault(
            publisher,
            [],
        ).append(article)

    for publishers in categories.values():
        for items in publishers.values():
            items.sort(key=_candidate_order)

    selected = []

    category_names = [
        category
        for category in canonical_categories
        if category in categories
    ]
    category_cap = (
        limit
        if len(category_names) < 2
        else max(1, (limit + 1) // 2)
    )
    selected_by_category: dict[str, int] = {}
    while len(selected) < limit:

        added = False

        for category in category_names:

            publishers = categories[category]
            if selected_by_category.get(category, 0) >= category_cap:
                continue

            candidates = [
                (items[0], publisher)
                for publisher, items in publishers.items()
                if items
            ]

            if not candidates:
                continue

            candidates.sort(
                key=lambda pair: _candidate_order(pair[0])
            )

            article, publisher = candidates[0]
            selected_article = publishers[publisher].pop(0)
            selected_article["category"] = category
            selected.append(selected_article)
            selected_by_category[category] = (
                selected_by_category.get(category, 0) + 1
            )

            added = True

            if len(selected) >= limit:
                break

        if not added:
            break

    return selected


def _source_reference(article: dict) -> dict:

    return {
        "publisher": article.get("publisher", ""),
        "url": article.get("url", ""),
        "discovery_url": article.get(
            "discovery_url",
            article.get("url", ""),
        ),
        "source_type": article.get("source_type", ""),
        "source_tier": article.get("source_tier", 4),
        "category": normalize_category(article.get("category")),
    }


def _merge_candidates(articles: list[dict]) -> list[dict]:

    merged: dict[str, dict] = {}

    for article in articles:

        if not article.get("url"):
            continue

        article.setdefault(
            "discovery_url",
            article["url"],
        )

        general_error = None
        try:
            key = normalize_url(article["url"])

        except ValueError:

            LOG.warning(
                "Ignoring candidate with invalid URL for article %s",
                article.get("title", "untitled"),
            )

            continue

        existing = merged.get(key)

        if existing is None:

            candidate = dict(article)

            candidate["source_references"] = list(
                article.get("source_references", [])
            )

            candidate["source_references"].append(
                _source_reference(article)
            )

            merged[key] = candidate

            continue

        references = (
            existing.get("source_references", [])
            + list(article.get("source_references", []))
        )

        references.append(
            _source_reference(article)
        )

        references = list({
            (
                item.get("publisher"),
                item.get("url"),
                item.get("source_type"),
            ): item
            for item in references
        }.values())

        if _candidate_order(article) < _candidate_order(existing):

            candidate = dict(article)
            candidate["source_references"] = references

            merged[key] = candidate

        else:

            existing["source_references"] = references

            if (
                not existing.get("description")
                and article.get("description")
            ):
                existing["description"] = article["description"]

            if (
                not existing.get("content")
                and article.get("content")
            ):
                existing["content"] = article["content"]

            if (
                not existing.get("published_at")
                and article.get("published_at")
            ):
                existing["published_at"] = article["published_at"]

    for candidate in merged.values():
        primary = normalize_category(candidate.get("category"))
        if primary:
            candidate["category"] = primary
        secondary = []
        for reference in candidate.get("source_references", []):
            category = normalize_category(reference.get("category"))
            if category and category != primary and category not in secondary:
                secondary.append(category)
        candidate["secondary_tags"] = secondary
    return list(merged.values())


def freshness_status(
    article: dict,
    max_age_hours: int,
    now: datetime | None = None,
) -> str:
    status, freshness_date, reference_type = evaluate_freshness(
        article,
        max_age_hours=max_age_hours,
        now=now,
    )
    article["freshness_reference_at"] = freshness_date
    article["freshness_reference_type"] = reference_type
    article["freshness_status"] = status
    return status


def _normalize_freshness_timestamps(article: dict) -> None:
    normalize_freshness_fields(article)


def _extract_if_needed(article: dict) -> dict:

    if article.get("_extraction_attempted"):
        return article

    article["_extraction_attempted"] = True

    if article.get("source_type") == "arxiv":
        return article

    if (
        article.get("source_type") == "google_news"
        and is_google_news_url(article["url"])
    ):

        article["source_link_note"] = (
            "Google News discovery link; "
            "original publisher URL could not be resolved"
        )

    elif article.get("source_type") == "google_news":

        article.pop("source_link_note", None)

    content = article.get("content") or ""
    description = article.get("description") or ""

    if len(content) >= 1000 or len(description) >= 3000:

        article["content"] = content or description

        article["content_status"] = article.get(
            "content_status",
            "partial",
        )

        return article

    try:

        if article.get("source_type") == "google_news":

            publisher_url = extract_embedded_publisher_url(
                article["url"]
            )

            if publisher_url:

                article.setdefault(
                    "discovery_url",
                    article["url"],
                )

                article["url"] = publisher_url

        extracted = extract_article(
            article["url"]
        )

        if (
            article.get("source_type") == "google_news"
            and is_google_news_url(
                extracted.get("final_url", article["url"])
            )
            and extracted.get("canonical_url")
            and not is_google_news_url(
                extracted["canonical_url"]
            )
        ):

            article["url"] = extracted["canonical_url"]

            extracted = extract_article(
                article["url"]
            )

        if extracted.get("content"):

            article["content"] = extracted["content"]

            article["content_status"] = extracted["status"]

        elif description:

            article["content"] = description

            article["content_status"] = (
                "metadata_only"
                if article.get("source_type")
                in {"rss", "atom", "google_news"}
                else "partial"
            )

        if extracted.get("author"):
            article["author"] = extracted["author"]

        if (
            extracted.get("published_at")
            and not article.get("published_at")
        ):
            article["published_at"] = extracted["published_at"]

        if extracted.get("final_url"):
            article["url"] = extracted["final_url"]

        if (
            article.get("source_type") == "google_news"
            and is_google_news_url(article["url"])
        ):

            article["source_link_note"] = (
                "Google News discovery link; "
                "original publisher URL could not be resolved"
            )

        elif article.get("source_type") == "google_news":

            article.pop("source_link_note", None)

        article["etag"] = extracted.get("etag")
        article["last_modified"] = extracted.get("last_modified")

    except Exception as exc:

        LOG.warning(
            "Article extraction failed for %s (%s)",
            article.get("title", "untitled"),
            type(exc).__name__,
        )

        article["_extraction_error"] = type(exc).__name__

        if article.get("source_type") == "google_news":

            article["source_link_note"] = (
                "Google News discovery link; "
                "original publisher URL could not be resolved"
            )

        if description:

            article["content"] = description

            article["content_status"] = (
                "metadata_only"
                if article.get("source_type")
                in {"rss", "atom", "google_news"}
                else "partial"
            )

    return article


def select_general_news_fallback(
    candidates: list[dict],
    *,
    db: MongoDBService,
    settings: Settings,
    already_selected: list[dict],
    now: datetime | None = None,
    execution_id: str | None = None,
) -> list[dict]:
    """Select bounded important recent articles (48h..168h) only for categories with zero fresh news."""
    metrics: dict[str, object] = {
        "fallback_candidates_examined": 0,
        "fallback_candidates_eligible": 0,
        "fallback_candidates_rejected": 0,
        "fallback_candidates_selected": 0,
        "fallback_rejection_reasons": {},
        "fallback_selected_by_category": {},
    }
    if not getattr(settings, "general_news_fallback_enabled", True):
        db.set_state("last_collection_fallback_metrics", metrics)
        return []
    current_utc = normalize_datetime(now) or utc_now()
    primary_hours = int(getattr(settings, "max_article_age_hours", 48))
    fallback_max_hours = int(getattr(settings, "general_news_fallback_max_age_hours", 168))
    max_per_run = int(getattr(settings, "general_news_fallback_max_articles_per_run", 2))
    max_per_cat = int(getattr(settings, "general_news_fallback_max_articles_per_category", 1))
    cooldown_hours = int(getattr(settings, "general_news_fallback_cooldown_hours", 24))
    if fallback_max_hours <= primary_hours or max_per_run < 1 or max_per_cat < 1:
        db.set_state("last_collection_fallback_metrics", metrics)
        return []

    fresh_categories = {
        normalize_category(item.get("category"))
        for item in already_selected
        if normalize_category(item.get("category")) in CANONICAL_GENERAL_CATEGORIES
    }
    empty_categories = [
        cat for cat in CANONICAL_GENERAL_CATEGORIES if cat not in fresh_categories
    ]
    LOG.info(
        "[FALLBACK_STAGE] STARTED execution_id=%s empty_categories=%s candidate_pool=%d",
        execution_id or "unknown",
        empty_categories,
        len(candidates),
    )
    if not empty_categories:
        db.set_state("last_collection_fallback_metrics", metrics)
        LOG.info("[FALLBACK_STAGE] COMPLETED execution_id=%s selected=0", execution_id or "unknown")
        return []

    cooldown_state = db.get_state("general_news_fallback_last_by_category", {})
    if not isinstance(cooldown_state, dict):
        cooldown_state = {}
    selected_urls = set()
    for item in already_selected:
        try:
            selected_urls.add(normalize_url(str(item.get("url") or "")))
        except ValueError:
            pass

    reasons = metrics["fallback_rejection_reasons"]

    def reject(reason: str, article: dict) -> None:
        metrics["fallback_candidates_rejected"] = int(metrics["fallback_candidates_rejected"]) + 1
        reasons[reason] = int(reasons.get(reason, 0)) + 1
        article_id_val = article.get("article_id")
        if not article_id_val and article.get("url"):
            try:
                import hashlib
                article_id_val = hashlib.sha256(
                    normalize_url(str(article.get("url"))).encode("utf-8")
                ).hexdigest()
                article["article_id"] = article_id_val
            except ValueError:
                pass
        LOG.debug(
            "[FALLBACK_STAGE] CANDIDATE_REJECTED execution_id=%s article_id=%s reason=%s",
            execution_id or "unknown",
            article_id_val,
            reason,
        )

    eligible_by_category: dict[str, list[dict]] = {}
    seen_fallback_urls: set[str] = set()
    for article in candidates:
        metrics["fallback_candidates_examined"] = int(metrics["fallback_candidates_examined"]) + 1
        category = infer_primary_category(
            article.get("title"),
            article.get("description"),
            article.get("content"),
            article.get("category"),
        )
        if category not in CANONICAL_GENERAL_CATEGORIES:
            reject("unsupported_category", article)
            continue
        if category not in empty_categories:
            reject("category_already_selected", article)
            continue
        last_sent = normalize_datetime(cooldown_state.get(category))
        if last_sent is not None and (current_utc - last_sent).total_seconds() < cooldown_hours * 3600:
            reject("cooldown_active", article)
            continue
        try:
            norm_url = normalize_url(str(article.get("original_url") or article.get("url") or ""))
        except ValueError:
            reject("invalid_source_url", article)
            continue
        if norm_url in selected_urls or norm_url in seen_fallback_urls:
            reject("duplicate_candidate", article)
            continue
        seen_fallback_urls.add(norm_url)
        ref, _ref_type = freshness_reference(article)
        if ref is None:
            reject("undated_or_invalid", article)
            continue
        age_hours = (current_utc - ref).total_seconds() / 3600.0
        if age_hours < -6.0:
            reject("future_dated", article)
            continue
        if age_hours <= primary_hours:
            reject("within_primary_freshness", article)
            continue
        if age_hours > fallback_max_hours:
            reject("outside_fallback_window", article)
            continue
        metrics["fallback_candidates_eligible"] = int(metrics["fallback_candidates_eligible"]) + 1
        fallback_item = dict(article)
        fallback_item["category"] = category
        fallback_item["freshness_status"] = "fallback"
        fallback_item["news_type"] = "RECENT_IMPORTANT_FALLBACK"
        fallback_item["notification_decision"] = "SEND_NOW"
        fallback_item["notification_decision_reason"] = "recent_important_fallback"
        eligible_by_category.setdefault(category, []).append(fallback_item)

    chosen: list[dict] = []
    updated_cooldown = dict(cooldown_state)
    selected_by_cat: dict[str, int] = {}
    for category in empty_categories:
        pool = sorted(
            eligible_by_category.get(category, []),
            key=lambda item: (
                int(item.get("source_tier", 4)),
                -(freshness_reference(item)[0].timestamp() if freshness_reference(item)[0] else 0),
            ),
        )
        LOG.info(
            "[FALLBACK_STAGE] CATEGORY_EVALUATED execution_id=%s category=%s eligible=%d",
            execution_id or "unknown",
            category,
            len(pool),
        )
        for item in pool[:max_per_cat]:
            chosen.append(item)
            updated_cooldown[category] = current_utc.isoformat()
            selected_by_cat[category] = selected_by_cat.get(category, 0) + 1
            LOG.info(
                "[FALLBACK_STAGE] CANDIDATE_SELECTED execution_id=%s category=%s article_id=%s",
                execution_id or "unknown",
                category,
                item.get("article_id"),
            )
            if len(chosen) >= max_per_run:
                break
        if len(chosen) >= max_per_run:
            break
    metrics["fallback_candidates_selected"] = len(chosen)
    metrics["fallback_selected_by_category"] = selected_by_cat
    db.set_state("last_collection_fallback_metrics", metrics)
    if chosen:
        db.set_state("general_news_fallback_last_by_category", updated_cooldown)
    LOG.info(
        "[FALLBACK_STAGE] COMPLETED execution_id=%s examined=%d eligible=%d selected=%d",
        execution_id or "unknown",
        metrics["fallback_candidates_examined"],
        metrics["fallback_candidates_eligible"],
        len(chosen),
    )
    return chosen


def _screen_general_candidates(
    articles: list[dict],
    *,
    digest_max_count: int,
    max_age_hours: int = 48,
) -> tuple[list[dict], dict[str, int], dict[str, int]]:
    """Relevance-only candidate screening before MongoDB persistence.

    NO priority scores, P0/P1/P2/P3, or mandatory importance checks are used.
    """
    seen: set[str] = set()
    qualified: list[dict] = []
    counts = {
        "SEND_NOW": 0,
        "DIGEST": 0,
        "SKIP": 0,
        "duplicates": 0,
        "undated": 0,
        "invalid_date": 0,
        "stale": 0,
        "future_dated": 0,
        "digest_limit_excluded": 0,
    }
    by_category: dict[str, int] = {}
    send_now_candidates: list[dict] = []
    digest_candidates: list[dict] = []

    def mark_rejected(article: dict, reason: str) -> None:
        article["category"] = _article_subject_category(article)
        article["notification_decision"] = "SKIP"
        article["notification_decision_reason"] = reason

    for article in articles:
        _normalize_freshness_timestamps(article)
        try:
            normalized = normalize_url(
                str(article.get("original_url") or article.get("url") or "")
            )
        except ValueError:
            counts["SKIP"] += 1
            mark_rejected(article, "invalid_source_url")
            continue

        title_key = re.sub(
            r"\W+",
            " ",
            str(article.get("title") or "").casefold(),
        ).strip()
        fingerprint = f"{normalized}|{title_key}"
        if fingerprint in seen:
            counts["SKIP"] += 1
            counts["duplicates"] += 1
            mark_rejected(article, "duplicate_candidate")
            continue
        seen.add(fingerprint)

        inferred_category = infer_primary_category(
            article.get("title"),
            article.get("description"),
            article.get("content"),
            article.get("category"),
        )
        source_category = normalize_category(article.get("category"))
        article["category_source_fallback"] = bool(
            inferred_category
            and source_category == inferred_category
            and not category_subject_match(
                inferred_category,
                " ".join(
                    str(article.get(field) or "")
                    for field in ("title", "description", "content")
                ),
            )
        )
        category = inferred_category or "unknown"
        article["category"] = category

        eligibility = dict(article)
        eligibility["freshness_status"] = freshness_status(
            eligibility,
            max_age_hours,
        )
        article["freshness_status"] = eligibility["freshness_status"]
        article["freshness_reference_at"] = eligibility.get(
            "freshness_reference_at"
        )
        article["freshness_reference_type"] = eligibility.get(
            "freshness_reference_type"
        )
        if eligibility["freshness_status"] != "fresh":
            freshness_key = eligibility["freshness_status"]
            if freshness_key in counts:
                counts[freshness_key] += 1
            counts["SKIP"] += 1
            mark_rejected(article, f"article_{freshness_key}")
            continue

        eligibility["category"] = category
        decision = classify_general_news(eligibility, pre_extraction=True)
        verdict = str(decision["decision"])
        article["category"] = category
        article["notification_decision"] = verdict
        article["notification_decision_reason"] = decision["reason"]
        if verdict == "SKIP":
            counts["SKIP"] += 1
            continue

        category = _metric_category(article.get("category"))
        article["category"] = category
        by_category[category] = by_category.get(category, 0) + 1
        candidate = dict(article)
        candidate["notification_decision"] = verdict
        candidate["notification_decision_reason"] = decision["reason"]
        candidate["content_usefulness"] = decision.get("content_usefulness", "MEDIUM")
        counts[verdict] += 1
        if verdict == "DIGEST":
            digest_candidates.append(candidate)
        else:
            send_now_candidates.append(candidate)

    selected_digests = _select_diverse_candidates(
        digest_candidates,
        max(0, digest_max_count),
    )
    counts["digest_limit_excluded"] = max(
        0,
        len(digest_candidates) - len(selected_digests),
    )
    qualified.extend(send_now_candidates)
    qualified.extend(selected_digests)
    return qualified, counts, by_category


def collect_news(
    config: dict,
    settings: Settings,
    db: MongoDBService,
    execution_id: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Collect, validate, deduplicate, select, and persist general candidates."""
    collect_started = time.perf_counter()
    selected: list[dict] = []
    selected_by_url: dict[str, dict] = {}
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s stage=RSS_COLLECTION_STARTED "
        "input_count=0 output_count=0 rejected_count=0",
        execution_id or "unknown",
    )

    configured_sources = config.get("sources", [])

    db.sync_source_registry(configured_sources)

    sources = [
        source
        for source in configured_sources
        if source.get("enabled")
    ]

    for source in sources:

        source_id = (
            source.get("source_id")
            or source["name"]
        )

        source.update(
            db.get_source_cache(source_id)
        )

    try:
        articles, health = collect_all(sources)
    except Exception as exc:
        LOG.exception(
            "[GENERAL_STAGE] execution_id=%s stage=RSS_COLLECTION_FAILED "
            "duration_seconds=%.2f error=%s",
            execution_id or "unknown",
            time.perf_counter() - collect_started,
            type(exc).__name__,
        )
        articles, health = [], []
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s stage=RSS_COLLECTION_COMPLETED "
        "duration_seconds=%.2f input_count=%d output_count=%d rejected_count=%d",
        execution_id or "unknown",
        time.perf_counter() - collect_started,
        len(sources),
        len(articles),
        sum(1 for item in health if item.get("ok") is False),
    )

    extra_health: list[dict] = []
    google = config.get("google_news", {})

    if google.get("enabled", True):

        regions = google.get("languages") or [
            {
                "language": "en",
                "region": "US",
            }
        ]

        region_index = (
            int(db.get_state("google_news_region_index", 0))
            % len(regions)
        )

        locale = regions[region_index]

        with ThreadPoolExecutor(
            max_workers=min(4, len(SEARCH_TERMS))
        ) as executor:

            futures = {
                executor.submit(
                    collect_google_news,
                    category,
                    language=locale["language"],
                    region=locale["region"],
                ): category
                for category in SEARCH_TERMS
            }

            for future in as_completed(futures):

                category = futures[future]

                source_id = (
                    f"google_news_"
                    f"{category.lower().replace(' ', '_')}"
                )

                try:

                    found = future.result()

                    articles.extend(found)

                    extra_health.append({
                        "source_id": source_id,
                        "source_name": f"Google News: {category}",
                        "source_type": "google_news",
                        "ok": True,
                        "count": len(found),
                        "error": None,
                    })

                    _record_health(
                        db,
                        source_id,
                        f"Google News: {category}",
                        True,
                        len(found),
                    )

                except Exception as exc:

                    extra_health.append({
                        "source_id": source_id,
                        "source_name": f"Google News: {category}",
                        "source_type": "google_news",
                        "ok": False,
                        "count": 0,
                        "error": type(exc).__name__,
                    })

                    _record_health(
                        db,
                        source_id,
                        f"Google News: {category}",
                        False,
                        error=type(exc).__name__,
                    )

                    LOG.warning(
                        "Google News collection failed for %s/%s (%s)",
                        category,
                        locale.get("region", "?"),
                        type(exc).__name__,
                    )

        db.set_state(
            "google_news_region_index",
            (region_index + 1) % len(regions),
        )

    arxiv_config = config.get("arxiv", {})

    if arxiv_config.get("enabled", True):

        try:

            found = collect_arxiv(
                tuple(
                    arxiv_config.get(
                        "categories",
                        [
                            "cs.AI",
                            "cs.LG",
                            "cs.RO",
                            "astro-ph",
                        ],
                    )
                )
            )

            articles.extend(found)

            extra_health.append({
                "source_id": "arxiv",
                "source_name": "arXiv",
                "source_type": "arxiv",
                "ok": True,
                "count": len(found),
                "error": None,
            })

            _record_health(
                db,
                "arxiv",
                "arXiv",
                True,
                len(found),
            )

        except Exception as exc:

            extra_health.append({
                "source_id": "arxiv",
                "source_name": "arXiv",
                "source_type": "arxiv",
                "ok": False,
                "count": 0,
                "error": type(exc).__name__,
            })

            _record_health(
                db,
                "arxiv",
                "arXiv",
                False,
                error=type(exc).__name__,
            )

            LOG.warning(
                "arXiv collection failed: %s",
                exc,
            )

    last_github_fetch = db.get_state(
        "last_github_fetch"
    )

    github_due = not last_github_fetch

    if last_github_fetch:

        try:

            if last_github_fetch.tzinfo is None:
                last_github_fetch = last_github_fetch.replace(
                    tzinfo=timezone.utc
                )

            github_due = (
                datetime.now(timezone.utc)
                - last_github_fetch
                >= timedelta(hours=6)
            )

        except AttributeError:

            github_due = True

    if github_due:

        try:

            found = collect_releases(
                settings.github_token
            )

            articles.extend(found)

            extra_health.append({
                "source_id": "github_releases",
                "source_name": "GitHub Releases",
                "source_type": "github_releases",
                "ok": True,
                "count": len(found),
                "error": None,
            })

            _record_health(
                db,
                "github_releases",
                "GitHub Releases",
                True,
                len(found),
            )

            db.set_state(
                "last_github_fetch",
                utc_now(),
            )

        except Exception as exc:

            extra_health.append({
                "source_id": "github_releases",
                "source_name": "GitHub Releases",
                "source_type": "github_releases",
                "ok": False,
                "count": 0,
                "error": type(exc).__name__,
            })

            _record_health(
                db,
                "github_releases",
                "GitHub Releases",
                False,
                error=type(exc).__name__,
            )

            LOG.warning(
                "GitHub release collection failed: %s",
                exc,
            )

    normalized_started = time.perf_counter()
    collection_timestamp = utc_now()
    for article in articles:
        _normalize_freshness_timestamps(article)
        for field in (
            "first_seen_at",
            "collected_at",
            "discovered_at",
            "created_at",
            "queued_at",
        ):
            if field in article:
                article[field] = normalize_datetime(article[field])
        article.setdefault("collected_at", collection_timestamp)
        article.setdefault("discovered_at", utc_now())
    unique: dict[str, dict] = {}
    malformed_urls = 0
    for article in _merge_candidates(articles):
        try:
            url = str(article.get("url") or "").strip()
            normalized = normalize_url(url)
        except (TypeError, ValueError):
            malformed_urls += 1
            continue
        unique.setdefault(normalized, article)
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s stage=ARTICLE_NORMALIZATION_COMPLETED "
        "duration_seconds=%.2f input_count=%d output_count=%d rejected_count=%d",
        execution_id or "unknown",
        time.perf_counter() - normalized_started,
        len(articles),
        len(unique),
        malformed_urls,
    )

    for item in health:
        db.record_source_health(item)

    normalized_urls = list(unique)

    known_urls = db.known_article_urls(
        normalized_urls
    )

    unseen = [
        article
        for url, article in unique.items()
        if url not in known_urls
    ]
    dedup_started = time.perf_counter()
    qualified, decision_counts, qualified_by_category = _screen_general_candidates(
        unseen,
        digest_max_count=settings.news_digest_candidate_max_count,
        max_age_hours=settings.max_article_age_hours,
    )
    rejection_trace = [
        {
            "article_id": str(article.get("article_id") or ""),
            "title": str(article.get("title") or "")[:200],
            "url": str(article.get("url") or ""),
            "category": _metric_category(article.get("category")),
            "reason": str(
                article.get("notification_decision_reason") or "unspecified"
            ),
            "freshness_status": str(article.get("freshness_status") or ""),
            "published_at": article.get("published_at"),
            "source_updated_at": article.get("source_updated_at"),
            "updated_at": article.get("updated_at"),
            "collected_at": article.get("collected_at"),
        }
        for article in unseen
        if article.get("notification_decision") == "SKIP"
    ][:500]
    db.set_state("last_collection_rejection_trace", rejection_trace)
    normal_selected = _select_diverse_candidates(
        qualified,
        settings.max_articles_per_run,
    )
    fallback_selected = select_general_news_fallback(
        unseen,
        db=db,
        settings=settings,
        already_selected=normal_selected,
        execution_id=execution_id,
    )
    selected = [*normal_selected, *fallback_selected] if fallback_selected else normal_selected
    db.set_state("last_collection_fallback_count", len(fallback_selected))
    db.set_state("last_collection_normal_selected_count", len(normal_selected))
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s stage=CATEGORY_SELECTION_COMPLETED "
        "duration_seconds=%.2f input_count=%d output_count=%d rejected_count=%d",
        execution_id or "unknown",
        time.perf_counter() - dedup_started,
        len(unseen),
        len(selected),
        max(0, len(unseen) - len(qualified))
        + max(0, len(qualified) - len(selected)),
    )
    selected_by_url: dict[str, dict] = {}
    for article in selected:
        try:
            selected_url = normalize_url(str(article.get("url") or ""))
        except (TypeError, ValueError):
            continue
        selected_by_url[selected_url] = article
    persistence_started = time.perf_counter()
    enqueue_max_age = (
        max(
            settings.max_article_age_hours,
            int(getattr(settings, "general_news_fallback_max_age_hours", 168)),
        )
        if fallback_selected
        else settings.max_article_age_hours
    )
    try:
        queue_result = db.enqueue_articles(
            list(selected_by_url.values()),
            queue_max_size=getattr(settings, "news_queue_max_size", None),
            max_article_age_hours=enqueue_max_age,
        )
    except TypeError:
        queue_result = db.enqueue_articles(list(selected_by_url.values()))
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s stage=MONGODB_PERSISTENCE_COMPLETED "
        "duration_seconds=%.2f input_count=%d output_count=%d rejected_count=%d",
        execution_id or "unknown",
        time.perf_counter() - persistence_started,
        len(selected_by_url),
        queue_result.get("enqueued", 0),
        queue_result.get("rejected", 0) + queue_result.get("duplicates", 0),
    )
    duplicates_rejected = (
        max(0, len(articles) - len(unique))
        + max(0, len(unique) - len(unseen))
        + queue_result["duplicates"]
    )
    db.set_state("last_collection_articles_discovered", len(articles))
    db.set_state("last_collection_decision_counts", decision_counts)
    db.set_state("last_collection_qualified_by_category", qualified_by_category)
    db.set_state(
        "last_collection_duplicates_rejected",
        duplicates_rejected,
    )
    db.set_state("last_collection_articles_enqueued", queue_result["enqueued"])
    db.set_state("last_collection_candidates_inserted", queue_result.get("inserted", queue_result["enqueued"]))
    db.set_state("last_collection_candidates_existing", queue_result.get("existing", 0))
    db.set_state("last_collection_candidates_updated", queue_result.get("updated", 0))
    db.set_state("last_collection_candidates_rejected", queue_result["rejected"])
    db.set_state("last_collection_articles_selected", len(selected))
    db.set_state(
        "last_collection_digest_limit_excluded",
        decision_counts["digest_limit_excluded"],
    )
    db.set_state("last_collection_candidates_qualified", len(qualified))
    db.set_state(
        "last_collection_candidates_not_selected",
        max(0, len(qualified) - len(selected)),
    )
    db.set_state("last_collection_articles_queue_duplicates", queue_result["duplicates"])
    db.set_state("last_collection_invalid_articles", queue_result["rejected"])
    db.set_state("last_global_collection_completed", utc_now())
    db.set_state("last_global_collection_new_articles", queue_result["enqueued"])
    db.set_state("last_global_collection_duplicates_rejected", duplicates_rejected)
    category_counts = {category: 0 for category in CANONICAL_CATEGORIES}
    category_counts["Uncategorized"] = 0
    for article in articles:
        category = _article_subject_category(article)
        category_counts[category] = category_counts.get(category, 0) + 1
    db.set_state(
        "last_collection_articles_discovered_by_category",
        category_counts,
    )
    selected_by_category = {
        category: 0 for category in CANONICAL_GENERAL_CATEGORIES
    }
    selected_by_category["Uncategorized"] = 0
    new_by_category = {category: 0 for category in selected_by_category}
    for article in unseen:
        category = _article_subject_category(article)
        new_by_category[category] = new_by_category.get(category, 0) + 1
    for article in selected:
        category = _article_subject_category(article)
        selected_by_category[category] = (
            selected_by_category.get(category, 0) + 1
        )

    stage_template = {
        "discovered": 0,
        "normalized": 0,
        "normalized_fresh": 0,
        "known_fresh": 0,
        "new": 0,
        "fresh": 0,
        "qualified": 0,
        "rejected": 0,
        "rejected_by_reason": {},
        "selected": 0,
        "digest_selected": 0,
        "persisted": 0,
        "queue_duplicates": 0,
        "queue_rejected": 0,
    }

    def empty_collection_stages() -> dict:
        return {
            key: {} if isinstance(value, dict) else 0
            for key, value in stage_template.items()
        }

    collection_stages = {
        category: empty_collection_stages()
        for category in (
            set(CANONICAL_GENERAL_CATEGORIES) | {"Uncategorized"}
        )
    }

    def increment_stage(article: dict, stage: str) -> None:
        category = _article_subject_category(article)
        category_stages = collection_stages.setdefault(
            category,
            empty_collection_stages(),
        )
        category_stages[stage] += 1

    unseen_urls = {str(item.get("url") or "") for item in unseen}
    for article in articles:
        increment_stage(article, "discovered")
    for article in unique.values():
        increment_stage(article, "normalized")
        if freshness_status(dict(article), settings.max_article_age_hours) == "fresh":
            increment_stage(article, "normalized_fresh")
            if str(article.get("url") or "") not in unseen_urls:
                increment_stage(article, "known_fresh")
    logged_freshness_samples: set[str] = set()
    for article in unseen:
        increment_stage(article, "new")
        if freshness_status(dict(article), settings.max_article_age_hours) == "fresh":
            increment_stage(article, "fresh")
        if article.get("notification_decision") == "SKIP":
            category = _article_subject_category(article)
            category_stages = collection_stages.setdefault(
                category,
                empty_collection_stages(),
            )
            reasons = category_stages["rejected_by_reason"]
            reason = str(
                article.get("notification_decision_reason") or "unspecified"
            )
            reasons[reason] = reasons.get(reason, 0) + 1
            if (
                reason.startswith("article_")
                and category not in logged_freshness_samples
            ):
                logged_freshness_samples.add(category)
                ref_at = article.get("freshness_reference_at")
                age_hours = (
                    round((utc_now() - ref_at).total_seconds() / 3600, 2)
                    if isinstance(ref_at, datetime)
                    else None
                )
                LOG.info(
                    "[FRESHNESS_SAMPLE] execution_id=%s category=%s title=%s "
                    "published_at=%s source_updated_at=%s updated_at=%s "
                    "collected_at=%s first_seen_at=%s ref_type=%s age_hours=%s reason=%s",
                    execution_id or "unknown",
                    category,
                    str(article.get("title") or "")[:80],
                    article.get("published_at"),
                    article.get("source_updated_at"),
                    article.get("updated_at"),
                    article.get("collected_at"),
                    article.get("first_seen_at"),
                    article.get("freshness_reference_type"),
                    age_hours,
                    reason,
                )
    for category, count in qualified_by_category.items():
        category = normalize_category(category) or "Uncategorized"
        category_stages = collection_stages.setdefault(
            category,
            empty_collection_stages(),
        )
        category_stages["qualified"] += count
    for article in selected:
        increment_stage(article, "selected")
        if article.get("notification_decision") == "DIGEST":
            increment_stage(article, "digest_selected")
    for category, stages in collection_stages.items():
        stages["rejected"] = max(
            0,
            stages["new"] - stages["qualified"],
        )
    for category, queue_stages in (
        queue_result.get("by_category", {}).items()
        if isinstance(queue_result.get("by_category"), dict)
        else ()
    ):
        category = normalize_category(category) or "Uncategorized"
        category_stages = collection_stages.setdefault(
            category,
            empty_collection_stages(),
        )
        category_stages["persisted"] = (
            queue_stages.get("enqueued", 0)
            + queue_stages.get("updated", 0)
        )
        category_stages["queue_duplicates"] = queue_stages.get(
            "duplicates",
            0,
        )
        category_stages["queue_rejected"] = queue_stages.get("rejected", 0)
    db.set_state(
        "last_collection_candidate_stages_by_category",
        collection_stages,
    )
    db.set_state(
        "last_collection_rejection_reasons_by_category",
        {
            category: stages["rejected_by_reason"]
            for category, stages in collection_stages.items()
        },
    )
    db.set_state(
        "last_collection_articles_new_by_category",
        new_by_category,
    )
    db.set_state(
        "last_collection_candidates_selected_by_category",
        selected_by_category,
    )

    db.set_state(
        "last_collection_extra_source_health",
        extra_health,
    )

    source_diagnostics: dict[str, dict[str, int]] = {}
    for item in health:
        sid = str(item.get("source_id") or item.get("source_name") or "unknown")
        source_diagnostics[sid] = {
            "total_fetched": int(item.get("count") or 0),
            "newly_discovered": 0,
            "valid_timestamps": 0,
            "missing_timestamps": 0,
            "invalid_timestamps": 0,
            "fresh_entries": 0,
            "known_fresh": 0,
            "new_fresh": 0,
            "stale_entries": 0,
            "duplicates": 0,
            "selected_candidates": 0,
        }
    for art in articles:
        sid = str(art.get("source_id") or art.get("publisher") or "unknown")
        diag = source_diagnostics.setdefault(
            sid,
            {
                "total_fetched": 0,
                "newly_discovered": 0,
                "valid_timestamps": 0,
                "missing_timestamps": 0,
                "invalid_timestamps": 0,
                "fresh_entries": 0,
                "known_fresh": 0,
                "new_fresh": 0,
                "stale_entries": 0,
                "duplicates": 0,
                "selected_candidates": 0,
            },
        )
        f_status, _, _ = evaluate_freshness(dict(art), settings.max_article_age_hours)
        if f_status == "undated":
            diag["missing_timestamps"] += 1
        elif f_status in {"invalid_date", "future_dated"}:
            diag["invalid_timestamps"] += 1
        else:
            diag["valid_timestamps"] += 1
            if f_status == "fresh":
                diag["fresh_entries"] += 1
            elif f_status == "stale":
                diag["stale_entries"] += 1
        try:
            norm_url = normalize_url(str(art.get("url") or ""))
        except ValueError:
            norm_url = ""
        if norm_url and norm_url in known_urls:
            diag["duplicates"] += 1
            if f_status == "fresh":
                diag["known_fresh"] += 1
        elif norm_url and f_status == "fresh":
            diag["new_fresh"] += 1
    for art in unseen:
        sid = str(art.get("source_id") or art.get("publisher") or "unknown")
        if sid in source_diagnostics:
            source_diagnostics[sid]["newly_discovered"] += 1
    for art in selected:
        sid = str(art.get("source_id") or art.get("publisher") or "unknown")
        if sid in source_diagnostics:
            source_diagnostics[sid]["selected_candidates"] += 1
    db.set_state("last_collection_source_diagnostics", source_diagnostics)

    total_fresh_canonical = sum(
        collection_stages.get(cat, {}).get("fresh", 0)
        for cat in CANONICAL_GENERAL_CATEGORIES
    )
    prev_zero_runs = int(db.get_state("consecutive_zero_fresh_news_runs", 0) or 0)
    consecutive_zero_runs = 0 if total_fresh_canonical > 0 else (prev_zero_runs + 1)
    db.set_state("consecutive_zero_fresh_news_runs", consecutive_zero_runs)
    if consecutive_zero_runs >= 3:
        failed_rss = [
            str(item.get("source_id") or item.get("source_name"))
            for item in health
            if not item.get("ok")
        ]
        stale_only_feeds = [
            sid
            for sid, d in source_diagnostics.items()
            if d["total_fetched"] > 0 and d["fresh_entries"] == 0 and d["stale_entries"] > 0
        ]
        LOG.warning(
            "[ZERO_NEWS_DIAGNOSTIC] consecutive_zero_fresh_runs=%d "
            "failed_rss_sources=%s stale_only_feeds=%d",
            consecutive_zero_runs,
            failed_rss,
            len(stale_only_feeds),
        )

    return (
        selected,
        health,
    )


# --------------------------------------------------
# ARTICLE PROCESSING
# --------------------------------------------------

def process_article(
    article: dict,
    db: MongoDBService,
    gemini: GeminiService,
    max_age_hours: int = 48,
    execution_id: str | None = None,
) -> bool:

    queued_article = article
    _normalize_freshness_timestamps(article)
    for field in (
        "first_seen_at",
        "discovered_at",
        "collected_at",
        "created_at",
        "queued_at",
    ):
        if field in article:
            article[field] = normalize_datetime(article[field])
    existing_reader = getattr(db, "get_article_by_id", None)
    existing = (
        existing_reader(str(article["article_id"]))
        if existing_reader and article.get("article_id")
        else None
    )
    initial_category = infer_primary_category(
        article.get("title"),
        article.get("description"),
        article.get("content"),
        article.get("category"),
    )
    article["category"] = initial_category or "unknown"
    similar = db.find_similar_articles(article)
    duplicate = find_duplicate(article, similar)
    if duplicate:
        duplicate_url = duplicate.get("normalized_url")
        reason = "same_content_fingerprint"
        try:
            same_url = duplicate_url == normalize_url(str(article.get("url") or ""))
            same_fingerprint = duplicate.get("url_hash") == url_fingerprint(
                str(article.get("url") or "")
            )
            discovery_url = article.get("discovery_url") or article.get("url")
            same_discovery = duplicate.get("discovery_url_hash") == url_fingerprint(
                str(discovery_url or "")
            )
        except ValueError:
            same_url = False
            same_fingerprint = False
            same_discovery = False
        if same_url:
            reason = "normalized_url"
        elif same_fingerprint:
            reason = "url_fingerprint"
        elif same_discovery:
            reason = "discovery_url_fingerprint"
        LOG.info(
            "[DUPLICATE] Rejected execution_id=%s article_id=%s "
            "matched_article_id=%s reason=%s category=%s",
            execution_id or "unknown",
            article.get("article_id"),
            duplicate.get("article_id") or duplicate.get("_id") or "unknown",
            reason,
            _metric_category(article.get("category")),
        )
        return False

    article["freshness_status"] = freshness_status(
        article,
        max_age_hours,
    )
    existing_content_hash = content_hash(article)
    reusable_existing_analysis = bool(
        existing
        and existing.get("analysis_status") == "analyzed"
        and existing.get("english_summary")
        and existing.get("sinhala_summary")
        and existing_content_hash
        and existing.get("analysis_content_hash") == existing_content_hash
    )
    if article["freshness_status"] in {"stale", "future_dated", "undated", "invalid_date"} and not reusable_existing_analysis:
        article["notification_status"] = (
            "unknown_date"
            if article["freshness_status"] == "undated"
            else article["freshness_status"]
        )
        article["analysis_status"] = "excluded"
        article["immediate_notification_status"] = "skipped"
        article["daily_digest_status"] = "excluded"
        article["weekly_digest_status"] = "excluded"
        article["notification_decision"] = "SKIP"
        article["notification_decision_reason"] = (
            "article_date_unknown_conservative_skip"
            if article["freshness_status"] == "undated"
            else f"article_{article['freshness_status']}"
        )
        _, inserted = db.save_article(article)
        article["article_persisted"] = bool(inserted)
        queued_article["article_persisted"] = bool(inserted)
        LOG.info(
            "[QUEUE] Article rejected by freshness policy "
            "execution_id=%s article_id=%s category=%s reason=%s",
            execution_id or "unknown",
            article.get("article_id"),
            _metric_category(article.get("category")),
            article["freshness_status"],
        )
        return False

    article = _extract_if_needed(article)

    current_content_hash = content_hash(article)
    if (
        existing
        and existing.get("analysis_status") == "analyzed"
        and existing.get("english_summary")
        and existing.get("sinhala_summary")
        and current_content_hash
        and existing.get("analysis_content_hash") == current_content_hash
    ):
        article.update(existing)
        if normalize_general_decision(article.get("notification_decision")) == "SEND_NOW":
            notification_writer = getattr(
                db,
                "persist_immediate_notification",
                None,
            )
            if notification_writer is None:
                raise RuntimeError(
                    "Notification repository does not support immediate persistence"
                )
            article["notification_persistence_attempted"] = True
            notification, created = notification_writer(article)
            if notification is None:
                raise RuntimeError(
                    "Immediate notification persistence failed for existing article"
                )
            article["notification_id"] = notification.get(
                "notification_id",
                f"immediate:{article.get('article_id')}",
            )
            article["notification_persisted"] = True
            article["notification_created"] = created
            LOG.info(
                "[NOTIFICATION] Recovered persisted analysis execution_id=%s "
                "article_id=%s notification_id=%s category=%s created=%s",
                execution_id or "unknown",
                article.get("article_id"),
                article["notification_id"],
                _metric_category(article.get("category")),
                created,
            )
        LOG.info(
            "[ARTICLE] Reused persisted analysis execution_id=%s article_id=%s "
            "category=%s decision=%s",
            execution_id or "unknown",
            article.get("article_id"),
            _metric_category(article.get("category")),
            article.get("notification_decision"),
        )
        return True

    source_text = (
        article.get("content")
        or article.get("description")
        or ""
    )

    if len(source_text.strip()) < 50:

        article["content_status"] = "insufficient_content"

        article["verification_status"] = (
            "INSUFFICIENT_CONTENT"
        )

        article["english_summary"] = (
            "Insufficient source material is available "
            "to summarize this item reliably."
        )

        article["sinhala_summary"] = (
            "මෙම පුවත විශ්වාසදායකව සාරාංශ කිරීමට "
            "ප්‍රමාණවත් මුල් තොරතුරු නොමැත."
        )

        article["why_it_matters_en"] = (
            "More source material is needed before "
            "assessing its significance."
        )

        article["why_it_matters_si"] = (
            "වැදගත්කම තක්සේරු කිරීමට තවත් මුල් "
            "තොරතුරු අවශ්‍යය."
        )

        article["key_details"] = []

        article["limitations_en"] = (
            "Only limited metadata was available."
        )

        article["limitations_si"] = (
            "ලබාගත හැකි වූයේ සීමිත පාර-දත්ත පමණි."
        )

        article["notification_status"] = (
            "insufficient_content"
        )
        article["analysis_status"] = "failed"
        article["immediate_notification_status"] = "skipped"
        article["daily_digest_status"] = "excluded"
        article["weekly_digest_status"] = "excluded"
        article["notification_decision"] = "SKIP"
        article["notification_decision_reason"] = "insufficient_content"

        article.pop("_extraction_attempted", None)

        _, inserted = db.save_article(article)
        article["article_persisted"] = bool(inserted)
        queued_article["article_persisted"] = bool(inserted)

        LOG.info(
            "Saved article with insufficient content: %s",
            article.get("title", "untitled"),
        )

        return False

    article["freshness_status"] = freshness_status(
        article,
        max_age_hours,
    )

    if article["freshness_status"] != "fresh":

        article["notification_status"] = (
            article["freshness_status"]
        )
        article["analysis_status"] = "excluded"
        article["immediate_notification_status"] = "skipped"
        article["daily_digest_status"] = "excluded"
        article["weekly_digest_status"] = "excluded"
        article["notification_decision"] = "SKIP"
        article["notification_decision_reason"] = (
            f"article_{article['freshness_status']}"
        )

        article.pop("_extraction_attempted", None)

        _, inserted = db.save_article(article)
        article["article_persisted"] = bool(inserted)
        queued_article["article_persisted"] = bool(inserted)

        LOG.info(
            "Skipping Gemini and immediate delivery for %s article: %s",
            article["freshness_status"],
            article.get("title", "untitled"),
        )

        return False

    original_title = article.get("title", "")
    original_category = article.get("category", "")
    inferred_category = infer_primary_category(
        original_title,
        article.get("description"),
        article.get("content"),
        original_category,
    )
    article["category"] = inferred_category or normalize_category(original_category) or "unknown"
    status = verification_status(article)

    try:

        analysis_started = time.perf_counter()
        cache_key = hashlib.sha256(
            "\n".join(
                str(article.get(field) or "")
                for field in (
                    "title",
                    "description",
                    "content",
                    "category",
                    "publisher",
                    "published_at",
                    "content_status",
                    "verification_status",
                )
            ).encode("utf-8")
        ).hexdigest()
        cached_analysis = article.pop("_gemini_analysis_cache", None)
        cached_analysis_key = article.pop(
            "_gemini_analysis_content_hash",
            None,
        )
        if (
            isinstance(cached_analysis, dict)
            and cached_analysis_key == cache_key
        ):
            analysis = cached_analysis
            LOG.info(
                "[GEMINI] Reusing persisted analysis execution_id=%s article_id=%s",
                execution_id or "unknown",
                article.get("article_id"),
            )
        else:
            general_analyzer = getattr(gemini, "analyze_general_news", None)
            if callable(general_analyzer):
                analysis = general_analyzer(article, status)
            else:
                analysis = gemini.analyze(article, status, "GENERAL")
            cache_writer = getattr(
                db,
                "persist_queue_gemini_analysis",
                None,
            )
            if cache_writer and article.get("article_id"):
                try:
                    cache_writer(
                        str(article["article_id"]),
                        analysis,
                        cache_key,
                    )
                except Exception:
                    LOG.exception(
                        "[GEMINI] Could not persist analysis cache; "
                        "continuing with the completed response article_id=%s",
                        article.get("article_id"),
                    )

        LOG.info(
            "[TIMING] Gemini summarized '%s' in %.2fs",
            article.get("title", "untitled")[:100],
            time.perf_counter() - analysis_started,
        )

        _record_health(
            db,
            "gemini",
            "Gemini",
            True,
            1,
            processed=True,
        )

    except Exception as exc:

        _record_health(
            db,
            "gemini",
            "Gemini",
            False,
            error=type(exc).__name__,
        )

        raise

    gemini_category = normalize_category(analysis.get("category"))
    gemini_decision = analysis.get("delivery_decision")
    gemini_reason = analysis.get("relevance_reason")
    credibility_status = analysis.get("credibility_status")

    article.update(analysis)

    article["title"] = original_title
    article["category"] = (
        gemini_category
        if gemini_category in CANONICAL_GENERAL_CATEGORIES
        else inferred_category or "unknown"
    )

    article["verification_status"] = status
    if gemini_decision:
        article["gemini_delivery_decision"] = gemini_decision
    if credibility_status:
        article["credibility_status"] = credibility_status

    # Ensure no priority/importance fields leak onto General News records.
    for forbidden in ("importance", "importance_score", "priority", "priority_rank", "severity"):
        article.pop(forbidden, None)

    article["content_status"] = article.get(
        "content_status",
        "metadata_only",
    )

    article["source_url"] = article.get("url")

    classification = classify_general_news(
        article,
        gemini_decision=gemini_decision,
        gemini_reason=gemini_reason,
        credibility_status=credibility_status,
    )
    decision = classification["decision"]
    send_now = decision == "SEND_NOW"

    article["notification_status"] = (
        "pending"
        if send_now
        else "digest_eligible" if decision == "DIGEST" else "skipped"
    )
    article["analysis_status"] = "analyzed"
    article["analysis_content_hash"] = content_hash(article)
    article["immediate_notification_status"] = (
        "pending" if send_now else "skipped"
    )
    digest_status = "eligible" if decision == "DIGEST" else "excluded"
    article["daily_digest_status"] = digest_status
    article["weekly_digest_status"] = digest_status
    article["notification_decision"] = decision
    article["notification_decision_reason"] = classification["reason"]
    if decision == "DIGEST":
        article["digest_eligible_at"] = (
            normalize_datetime(article.get("digest_eligible_at")) or utc_now()
        )
    else:
        article["digest_eligible_at"] = None
    article["content_usefulness"] = classification.get("content_usefulness", "MEDIUM")

    article.pop("_extraction_attempted", None)

    saved_article, inserted = db.save_article(article)

    if not inserted:
        LOG.info(
            "[ARTICLE] Updating existing record execution_id=%s article_id=%s",
            execution_id or "unknown",
            saved_article.get("article_id"),
        )
        updater = getattr(db, "update_article_analysis", None)
        if updater is None:
            raise RuntimeError("Article repository cannot update an existing analysis")
        update_fields = {
            key: value
            for key, value in article.items()
            if key not in {
                "_id",
                "article_id",
                "normalized_url",
                "discovery_url",
                "created_at",
                "discovered_at",
            }
            and not key.startswith("_")
        }
        if not updater(str(saved_article["article_id"]), update_fields):
            raise RuntimeError(
                f"Existing article update was not acknowledged: {saved_article['article_id']}"
            )
        saved_article.update(update_fields)
    article["article_persisted"] = True
    queued_article["article_persisted"] = True
    saved_article["article_persisted"] = True
    LOG.info(
        "[ARTICLE] Persisted execution_id=%s article_id=%s category=%s "
        "inserted=%s updated=%s",
        execution_id or "unknown",
        saved_article.get("article_id"),
        _metric_category(saved_article.get("category")),
        inserted,
        not inserted,
    )
    if decision == "SEND_NOW":
        LOG.info(
            "[NOTIFICATION] Classification completed execution_id=%s "
            "article_id=%s category=%s decision=SEND_NOW",
            execution_id or "unknown",
            saved_article.get("article_id"),
            _metric_category(saved_article.get("category")),
        )
        persist_notification = getattr(db, "persist_immediate_notification", None)
        if persist_notification is None:
            raise RuntimeError("Notification repository does not support immediate persistence")
        LOG.info(
            "[NOTIFICATION] Document creation started execution_id=%s "
            "article_id=%s category=%s",
            execution_id or "unknown",
            saved_article.get("article_id"),
            _metric_category(saved_article.get("category")),
        )
        article["notification_persistence_attempted"] = True
        notification, notification_inserted = persist_notification(saved_article)
        if notification is None:
            raise RuntimeError("Immediate notification persistence failed")
        article["notification_id"] = notification.get(
            "notification_id",
            f"immediate:{saved_article.get('article_id')}",
        )
        article["notification_persisted"] = True
        article["notification_created"] = notification_inserted
        LOG.info(
            "[NOTIFICATION] Document persisted execution_id=%s article_id=%s "
            "notification_id=%s category=%s inserted=%s",
            execution_id or "unknown",
            saved_article.get("article_id"),
            notification.get("notification_id"),
            notification.get("category"),
            notification_inserted,
        )
    else:
        LOG.info(
            "[NOTIFICATION] Classification completed execution_id=%s "
            "article_id=%s category=%s decision=%s reason=%s",
            execution_id or "unknown",
            saved_article.get("article_id"),
            _metric_category(saved_article.get("category")),
            decision,
            classification["reason"],
        )

    db.set_state(
        "last_gemini_success",
        utc_now(),
    )

    LOG.info(
        "[ARTICLE] %s | category=%s | decision=%s",
        article.get("title", "untitled")[:100],
        _metric_category(article.get("category")),
        decision,
    )

    return True


# --------------------------------------------------
# TELEGRAM DELIVERY
# --------------------------------------------------

def deliver_pending_notifications(
    db: MongoDBService,
    telegram: TelegramService,
    limit: int = 40,
    execution_id: str | None = None,
) -> int:

    delivered = 0
    failed = 0
    attempts = 0
    claimed = 0
    retried = 0
    messages_sent = 0
    state_update_failures = 0
    by_category: dict[str, dict[str, int]] = {}

    pending = db.get_pending_notifications(limit)

    LOG.info(
        "[NOTIFICATION] Pending query matched execution_id=%s count=%d",
        execution_id or "unknown",
        len(pending),
    )
    for article in pending:
        LOG.info(
            "[NOTIFICATION] Pending query matched execution_id=%s article_id=%s "
            "notification_id=%s category=%s",
            execution_id or "unknown",
            article.get("article_id"),
            f"immediate:{article.get('article_id')}",
            _metric_category(article.get("category")),
        )

    for article in pending:

        article_id_value = article["article_id"]
        category = _metric_category(article.get("category"))
        category_metrics = by_category.setdefault(
            category,
            {"attempted": 0, "sent": 0, "failed": 0, "messages_sent": 0},
        )
        attempt_reader = getattr(db, "get_notification_attempt_count", None)
        previous_attempts = (
            attempt_reader(article_id_value, "immediate")
            if attempt_reader
            else 0
        )

        if not db.reserve_notification(
            article_id_value,
            "immediate",
        ):

            LOG.info(
                "[TELEGRAM] Notification already reserved: %s",
                article.get("title", "untitled"),
            )

            continue
        LOG.info(
            "[NOTIFICATION] Atomic claim successful execution_id=%s article_id=%s "
            "notification_id=%s category=%s",
            execution_id or "unknown",
            article_id_value,
            f"immediate:{article_id_value}",
            category,
        )

        claimed += 1
        attempts += 1
        category_metrics["attempted"] += 1
        if previous_attempts:
            retried += 1

        try:
            LOG.info(
                "[NOTIFICATION] Telegram send started execution_id=%s article_id=%s "
                "notification_id=%s category=%s",
                execution_id or "unknown",
                article_id_value,
                f"immediate:{article_id_value}",
                category,
            )
            message_ids = telegram.send_article(article)
            messages_sent += len(message_ids)
            category_metrics["messages_sent"] += len(message_ids)
            delivered_at = utc_now()
            delay_metrics = compute_delay_metrics(article, delivered_at=delivered_at)
            published_utc = normalize_datetime(article.get("published_at"))
            detected_utc = normalize_datetime(
                article.get("first_detected_at")
                or article.get("first_seen_at")
                or article.get("collected_at")
            )
            published_local = to_colombo(published_utc)
            detected_local = to_colombo(detected_utc)
            delivered_local = to_colombo(delivered_at)
            LOG.info(
                "[NEWS_FRESHNESS_REPORT] category=%s recency=%s published=%s "
                "detected=%s delivered=%s published_utc=%s detected_utc=%s "
                "delivered_utc=%s pub_to_detect_min=%s "
                "detect_to_deliver_min=%s total_delay_min=%s",
                category,
                classify_article_recency(article, now=delivered_at),
                published_local.strftime("%Y-%m-%d %H:%M Asia/Colombo") if published_local else "unknown",
                detected_local.strftime("%Y-%m-%d %H:%M Asia/Colombo") if detected_local else "unknown",
                delivered_local.strftime("%Y-%m-%d %H:%M Asia/Colombo") if delivered_local else "unknown",
                published_utc.isoformat() if published_utc else "unknown",
                detected_utc.isoformat() if detected_utc else "unknown",
                delivered_at.isoformat(),
                delay_metrics["publication_to_detection_minutes"],
                delay_metrics["detection_to_delivery_minutes"],
                delay_metrics["total_delay_minutes"],
            )
            LOG.info(
                "[NOTIFICATION] Telegram send confirmed execution_id=%s article_id=%s "
                "notification_id=%s category=%s message_ids=%s",
                execution_id or "unknown",
                article_id_value,
                f"immediate:{article_id_value}",
                category,
                message_ids,
            )
        except Exception as exc:
            failed += 1
            category_metrics["failed"] += 1
            try:
                db.update_notification(
                    article_id_value,
                    "immediate",
                    "failed",
                    error=type(exc).__name__,
                )
            except Exception:
                LOG.exception(
                    "[NOTIFICATION] Failed to persist retry state execution_id=%s "
                    "article_id=%s notification_id=%s",
                    execution_id or "unknown",
                    article_id_value,
                    f"immediate:{article_id_value}",
                )
            _record_health(
                db,
                "telegram",
                "Telegram",
                False,
                error=type(exc).__name__,
            )
            LOG.error(
                "[TELEGRAM] Delivery failed execution_id=%s article_id=%s error=%s",
                execution_id or "unknown",
                article_id_value,
                type(exc).__name__,
            )
            continue

        try:
            db.update_notification(
                article_id_value,
                "immediate",
                "sent",
                message_ids,
            )
        except Exception:
            state_update_failures += 1
            failed += 1
            category_metrics["failed"] += 1
            LOG.exception(
                "[NOTIFICATION] Telegram confirmed but SENT persistence failed "
                "execution_id=%s article_id=%s notification_id=%s; lease retained",
                execution_id or "unknown",
                article_id_value,
                f"immediate:{article_id_value}",
            )
            continue

        try:
            LOG.info(
                "[NOTIFICATION] Marked SENT execution_id=%s article_id=%s "
                "notification_id=%s category=%s",
                execution_id or "unknown",
                article_id_value,
                f"immediate:{article_id_value}",
                category,
            )

            delivered += 1
            category_metrics["sent"] += 1

            _record_health(
                db,
                "telegram",
                "Telegram",
                True,
                1,
                processed=True,
            )

            db.set_state(
                "last_telegram_success",
                utc_now(),
            )

            LOG.info(
                "[TELEGRAM] Successfully sent General News (%s): %s",
                category,
                article.get("title", "untitled")[:100],
            )
        except Exception:
            LOG.exception(
                "[NOTIFICATION] Post-send bookkeeping failed execution_id=%s "
                "article_id=%s",
                execution_id or "unknown",
                article_id_value,
            )

    LOG.info(
        "[TELEGRAM] Article delivery summary: claimed=%d attempted=%d sent=%d "
        "messages_sent=%d failed=%d retried=%d state_update_failures=%d categories=%s",
        claimed,
        attempts,
        delivered,
        messages_sent,
        failed,
        retried,
        state_update_failures,
        by_category,
    )

    db.set_state("last_notification_delivery_sent", delivered)
    db.set_state("last_notification_delivery_failed", failed)
    db.set_state("last_notification_delivery_attempts", attempts)
    db.set_state("last_notification_delivery_claimed", claimed)
    db.set_state("last_notification_delivery_state_update_failures", state_update_failures)
    db.set_state("last_notification_delivery_retried", retried)
    db.set_state("last_notification_delivery_messages_sent", messages_sent)
    db.set_state("last_notification_delivery_by_category", by_category)
    pending_count_reader = getattr(db, "get_pending_notification_count", None)
    pending_count = (
        pending_count_reader()
        if pending_count_reader
        else max(0, len(pending) - delivered)
    )
    db.set_state("last_notification_delivery_pending", pending_count)
    return delivered


def run_cybersecurity_pipeline(
    db: MongoDBService,
    telegram: TelegramService,
    github_token: str = "",
    cancellation: SecurityCancellation | None = None,
    deadline_seconds: int = 180,
) -> dict:
    """Independent severity-first cybersecurity execution path."""
    started = time.perf_counter()
    started_at = utc_now()
    cancellation = cancellation or SecurityCancellation(deadline_seconds)
    metrics = {}
    service = None
    try:
        service = SecurityMonitorService(
            db,
            telegram,
            github_token=github_token,
            cancellation=cancellation,
        )
        metrics = service.run()
        return {
            "status": (
                "partial_failure"
                if (
                    metrics.get("security_sources_failed", 0)
                    or metrics.get("security_alert_delivery_failures", 0)
                    or metrics.get("security_incidents_failed", 0)
                )
                else "success"
            ),
            "duration_seconds": round(time.perf_counter() - started, 3),
            "metrics": metrics,
        }
    except SecurityPipelineCancelled as exc:
        LOG.warning(
            "Cybersecurity pipeline cancelled reason=%s",
            type(exc).__name__,
        )
        source_metrics_snapshot = dict(service.source_metrics) if service else {}
        progress_snapshot = dict(service.progress_metrics) if service else {}
        attempted_from_sources = len(source_metrics_snapshot)
        failed_from_sources = sum(
            1 for item in source_metrics_snapshot.values() if not item.get("ok")
        )
        metrics = {
            **(service.request_metrics if service else {}),
            "source_metrics": source_metrics_snapshot,
            "pipeline_started_at": started_at.isoformat(),
            "pipeline_ended_at": utc_now().isoformat(),
            "pipeline_duration_seconds": round(
                time.perf_counter() - started,
                3,
            ),
            "pipeline_terminal_state": "CANCELLED",
            "cancellation_requested_at": (
                cancellation.requested_at.isoformat()
                if cancellation.requested_at
                else None
            ),
            "security_sources_attempted": 0,
            "security_sources_failed": 0,
            "security_alerts_detected": 0,
            "security_alerts_delivered": 0,
            "security_incidents_delivered": 0,
            "security_incidents_failed": 0,
            "security_notification_batches_sent": 0,
            "security_telegram_message_parts_sent": 0,
            "security_alert_delivery_failures": 0,
            **progress_snapshot,
        }
        metrics["security_sources_attempted"] = max(
            int(metrics.get("security_sources_attempted", 0)),
            attempted_from_sources,
        )
        metrics["security_sources_failed"] = max(
            int(metrics.get("security_sources_failed", 0)),
            failed_from_sources,
        )
        return {
            "status": "cancelled",
            "duration_seconds": round(time.perf_counter() - started, 3),
            "metrics": metrics,
        }
    except Exception as exc:
        LOG.exception(
            "Cybersecurity pipeline failed independently error_type=%s",
            type(exc).__name__,
        )
        raise
    finally:
        metrics["worker_actual_completion_at"] = utc_now().isoformat()
        metrics.setdefault("pipeline_started_at", started_at.isoformat())
        metrics.setdefault("pipeline_ended_at", utc_now().isoformat())
        metrics.setdefault(
            "pipeline_terminal_state",
            "FAILED",
        )
        metrics.setdefault(
            "pipeline_duration_seconds",
            round(time.perf_counter() - started, 3),
        )


def run_general_news_pipeline(
    config: dict,
    settings: Settings,
    db: MongoDBService,
    telegram: TelegramService,
    execution_id: str | None = None,
) -> dict:
    """Bounded general-news pipeline with an independent error boundary."""
    pipeline_started = time.perf_counter()
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s "
        "stage=GENERAL_PIPELINE_STARTED",
        execution_id or "unknown",
    )
    gemini = GeminiService(
        settings.gemini_api_key,
        settings.gemini_model,
        settings.gemini_max_attempts,
        settings.gemini_retry_base_delay_seconds,
        settings.gemini_retry_max_delay_seconds,
        circuit_breaker=db,
        max_concurrency=settings.gemini_max_concurrency,
        request_timeout_ms=settings.gemini_request_timeout_ms,
    )

    try:
        new_candidates, health = collect_news(
            config,
            settings,
            db,
            execution_id=execution_id,
        )
        candidates_persisted_to_queue = int(
            db.get_state("last_collection_articles_enqueued", 0)
        )
        LOG.info(
            "[GENERAL_STAGE] execution_id=%s "
            "stage=SOURCE_VALIDATION_COMPLETED duration_seconds=%.2f "
            "input_count=%d output_count=%d rejected_count=%d",
            execution_id or "unknown",
            time.perf_counter() - pipeline_started,
            len(health),
            sum(1 for item in health if item.get("ok") is True),
            sum(1 for item in health if item.get("ok") is False),
        )
    except Exception as exc:
        LOG.exception(
            "[GENERAL_STAGE] execution_id=%s "
            "stage=GENERAL_PIPELINE_FAILED duration_seconds=%.2f error=%s",
            execution_id or "unknown",
            time.perf_counter() - pipeline_started,
            type(exc).__name__,
        )
        return {
            "status": "failed",
            "terminal_state": "FAILED",
            "failure_reason": type(exc).__name__,
            "duration_seconds": round(time.perf_counter() - pipeline_started, 2),
            "new_candidates": [],
            "health": [],
            "successful": 0,
            "collected": [],
            "stale_rejected": 0,
            "classification_counts": {"SEND_NOW": 0, "DIGEST": 0, "SKIP": 0},
            "classification_by_category": {},
            "candidates_persisted_to_queue": 0,
            "articles_claimed": 0,
            "articles_persisted": 0,
            "articles_processing_attempted": 0,
            "articles_processing_succeeded": 0,
            "articles_processing_failed": 0,
            "delivered": 0,
            "gemini_metrics": gemini.get_metrics(),
        }
    circuit_checker = getattr(db, "is_gemini_circuit_open", None)
    circuit_open = bool(circuit_checker and circuit_checker())
    try:
        category_start = int(db.get_state("article_queue_category_cursor", 0)) % len(
            QUEUE_CATEGORY_ORDER
        )
    except (TypeError, ValueError):
        category_start = 0
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s "
        "stage=QUEUE_PROCESSING_STARTED category_start=%s",
        execution_id or "unknown",
        QUEUE_CATEGORY_ORDER[category_start]
        if category_start < len(QUEUE_CATEGORY_ORDER)
        else "unknown",
    )

    queue_items = (
        []
        if circuit_open
        else db.claim_queued_articles(
            settings.max_articles_per_run,
            lease_seconds=settings.news_queue_lease_seconds,
            max_attempts=settings.news_queue_max_retries,
            category_start=category_start,
            max_article_age_hours=settings.max_article_age_hours,
            fallback_max_age_hours=int(
                getattr(settings, "general_news_fallback_max_age_hours", 168)
            ),
        )
    )
    if queue_items:
        last_category = normalize_category(queue_items[-1].get("category"))
        next_category_start = (
            QUEUE_CATEGORY_ORDER.index(last_category) + 1
            if last_category in QUEUE_CATEGORY_ORDER
            else (category_start + 1) % len(QUEUE_CATEGORY_ORDER)
        )
        db.set_state("article_queue_category_cursor", next_category_start)

    queue_metadata = {
        "_id",
        "processing_status",
        "processing_attempts",
        "processing_lease_until",
        "processing_started_at",
        "next_retry_at",
        "queued_at",
        "last_error",
        "processed_at",
        "failed_at",
        "processing_result",
    }
    processing_info = {
        item["article_id"]: {
            "attempts": item["processing_attempts"],
            "normalized_url": item["normalized_url"],
        }
        for item in queue_items
    }
    collected = [
        {key: value for key, value in item.items() if key not in queue_metadata}
        for item in queue_items
    ]
    for item in collected:
        if isinstance(item.get("gemini_analysis_cache"), dict):
            item["_gemini_analysis_cache"] = item.pop(
                "gemini_analysis_cache"
            )
            item["_gemini_analysis_content_hash"] = item.pop(
                "gemini_analysis_content_hash",
                None,
            )

    successful = 0
    stale_rejected = 0
    articles_persisted = 0
    notification_documents_created = 0
    notification_documents_persisted = 0
    notification_persistence_failed = 0
    notification_persistence_operations = 0
    created_notification_ids: set[str] = set()
    persisted_notification_ids: set[str] = set()
    classification_counts = {"SEND_NOW": 0, "DIGEST": 0, "SKIP": 0}
    classification_by_category: dict[str, dict[str, int]] = {}
    fresh_articles_processed = 0
    undated_articles = 0
    stale_articles = 0

    def process_claimed(article: dict) -> tuple[dict, bool, str | None]:
        article_id_value = article["article_id"]
        queue_state = processing_info[article_id_value]
        extraction_error = article.pop("_extraction_error", None)
        article.pop("_extraction_attempted", None)
        source_text = str(
            article.get("content") or article.get("description") or ""
        ).strip()
        if extraction_error and len(source_text) < 50:
            return article, False, f"extraction:{extraction_error}"

        category = _metric_category(article.get("category"))
        effective_max_age = (
            max(
                settings.max_article_age_hours,
                int(getattr(settings, "general_news_fallback_max_age_hours", 168)),
            )
            if article.get("news_type") == "RECENT_IMPORTANT_FALLBACK"
            else settings.max_article_age_hours
        )
        try:
            band, band_age = evaluate_freshness_band(article)
            LOG.info(
                "[ARTICLE_SELECTED] execution_id=%s article_id=%s category=%s age_hours=%s freshness_band=%s",
                execution_id or "unknown",
                article.get("article_id"),
                category,
                band_age,
                band,
            )
            processed = process_article(
                article,
                db,
                gemini,
                effective_max_age,
                execution_id=execution_id,
            )
        except Exception as exc:
            return article, False, type(exc).__name__
        else:
            return article, bool(processed), None

    processing_workers = min(4, max(1, len(collected)))
    if collected:
        with ThreadPoolExecutor(max_workers=processing_workers) as executor:
            futures = {
                executor.submit(process_claimed, article): article
                for article in collected
            }
            for future in as_completed(futures):
                article = futures[future]
                article_id_value = article["article_id"]
                queue_state = processing_info[article_id_value]
                try:
                    processed_article, processed, error = future.result(timeout=120)
                except Exception as exc:
                    processed_article = article
                    processed = False
                    error = type(exc).__name__
                category = _metric_category(processed_article.get("category"))
                category_counts = classification_by_category.setdefault(
                    category,
                    {
                        "processing_attempted": 0,
                        "processing_succeeded": 0,
                        "processing_failed": 0,
                        "notifications_created": 0,
                        "notifications_persisted": 0,
                        "notification_persistence_failed": 0,
                        "notification_persistence_operations": 0,
                        "notifications_persisted_unique": 0,
                        "classification_confidence_high": 0,
                        "classification_confidence_medium": 0,
                        "classification_confidence_low": 0,
                        "SEND_NOW": 0,
                        "DIGEST": 0,
                        "SKIP": 0,
                    },
                )
                category_counts["processing_attempted"] += 1
                persistence_attempted = bool(
                    processed_article.get("notification_persistence_attempted")
                )
                if persistence_attempted:
                    notification_persistence_operations += 1
                    category_counts["notification_persistence_operations"] += 1
                if processed_article.get("notification_persisted"):
                    category_counts["notifications_persisted"] += 1
                    notification_id = str(
                        processed_article.get("notification_id")
                        or f"immediate:{processed_article.get('article_id')}"
                    )
                    if notification_id not in persisted_notification_ids:
                        persisted_notification_ids.add(notification_id)
                        notification_documents_persisted += 1
                        category_counts["notifications_persisted_unique"] += 1
                if (
                    processed_article.get("notification_created")
                    and processed_article.get("notification_persisted")
                ):
                    category_counts["notifications_created"] += 1
                    notification_id = str(
                        processed_article.get("notification_id")
                        or f"immediate:{processed_article.get('article_id')}"
                    )
                    if notification_id not in created_notification_ids:
                        created_notification_ids.add(notification_id)
                        notification_documents_created += 1
                if error:
                    category_counts["processing_failed"] += 1
                    articles_persisted += int(
                        bool(processed_article.get("article_persisted"))
                    )
                    # Do NOT count pre-screening notification_decision as a completed
                    # classification when processing failed (e.g., Gemini 503 error).
                    if persistence_attempted and not processed_article.get(
                        "notification_persisted"
                    ):
                        notification_persistence_failed += 1
                        category_counts["notification_persistence_failed"] += 1
                    final_queue_status = db.finish_queued_article(
                        article_id_value,
                        succeeded=False,
                        attempts=queue_state["attempts"],
                        error=error,
                        max_attempts=settings.news_queue_max_retries,
                    )
                    LOG.warning(
                        "[ARTICLE_FAILURE] execution_id=%s article_id=%s "
                        "category=%s source=%s attempt=%d final_status=%s "
                        "error_type=%s",
                        execution_id or "unknown",
                        article_id_value,
                        category,
                        str(
                            processed_article.get("publisher")
                            or processed_article.get("source_name")
                            or processed_article.get("source_id")
                            or processed_article.get("source")
                            or "unknown"
                        ),
                        queue_state["attempts"],
                        final_queue_status,
                        error,
                    )
                    continue
                successful += int(processed)
                if not processed:
                    LOG.info(
                        "[ARTICLE_SKIP] execution_id=%s article_id=%s category=%s reason=%s",
                        execution_id or "unknown",
                        article_id_value,
                        category,
                        str(
                            processed_article.get("notification_decision_reason")
                            or processed_article.get("freshness_status")
                            or "unspecified"
                        ),
                    )
                articles_persisted += int(
                    bool(processed_article.get("article_persisted"))
                )
                category_counts["processing_succeeded"] += int(processed)
                decision = normalize_general_decision(
                    processed_article.get("notification_decision")
                )
                if decision in classification_counts:
                    classification_counts[decision] += 1
                    category_counts[decision] += 1
                freshness = processed_article.get("freshness_status")
                stale_rejected += int(
                    freshness in {"stale", "future_dated"}
                )
                fresh_articles_processed += int(freshness == "fresh")
                undated_articles += int(freshness == "undated")
                stale_articles += int(freshness == "stale")
                db.finish_queued_article(
                    article_id_value,
                    succeeded=True,
                    attempts=queue_state["attempts"],
                    max_attempts=settings.news_queue_max_retries,
                    result=(
                        processed_article.get("freshness_status")
                        if processed_article.get("freshness_status")
                        in {"stale", "undated", "future_dated"}
                        else "processed" if processed else "skipped"
                    ),
                )

    db.set_state(
        "last_notification_classification_counts",
        classification_counts,
    )
    db.set_state(
        "last_notification_classification_by_category",
        classification_by_category,
    )
    gemini_metrics = gemini.get_metrics()
    LOG.info(
        "Gemini request metrics: %s",
        json.dumps(gemini_metrics, sort_keys=True),
    )
    # Deliver General News notifications independently inside the General News pipeline
    # so Cybersecurity latency or failure never delays General News delivery.
    delivered_inside_pipeline = 0
    if telegram is not None:
        try:
            delivered_inside_pipeline = deliver_pending_notifications(
                db,
                telegram,
                max(40, settings.max_articles_per_run),
                execution_id=execution_id,
            )
        except Exception as exc:
            LOG.exception(
                "[GENERAL_STAGE] execution_id=%s stage=TELEGRAM_DELIVERY_FAILED error=%s",
                execution_id or "unknown",
                type(exc).__name__,
            )
    pending_reader = getattr(db, "get_pending_notification_count", None)
    pending_notifications = pending_reader() if pending_reader else 0
    LOG.info(
        "[GENERAL_STAGE] execution_id=%s "
        "stage=GENERAL_PROCESSING_COMPLETED duration_seconds=%.2f "
        "articles_claimed=%d articles_processed=%d "
        "classified=%s notifications_created=%d "
        "notifications_persisted=%d persistence_failures=%d "
        "persistence_operations=%d "
        "notifications_delivered=%d notifications_pending=%d "
        "candidates_persisted_to_queue=%d articles_persisted=%d",
        execution_id or "unknown",
        time.perf_counter() - pipeline_started,
        len(queue_items),
        successful,
        classification_counts,
        notification_documents_created,
        notification_documents_persisted,
        notification_persistence_failed,
        notification_persistence_operations,
        delivered_inside_pipeline,
        pending_notifications,
        candidates_persisted_to_queue,
        articles_persisted,
    )
    has_processing_failures = any(
        values.get("processing_failed", 0)
        for values in classification_by_category.values()
    )
    selected_urls = set()
    for candidate in new_candidates:
        try:
            selected_urls.add(normalize_url(str(candidate.get("url") or "")))
        except ValueError:
            continue
    selected_claimed = sum(
        normalize_url(str(item.get("url") or ""))
        in selected_urls
        for item in collected
        if item.get("url")
    )
    previously_queued_claimed = max(0, len(queue_items) - selected_claimed)
    terminal_status = (
        "partial_failure"
        if notification_persistence_failed or has_processing_failures
        else "success"
    )
    return {
        "status": terminal_status,
        "failure_reason": (
            "notification_or_article_processing_failed"
            if terminal_status != "success"
            else None
        ),
        "new_candidates": new_candidates,
        "health": health,
        "collected": collected,
        "successful": successful,
        "stale_rejected": stale_rejected,
        "classification_counts": classification_counts,
        "classification_by_category": classification_by_category,
        "notification_documents_created": notification_documents_created,
        "notification_documents_persisted": notification_documents_persisted,
        "notification_persistence_failed": notification_persistence_failed,
        "notification_persistence_operations": notification_persistence_operations,
        "unique_notifications_created": len(created_notification_ids),
        "unique_notifications_persisted": len(persisted_notification_ids),
        "notifications_pending": pending_notifications,
        "candidates_persisted_to_queue": candidates_persisted_to_queue,
        "candidates_inserted": int(db.get_state("last_collection_candidates_inserted", 0)),
        "candidates_existing_in_queue": int(db.get_state("last_collection_candidates_existing", 0)),
        "candidates_updated": int(db.get_state("last_collection_candidates_updated", 0)),
        "candidates_rejected": int(db.get_state("last_collection_candidates_rejected", 0)),
        "articles_claimed": len(queue_items),
        "newly_selected": len(new_candidates),
        "newly_selected_claimed": selected_claimed,
        "previously_queued_claimed": previously_queued_claimed,
        "fresh_articles_processed": fresh_articles_processed,
        "undated_articles": undated_articles,
        "stale_articles": stale_articles,
        "duplicate_articles": int(
            db.get_state("last_collection_duplicates_rejected", 0)
        ),
        "queue_duplicates": int(
            db.get_state("last_collection_articles_queue_duplicates", 0)
        ),
        "articles_persisted": articles_persisted,
        "articles_processing_attempted": len(collected),
        "articles_processing_succeeded": successful,
        "articles_processing_failed": sum(
            values.get("processing_failed", 0)
            for values in classification_by_category.values()
        ),
        "delivered": delivered_inside_pipeline,
        "gemini_metrics": gemini_metrics,
    }


# --------------------------------------------------
# MONITOR
# --------------------------------------------------

def run_monitor(settings: Settings) -> dict[str, str | int | float]:

    execution_id = uuid4().hex
    run_started = time.perf_counter()
    run_started_at = utc_now()
    LOG.info("Monitor execution requested execution_id=%s", execution_id)
    config = load_source_config()

    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    lock_token = None
    parallel_executor = None
    security_future = None
    general_future = None
    security_cancellation = None

    try:

        db.initialize()

        lock_token, lock_wait_seconds, lock_attempts = _acquire_monitor_lock(
            db,
            execution_id,
            settings,
        )

        if lock_token is None:
            return {
                "status": "skipped",
                "reason": "lock_unavailable",
                "execution_id": execution_id,
                "lock_wait_seconds": round(lock_wait_seconds, 2),
                "lock_attempts": lock_attempts,
            }

        LOG.info("Monitor started execution_id=%s", execution_id)

        _record_health(
            db,
            "mongodb",
            "MongoDB",
            True,
            processed=True,
        )

        db.set_state(
            "last_execution_started",
            utc_now(),
        )

        telegram = TelegramService(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
        )

        security_deadline_seconds = int(
            getattr(settings, "security_pipeline_deadline_seconds", 240)
        )
        security_cancellation = SecurityCancellation(
            security_deadline_seconds
        )
        parallel_executor = ThreadPoolExecutor(
            max_workers=2,
            thread_name_prefix="newsbot-pipeline",
        )
        LOG.info("[MONITOR] General pipeline started")
        LOG.info("[MONITOR] Security pipeline started")
        security_future = (
            parallel_executor.submit(
                run_cybersecurity_pipeline,
                db,
                telegram,
                settings.github_token,
                security_cancellation,
                security_deadline_seconds,
            )
            if getattr(settings, "security_pipeline_enabled", True)
            else None
        )
        general_future = (
            parallel_executor.submit(
                run_general_news_pipeline,
                config,
                settings,
                db,
                telegram,
                execution_id,
            )
            if (
                getattr(settings, "general_news_parallel_enabled", True)
                and getattr(settings, "general_news_pipeline_enabled", True)
            )
            else None
        )

        stage_started = time.perf_counter()

        general_error = None
        general_result = {"status": "failed"}
        try:
            general_result = (
                general_future.result(timeout=240)
                if general_future is not None
                else {"new_candidates": [], "health": [], "successful": 0,
                      "collected": [], "stale_rejected": 0,
                      "classification_counts": {"SEND_NOW": 0, "DIGEST": 0, "SKIP": 0},
                      "classification_by_category": {}, "delivered": 0,
                      "status": "disabled"}
            )
            new_candidates = general_result["new_candidates"]
            health = general_result["health"]
            general_pipeline_completed = general_result.get("status") in {
                "success",
                "partial_failure",
                "disabled",
            }
            if general_result.get("status") == "partial_failure":
                LOG.warning(
                    "[GENERAL] Pipeline completed with partial source failures: %s",
                    general_result.get("failure_reason")
                    or "general_pipeline_partial_failure",
                )
            elif not general_pipeline_completed:
                general_error = RuntimeError(
                    str(general_result.get("failure_reason") or "general_pipeline_failed")
                )
        except Exception as exc:
            new_candidates, health = [], []
            general_error = exc
            general_pipeline_completed = False
            if isinstance(exc, TimeoutError) and general_future is not None:
                general_future.cancel()
                LOG.error(
                    "[MONITOR] General pipeline timed out; cancellation requested "
                    "and lock held until worker completion"
                )
            LOG.exception(
                "General news pipeline failed independently error_type=%s",
                type(exc).__name__,
            )

        LOG.info(
            "[TIMING] Source collection and candidate selection: %.2fs",
            time.perf_counter() - stage_started,
        )

        LOG.info(
            "Discovered %d newly selected candidates; processing queue limit: %d",
            len(new_candidates),
            settings.max_articles_per_run,
        )

        extra_health_log = db.get_state("last_collection_extra_source_health", [])
        if not isinstance(extra_health_log, list):
            extra_health_log = []
        LOG.info(
            "RSS source health: %d healthy, %d failed "
            "(extra_general_sources: %d healthy, %d failed)",
            sum(1 for item in health if item.get("ok")),
            sum(1 for item in health if not item.get("ok")),
            sum(1 for item in extra_health_log if item.get("ok")),
            sum(1 for item in extra_health_log if not item.get("ok")),
        )

        security_error = None
        security_result = {"status": "disabled", "metrics": {}}
        raise_after_general_dispatch = False
        try:
            if security_future is not None:
                security_result = security_future.result(
                    timeout=max(
                        5.0,
                        security_cancellation.remaining_seconds(),
                    )
                )
                security_metrics = security_result["metrics"]
                if security_result.get("status") in {"cancelled", "failed"}:
                    security_error = RuntimeError(
                        str(security_result.get("status"))
                    )
                elif security_result.get("status") == "partial_failure":
                    LOG.warning(
                        "[SECURITY] Pipeline completed with partial source failures"
                    )
            else:
                security_metrics = {
                    "security_sources_attempted": 0,
                    "security_sources_failed": 0,
                    "security_alerts_detected": 0,
                    "security_alerts_delivered": 0,
                    "security_alert_delivery_failures": 0,
                }
                security_result = {
                    "status": "disabled",
                    "metrics": security_metrics,
                }
        except Exception as exc:
            security_error = exc
            security_result = {"status": "failed", "metrics": {}}
            LOG.error(
                "Cybersecurity pipeline failed independently error_type=%s",
                type(exc).__name__,
            )
            if isinstance(exc, TimeoutError) and security_future is not None:
                security_cancellation.request("monitor_timeout")
                security_future.cancel()
                LOG.error(
                    "[MONITOR] Security pipeline deadline reached; cooperative "
                    "cancellation requested"
                )
            raise_after_general_dispatch = general_error is not None
            persisted_sec_metrics = db.get_state("last_security_run_metrics", {})
            if not isinstance(persisted_sec_metrics, dict):
                persisted_sec_metrics = {}
            alert_queue_counts = (
                db.get_security_alert_metrics()
                if hasattr(db, "get_security_alert_metrics")
                else {}
            )
            security_metrics = {
                "security_sources_attempted": persisted_sec_metrics.get("security_sources_attempted", 0),
                "security_sources_failed": max(1, int(persisted_sec_metrics.get("security_sources_failed", 0))),
                "security_alerts_detected": persisted_sec_metrics.get("security_alerts_detected", 0),
                "security_alerts_delivered": persisted_sec_metrics.get("security_alerts_delivered", 0),
                "security_alert_delivery_failures": max(1, int(persisted_sec_metrics.get("security_alert_delivery_failures", 0))),
                "security_notification_batches_sent": persisted_sec_metrics.get("security_notification_batches_sent", 0),
                "security_incidents_delivered": persisted_sec_metrics.get("security_incidents_delivered", 0),
                "security_incidents_failed": persisted_sec_metrics.get("security_incidents_failed", 0),
                "security_alert_updates_sent": persisted_sec_metrics.get("security_alert_updates_sent", 0),
                "security_severity_escalations": persisted_sec_metrics.get("security_severity_escalations", 0),
                "security_alerts_queued": persisted_sec_metrics.get("security_alerts_queued", 0),
                "security_alert_updates_queued": persisted_sec_metrics.get("security_alert_updates_queued", 0),
                "security_telegram_message_parts_sent": persisted_sec_metrics.get("security_telegram_message_parts_sent", 0),
                "security_alert_retries": persisted_sec_metrics.get("security_alert_retries", 0),
                "security_alerts_pending": alert_queue_counts.get("pending", persisted_sec_metrics.get("security_alerts_pending", 0)),
                "security_alerts_failed": alert_queue_counts.get("failed_records", persisted_sec_metrics.get("security_alerts_failed", 0)),
                "security_sinhala_validation_failures": persisted_sec_metrics.get("security_sinhala_validation_failures", 0),
                "security_incomplete_bilingual_alerts": persisted_sec_metrics.get("security_incomplete_bilingual_alerts", 0),
                "security_events_selected": persisted_sec_metrics.get("security_events_selected", 0),
                "security_events_retained": persisted_sec_metrics.get("security_events_retained", 0),
                "security_duplicate_alerts_suppressed": persisted_sec_metrics.get("security_duplicate_alerts_suppressed", 0),
                "security_duplicate_events_removed": persisted_sec_metrics.get("security_duplicate_events_removed", 0),
                "red_alerts_detected": persisted_sec_metrics.get("red_alerts_detected", 0),
                "orange_alerts_detected": persisted_sec_metrics.get("orange_alerts_detected", 0),
                "blue_alerts_detected": persisted_sec_metrics.get("blue_alerts_detected", 0),
                "green_alerts_detected": persisted_sec_metrics.get("green_alerts_detected", 0),
                "red_alerts_delivered": persisted_sec_metrics.get("red_alerts_delivered", 0),
                "orange_alerts_delivered": persisted_sec_metrics.get("orange_alerts_delivered", 0),
                "blue_alerts_delivered": persisted_sec_metrics.get("blue_alerts_delivered", 0),
                "green_alerts_delivered": persisted_sec_metrics.get("green_alerts_delivered", 0),
            }
        LOG.info(
            "[GENERAL] Processing stage completed"
            if general_pipeline_completed
            else "[GENERAL] Pipeline terminal state: failed"
        )
        LOG.info(
            "[SECURITY] Pipeline completed"
            if security_future is not None and security_future.done()
            else "[SECURITY] Pipeline terminal state: failed"
        )
        _shutdown_pipeline_workers(
            parallel_executor,
            (general_future, security_future),
            security_cancellation,
        )
        parallel_executor = None
        if security_future is not None and security_future.done():
            try:
                finished_security_result = security_future.result()
            except Exception as exc:
                LOG.warning(
                    "[SECURITY] Worker stopped with error before metrics "
                    "collection error_type=%s",
                    type(exc).__name__,
                )
            else:
                security_metrics.update(
                    finished_security_result.get("metrics", {})
                )
        LOG.info("[MONITOR] Both pipeline results collected")

        if general_pipeline_completed:
            successful = int(general_result["successful"])
            collected = list(general_result["collected"])
            stale_rejected = int(general_result["stale_rejected"])
            notification_documents_created = int(
                general_result.get("notification_documents_created", 0)
            )
            notification_documents_persisted = int(
                general_result.get("notification_documents_persisted", 0)
            )
            notification_persistence_failed = int(
                general_result.get("notification_persistence_failed", 0)
            )
            notification_persistence_operations = int(
                general_result.get("notification_persistence_operations", 0)
            )
            unique_notifications_created = int(
                general_result.get("unique_notifications_created", 0)
            )
            unique_notifications_persisted = int(
                general_result.get("unique_notifications_persisted", 0)
            )
            candidates_persisted_to_queue = int(
                general_result.get("candidates_persisted_to_queue", 0)
            )
            articles_claimed = int(general_result.get("articles_claimed", 0))
            articles_persisted = int(general_result.get("articles_persisted", 0))
            articles_processing_attempted = int(
                general_result.get("articles_processing_attempted", 0)
            )
            articles_processing_succeeded = int(
                general_result.get("articles_processing_succeeded", 0)
            )
            articles_processing_failed = int(
                general_result.get("articles_processing_failed", 0)
            )
            classification_counts = dict(
                general_result["classification_counts"]
            )
            classification_by_category = dict(
                general_result["classification_by_category"]
            )
            queue_items = []
        else:
            successful = 0
            collected = []
            stale_rejected = 0
            notification_documents_created = 0
            notification_documents_persisted = 0
            notification_persistence_failed = 0
            notification_persistence_operations = 0
            unique_notifications_created = 0
            unique_notifications_persisted = 0
            candidates_persisted_to_queue = 0
            articles_claimed = 0
            articles_persisted = 0
            articles_processing_attempted = 0
            articles_processing_succeeded = 0
            articles_processing_failed = 0
            classification_counts = {
                "SEND_NOW": 0,
                "DIGEST": 0,
                "SKIP": 0,
            }
            classification_by_category = {}
            queue_items = []

        stage_started = time.perf_counter()

        delivered_in_general = int(general_result.get("delivered", 0)) if general_pipeline_completed else 0
        # Drain any remaining pending General News notifications (e.g. if the general worker
        # persisted notifications before timing out or an earlier run left pending items).
        extra_delivered = 0
        if delivered_in_general == 0:
            LOG.info(
                "[MONITOR] General notification drain started execution_id=%s",
                execution_id,
            )
            extra_delivered = deliver_pending_notifications(
                db,
                telegram,
                max(40, settings.max_articles_per_run),
                execution_id=execution_id,
            )
        delivered = delivered_in_general + extra_delivered
        pending_reader = getattr(db, "get_pending_notification_count", None)
        pending_notifications = pending_reader() if pending_reader else 0
        LOG.info(
            "[MONITOR] General notification dispatch completed execution_id=%s "
            "sent=%d pending=%d",
            execution_id,
            delivered,
            pending_notifications,
        )
        general_sources_failed_count = sum(
            item.get("ok") is False for item in all_general_health_for_status
        ) if "all_general_health_for_status" in locals() else 0
        general_log_status = (
            "partial_failure"
            if (
                general_result.get("status") == "partial_failure"
                or any(item.get("ok") is False for item in health)
            )
            else general_result.get("status", "disabled")
        )
        LOG.info(
            "[GENERAL] Pipeline completed execution_id=%s status=%s "
            "notifications_persisted=%d notifications_sent=%d pending=%d",
            execution_id,
            general_log_status,
            notification_documents_persisted,
            delivered,
            pending_notifications,
        )
        if raise_after_general_dispatch and security_error is not None:
            raise security_error

        LOG.info(
            "[TIMING] Telegram notification delivery: %.2fs",
            time.perf_counter() - stage_started,
        )

        db.set_state(
            "last_successful_news_check",
            utc_now(),
        )

        db.set_state(
            "last_execution_completed",
            utc_now(),
        )

        duration = round(
            time.perf_counter() - run_started,
            2,
        )

        db.set_state(
            "last_execution_duration_seconds",
            duration,
        )

        db.set_state(
            "last_execution_candidate_count",
            max(len(collected), len(new_candidates)),
        )

        db.set_state(
            "last_execution_processed_count",
            successful,
        )

        db.set_state(
            "last_execution_alert_count",
            delivered,
        )

        queue_metrics = db.get_article_queue_metrics()
        queue_by_category_reader = getattr(
            db,
            "get_article_queue_metrics_by_category",
            None,
        )
        queue_by_category = (
            queue_by_category_reader()
            if queue_by_category_reader
            else {}
        )
        partial_failure = bool(
            general_result.get("status") == "partial_failure"
            or security_result.get("status") == "partial_failure"
            or notification_persistence_failed
            or articles_processing_failed
            or db.get_state("last_notification_delivery_failed", 0)
            or security_metrics.get("security_alert_delivery_failures", 0)
        )
        general_message_parts_sent = db.get_state(
            "last_notification_delivery_messages_sent",
            0,
        )
        security_incidents_sent = security_metrics.get(
            "security_incidents_delivered",
            0,
        )
        delivery_totals = _telegram_delivery_totals(
            general_notifications_sent=delivered,
            general_messages_sent=general_message_parts_sent,
            general_message_parts_sent=general_message_parts_sent,
            general_notifications_failed=db.get_state(
                "last_notification_delivery_failed",
                0,
            ),
            security_incidents_sent=security_incidents_sent,
            security_incidents_failed=security_metrics.get(
                "security_incidents_failed",
                0,
            ),
            security_batches_sent=security_metrics.get(
                "security_notification_batches_sent",
                security_metrics.get("security_alerts_delivered", 0),
            ),
            security_messages_sent=security_metrics.get(
                "security_telegram_message_parts_sent",
                0,
            ),
            security_message_parts_sent=security_metrics.get(
                "security_telegram_message_parts_sent",
                0,
            ),
        )
        queue_category_totals = {
            status: sum(
                category_metrics.get(status, 0)
                for category_metrics in queue_by_category.values()
            )
            for status in ("pending", "processing", "retry", "failed")
        }
        registered_sources_reader = getattr(
            db,
            "get_registered_sources",
            None,
        )
        registered_sources = (
            registered_sources_reader()
            if registered_sources_reader
            else []
        )
        extra_health = db.get_state("last_collection_extra_source_health", [])
        if not isinstance(extra_health, list):
            extra_health = []
        all_general_health = [*health, *extra_health]
        general_sources_attempted = len(all_general_health)
        general_sources_healthy = sum(item.get("ok") is True for item in all_general_health)
        general_sources_failed = sum(item.get("ok") is False for item in all_general_health)
        security_sources_attempted = int(security_metrics.get("security_sources_attempted", 0))
        security_sources_failed = int(security_metrics.get("security_sources_failed", 0))
        security_sources_healthy = max(0, security_sources_attempted - security_sources_failed)
        rss_sources_attempted = len(health)
        rss_sources_healthy = sum(item.get("ok") is True for item in health)
        rss_sources_failed = sum(item.get("ok") is False for item in health)
        extra_general_sources_attempted = len(extra_health)
        extra_general_sources_healthy = sum(item.get("ok") is True for item in extra_health)
        extra_general_sources_failed = sum(item.get("ok") is False for item in extra_health)
        source_metrics = {
            "rss_sources_attempted": rss_sources_attempted,
            "rss_sources_healthy": rss_sources_healthy,
            "rss_sources_failed": rss_sources_failed,
            "extra_general_sources_attempted": extra_general_sources_attempted,
            "extra_general_sources_healthy": extra_general_sources_healthy,
            "extra_general_sources_failed": extra_general_sources_failed,
            "general_sources_attempted": general_sources_attempted,
            "general_sources_healthy": general_sources_healthy,
            "general_sources_failed": general_sources_failed,
            "security_sources_attempted": security_sources_attempted,
            "security_sources_healthy": security_sources_healthy,
            "security_sources_failed": security_sources_failed,
            "sources_attempted": (
                general_sources_attempted + security_sources_attempted
            ),
            "sources_healthy": (
                general_sources_healthy + security_sources_healthy
            ),
            "sources_failed": (
                general_sources_failed + security_sources_failed
            ),
            "sources_stale": sum(
                source_health_status(source) == "STALE"
                for source in registered_sources
            ),
        }
        discovered_by_category = db.get_state(
            "last_collection_articles_discovered_by_category",
            {},
        )
        new_by_category = db.get_state(
            "last_collection_articles_new_by_category",
            {},
        )
        selected_by_category = db.get_state(
            "last_collection_candidates_selected_by_category",
            {},
        )
        decision_qualification_counts = db.get_state(
            "last_collection_decision_counts",
            {},
        )
        collection_stale_rejected = (
            int(decision_qualification_counts.get("stale", 0))
            if isinstance(decision_qualification_counts, dict)
            else 0
        )
        collection_stages = db.get_state(
            "last_collection_candidate_stages_by_category",
            {},
        )
        delivery_by_category = db.get_state(
            "last_notification_delivery_by_category",
            {},
        )
        category_names = (
            set(CANONICAL_GENERAL_CATEGORIES)
            | set(discovered_by_category)
            | set(collection_stages)
            | set(classification_by_category)
            | set(delivery_by_category)
        )
        article_notification_by_category = {
            category: {
                "discovered": discovered_by_category.get(category, 0),
                "new": new_by_category.get(category, 0),
                "candidates_selected": selected_by_category.get(category, 0),
                "queue": queue_by_category.get(category, {}),
                "collection_stages": collection_stages.get(category, {}),
                **classification_by_category.get(category, {}),
                **delivery_by_category.get(category, {}),
            }
            for category in sorted(category_names)
        }
        general_delivery_status = (
            "DELIVERY_FAILED"
            if db.get_state("last_notification_delivery_failed", 0)
            else (
                "PERSISTENCE_FAILED"
                if notification_persistence_failed
                else (
                    "PROCESSING_FAILED"
                    if articles_processing_failed and successful == 0
                    else (
                        "PARTIAL_SUCCESS"
                        if (articles_processing_failed or general_sources_failed)
                        and delivered > 0
                        else (
                            "DELIVERY_SUCCESS"
                            if delivered > 0
                            else (
                                "NO_RELEVANT_ARTICLES"
                                if successful > 0
                                else "NO_FRESH_ARTICLES"
                            )
                        )
                    )
                )
            )
        )
        metrics = {
            **source_metrics,
            **delivery_totals,
            "pipeline_started_at": run_started_at.isoformat(),
            "pipeline_ended_at": utc_now().isoformat(),
            "pipeline_duration_seconds": duration,
            "pipeline_terminal_state": _terminal_state(
                general_error is not None or security_error is not None,
                partial_failure or bool(general_sources_failed),
            ),
            "general_pipeline_terminal_state": _general_pipeline_status(
                general_error=general_error,
                general_status=str(general_result.get("status") or "failed"),
                delivered=delivered,
                processed=articles_processing_succeeded,
                processing_failed=articles_processing_failed,
                notification_failed=notification_persistence_failed,
                source_failed=general_sources_failed,
                candidates_claimed=articles_claimed,
                newly_selected=general_result.get("newly_selected", len(new_candidates)),
            ),
            "general_delivery_status": general_delivery_status,
            "consecutive_zero_fresh_news_runs": db.get_state(
                "consecutive_zero_fresh_news_runs",
                0,
            ),
            "source_diagnostics": db.get_state(
                "last_collection_source_diagnostics",
                {},
            ),
            "security_pipeline_terminal_state": (
                _security_pipeline_status(
                    security_error=security_error,
                    security_status=str(security_result.get("status") or "failed"),
                    delivered=int(security_metrics.get("security_alerts_delivered", 0)),
                    failed_alerts=int(
                        security_metrics.get("security_alert_delivery_failures", 0)
                    ),
                    source_failed=int(security_metrics.get("security_sources_failed", 0)),
                )
            ),
            "security_pipeline_started_at": security_metrics.get(
                "pipeline_started_at"
            ),
            "security_pipeline_ended_at": security_metrics.get(
                "pipeline_ended_at"
            ),
            "security_pipeline_duration_seconds": security_metrics.get(
                "pipeline_duration_seconds"
            ),
            "security_cancellation_requested_at": security_metrics.get(
                "cancellation_requested_at"
            ),
            "security_worker_actual_completion_at": security_metrics.get(
                "worker_actual_completion_at"
            ),
            "security_source_request_count": security_metrics.get(
                "source_request_count",
                0,
            ),
            "security_source_request_attempt_count": security_metrics.get(
                "source_request_attempt_count",
                0,
            ),
            "security_source_request_attempts_by_source": security_metrics.get(
                "source_request_attempts_by_source",
                {},
            ),
            "security_source_request_duration_seconds": security_metrics.get(
                "source_request_duration_seconds",
                {},
            ),
            "security_source_timeout_count": security_metrics.get(
                "source_timeout_count",
                0,
            ),
            "security_source_error_count": security_metrics.get(
                "source_error_count",
                0,
            ),
            "security_source_failure_reasons_by_source": security_metrics.get(
                "source_failure_reasons_by_source",
                {},
            ),
            "security_source_metrics": security_metrics.get(
                "source_metrics",
                {},
            ),
            "gemini_metrics": general_result.get("gemini_metrics", {}),
            "fallback_metrics": db.get_state("last_collection_fallback_metrics", {}),
            "normal_selected_candidates": db.get_state(
                "last_collection_normal_selected_count",
                0,
            ),
            "fallback_candidates_selected": db.get_state(
                "last_collection_fallback_count",
                0,
            ),
            "candidates_selected": len(new_candidates),
            "candidates_persisted_to_queue": candidates_persisted_to_queue,
            "articles_claimed": articles_claimed,
            "newly_selected": general_result.get(
                "newly_selected",
                len(new_candidates),
            ),
            "newly_selected_claimed": general_result.get(
                "newly_selected_claimed",
                0,
            ),
            "previously_queued_claimed": general_result.get(
                "previously_queued_claimed",
                articles_claimed,
            ),
            "fresh_articles_processed": general_result.get(
                "fresh_articles_processed",
                0,
            ),
            "undated_articles": general_result.get("undated_articles", 0),
            "stale_articles": general_result.get("stale_articles", 0),
            "duplicate_articles": general_result.get("duplicate_articles", 0),
            "queue_duplicates": general_result.get("queue_duplicates", 0),
            "articles_persisted": articles_persisted,
            "articles_processing_attempted": articles_processing_attempted,
            "articles_processing_succeeded": articles_processing_succeeded,
            "articles_processing_failed": articles_processing_failed,
            "current_run_articles_processing_failed": articles_processing_failed,
            "historical_queue_permanently_failed": queue_metrics.get("failed", 0),
            "decision_qualification_counts": decision_qualification_counts,
            "collection_screening_counts": decision_qualification_counts,
            "gemini_classification_counts": general_result.get(
                "classification_counts",
                {},
            ),
            "collection_stale_rejected": collection_stale_rejected,
            "qualified_by_category": db.get_state(
                "last_collection_qualified_by_category",
                {},
            ),
            "articles_discovered": db.get_state(
                "last_collection_articles_discovered",
                0,
            ),
            "articles_discovered_by_category": discovered_by_category,
            "articles_new_by_category": new_by_category,
            "candidates_selected_by_category": selected_by_category,
            "article_queue_by_category": queue_by_category,
            "articles_rejected_duplicates": db.get_state(
                "last_collection_duplicates_rejected",
                0,
            ),
            "articles_rejected_stale": collection_stale_rejected + stale_rejected,
            "queue_stale_rejected": stale_rejected,
            "articles_awaiting_processing": (
                queue_metrics.get("pending", 0)
                + queue_metrics.get("processing", 0)
                + queue_metrics.get("retry", 0)
            ),
            "article_queue_category_totals": queue_category_totals,
            "article_queue_counts_reconcile": {
                status: queue_category_totals[status] == queue_metrics.get(status, 0)
                for status in queue_category_totals
            },
            "articles_processed": successful,
            "articles_failed": queue_metrics.get("failed", 0),
            "queue_permanently_failed": queue_metrics.get("failed", 0),
            "articles_scheduled_for_retry": queue_metrics.get("retry", 0),
            "queue_retry_scheduled": queue_metrics.get("retry", 0),
            "article_telegram_notifications_sent": delivered,
            "article_notification_classified_send_now": classification_counts[
                "SEND_NOW"
            ],
            "article_notification_classified_digest": classification_counts[
                "DIGEST"
            ],
            "article_notification_classified_skip": classification_counts[
                "SKIP"
            ],
            "general_notifications_classified_send_now": classification_counts[
                "SEND_NOW"
            ],
            "general_notifications_classified_digest": classification_counts[
                "DIGEST"
            ],
            "general_notifications_classified_skip": classification_counts[
                "SKIP"
            ],
            "article_notifications_created": notification_documents_created,
            "notification_documents_created": notification_documents_created,
            "unique_notifications_created": unique_notifications_created,
            "unique_notifications_persisted": unique_notifications_persisted,
            "article_notifications_persisted": notification_documents_persisted,
            "notification_documents_persisted": notification_documents_persisted,
            "notification_persistence_operations": notification_persistence_operations,
            "article_notification_persistence_failures": notification_persistence_failed,
            "notification_persistence_failures": notification_persistence_failed,
            "article_notifications_sent": delivered,
            "notifications_sent": delivered,
            "notifications_pending": pending_notifications,
            "notifications_attempted": db.get_state(
                "last_notification_delivery_attempts",
                0,
            ),
            "notifications_claimed": db.get_state(
                "last_notification_delivery_claimed",
                0,
            ),
            "notifications_failed": db.get_state(
                "last_notification_delivery_failed",
                0,
            ),
            "notifications_retried": db.get_state(
                "last_notification_delivery_retried",
                0,
            ),
            "article_notifications_attempted": db.get_state(
                "last_notification_delivery_attempts",
                0,
            ),
            "article_notifications_claimed": db.get_state(
                "last_notification_delivery_claimed",
                0,
            ),
            "article_notification_state_update_failures": db.get_state(
                "last_notification_delivery_state_update_failures",
                0,
            ),
            "article_notifications_retried": db.get_state(
                "last_notification_delivery_retried",
                0,
            ),
            "article_notifications_pending": db.get_state(
                "last_notification_delivery_pending",
                0,
            ),
            "article_notifications_failed": db.get_state(
                "last_notification_delivery_failed",
                0,
            ),
            "article_telegram_messages_sent": db.get_state(
                "last_notification_delivery_messages_sent",
                0,
            ),
            "article_notifications_by_category": article_notification_by_category,
            "telegram_message_parts_sent": delivery_totals[
                "telegram_message_parts_sent"
            ],
            "security_alerts_detected": security_metrics["security_alerts_detected"],
            "security_alerts_delivered": security_metrics.get(
                "security_incidents_delivered",
                security_metrics["security_alerts_delivered"],
            ),
            "security_alert_delivery_failures": security_metrics[
                "security_alert_delivery_failures"
            ],
            "security_alert_updates_sent": security_metrics.get(
                "security_alert_updates_sent",
                0,
            ),
            "security_alerts_queued": security_metrics.get(
                "security_alerts_queued",
                0,
            ),
            "security_alert_updates_queued": security_metrics.get(
                "security_alert_updates_queued",
                0,
            ),
            "security_severity_escalations": security_metrics.get(
                "security_severity_escalations",
                0,
            ),
            "security_telegram_message_parts_sent": security_metrics.get(
                "security_telegram_message_parts_sent",
                0,
            ),
            "security_alert_retries": security_metrics.get(
                "security_alert_retries",
                0,
            ),
            "security_alerts_pending": security_metrics.get(
                "security_alerts_pending",
                0,
            ),
            "security_alerts_failed": security_metrics.get(
                "security_alerts_failed",
                0,
            ),
            "security_sinhala_validation_failures": security_metrics.get(
                "security_sinhala_validation_failures",
                0,
            ),
            "security_incomplete_bilingual_alerts": security_metrics.get(
                "security_incomplete_bilingual_alerts",
                0,
            ),
            "security_events_selected": security_metrics.get("security_events_selected", 0),
            "security_events_retained": security_metrics.get("security_events_retained", 0),
            "security_duplicate_events_removed": security_metrics.get("security_duplicate_events_removed", 0),
            "security_duplicate_alerts_suppressed": security_metrics.get(
                "security_duplicate_alerts_suppressed",
                0,
            ),
            "security_sources_attempted": security_metrics["security_sources_attempted"],
            "security_sources_failed": security_metrics["security_sources_failed"],
            "red_alerts_detected": security_metrics["red_alerts_detected"],
            "red_alerts_delivered": security_metrics["red_alerts_delivered"],
            "orange_alerts_detected": security_metrics["orange_alerts_detected"],
            "orange_alerts_delivered": security_metrics["orange_alerts_delivered"],
            "blue_alerts_detected": security_metrics.get("blue_alerts_detected", 0),
            "blue_alerts_delivered": security_metrics.get("blue_alerts_delivered", 0),
            "green_alerts_detected": security_metrics.get("green_alerts_detected", 0),
            "green_alerts_delivered": security_metrics.get("green_alerts_delivered", 0),
        }
        db.set_state("last_run_metrics", metrics)
        LOG.info("Reliability metrics: %s", metrics)

        LOG.info(
            "Monitor completed execution_id=%s processed=%d candidates=%d "
            "general_notifications_sent=%d security_alerts_delivered=%d duration_seconds=%.2f",
            execution_id,
            successful,
            len(collected),
            delivered,
            security_metrics["security_alerts_delivered"],
            duration,
        )

        return {
            "status": (
                "failed"
                if general_error is not None or security_error is not None
                else (
                    "partial_failure"
                    if partial_failure
                    else (
                        "no_new_articles"
                        if not new_candidates and not queue_items
                        else "succeeded"
                    )
                )
            ),
            "candidate_count": max(len(collected), len(new_candidates)),
            "processed_count": (
                max(successful, general_result["successful"])
                if general_pipeline_completed
                else successful
            ),
            "alert_count": delivered,
            "execution_id": execution_id,
            "duration_seconds": duration,
            "lock_wait_seconds": round(lock_wait_seconds, 2),
        }

    except Exception:
        LOG.exception(
            "Monitor execution failed execution_id=%s duration_seconds=%.2f",
            execution_id,
            time.perf_counter() - run_started,
        )
        raise

    finally:

        try:
            if parallel_executor is not None:
                _shutdown_pipeline_workers(
                    parallel_executor,
                    (general_future, security_future),
                    security_cancellation,
                )
                parallel_executor = None
            if lock_token is not None:
                db.release_execution_lock(
                    "monitor",
                    lock_token,
                    owner_id=execution_id,
                )
        finally:
            db.close()


# --------------------------------------------------
# DAILY / WEEKLY DIGEST
# --------------------------------------------------

def run_digest(
    settings: Settings,
    digest_type: str,
) -> dict[str, object]:

    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )

    try:

        db.initialize()

        _record_health(
            db,
            "mongodb",
            "MongoDB",
            True,
            processed=True,
        )

        telegram = TelegramService(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
        )

        now = utc_now()

        window_start, window_end = digest_period(
            digest_type,
            now,
        )

        period_key = window_end

        prior_digest = (
            db.get_digest(digest_type, period_key)
            if hasattr(db, "get_digest")
            else None
        )
        if (
            prior_digest
            and prior_digest.get("delivery_status") == "sent"
            and prior_digest.get("article_ids")
        ):
            article_ids = prior_digest["article_ids"]
            included_count = db.mark_digest_articles(
                article_ids,
                digest_type=digest_type,
            )
            metric_prefix = f"{digest_type}_digest_articles"
            selected_count = prior_digest.get(
                f"{metric_prefix}_selected",
                prior_digest.get("selected_article_count", len(article_ids)),
            )
            sent_count = prior_digest.get(
                f"{metric_prefix}_sent",
                len(article_ids),
            )
            digest_metrics = {
                f"{metric_prefix}_included": included_count,
                "digest_articles_selected": selected_count,
                "digest_articles_included": included_count,
            }
            delivery_attempted_metric = (
                f"{digest_type}_digest_delivery_attempted"
            )
            delivery_succeeded_metric = (
                f"{digest_type}_digest_delivery_succeeded"
            )
            if delivery_attempted_metric in prior_digest:
                digest_metrics[delivery_attempted_metric] = prior_digest[
                    delivery_attempted_metric
                ]
            digest_metrics[delivery_succeeded_metric] = 1
            if "digest_articles_eligible" in prior_digest:
                digest_metrics["digest_articles_eligible"] = prior_digest[
                    "digest_articles_eligible"
                ]
            if "digest_articles_excluded_by_reason" in prior_digest:
                digest_metrics["digest_articles_excluded_by_reason"] = (
                    prior_digest["digest_articles_excluded_by_reason"]
                )
            db.update_digest(
                digest_type,
                period_key,
                prior_digest.get("period_start", window_start),
                prior_digest.get("period_end", window_end),
                article_ids,
                "sent",
                text=prior_digest.get("text", ""),
                messages=prior_digest.get("messages"),
                eligible_article_count=prior_digest.get(
                    "eligible_article_count"
                ),
                selected_article_count=selected_count,
                included_article_count=included_count,
                digest_metrics=digest_metrics,
            )
            return {
                "status": "already_processed",
                "article_count": 0,
                "eligible_article_count": prior_digest.get(
                    "digest_articles_eligible"
                ),
                "selected_article_count": selected_count,
                "sent_article_count": sent_count,
                "included_article_count": included_count,
                "digest_articles_selected": selected_count,
                "digest_articles_included": included_count,
                "digest_delivery_attempted": prior_digest.get(
                    delivery_attempted_metric
                ),
                "digest_delivery_succeeded": 1,
                delivery_attempted_metric: prior_digest.get(
                    delivery_attempted_metric
                ),
                delivery_succeeded_metric: 1,
                "digest_articles_excluded_by_reason": prior_digest.get(
                    "digest_articles_excluded_by_reason"
                ),
            }

        if not db.reserve_digest(
            digest_type,
            period_key,
        ):

            LOG.info(
                "Skipping %s digest: this period is already "
                "being delivered or was sent",
                digest_type,
            )

            return {
                "status": "already_processed",
                "article_count": 0,
                "eligible_article_count": (
                    prior_digest.get("digest_articles_eligible")
                    if prior_digest
                    else None
                ),
                "selected_article_count": (
                    prior_digest.get(
                        f"{digest_type}_digest_articles_selected",
                        prior_digest.get("selected_article_count"),
                    )
                    if prior_digest
                    else None
                ),
                "sent_article_count": (
                    prior_digest.get(
                        f"{digest_type}_digest_articles_sent",
                    )
                    if prior_digest
                    else None
                ),
                "included_article_count": (
                    prior_digest.get(
                        f"{digest_type}_digest_articles_included",
                        prior_digest.get("included_article_count"),
                    )
                    if prior_digest
                    else None
                ),
                "digest_articles_excluded_by_reason": (
                    prior_digest.get("digest_articles_excluded_by_reason")
                    if prior_digest
                    else None
                ),
                "digest_delivery_attempted": (
                    prior_digest.get(
                        f"{digest_type}_digest_delivery_attempted"
                    )
                    if prior_digest
                    else None
                ),
                "digest_delivery_succeeded": (
                    1
                    if prior_digest
                    and prior_digest.get("delivery_status") == "sent"
                    else (
                        prior_digest.get(
                            f"{digest_type}_digest_delivery_succeeded"
                        )
                        if prior_digest
                        else None
                    )
                ),
                f"{digest_type}_digest_delivery_attempted": (
                    prior_digest.get(
                        f"{digest_type}_digest_delivery_attempted"
                    )
                    if prior_digest
                    else None
                ),
                f"{digest_type}_digest_delivery_succeeded": (
                    1
                    if prior_digest
                    and prior_digest.get("delivery_status") == "sent"
                    else (
                        prior_digest.get(
                            f"{digest_type}_digest_delivery_succeeded"
                        )
                        if prior_digest
                        else None
                    )
                ),
            }

        articles = db.get_articles_for_period(
            window_start,
            window_end,
            limit=100,
            digest_type=digest_type,
        )

        gemini = None
        if digest_type == "daily":
            if settings.gemini_api_key and settings.gemini_model:
                gemini = GeminiService(
                    settings.gemini_api_key,
                    settings.gemini_model,
                    settings.gemini_max_attempts,
                    settings.gemini_retry_base_delay_seconds,
                    settings.gemini_retry_max_delay_seconds,
                    circuit_breaker=db,
                    max_concurrency=settings.gemini_max_concurrency,
                    request_timeout_ms=settings.gemini_request_timeout_ms,
                )
            if gemini:
                for item in articles:
                    if item.get("analysis_status") in {"analyzed", "excluded"}:
                        continue
                    if item.get("english_summary") and item.get("sinhala_summary"):
                        continue
                    try:
                        process_article(
                            item,
                            db,
                            gemini,
                            settings.max_article_age_hours,
                        )
                    except Exception as exc:
                        db.update_article_analysis(
                            item["article_id"],
                            {
                                "analysis_status": "failed",
                                "daily_digest_status": "retry",
                                "weekly_digest_status": "retry",
                                "analysis_error": type(exc).__name__,
                            },
                        )
                        LOG.warning(
                            "Daily digest analysis retry preserved for article %s",
                            item.get("article_id"),
                        )
            articles = db.get_articles_for_period(
                window_start,
                window_end,
                limit=100,
                digest_type=digest_type,
            )

        for item in articles:
            if item.get("notification_decision"):
                if item.get("notification_decision") == "DIGEST":
                    category = normalize_category(item.get("category"))
                    inferred = infer_primary_category(
                        item.get("title"),
                        item.get("description"),
                        item.get("content"),
                        item.get("category"),
                    )
                    gemini_reclassified = (
                        item.get("analysis_status") == "analyzed"
                        and bool(item.get("gemini_delivery_decision"))
                        and inferred in CANONICAL_GENERAL_CATEGORIES
                    )
                    if (
                        not gemini_reclassified
                        and category in CANONICAL_GENERAL_CATEGORIES
                        and inferred != category
                    ):
                        item["_digest_exclusion_reason"] = (
                            "category_subject_mismatch"
                        )
                    else:
                        current_classification = classify_general_news(
                            item,
                            gemini_decision="DIGEST",
                        )
                        if current_classification["decision"] == "SKIP":
                            item["_digest_exclusion_reason"] = (
                                current_classification["reason"]
                            )
                continue
            classification = classify_general_news(item)
            item["notification_decision"] = classification["decision"]
            item["notification_decision_reason"] = classification["reason"]
            updates = {
                "notification_decision": item["notification_decision"],
                "notification_decision_reason": item[
                    "notification_decision_reason"
                ],
            }
            if item["notification_decision"] == "DIGEST":
                item["digest_eligible_at"] = (
                    normalize_datetime(item.get("digest_eligible_at"))
                    or utc_now()
                )
                updates["digest_eligible_at"] = item["digest_eligible_at"]
            db.update_article_analysis(item["article_id"], updates)

        gemini_metrics = gemini.get_metrics() if gemini else None
        if gemini_metrics is not None:
            LOG.info(
                "Digest Gemini request metrics: %s",
                json.dumps(gemini_metrics, sort_keys=True),
            )

        eligible = []
        excluded_by_reason: dict[str, int] = (
            db.get_digest_exclusion_counts_for_period(
                window_start,
                window_end,
                digest_type=digest_type,
            )
            if hasattr(db, "get_digest_exclusion_counts_for_period")
            else {}
        )
        for item in articles:
            if item.get("_digest_exclusion_reason"):
                reason = item["_digest_exclusion_reason"]
            elif item.get("notification_decision") != "DIGEST":
                reason = "not_digest_classification"
            elif (
                normalize_category(item.get("category"))
                in CANONICAL_GENERAL_CATEGORIES
                and not (
                    item.get("analysis_status") == "analyzed"
                    and bool(item.get("gemini_delivery_decision"))
                    and infer_primary_category(
                        item.get("title"),
                        item.get("description"),
                        item.get("content"),
                        item.get("category"),
                    )
                    in CANONICAL_GENERAL_CATEGORIES
                )
                and infer_primary_category(
                    item.get("title"),
                    item.get("description"),
                    item.get("content"),
                    item.get("category"),
                )
                != normalize_category(item.get("category"))
            ):
                reason = "category_subject_mismatch"
            elif item.get("analysis_status") == "failed":
                reason = "analysis_failed"
            elif item.get("content_status") == "insufficient_content":
                reason = "insufficient_content"
            elif not str(item.get("english_summary") or "").strip():
                reason = "missing_english_summary"
            elif not str(item.get("sinhala_summary") or "").strip():
                reason = "missing_sinhala_summary"
            elif not is_usable_source_url(
                item.get("original_url") or item.get("url")
            ):
                reason = "invalid_source_url"
            elif not item.get("article_id"):
                reason = "missing_article_id"
            else:
                eligible.append(item)
                continue
            excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1

        try:
            if digest_type == "daily":
                daily_digest = format_daily_digest(
                    eligible,
                    window_start,
                    window_end,
                    security_events=(
                        db.get_security_alerts_for_period(
                            window_start,
                            window_end,
                            limit=100,
                        )
                        if hasattr(db, "get_security_alerts_for_period")
                        else []
                    ),
                )
                text = daily_digest.text
                digest_articles = daily_digest.articles
                end = window_end
                message_chunks = daily_digest.messages
            else:
                weekly_digest = format_weekly_digest(
                    eligible,
                    window_start,
                    window_end,
                    security_events=(
                        db.get_security_alerts_for_period(
                            window_start,
                            window_end,
                            limit=100,
                        )
                        if hasattr(db, "get_security_alerts_for_period")
                        else []
                    ),
                )
                text = weekly_digest.text
                digest_articles = weekly_digest.articles
                end = window_end
                message_chunks = weekly_digest.messages
        except Exception:
            LOG.exception(
                "Failed to generate %s digest for period %s",
                digest_type,
                period_key.isoformat(),
            )
            db.update_digest(
                digest_type,
                period_key,
                window_start,
                window_end,
                [],
                "failed",
                eligible_article_count=len(eligible),
                selected_article_count=0,
                included_article_count=0,
                digest_metrics={
                    "digest_articles_eligible": len(eligible),
                    f"{digest_type}_digest_articles_selected": 0,
                    f"{digest_type}_digest_articles_sent": 0,
                    f"{digest_type}_digest_articles_included": 0,
                    "digest_articles_selected": 0,
                    "digest_articles_included": 0,
                    "digest_articles_excluded_by_reason": excluded_by_reason,
                },
            )
            raise

        selected_ids = {
            item.get("article_id")
            for item in digest_articles
            if item.get("article_id")
        }
        selected_urls = {
            normalize_url(str(item.get("original_url") or item.get("url") or ""))
            for item in digest_articles
        }
        for item in eligible:
            if item.get("article_id") in selected_ids:
                continue
            normalized_url = normalize_url(
                str(item.get("original_url") or item.get("url") or "")
            )
            reason = (
                "duplicate_source_url"
                if normalized_url in selected_urls
                else "not_selected_by_digest_formatter"
            )
            excluded_by_reason[reason] = excluded_by_reason.get(reason, 0) + 1

        prior_delivery_attempts = (
            int(prior_digest.get(
                f"{digest_type}_digest_delivery_attempted",
                0,
            ) or 0)
            if prior_digest
            else 0
        )
        attempt_recorder = getattr(db, "record_digest_delivery_attempt", None)
        if attempt_recorder is None:
            raise RuntimeError(
                "Digest repository does not support delivery attempt tracking"
            )
        attempt_recorder(digest_type, period_key)
        delivery_attempts = prior_delivery_attempts + 1

        try:
            telegram.send_html_messages(message_chunks)
        except Exception as exc:
            db.update_digest(
                digest_type,
                period_key,
                window_start,
                end,
                [],
                "failed",
                eligible_article_count=len(eligible),
                selected_article_count=len(digest_articles),
                included_article_count=0,
                digest_metrics={
                    "digest_articles_eligible": len(eligible),
                    f"{digest_type}_digest_articles_selected": len(
                        digest_articles
                    ),
                    f"{digest_type}_digest_articles_sent": 0,
                    f"{digest_type}_digest_articles_included": 0,
                    "digest_articles_selected": len(digest_articles),
                    "digest_articles_included": 0,
                    f"{digest_type}_digest_delivery_attempted": (
                        delivery_attempts
                    ),
                    f"{digest_type}_digest_delivery_succeeded": 0,
                    "digest_delivery_attempted": delivery_attempts,
                    "digest_delivery_succeeded": 0,
                    "digest_articles_excluded_by_reason": excluded_by_reason,
                },
            )
            _record_health(
                db,
                "telegram",
                "Telegram",
                False,
                error=type(exc).__name__,
            )
            raise

        article_ids = [item["article_id"] for item in digest_articles]
        digest_metrics = {
            "digest_articles_eligible": len(eligible),
            "digest_articles_selected": len(digest_articles),
            "digest_articles_included": 0,
            f"{digest_type}_digest_articles_selected": len(digest_articles),
            f"{digest_type}_digest_articles_sent": len(digest_articles),
            f"{digest_type}_digest_articles_included": 0,
            f"{digest_type}_digest_delivery_attempted": delivery_attempts,
            f"{digest_type}_digest_delivery_succeeded": 1,
            "digest_delivery_attempted": delivery_attempts,
            "digest_delivery_succeeded": 1,
            "digest_articles_excluded_by_reason": excluded_by_reason,
        }
        db.update_digest(
            digest_type,
            period_key,
            window_start,
            end,
            article_ids,
            "sent",
            text=text,
            messages=message_chunks,
            eligible_article_count=len(eligible),
            selected_article_count=len(digest_articles),
            included_article_count=0,
            digest_metrics=digest_metrics,
        )

        included_count = db.mark_digest_articles(
            article_ids,
            digest_type=digest_type,
        )
        if included_count != len(article_ids):
            raise RuntimeError(
                "Digest was delivered, but MongoDB acknowledged inclusion for "
                f"{included_count} of {len(article_ids)} articles"
            )

        digest_metrics[f"{digest_type}_digest_articles_included"] = (
            included_count
        )
        digest_metrics["digest_articles_included"] = included_count
        db.update_digest(
            digest_type,
            period_key,
            window_start,
            end,
            article_ids,
            "sent",
            text=text,
            messages=message_chunks,
            eligible_article_count=len(eligible),
            selected_article_count=len(digest_articles),
            included_article_count=included_count,
            digest_metrics=digest_metrics,
        )

        _record_health(
            db,
            "telegram",
            "Telegram",
            True,
            1,
            processed=True,
        )
        db.set_state("last_telegram_success", utc_now())

        LOG.info(
            "Sent %s digest eligible_articles=%d selected_articles=%d "
            "included_articles=%d",
            digest_type,
            len(eligible),
            len(digest_articles),
            included_count,
        )
        LOG.info(
            "Digest metrics: %s",
            json.dumps(
                {
                    "digest_articles_eligible": len(eligible),
                    "digest_articles_selected": len(digest_articles),
                    "digest_articles_included": included_count,
                    f"{digest_type}_digest_articles_selected": len(
                        digest_articles
                    ),
                    f"{digest_type}_digest_articles_sent": len(
                        digest_articles
                    ),
                    f"{digest_type}_digest_articles_included": included_count,
                    f"{digest_type}_digest_delivery_attempted": (
                        delivery_attempts
                    ),
                    f"{digest_type}_digest_delivery_succeeded": 1,
                    "digest_delivery_attempted": delivery_attempts,
                    "digest_delivery_succeeded": 1,
                    "digest_articles_excluded_by_reason": excluded_by_reason,
                },
                sort_keys=True,
            ),
        )
        return {
            "status": "succeeded" if digest_articles else "no_new_articles",
            "article_count": len(digest_articles),
            "eligible_article_count": len(eligible),
            "digest_articles_eligible": len(eligible),
            "selected_article_count": len(digest_articles),
            "sent_article_count": len(digest_articles),
            "included_article_count": included_count,
            f"{digest_type}_digest_articles_selected": len(digest_articles),
            f"{digest_type}_digest_articles_sent": len(digest_articles),
            f"{digest_type}_digest_articles_included": included_count,
            f"{digest_type}_digest_delivery_attempted": delivery_attempts,
            f"{digest_type}_digest_delivery_succeeded": 1,
            "digest_articles_selected": len(digest_articles),
            "digest_articles_included": included_count,
            "digest_delivery_attempted": delivery_attempts,
            "digest_delivery_succeeded": 1,
            "digest_articles_excluded_by_reason": excluded_by_reason,
            "gemini_metrics": gemini_metrics,
            "period_start": window_start.isoformat(),
            "period_end": end.isoformat(),
        }

    finally:

        db.close()


# --------------------------------------------------
# APPLICATION ENTRY POINT
# --------------------------------------------------

def run_database_reset(
    settings: Settings,
    *,
    execute: bool,
) -> dict:
    if not settings.database_reset_enabled:
        return {
            "status": "blocked",
            "reason": "DATABASE_RESET_ENABLED=false",
        }

    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    try:
        db.client.admin.command("ping")
        reset = DatabaseResetService(db, settings)
        dry_run_report = reset.dry_run()
        if dry_run_report["unknown_collections"]:
            return {
                "status": "blocked",
                "reason": "ambiguous_collections",
                "dry_run": dry_run_report,
            }
        if not execute:
            return {
                "status": "dry_run_success",
                "dry_run": dry_run_report,
                "execute_allowed": False,
            }

        confirmation = input(
            f"Type the exact database name '{settings.mongodb_database}' to continue: "
        ).strip()
        if not hmac.compare_digest(
            confirmation,
            settings.mongodb_database,
        ):
            return {
                "status": "blocked",
                "reason": "wrong_database_confirmation",
                "dry_run": dry_run_report,
            }

        token = input(
            f"Type 'RESET {settings.mongodb_database}' to confirm deletion: "
        ).strip()
        if not hmac.compare_digest(
            token,
            f"RESET {settings.mongodb_database}",
        ):
            return {
                "status": "blocked",
                "reason": "invalid_reset_confirmation_token",
                "dry_run": dry_run_report,
            }

        revalidated = reset.dry_run()
        if revalidated["unknown_collections"]:
            return {
                "status": "blocked",
                "reason": "protected_records_or_schema_changed",
                "dry_run": revalidated,
            }

        backup = reset.create_backup()
        verification = reset.execute()
        return {
            "status": "success" if verification["success"] else "failed",
            "dry_run": revalidated,
            "backup": backup,
            "verification": verification,
        }
    finally:
        db.close()


def run_cleanup(
    settings: Settings,
    *,
    dry_run: bool = False,
) -> dict:
    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    try:
        if not dry_run:
            db.initialize()
        return MongoDBCleanupService(db, settings).run(dry_run=dry_run)
    finally:
        db.close()


def run_queue_audit(settings: Settings) -> dict:
    """Return read-only queue counts; do not initialize indexes or mutate records."""
    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    try:
        return db.get_article_queue_audit(
            max_attempts=settings.news_queue_max_retries,
        )
    finally:
        db.close()


def run_security_audit(settings: Settings) -> list[dict]:
    """Return read-only audit of pending/retry/sending/failed security alerts."""
    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    try:
        return db.get_security_alerts_audit()
    finally:
        db.close()


def run_security_recover(settings: Settings, *, dry_run: bool = True) -> dict:
    """Safely recover validated FAILED security alerts with bounded retries."""
    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
        article_retention_days=settings.article_retention_days,
        dedup_retention_days=settings.dedup_retention_days,
    )
    try:
        return db.recover_recoverable_failed_security_alerts(dry_run=dry_run)
    finally:
        db.close()


def main() -> None:

    configure_logging()

    parser = argparse.ArgumentParser(
        description="Personal bilingual AI news assistant"
    )

    parser.add_argument(
        "task",
        choices=(
            "monitor",
            "daily",
            "weekly",
            "cleanup",
            "database-reset",
            "queue-audit",
            "security-audit",
            "security-recover",
        ),
        nargs="?",
        default="monitor",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report cleanup or recovery candidates without mutating data",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Perform a manually confirmed database reset",
    )

    args = parser.parse_args()

    settings = Settings.from_env(
        require_gemini=args.task == "monitor",
        require_telegram=args.task not in {
            "cleanup",
            "database-reset",
            "queue-audit",
            "security-audit",
            "security-recover",
        },
    )

    if args.task == "queue-audit":
        LOG.info(
            "Read-only article queue audit: %s",
            json.dumps(run_queue_audit(settings), sort_keys=True),
        )

    elif args.task == "security-audit":
        LOG.info(
            "Read-only security alert audit: %s",
            json.dumps(run_security_audit(settings), default=str, sort_keys=True),
        )

    elif args.task == "security-recover":
        LOG.info(
            "Security alert recovery report: %s",
            json.dumps(
                run_security_recover(settings, dry_run=args.dry_run),
                default=str,
                sort_keys=True,
            ),
        )

    elif args.task == "database-reset":
        if args.dry_run and args.execute:
            raise SystemExit("Use either --dry-run or --execute, not both")
        report = run_database_reset(
            settings,
            execute=args.execute,
        )
        LOG.info("Database reset report: %s", json.dumps(report, sort_keys=True))
        if report["status"] not in {"dry_run_success", "success"}:
            raise SystemExit(1)

    elif args.task == "cleanup":
        report = run_cleanup(settings, dry_run=args.dry_run)
        LOG.info(
            "MongoDB cleanup report: %s",
            json.dumps(report, sort_keys=True),
        )
        summary_path = os.getenv("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as summary:
                summary.write(
                    "# MongoDB retention cleanup\n\n"
                    f"- Status: {'success' if report['success'] else 'failed'}\n"
                    f"- Mode: {'dry run' if report.get('dry_run') else 'apply'}\n"
                    f"- Deleted documents: {report['deleted_documents']}\n"
                    f"- Expired articles found: {report['expired_articles']}\n"
                    f"- Execution time: {report['execution_seconds']:.2f}s\n"
                )
                if report.get("dry_run"):
                    summary.write(
                        f"- Documents that would be deleted: "
                        f"{report.get('would_delete_documents', 0)}\n"
                        f"- Digest records that would be deleted: "
                        f"{report.get('would_delete_digests', 0)}\n"
                    )
                else:
                    summary.write(
                        f"- Digest records deleted: "
                        f"{report.get('deleted_by_collection', {}).get('digests', 0)}\n"
                    )
                summary.write("\n")
                storage = report.get("storage_after", {})
                if storage.get("available"):
                    summary.write(
                        f"- Database logical data: "
                        f"{storage['data_bytes'] / 1_000_000:.1f} MB\n"
                        f"- Database allocated storage: "
                        f"{storage['allocated_bytes'] / 1_000_000:.1f} MB\n"
                        f"- Database documents: {storage['document_count']}\n"
                        f"- Collections: {storage['collection_count']}\n\n"
                        "## Largest collections\n\n"
                        "| Collection | Documents | Data MB | Allocated MB |\n"
                        "|---|---:|---:|---:|\n"
                    )
                    for collection in storage.get(
                        "largest_collections",
                        [],
                    ):
                        summary.write(
                            f"| {collection['name']} | "
                            f"{collection['document_count']} | "
                            f"{collection.get('data_bytes', 0) / 1_000_000:.2f} | "
                            f"{collection.get('allocated_bytes', 0) / 1_000_000:.2f} |\n"
                        )
                else:
                    summary.write(
                        "- Database storage statistics: unavailable "
                        f"({storage.get('error', 'not reported')})\n"
                    )
                summary.write("\n## Deleted by collection\n\n")
                for collection, count in report.get(
                    "deleted_by_collection",
                    {},
                ).items():
                    summary.write(f"- `{collection}`: {count}\n")
                for warning in report.get("storage_warnings", []):
                    summary.write(f"\n> Warning: {warning}\n")
                summary.write(
                    "\n- Note: deletion does not guarantee immediate release "
                    "of allocated MongoDB storage.\n"
                )
        if not report["success"]:
            raise SystemExit(1)

    elif args.task == "monitor":

        result = run_monitor(settings)
        if result is None:
            result = {"status": "skipped"}
        output_path = os.getenv("GITHUB_OUTPUT")
        if output_path and result:
            status = result.get("status", "failed")
            if status not in {
                "succeeded",
                "no_new_articles",
                "partial_failure",
                "skipped",
            }:
                status = "failed"
            with open(output_path, "a", encoding="utf-8") as output:
                output.write(f"status={status}\n")
        if result.get("status") in {"failed", "error"}:
            raise SystemExit(1)

    else:

        run_digest(
            settings,
            args.task,
        )


if __name__ == "__main__":
    main()