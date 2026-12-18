from __future__ import annotations

import argparse
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path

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
from services.deduplication_service import find_duplicate
from services.gemini_service import GeminiService
from services.importance_service import (
    score_importance,
    should_notify_immediately,
)
from services.mongodb_service import MongoDBService
from services.source_health_service import collect_all
from services.telegram_service import TelegramService
from services.verification_service import verification_status
from utils.date_utils import parse_date, utc_now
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


def load_source_config(path: Path = SOURCE_CONFIG) -> dict:

    with path.open(encoding="utf-8") as file:
        data = yaml.safe_load(file) or {}

    if not isinstance(data.get("sources", []), list):
        raise ValueError(
            "config/sources.yaml must contain a sources list"
        )

    data["sources"] = normalize_sources(data.get("sources", []))
    return data


def _candidate_priority(article: dict) -> tuple:

    published = article.get("published_at")

    timestamp = (
        published.timestamp()
        if isinstance(published, datetime)
        else 0
    )

    ranking = score_importance(article)

    return (
        int(article.get("source_tier", 4)),
        -ranking["importance_score"],
        -timestamp,
    )


def _select_diverse_candidates(
    articles: list[dict],
    limit: int,
) -> list[dict]:

    categories: dict[str, dict[str, list[dict]]] = {}

    for article in articles:

        category = article.get(
            "category",
            "Technology",
        )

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
            items.sort(key=_candidate_priority)

    selected = []

    category_names = list(categories)
    round_index = 0

    while len(selected) < limit:

        added = False

        for category in category_names:

            publishers = categories[category]

            candidates = [
                (items[0], publisher)
                for publisher, items in publishers.items()
                if items
            ]

            if not candidates:
                continue

            candidates.sort(
                key=lambda pair: _candidate_priority(pair[0])
            )

            article, publisher = candidates[
                round_index % len(candidates)
            ]

            selected.append(
                publishers[publisher].pop(0)
            )

            added = True

            if len(selected) >= limit:
                break

        if not added:
            break

        round_index += 1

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

        if _candidate_priority(article) < _candidate_priority(existing):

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

    return list(merged.values())


def freshness_status(
    article: dict,
    max_age_hours: int,
    now: datetime | None = None,
) -> str:

    published = article.get("published_at")

    if isinstance(published, str):
        published = parse_date(published)

    if not isinstance(published, datetime):
        return "undated"

    if published.tzinfo is None:
        published = published.replace(
            tzinfo=timezone.utc
        )

    age = (
        (now or utc_now())
        - published.astimezone(timezone.utc)
    ).total_seconds()

    if age < -6 * 3600:
        return "future_dated"

    return (
        "fresh"
        if age <= max_age_hours * 3600
        else "stale"
    )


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


def collect_news(
    config: dict,
    settings: Settings,
    db: MongoDBService,
) -> tuple[list[dict], list[dict]]:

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

    articles, health = collect_all(sources)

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

                    _record_health(
                        db,
                        source_id,
                        f"Google News: {category}",
                        True,
                        len(found),
                    )

                except Exception as exc:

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

            _record_health(
                db,
                "arxiv",
                "arXiv",
                True,
                len(found),
            )

        except Exception as exc:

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

    unique = {
        normalize_url(article["url"]): article
        for article in _merge_candidates(articles)
    }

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
    db.set_state("last_global_collection_completed", utc_now())
    db.set_state("last_global_collection_new_articles", len(unseen))
    db.set_state(
        "last_global_collection_duplicates_rejected",
        len(unique) - len(unseen),
    )

    return (
        _select_diverse_candidates(
            unseen,
            settings.max_articles_per_run,
        ),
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
) -> bool:

    article = _extract_if_needed(article)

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

        ranking = score_importance(article)

        article.update(ranking)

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

        article.pop("_extraction_attempted", None)

        db.save_article(article)

        LOG.info(
            "Saved article with insufficient content: %s",
            article.get("title", "untitled"),
        )

        return False

    similar = db.find_similar_articles(article)

    duplicate = find_duplicate(
        article,
        similar,
    )

    if duplicate:

        LOG.info(
            "Skipping duplicate story: %s",
            article.get("title", ""),
        )

        return False

    article["freshness_status"] = freshness_status(
        article,
        max_age_hours,
    )

    if article["freshness_status"] != "fresh":

        article.update(
            score_importance(article)
        )

        article["notification_status"] = (
            article["freshness_status"]
        )

        article.pop("_extraction_attempted", None)

        db.save_article(article)

        LOG.info(
            "Skipping Gemini and immediate delivery for %s article: %s",
            article["freshness_status"],
            article.get("title", "untitled"),
        )

        return False

    ranking = score_importance(article)

    status = verification_status(article)

    original_title = article.get("title", "")
    original_category = article.get("category", "")

    try:

        analysis_started = time.perf_counter()

        analysis = gemini.analyze(
            article,
            status,
            ranking["importance"],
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

    article.update(analysis)
    article.update(ranking)

    article["title"] = original_title
    article["category"] = original_category

    article["verification_status"] = status
    article["importance"] = ranking["importance"]

    article["content_status"] = article.get(
        "content_status",
        "metadata_only",
    )

    article["source_url"] = article.get("url")

    # Decide notification eligibility using the new policy.
    immediate = should_notify_immediately(article)

    article["notification_status"] = (
        "pending"
        if immediate
        else "digest_eligible"
    )

    article.pop("_extraction_attempted", None)

    _, inserted = db.save_article(article)

    if not inserted:

        LOG.info(
            "Article already exists in MongoDB: %s",
            article.get("title", "untitled"),
        )

        return False

    db.set_state(
        "last_gemini_success",
        utc_now(),
    )

    LOG.info(
        "[ARTICLE] %s | score=%s | priority=%s | notification=%s",
        article.get("title", "untitled")[:100],
        article.get("importance_score", 0),
        article.get("importance", "UNKNOWN"),
        "IMMEDIATE" if immediate else "DIGEST",
    )

    return True


# --------------------------------------------------
# TELEGRAM DELIVERY
# --------------------------------------------------

def deliver_pending_notifications(
    db: MongoDBService,
    telegram: TelegramService,
    limit: int = 40,
) -> int:

    delivered = 0
    failed = 0

    pending = db.get_pending_notifications(limit)

    LOG.info(
        "[TELEGRAM] Found %d pending immediate notifications",
        len(pending),
    )

    for article in pending:

        article_id_value = article["article_id"]

        if not db.reserve_notification(
            article_id_value,
            "immediate",
        ):

            LOG.info(
                "[TELEGRAM] Notification already reserved: %s",
                article.get("title", "untitled"),
            )

            continue

        try:

            message_ids = telegram.send_article(article)

            db.update_notification(
                article_id_value,
                "immediate",
                "sent",
                message_ids,
            )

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

            delivered += 1

            LOG.info(
                "[TELEGRAM] Successfully sent %s alert: %s",
                article.get("importance", "UNKNOWN"),
                article.get("title", "untitled")[:100],
            )

        except Exception as exc:

            failed += 1

            db.update_notification(
                article_id_value,
                "immediate",
                "failed",
            )

            _record_health(
                db,
                "telegram",
                "Telegram",
                False,
                error=type(exc).__name__,
            )

            LOG.error(
                "[TELEGRAM] Delivery failed for %s (%s)",
                article.get("title", "untitled"),
                type(exc).__name__,
            )

    LOG.info(
        "[TELEGRAM] Delivery summary: %d sent, %d failed",
        delivered,
        failed,
    )

    return delivered


# --------------------------------------------------
# MONITOR
# --------------------------------------------------

def run_monitor(settings: Settings) -> dict[str, str | int] | None:

    run_started = time.perf_counter()

    config = load_source_config()

    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
    )
    lock_token = None

    try:

        db.initialize()

        lock_token = db.acquire_execution_lock("monitor")

        if lock_token is None:
            LOG.info("Skipping monitor: another monitor run is active")
            return None

        _record_health(
            db,
            "mongodb",
            "MongoDB",
            True,
            processed=True,
        )

        gemini = GeminiService(
            settings.gemini_api_key,
            settings.gemini_model,
            settings.gemini_max_attempts,
            settings.gemini_retry_base_delay_seconds,
            settings.gemini_retry_max_delay_seconds,
        )

        db.set_state(
            "last_execution_started",
            utc_now(),
        )

        telegram = TelegramService(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
        )

        stage_started = time.perf_counter()

        collected, health = collect_news(
            config,
            settings,
            db,
        )

        LOG.info(
            "[TIMING] Source collection and candidate selection: %.2fs",
            time.perf_counter() - stage_started,
        )

        LOG.info(
            "Collected %d candidate articles (per-run limit: %d)",
            len(collected),
            settings.max_articles_per_run,
        )

        LOG.info(
            "Source health: %d healthy, %d failed",
            sum(1 for item in health if item["ok"]),
            sum(1 for item in health if not item["ok"]),
        )

        stage_started = time.perf_counter()

        with ThreadPoolExecutor(
            max_workers=min(8, max(1, len(collected)))
        ) as executor:

            futures = [
                executor.submit(
                    _extract_if_needed,
                    article,
                )
                for article in collected
            ]

            collected = _merge_candidates([
                future.result()
                for future in as_completed(futures)
            ])

        LOG.info(
            "[TIMING] Article extraction: %.2fs",
            time.perf_counter() - stage_started,
        )

        extraction_failures = sum(
            bool(article.get("_extraction_error"))
            for article in collected
        )

        _record_health(
            db,
            "article_extraction",
            "Article extraction",
            extraction_failures == 0,
            len(collected) - extraction_failures,
            error=(
                "one or more extraction requests failed"
                if extraction_failures
                else None
            ),
            processed=True,
        )

        for item in collected:
            item.pop("_extraction_error", None)

        successful = 0

        stage_started = time.perf_counter()

        for article in collected:

            try:

                successful += int(
                    process_article(
                        article,
                        db,
                        gemini,
                        settings.max_article_age_hours,
                    )
                )

            except Exception as exc:

                LOG.error(
                    "Failed to process article %s (%s)",
                    article.get("title", "untitled"),
                    type(exc).__name__,
                )

        LOG.info(
            "[TIMING] Gemini analysis and database saves: %.2fs",
            time.perf_counter() - stage_started,
        )

        stage_started = time.perf_counter()

        delivered = deliver_pending_notifications(
            db,
            telegram,
            settings.max_articles_per_run,
        )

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
            len(collected),
        )

        db.set_state(
            "last_execution_processed_count",
            successful,
        )

        db.set_state(
            "last_execution_alert_count",
            delivered,
        )

        LOG.info(
            "Processed %d of %d candidate articles "
            "and delivered %d immediate alerts in %.2fs",
            successful,
            len(collected),
            delivered,
            duration,
        )

        return {
            "status": "no_new_articles" if not collected else "succeeded",
            "candidate_count": len(collected),
            "processed_count": successful,
            "alert_count": delivered,
        }

    finally:

        try:
            if lock_token is not None:
                db.release_execution_lock("monitor", lock_token)
        finally:
            db.close()


# --------------------------------------------------
# DAILY / WEEKLY DIGEST
# --------------------------------------------------

def run_digest(
    settings: Settings,
    digest_type: str,
) -> dict[str, str | int]:

    db = MongoDBService(
        settings.mongodb_uri,
        settings.mongodb_database,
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
            }

        articles = db.get_articles_for_period(
            window_start,
            window_end,
            limit=100,
        )

        eligible = [
            item
            for item in articles
            if item.get("english_summary")
            and item.get("sinhala_summary")
            and item.get("content_status") != "insufficient_content"
            and item.get("importance") in {"MEDIUM", "LOW"}
            and item.get("notification_status") == "digest_eligible"
            and is_usable_source_url(
                item.get("original_url") or item.get("url")
            )
        ]

        if digest_type == "daily":
            daily_digest = format_daily_digest(
                eligible,
                window_start,
                window_end,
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
            )
            text = weekly_digest.text
            digest_articles = weekly_digest.articles
            end = window_end
            message_chunks = weekly_digest.messages

        try:

            telegram.send_html_messages(message_chunks)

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

            db.update_digest(
                digest_type,
                period_key,
                window_start,
                end,
                [item["article_id"] for item in digest_articles],
                "sent",
                text=text,
                messages=message_chunks,
            )

            db.mark_digest_articles([
                item["article_id"]
                for item in digest_articles
            ])

        except Exception:

            _record_health(
                db,
                "telegram",
                "Telegram",
                False,
                error="delivery failed",
            )

            db.update_digest(
                digest_type,
                period_key,
                window_start,
                now,
                [],
                "failed",
            )

            raise

        LOG.info(
            "Sent %s digest with %d articles",
            digest_type,
            len(digest_articles),
        )

        return {
            "status": "succeeded" if digest_articles else "no_new_articles",
            "article_count": len(digest_articles),
            "period_start": window_start.isoformat(),
            "period_end": end.isoformat(),
        }

    finally:

        db.close()


# --------------------------------------------------
# APPLICATION ENTRY POINT
# --------------------------------------------------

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
        ),
        nargs="?",
        default="monitor",
    )

    args = parser.parse_args()

    settings = Settings.from_env(
        require_gemini=args.task == "monitor"
    )

    if args.task == "monitor":

        result = run_monitor(settings)
        output_path = os.getenv("GITHUB_OUTPUT")
        if output_path and result:
            status = result.get("status", "failed")
            if status not in {"succeeded", "no_new_articles"}:
                status = "failed"
            with open(output_path, "a", encoding="utf-8") as output:
                output.write(f"status={status}\n")

    else:

        run_digest(
            settings,
            args.task,
        )


if __name__ == "__main__":
    main()