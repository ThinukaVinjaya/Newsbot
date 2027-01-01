from __future__ import annotations

import logging
import os
import random
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError

from services.category_service import (
    CANONICAL_GENERAL_CATEGORIES,
    category_aliases,
    normalize_category,
)
from services.deduplication_service import content_hash, url_fingerprint
from services.general_news_classifier import normalize_general_decision
from utils.date_utils import (
    evaluate_freshness,
    freshness_reference,
    normalize_datetime,
    parse_date,
    utc_now,
)
from utils.url_utils import article_id, normalize_url

LOG = logging.getLogger(__name__)
# The GitHub Actions monitor timeout is 12 minutes; retain an 8-minute crash margin.
EXECUTION_LOCK_LEASE_SECONDS = 20 * 60
QUEUE_CATEGORY_ORDER = (
    *CANONICAL_GENERAL_CATEGORIES,
)
QUEUE_AGING_PROTECTION_HOURS = 12


def _category_for_notification(category: object) -> str:
    return normalize_category(category) or str(category or "unknown")


def _category_aliases(category: object) -> list[str]:
    return category_aliases(category)


class MongoDBService:

    def __init__(
        self,
        uri: str,
        database: str,
        client=None,
        article_retention_days: int = 14,
        dedup_retention_days: int = 90,
    ):
        if not uri and client is None:
            raise ValueError("MongoDB URI is required")
        if article_retention_days < 1 or dedup_retention_days < 1:
            raise ValueError("MongoDB retention periods must be positive")

        self.client = client or MongoClient(
            uri,
            serverSelectionTimeoutMS=8000,
            connectTimeoutMS=8000,
            socketTimeoutMS=15000,
            waitQueueTimeoutMS=8000,
            tz_aware=True,
        )

        self.db = self.client[database]

        self.articles = self.db["articles"]
        self.article_queue = self.db["article_queue"]
        self.notifications = self.db["notifications"]
        self.security_alerts = self.db["security_alerts"]
        self.digests = self.db["digests"]
        self.sources = self.db["sources"]
        self.bot_state = self.db["bot_state"]
        self.telegram_updates = self.db["telegram_webhook_updates"]
        self.dedup_fingerprints = self.db["dedup_fingerprints"]
        self.article_retention_days = article_retention_days
        self.dedup_retention_days = dedup_retention_days

    def _ensure_ttl_index(
        self,
        collection,
        collection_name: str,
        keys: list[tuple[str, int]],
        expire_after_seconds: int,
        name: str,
    ) -> None:
        index_information = getattr(collection, "index_information", None)
        indexes = index_information() if index_information else {}
        existing = indexes.get(name)
        if existing is None:
            existing = next(
                (
                    details
                    for details in indexes.values()
                    if details.get("key") == keys
                ),
                None,
            )
        if existing is None:
            collection.create_index(
                keys,
                expireAfterSeconds=expire_after_seconds,
                name=name,
            )
        elif existing.get("expireAfterSeconds") != expire_after_seconds:
            existing_name = next(
                (
                    index_name
                    for index_name, details in indexes.items()
                    if details is existing
                ),
                name,
            )
            self.db.command(
                "collMod",
                collection_name,
                index={
                    "name": existing_name,
                    "expireAfterSeconds": expire_after_seconds,
                },
            )

    def _backfill_article_fingerprints(self) -> None:
        index_information = getattr(
            self.articles,
            "index_information",
            None,
        )
        indexes = index_information() if index_information else {}
        target_seconds = self.article_retention_days * 86400
        article_ttl = next(
            (
                details
                for details in indexes.values()
                if details.get("key") == [("created_at", ASCENDING)]
            ),
            None,
        )
        if (
            article_ttl
            and article_ttl.get("expireAfterSeconds") == target_seconds
        ):
            return

        cutoff = utc_now() - timedelta(days=self.dedup_retention_days)
        articles = self.articles.find(
            {"created_at": {"$type": "date", "$gte": cutoff}},
            {
                "article_id": 1,
                "url": 1,
                "original_url": 1,
                "normalized_url": 1,
                "discovery_url": 1,
                "content_hash": 1,
                "title": 1,
                "category": 1,
                "created_at": 1,
            },
        )
        batch_size = getattr(articles, "batch_size", None)
        if batch_size:
            articles = batch_size(200)
        for article in articles:
            self.record_article_fingerprint(
                article,
                retained_from=article.get("created_at"),
            )

    def _backfill_queue_fingerprints(self) -> None:
        queued_articles = self.article_queue.find(
            {"queued_at": {"$type": "date"}},
            {
                "article_id": 1,
                "url": 1,
                "original_url": 1,
                "normalized_url": 1,
                "discovery_url": 1,
                "content_hash": 1,
                "title": 1,
                "category": 1,
                "queued_at": 1,
            },
        )
        batch_size = getattr(queued_articles, "batch_size", None)
        if batch_size:
            queued_articles = batch_size(200)
        for article in queued_articles:
            self.record_article_fingerprint(
                article,
                retained_from=article.get("queued_at"),
                refresh_expiry=False,
            )

    def _remove_notification_ttl_index(self) -> bool:
        index_information = getattr(
            self.notifications,
            "index_information",
            None,
        )
        indexes = index_information() if index_information else {}
        removed_ttl = False
        for name, details in list(indexes.items()):
            if (
                details.get("key") == [("created_at", ASCENDING)]
                and details.get("expireAfterSeconds") is not None
            ):
                self.notifications.drop_index(name)
                removed_ttl = True
                LOG.warning(
                    "Removed unconditional notification TTL index name=%s; "
                    "the cleanup service now preserves pending and retryable deliveries",
                    name,
                )
        return removed_ttl

    def _remove_digest_ttl_indexes(self) -> bool:
        index_information = getattr(self.digests, "index_information", None)
        indexes = index_information() if index_information else {}
        removed_ttl = False
        for name, details in list(indexes.items()):
            partial_filter = details.get("partialFilterExpression") or {}
            if (
                details.get("expireAfterSeconds") is not None
                and details.get("key") == [("created_at", ASCENDING)]
                and partial_filter.get("digest_type") in {"daily", "weekly"}
            ):
                self.digests.drop_index(name)
                removed_ttl = True
                LOG.warning(
                    "Removed digest TTL index name=%s; user-visible digest "
                    "history is retained by default",
                    name,
                )
        return removed_ttl

    def _remove_queue_age_ttl_index(self) -> bool:
        index_information = getattr(
            self.article_queue,
            "index_information",
            None,
        )
        indexes = index_information() if index_information else {}
        removed_ttl = False

        for name, details in list(indexes.items()):
            if (
                details.get("key") == [("queued_at", ASCENDING)]
                and details.get("expireAfterSeconds") is not None
            ):
                self.article_queue.drop_index(name)
                removed_ttl = True
                LOG.warning(
                    "Removed unsafe article queue TTL index name=%s; "
                    "unfinished queue records are no longer expired by age",
                    name,
                )

        remaining_indexes = (
            index_information() if index_information else indexes
        )
        if not any(
            details.get("key") == [("queued_at", ASCENDING)]
            for details in remaining_indexes.values()
        ):
            self.article_queue.create_index(
                [("queued_at", ASCENDING)],
                name="queued_at_1",
            )
        return removed_ttl

    def _ensure_partial_ttl_index(
        self,
        collection,
        collection_name: str,
        keys: list[tuple[str, int]],
        expire_after_seconds: int,
        partial_filter: dict,
        name: str,
    ) -> None:
        index_information = getattr(collection, "index_information", None)
        indexes = index_information() if index_information else {}
        existing_name = name if name in indexes else None
        if existing_name is None:
            existing_name = next(
                (
                    index_name
                    for index_name, details in indexes.items()
                    if details.get("key") == keys
                    and details.get("partialFilterExpression")
                    == partial_filter
                ),
                None,
            )

        if existing_name is None:
            collection.create_index(
                keys,
                expireAfterSeconds=expire_after_seconds,
                partialFilterExpression=partial_filter,
                name=name,
            )
            return

        existing = indexes[existing_name]
        if (
            existing.get("key") != keys
            or existing.get("partialFilterExpression") != partial_filter
        ):
            collection.drop_index(existing_name)
            collection.create_index(
                keys,
                expireAfterSeconds=expire_after_seconds,
                partialFilterExpression=partial_filter,
                name=name,
            )
        elif existing.get("expireAfterSeconds") != expire_after_seconds:
            self.db.command(
                "collMod",
                collection_name,
                index={
                    "name": existing_name,
                    "expireAfterSeconds": expire_after_seconds,
                },
            )

    def initialize(self) -> None:
        # Remove the legacy age-based TTL before any other initialization work
        # can leave the TTL monitor time to delete unfinished queue records.
        queue_ttl_removed = self._remove_queue_age_ttl_index()
        if queue_ttl_removed:
            self._backfill_queue_fingerprints()
        self._remove_notification_ttl_index()
        self._remove_digest_ttl_indexes()

        index_information = getattr(
            self.articles,
            "index_information",
            None,
        )

        if index_information:
            for name, details in list(index_information().items()):
                keys = details.get("key", [])

                if (
                    details.get("unique")
                    and keys == [("content_hash", ASCENDING)]
                ):
                    self.articles.drop_index(name)

        self.articles.create_index(
            [("normalized_url", ASCENDING)],
            unique=True,
        )

        self.articles.create_index(
            [("discovery_url", ASCENDING)],
            unique=True,
            sparse=True,
        )

        self.articles.create_index(
            [("content_hash", ASCENDING)]
        )

        self._backfill_article_fingerprints()
        self._ensure_ttl_index(
            self.articles,
            "articles",
            [("created_at", ASCENDING)],
            self.article_retention_days * 86400,
            "created_at_1",
        )

        self.articles.create_index(
            [("published_at", DESCENDING)]
        )

        self.article_queue.create_index(
            [("normalized_url", ASCENDING)],
            unique=True,
        )
        self.article_queue.create_index(
            [
                ("processing_status", ASCENDING),
                ("next_retry_at", ASCENDING),
                ("freshness_timestamp", ASCENDING),
            ]
        )
        self.article_queue.create_index(
            [("processing_lease_until", ASCENDING)]
        )
        queue_retention_seconds = self.article_retention_days * 86400
        self._ensure_partial_ttl_index(
            self.article_queue,
            "article_queue",
            [("processed_at", ASCENDING)],
            queue_retention_seconds,
            {"processing_status": "PROCESSED"},
            "processed_queue_ttl",
        )
        self._ensure_partial_ttl_index(
            self.article_queue,
            "article_queue",
            [("failed_at", ASCENDING)],
            queue_retention_seconds,
            {"processing_status": "FAILED"},
            "failed_queue_ttl",
        )

        self.notifications.create_index(
            [
                ("article_id", ASCENDING),
                ("notification_type", ASCENDING),
            ],
            unique=True,
        )

        self.notifications.create_index([("created_at", ASCENDING)])

        self.security_alerts.create_index(
            [("alert_id", ASCENDING)],
            unique=True,
        )
        self.security_alerts.create_index(
            [
                ("delivery_status", ASCENDING),
                ("next_retry_at", ASCENDING),
                ("created_at", ASCENDING),
            ]
        )
        security_indexes = getattr(
            self.security_alerts,
            "index_information",
            None,
        )
        if security_indexes:
            existing_security_indexes = security_indexes()
            for name in (
                "sent_security_alert_ttl",
                "failed_security_alert_ttl",
            ):
                if name in existing_security_indexes:
                    self.security_alerts.drop_index(name)
        self.security_alerts.create_index([("resolved_at", ASCENDING)])
        self.security_alerts.create_index([("created_at", ASCENDING)])

        self.digests.create_index(
            [
                ("digest_type", ASCENDING),
                ("period_key", ASCENDING),
            ],
            unique=True,
        )

        self.digests.create_index([("created_at", ASCENDING)])

        self.sources.create_index(
            [("source_id", ASCENDING)],
            unique=True,
        )
        self.sources.create_index(
            [("verification_status", ASCENDING), ("enabled", ASCENDING)]
        )
        self.sources.create_index(
            [("record_kind", ASCENDING), ("source_name", ASCENDING)]
        )
        self.sources.create_index(
            [("record_kind", ASCENDING), ("updated_at", ASCENDING)]
        )
        self.sources.create_index([("supported_categories", ASCENDING)])
        self.sources.create_index([("country", ASCENDING), ("region", ASCENDING)])
        self.sources.create_index([("language", ASCENDING)])

        self.telegram_updates.create_index(
            [("created_at", ASCENDING)],
            expireAfterSeconds=7 * 86400,
        )
        self._ensure_ttl_index(
            self.dedup_fingerprints,
            "dedup_fingerprints",
            [("expires_at", ASCENDING)],
            0,
            "expires_at_1",
        )
        self.dedup_fingerprints.create_index(
            [("url_hash", ASCENDING), ("expires_at", ASCENDING)]
        )
        self.dedup_fingerprints.create_index(
            [("category", ASCENDING), ("expires_at", ASCENDING)]
        )

    def record_article_fingerprint(
        self,
        article: dict,
        *,
        retained_from: datetime | None = None,
        refresh_expiry: bool = False,
    ) -> None:
        url = (
            article.get("normalized_url")
            or article.get("original_url")
            or article.get("url")
        )
        normalized = normalize_url(str(url or ""))
        discovery_url = article.get("discovery_url")
        try:
            discovery_hash = (
                url_fingerprint(str(discovery_url))
                if discovery_url
                else None
            )
        except ValueError:
            discovery_hash = None
        reference_time = retained_from or article.get("queued_at") or article.get(
            "created_at"
        )
        if not isinstance(reference_time, datetime):
            reference_time = utc_now()
        if reference_time.tzinfo is None:
            reference_time = reference_time.replace(tzinfo=utc_now().tzinfo)
        reference_time = reference_time.astimezone(utc_now().tzinfo)
        expires_at = reference_time + timedelta(
            days=self.dedup_retention_days
        )
        title = " ".join(str(article.get("title") or "").split())[:512]
        published_at = article.get("published_at")
        if isinstance(published_at, str):
            published_at = parse_date(published_at)
        if isinstance(published_at, datetime) and published_at.tzinfo is None:
            published_at = published_at.replace(tzinfo=timezone.utc)
        fields = {
            "url_hash": url_fingerprint(normalized),
            "discovery_url_hash": discovery_hash,
            "content_hash": article.get("content_hash") or content_hash(article),
            "title": title,
            "category": article.get("category"),
            "published_at": published_at,
        }
        fields = {
            key: value
            for key, value in fields.items()
            if value is not None
        }
        update = {
            "$set": fields,
            "$setOnInsert": {
                "created_at": reference_time,
            },
        }
        if refresh_expiry:
            update["$max"] = {"expires_at": utc_now() + timedelta(
                days=self.dedup_retention_days
            )}
        else:
            update["$setOnInsert"]["expires_at"] = expires_at
        self.dedup_fingerprints.update_one(
            {"_id": article_id(normalized)},
            update,
            upsert=True,
        )

    # --------------------------------------------------
    # ARTICLE STORAGE
    # --------------------------------------------------

    def save_article(self, article: dict) -> tuple[dict, bool]:

        normalized = normalize_url(article["url"])
        article_id_value = article_id(normalized)
        immediate_decision = (
            normalize_general_decision(article.get("notification_decision")) == "SEND_NOW"
        )

        document = {
            **article,
            "article_id": article_id_value,
            "normalized_url": normalized,
            "discovery_url": normalize_url(
                article.get("discovery_url", article["url"])
            ),
            "original_url": article["url"],
            "content_hash": content_hash(article),
            "discovered_at": article.get(
                "discovered_at",
                utc_now(),
            ),
            "created_at": utc_now(),
        }

        document.setdefault(
            "notification_status",
            (
                "pending"
                if immediate_decision
                else "digest_eligible"
            ),
        )
        document.setdefault(
            "analysis_status",
            "analyzed" if article.get("english_summary") else "pending",
        )
        document.setdefault(
            "immediate_notification_status",
            (
                "pending"
                if immediate_decision
                else "skipped"
            ),
        )
        digest_eligibility = (
            "eligible"
            if str(document.get("notification_decision") or "").upper()
            == "DIGEST"
            else "excluded"
        )
        document.setdefault("daily_digest_status", digest_eligibility)
        document.setdefault("weekly_digest_status", digest_eligibility)
        if str(document.get("notification_decision") or "").upper() == "DIGEST":
            document["digest_eligible_at"] = (
                normalize_datetime(document.get("digest_eligible_at"))
                or utc_now()
            )
        else:
            document.setdefault("digest_eligible_at", None)

        try:
            insert_result = self.articles.insert_one(document)
            if not getattr(insert_result, "acknowledged", True):
                raise RuntimeError("MongoDB did not acknowledge article persistence")
            self.record_article_fingerprint(
                document,
                refresh_expiry=False,
            )
            return document, True

        except DuplicateKeyError:

            existing = self.articles.find_one(
                {
                    "$or": [
                        {"normalized_url": normalized},
                        {
                            "discovery_url":
                                document["discovery_url"]
                        },
                    ]
                }
            )
            self.record_article_fingerprint(
                existing or document,
                refresh_expiry=False,
            )

            return existing or document, False

    def get_recent_articles(
        self,
        limit: int = 10,
        since: datetime | None = None,
    ) -> list[dict]:

        query = (
            {"created_at": {"$gte": since}}
            if since
            else {}
        )

        return list(
            self.articles.find(query)
            .sort("created_at", DESCENDING)
            .limit(limit)
        )

    def enqueue_articles(
        self,
        articles: list[dict],
        *,
        queue_max_size: int | None = None,
        max_article_age_hours: int | None = None,
    ) -> dict[str, object]:
        enqueued = existing = updated = duplicates = rejected = 0
        by_category: dict[str, dict[str, int]] = {}

        def record(category: str, field: str) -> None:
            category_metrics = by_category.setdefault(
                category,
                {
                    "enqueued": 0,
                    "updated": 0,
                    "existing": 0,
                    "duplicates": 0,
                    "rejected": 0,
                },
            )
            category_metrics[field] += 1

        now = utc_now()
        if queue_max_size is None:
            queue_max_size = int(os.getenv("NEWS_QUEUE_MAX_SIZE", "200"))
        if max_article_age_hours is None:
            max_article_age_hours = int(os.getenv("MAX_ARTICLE_AGE_HOURS", "48"))
        active_statuses = ["PENDING", "PROCESSING", "RETRY", "RETRY_PENDING"]
        count_documents = getattr(self.article_queue, "count_documents", None)
        active_queue_count = (
            count_documents({"processing_status": {"$in": active_statuses}})
            if count_documents
            else 0
        )
        find_existing = getattr(self.article_queue, "find_one", None)
        for article in articles:
            category = normalize_category(article.get("category")) or "Uncategorized"
            url = article.get("original_url") or article.get("url")
            try:
                normalized = normalize_url(str(url or ""))
            except ValueError:
                rejected += 1
                record(category, "rejected")
                continue
            status, freshness_timestamp, freshness_reference_type = evaluate_freshness(
                article,
                max_age_hours=max_article_age_hours,
                now=now,
            )
            if status != "fresh" or freshness_timestamp is None:
                rejected += 1
                record(category, "rejected")
                continue
            published_at = normalize_datetime(article.get("published_at"))
            updated_at = normalize_datetime(
                article.get("updated_at")
                or article.get("source_updated_at")
            )
            collected_at = normalize_datetime(article.get("collected_at")) or now
            first_seen_at = (
                normalize_datetime(article.get("first_seen_at"))
                or normalize_datetime(article.get("discovered_at"))
                or collected_at
            )
            document = {
                **article,
                "category": category,
                "published_at": published_at,
                "updated_at": updated_at,
                "source_updated_at": normalize_datetime(
                    article.get("source_updated_at")
                ),
                "collected_at": collected_at,
                "first_seen_at": first_seen_at,
                "freshness_timestamp": freshness_timestamp,
                "freshness_reference_at": freshness_timestamp,
                "freshness_reference_type": freshness_reference_type,
                "article_id": article_id(normalized),
                "normalized_url": normalized,
                "original_url": str(url),
                "url": str(url),
                "content_hash": content_hash(article),
                "queued_at": now,
                "processing_status": "PENDING",
                "processing_attempts": 0,
                "next_retry_at": now,
            }
            document.pop("_id", None)
            existing_document = (
                find_existing({"normalized_url": normalized})
                if find_existing
                else None
            )
            if existing_document:
                previous_status = str(
                    existing_document.get("processing_status") or ""
                ).upper()
                old_timestamp, _ = freshness_reference(existing_document)
                old_title = " ".join(
                    str(existing_document.get("title") or "").split()
                )
                new_title = " ".join(str(article.get("title") or "").split())
                old_hash = existing_document.get("content_hash")
                new_hash = document["content_hash"]
                version_changed = (
                    bool(new_hash and old_hash and new_hash != old_hash)
                    or bool(old_title and new_title and old_title != new_title)
                )
                newer_source_version = (
                    old_timestamp is None
                    or freshness_timestamp > old_timestamp
                )
                may_refresh = (
                    previous_status in {"PROCESSED", "FAILED", "STALE"}
                    and version_changed
                    and newer_source_version
                )
                sent_notification = self.notifications.find_one(
                    {
                        "article_id": document["article_id"],
                        "delivery_status": {"$in": ["SENT", "sent"]},
                    }
                )
                if may_refresh and sent_notification is None:
                    old_version = {
                        "title": existing_document.get("title"),
                        "content_hash": existing_document.get("content_hash"),
                        "published_at": existing_document.get("published_at"),
                        "source_updated_at": existing_document.get(
                            "source_updated_at"
                        ),
                        "recorded_at": now,
                    }
                    document["first_seen_at"] = (
                        existing_document.get("first_seen_at")
                        or existing_document.get("queued_at")
                        or first_seen_at
                    )
                    document["version"] = int(
                        existing_document.get("version", 1)
                    ) + 1
                    result = self.article_queue.update_one(
                        {
                            "normalized_url": normalized,
                            "content_hash": old_hash,
                            "processing_status": existing_document.get(
                                "processing_status"
                            ),
                        },
                        {
                            "$set": document,
                            "$push": {
                                "version_history": {
                                    "$each": [old_version],
                                    "$slice": -10,
                                }
                            },
                            "$unset": {
                                "processed_at": "",
                                "failed_at": "",
                                "processing_lease_until": "",
                                "last_error": "",
                                "next_retry_at": "",
                                "gemini_analysis_cache": "",
                                "gemini_analysis_content_hash": "",
                            },
                        },
                    )
                    if getattr(result, "matched_count", 0):
                        updated += 1
                        record(category, "updated")
                        self.record_article_fingerprint(
                            document,
                            refresh_expiry=False,
                        )
                        continue
                existing += 1
                duplicates += 1
                record(category, "existing")
                record(category, "duplicates")
                self.record_article_fingerprint(
                    existing_document,
                    refresh_expiry=False,
                )
                continue
            if active_queue_count >= queue_max_size:
                rejected += 1
                record(category, "rejected")
                continue
            try:
                result = self.article_queue.update_one(
                    {"normalized_url": normalized},
                    {"$setOnInsert": document},
                    upsert=True,
                )
            except DuplicateKeyError:
                duplicates += 1
                record(category, "existing")
                record(category, "duplicates")
                self.record_article_fingerprint(
                    document,
                    refresh_expiry=False,
                )
                continue
            except Exception as exc:
                rejected += 1
                record(category, "rejected")
                LOG.error(
                    "[QUEUE] Persistence failed article_id=%s normalized_url=%s error=%s",
                    document["article_id"],
                    normalized,
                    type(exc).__name__,
                )
                continue
            acknowledged = getattr(result, "acknowledged", True)
            if not acknowledged:
                rejected += 1
                record(category, "rejected")
                LOG.error(
                    "[QUEUE] Unacknowledged persistence result article_id=%s",
                    document["article_id"],
                )
                continue
            self.record_article_fingerprint(
                document,
                refresh_expiry=False,
            )
            if result.upserted_id is not None:
                enqueued += 1
                record(category, "enqueued")
                active_queue_count += 1
            else:
                existing += 1
                duplicates += 1
                record(category, "existing")
                record(category, "duplicates")
        return {
            "enqueued": enqueued,
            "inserted": enqueued,
            "existing": existing,
            "updated": updated,
            "duplicates": duplicates,
            "rejected": rejected,
            "by_category": by_category,
        }

    def claim_queued_articles(
        self,
        limit: int,
        *,
        now: datetime | None = None,
        lease_seconds: int = 900,
        max_attempts: int = 5,
        category_start: int = 0,
        max_article_age_hours: int = 48,
        fallback_max_age_hours: int = 168,
    ) -> list[dict]:
        if limit < 1:
            return []
        if lease_seconds < 1 or max_attempts < 1 or max_article_age_hours < 1:
            raise ValueError("Queue lease and retry limit must be positive")
        now = now or utc_now()
        stale_cutoff = now - timedelta(hours=max_article_age_hours)
        fallback_cutoff = now - timedelta(hours=max(max_article_age_hours, fallback_max_age_hours))
        future_cutoff = now + timedelta(hours=6)
        trusted_freshness = self._trusted_queue_freshness_query(
            stale_cutoff,
            future_cutoff,
        )
        fallback_freshness = {
            "$and": [
                {"news_type": "RECENT_IMPORTANT_FALLBACK"},
                self._trusted_queue_freshness_query(
                    fallback_cutoff,
                    future_cutoff,
                ),
            ]
        }
        effective_freshness = {"$or": [trusted_freshness, fallback_freshness]}
        pending_retry_states = ["PENDING", "RETRY", "RETRY_PENDING"]
        self.article_queue.update_many(
            {
                "$and": [
                    {
                        "processing_status": {
                            "$in": pending_retry_states
                        }
                    },
                    {"$nor": [effective_freshness]},
                ]
            },
            {
                "$set": {
                    "processing_status": "STALE",
                    "stale_at": now,
                    "processing_result": "stale_or_undated",
                },
                "$unset": {"processing_lease_until": "", "next_retry_at": ""},
            },
        )
        expired_or_missing_lease = {
            "$or": [
                {"processing_lease_until": {"$type": "date", "$lte": now}},
                {"processing_lease_until": {"$exists": False}},
                {"processing_lease_until": None},
                {"processing_lease_until": {"$not": {"$type": "date"}}},
            ]
        }
        self.article_queue.update_many(
            {
                "processing_status": "PROCESSING",
                **expired_or_missing_lease,
                "processing_attempts": {"$gte": max_attempts},
            },
            {
                "$set": {
                    "processing_status": "FAILED",
                    "last_error": "processing lease expired after retry limit",
                    "failed_at": now,
                },
                "$unset": {"processing_lease_until": ""},
            },
        )
        self.article_queue.update_many(
            {
                "$and": [
                    {"processing_status": "PROCESSING"},
                    expired_or_missing_lease,
                    {
                        "$or": [
                            {"processing_attempts": {"$exists": False}},
                            {"processing_attempts": {"$lt": max_attempts}},
                        ]
                    },
                    {"$nor": [trusted_freshness]},
                ]
            },
            {
                "$set": {
                    "processing_status": "STALE",
                    "stale_at": now,
                    "processing_result": "stale_or_undated",
                },
                "$unset": {"processing_lease_until": "", "next_retry_at": ""},
            },
        )

        claimed = []
        eligible = {
            "$and": [
                effective_freshness,
                {
                    "$or": [
                        {
                            "$and": [
                                {
                                    "processing_status": {
                                        "$in": pending_retry_states
                                    }
                                },
                                {
                                    "$or": [
                                        {"next_retry_at": {"$lte": now}},
                                        {"next_retry_at": {"$exists": False}},
                                        {"next_retry_at": None},
                                    ]
                                },
                                {
                                    "$or": [
                                        {"processing_attempts": {"$lt": max_attempts}},
                                        {"processing_attempts": {"$exists": False}},
                                    ]
                                },
                            ]
                        },
                        {
                            "$and": [
                                {"processing_status": "PROCESSING"},
                                expired_or_missing_lease,
                                {
                                    "$or": [
                                        {"processing_attempts": {"$exists": False}},
                                        {"processing_attempts": {"$lt": max_attempts}},
                                    ]
                                },
                            ]
                        },
                    ]
                },
            ]
        }
        category_start %= len(QUEUE_CATEGORY_ORDER)
        category_order = (
            QUEUE_CATEGORY_ORDER[category_start:]
            + QUEUE_CATEGORY_ORDER[:category_start]
        )
        claim_update = {
            "$set": {
                "processing_status": "PROCESSING",
                "processing_lease_until": now
                + timedelta(seconds=lease_seconds),
                "processing_started_at": now,
            },
            "$inc": {"processing_attempts": 1},
        }
        aged_cutoff = now - timedelta(hours=QUEUE_AGING_PROTECTION_HOURS)
        category_cursor = 0
        for _ in range(limit):
            article = None
            for offset in range(len(category_order)):
                category = category_order[
                    (category_cursor + offset) % len(category_order)
                ]
                category_variants = category_aliases(category)
                article = self.article_queue.find_one_and_update(
                    {
                        "$and": [
                            eligible,
                            {"category": {"$in": category_variants}},
                        ]
                    },
                    claim_update,
                    sort=[
                        ("freshness_timestamp", DESCENDING),
                        ("published_at", DESCENDING),
                        ("queued_at", ASCENDING),
                    ],
                    return_document=ReturnDocument.AFTER,
                )
                if article is not None:
                    category_cursor = (
                        (category_cursor + offset + 1)
                        % len(category_order)
                    )
                    break
            if article is None:
                article = self.article_queue.find_one_and_update(
                    {
                        "$and": [
                            eligible,
                            {
                                "$or": [
                                    {"category": {"$exists": False}},
                                    {
                                        "category": {
                                            "$nin": [
                                                alias
                                                for category in QUEUE_CATEGORY_ORDER
                                                for alias in category_aliases(
                                                    category
                                                )
                                            ]
                                        }
                                    },
                                ]
                            },
                        ]
                    },
                    claim_update,
                    sort=[
                        ("freshness_timestamp", DESCENDING),
                        ("queued_at", ASCENDING),
                        ("published_at", DESCENDING),
                        ("first_seen_at", DESCENDING),
                    ],
                    return_document=ReturnDocument.AFTER,
                )
                if article is not None:
                    category_cursor = (
                        (category_cursor + 1) % len(category_order)
                    )
            if article is None:
                break
            self.record_article_fingerprint(
                article,
                refresh_expiry=False,
            )
            claimed.append(article)
        return claimed

    @staticmethod
    def _trusted_queue_freshness_query(
        stale_cutoff: datetime,
        future_cutoff: datetime,
    ) -> dict:
        canonical_missing = {
            "$or": [
                {"freshness_timestamp": {"$exists": False}},
                {"freshness_timestamp": None},
                {"freshness_timestamp": {"$not": {"$type": "date"}}},
            ]
        }
        publication_missing = {
            "$or": [
                {"published_at": {"$exists": False}},
                {"published_at": None},
                {"published_at": {"$not": {"$type": "date"}}},
            ]
        }
        source_update_missing = {
            "$or": [
                {"source_updated_at": {"$exists": False}},
                {"source_updated_at": None},
                {"source_updated_at": {"$not": {"$type": "date"}}},
            ]
        }
        accepted_range = {
            "$gte": stale_cutoff,
            "$lte": future_cutoff,
        }
        return {
            "$or": [
                {
                    "freshness_timestamp": {
                        "$type": "date",
                        **accepted_range,
                    }
                },
                {
                    "$and": [
                        canonical_missing,
                        {"published_at": {"$type": "date", **accepted_range}},
                    ]
                },
                {
                    "$and": [
                        canonical_missing,
                        publication_missing,
                        {
                            "source_updated_at": {
                                "$type": "date",
                                **accepted_range,
                            }
                        },
                    ]
                },
                {
                    "$and": [
                        canonical_missing,
                        publication_missing,
                        source_update_missing,
                        {"updated_at": {"$type": "date", **accepted_range}},
                    ]
                },
            ]
        }

    def finish_queued_article(
        self,
        article_id_value: str,
        *,
        succeeded: bool,
        attempts: int,
        error: str | None = None,
        result: str | None = None,
        now: datetime | None = None,
        max_attempts: int = 5,
        retry_base_seconds: int = 300,
        retry_max_seconds: int = 21600,
    ) -> str:
        if attempts < 1 or max_attempts < 1:
            raise ValueError("Queue attempts and retry limit must be positive")
        now = now or utc_now()
        if succeeded and result in {
            "stale",
            "stale_or_undated",
            "undated",
            "invalid_date",
            "future_dated",
        }:
            status = "STALE"
            fields = {
                "processing_status": status,
                "stale_at": now,
                "processing_result": result,
                "last_error": None,
            }
        elif succeeded:
            status = "PROCESSED"
            fields = {
                "processing_status": status,
                "processed_at": now,
                "processing_result": result or "processed",
                "last_error": None,
            }
        elif attempts < max_attempts:
            status = "RETRY"
            delay = min(
                retry_max_seconds,
                max(
                    1,
                    int(
                        retry_base_seconds
                        * (2 ** (attempts - 1))
                        * random.uniform(0.8, 1.2)
                    ),
                ),
            )
            fields = {
                "processing_status": status,
                "next_retry_at": now + timedelta(seconds=delay),
                "last_error": error or "processing failed",
            }
        else:
            status = "FAILED"
            fields = {
                "processing_status": status,
                "failed_at": now,
                "last_error": error or "processing failed",
            }
        self.article_queue.update_one(
            {"article_id": article_id_value},
            {
                "$set": fields,
                "$unset": {
                    "processing_lease_until": "",
                    **(
                        {
                            "gemini_analysis_cache": "",
                            "gemini_analysis_content_hash": "",
                        }
                        if succeeded
                        else {}
                    ),
                },
            },
        )
        return status

    def persist_queue_gemini_analysis(
        self,
        article_id_value: str,
        analysis: dict,
        analysis_content_hash: str,
    ) -> None:
        result = self.article_queue.update_one(
            {"article_id": article_id_value, "processing_status": "PROCESSING"},
            {
                "$set": {
                    "gemini_analysis_cache": analysis,
                    "gemini_analysis_content_hash": analysis_content_hash,
                }
            },
        )
        if (
            not getattr(result, "acknowledged", True)
            or getattr(result, "matched_count", 1) != 1
        ):
            raise RuntimeError(
                f"MongoDB did not acknowledge Gemini analysis cache: {article_id_value}"
            )

    def get_article_queue_metrics(self) -> dict[str, int]:
        metrics = {
            status.lower(): self.article_queue.count_documents(
                {"processing_status": status}
            )
            for status in (
                "PENDING",
                "PROCESSING",
                "PROCESSED",
                "FAILED",
                "STALE",
            )
        }
        metrics["retry"] = self.article_queue.count_documents(
            {"processing_status": {"$in": ["RETRY", "RETRY_PENDING"]}}
        )
        return metrics | {
            "stale": self.article_queue.count_documents(
                {"processing_result": "stale"}
            ),
            "undated": self.article_queue.count_documents(
                {"processing_result": "undated"}
            ),
        }

    def get_article_queue_metrics_by_category(self) -> dict[str, dict[str, int]]:
        result = {}
        for category in CANONICAL_GENERAL_CATEGORIES:
            variants = category_aliases(category)
            result[category] = {
                **{
                    status.lower(): self.article_queue.count_documents(
                        {
                            "category": {"$in": variants},
                            "processing_status": status,
                        }
                    )
                    for status in (
                        "PENDING",
                        "PROCESSING",
                        "PROCESSED",
                        "FAILED",
                        "STALE",
                    )
                },
                "retry": self.article_queue.count_documents(
                    {
                        "category": {"$in": variants},
                        "processing_status": {
                            "$in": ["RETRY", "RETRY_PENDING"]
                        },
                    }
                ),
            }
        known_aliases = [
            alias
            for category in QUEUE_CATEGORY_ORDER
            for alias in category_aliases(category)
        ]
        result["Uncategorized"] = {
            status.lower(): self.article_queue.count_documents(
                {
                    "category": {"$nin": known_aliases},
                    "processing_status": status,
                }
            )
            for status in (
                "PENDING",
                "PROCESSING",
                "PROCESSED",
                "FAILED",
                "STALE",
            )
        }
        result["Uncategorized"]["retry"] = self.article_queue.count_documents(
            {
                "category": {"$nin": known_aliases},
                "processing_status": {"$in": ["RETRY", "RETRY_PENDING"]},
            }
        )
        return result

    def get_article_queue_audit(
        self,
        now: datetime | None = None,
        max_attempts: int = 5,
    ) -> dict:
        now = now or utc_now()
        by_category = self.get_article_queue_metrics_by_category()
        totals = self.get_article_queue_metrics()
        oldest = self.article_queue.find(
            {"processing_status": "PENDING"}
        ).sort("queued_at", ASCENDING).limit(1)
        oldest_item = next(iter(oldest), None)
        oldest_queued_at = (oldest_item or {}).get("queued_at")
        oldest_age_seconds = (
            max(0, int((now - oldest_queued_at).total_seconds()))
            if isinstance(oldest_queued_at, datetime)
            else None
        )
        expired_leases = self.article_queue.count_documents(
            {
                "processing_status": "PROCESSING",
                "$or": [
                    {"processing_lease_until": {"$lte": now}},
                    {"processing_lease_until": {"$exists": False}},
                    {"processing_lease_until": None},
                    {"processing_lease_until": {"$not": {"$type": "date"}}},
                ],
            }
        )
        eligible_retries = self.article_queue.count_documents(
            {
                "$and": [
                    {
                        "processing_status": {
                            "$in": ["RETRY", "RETRY_PENDING"]
                        }
                    },
                    {
                        "$or": [
                            {"next_retry_at": {"$lte": now}},
                            {"next_retry_at": {"$exists": False}},
                            {"next_retry_at": None},
                        ]
                    },
                    {
                        "$or": [
                            {"processing_attempts": {"$lt": max_attempts}},
                            {"processing_attempts": {"$exists": False}},
                        ]
                    },
                ]
            }
        )
        return {
            "as_of": now.isoformat(),
            "totals": totals,
            "by_category": by_category,
            "category_total": {
                status: sum(
                    category_metrics.get(status, 0)
                    for category_metrics in by_category.values()
                )
                for status in ("pending", "processing", "retry", "failed")
            },
            "oldest_pending_age_seconds": oldest_age_seconds,
            "expired_processing_leases": expired_leases,
            "eligible_for_retry": eligible_retries,
        }

    def enqueue_security_alerts(self, alerts: list[dict]) -> dict[str, int]:
        enqueued = duplicates = suppressed = updated = escalations = 0
        red = orange = blue = green = 0
        outcomes: list[dict[str, str]] = []
        now = utc_now()
        severity_rank = {"BLUE": 0, "GREEN": 0, "ORANGE": 1, "RED": 2}
        existing_by_id: dict[str, dict] | None = None
        if alerts and callable(getattr(self.security_alerts, "find", None)):
            try:
                alert_ids = [
                    a["alert_id"]
                    for a in alerts
                    if isinstance(a, dict) and a.get("alert_id")
                ]
                if alert_ids:
                    docs = self.security_alerts.find({"alert_id": {"$in": alert_ids}})
                    if docs is not None:
                        existing_by_id = {
                            doc["alert_id"]: doc
                            for doc in docs
                            if isinstance(doc, dict) and doc.get("alert_id")
                        }
            except Exception:
                existing_by_id = None
        pending_existing_updates: list[tuple[str, dict]] = []
        for alert in alerts:
            alert_id = alert["alert_id"]
            existing = (
                existing_by_id.get(alert_id)
                if existing_by_id is not None
                else self.security_alerts.find_one({"alert_id": alert_id})
            )
            if existing:
                duplicates += 1
                existing_sources = existing.get("sources") or []
                source_by_url = {
                    source.get("url"): source
                    for source in existing_sources
                    if isinstance(source, dict) and source.get("url")
                }
                source_by_url.update(
                    {
                        source["url"]: source
                        for source in alert.get("sources", [])
                        if isinstance(source, dict) and source.get("url")
                    }
                )
                update_fields = {
                    "sources": list(source_by_url.values()),
                    "last_seen_at": now,
                }
                incoming_rank = severity_rank.get(alert.get("severity"), 0)
                existing_rank = severity_rank.get(existing.get("severity"), 0)
                severity_escalation = incoming_rank > existing_rank
                verified_resolution = (
                    alert.get("severity") == "GREEN"
                    and alert.get("resolved_verified") is True
                    and bool(alert.get("what_changed"))
                )
                same_severity = alert.get("severity") == existing.get("severity")
                accept_incident_details = (
                    same_severity or severity_escalation or verified_resolution
                )
                cisa_evidence_upgrade = (
                    alert.get("cisa_known_exploited") is True
                    and existing.get("cisa_known_exploited") is not True
                )
                material_fields = (
                    "severity",
                    "threat",
                    "what_happened",
                    "why_it_matters",
                    "affected_systems",
                    "protective_actions",
                    "english_explanation",
                    "sinhala_explanation",
                    "english_actions",
                    "sinhala_actions",
                    "sinhala_why_it_matters",
                    "confidence",
                    "confidence_status",
                    "confidence_basis",
                    "detection_time",
                    "published_at",
                    "source_updated_at",
                    "what_changed",
                    "mitigation",
                    "required_action",
                    "incident_fingerprint",
                    "cisa_known_exploited",
                    "active_exploitation_verified",
                    "active_exploitation_source_id",
                    "exploitation_status",
                    "resolution_status",
                    "resolved_verified",
                    "cvss_score",
                    "affected_versions",
                )
                evidence_fields = (
                    "confidence_status",
                    "confidence_basis",
                    "cisa_known_exploited",
                )
                candidate_fields = (
                    material_fields if accept_incident_details else evidence_fields
                )

                def has_incoming_value(field: str) -> bool:
                    value = alert.get(field)
                    if value is None or value == "" or value == []:
                        return False
                    if (
                        field
                        in {
                            "cisa_known_exploited",
                            "active_exploitation_verified",
                            "resolved_verified",
                        }
                        and value is False
                        and existing.get(field) is True
                    ):
                        return False
                    return True

                incoming_fields = [
                    field
                    for field in candidate_fields
                    if field in alert and has_incoming_value(field)
                ]
                changed_fields = [
                    field
                    for field in incoming_fields
                    if alert.get(field) != existing.get(field)
                ]
                confidence_rank = {
                    "UNCONFIRMED": 0,
                    "VERIFIED": 1,
                    "CORROBORATED": 2,
                    "DISPUTED": 3,
                }
                incoming_confidence = alert.get("confidence_status")
                existing_confidence = existing.get("confidence_status")
                incoming_confidence_weaker = (
                    confidence_rank.get(incoming_confidence, 0)
                    < confidence_rank.get(existing_confidence, 0)
                )
                if (
                    incoming_confidence_weaker
                ):
                    changed_fields = [
                        field
                        for field in changed_fields
                        if field not in {"confidence_status", "confidence_basis"}
                    ]
                added_source = len(source_by_url) > len(
                    {
                        source.get("url")
                        for source in existing_sources
                        if isinstance(source, dict) and source.get("url")
                    }
                )
                meaningful_update = bool(
                    severity_escalation
                    or cisa_evidence_upgrade
                    or changed_fields
                    or added_source
                )
                cooldown_hours = int(
                    os.getenv("SECURITY_NOTIFICATION_COOLDOWN_HOURS", "24")
                )
                sent_at = existing.get("sent_at")
                within_cooldown = False
                if isinstance(sent_at, datetime):
                    if sent_at.tzinfo is None:
                        sent_at = sent_at.replace(tzinfo=timezone.utc)
                    within_cooldown = (
                        now - sent_at < timedelta(hours=cooldown_hours)
                    )
                critical_escalation = (
                    alert.get("security_level") == "S0"
                    or severity_escalation
                    or cisa_evidence_upgrade
                    or verified_resolution
                )
                if (
                    existing.get("delivery_status") == "SENT"
                    and within_cooldown
                    and meaningful_update
                    and not critical_escalation
                ):
                    meaningful_update = False
                    suppressed += 1
                if meaningful_update:
                    for field in incoming_fields:
                        if field in material_fields:
                            if (
                                field in {"confidence_status", "confidence_basis"}
                                and incoming_confidence_weaker
                            ):
                                continue
                            update_fields[field] = alert[field]
                    update_kind = (
                        "severity_escalation"
                        if severity_escalation
                        else "resolution_update"
                        if verified_resolution
                        else "mitigation_update"
                        if "mitigation" in changed_fields
                        or "required_action" in changed_fields
                        else "corroboration"
                        if added_source
                        else "material_update"
                    )
                    update_fields["delivery_update_kind"] = update_kind
                    delivery_status = existing.get("delivery_status")
                    if delivery_status in {"SENT", "FAILED"}:
                        update_fields.update(
                            {
                                "delivery_status": "PENDING",
                                "delivery_attempts": 0,
                                "next_retry_at": now,
                                "delivery_part_index": 0,
                                "delivery_parts_total": 0,
                                "delivery_message_ids": [],
                                "delivery_batch_id": None,
                            }
                        )
                    elif delivery_status == "RETRY":
                        update_fields.update(
                            {
                                "delivery_status": "PENDING",
                                "next_retry_at": now,
                                "delivery_part_index": 0,
                                "delivery_parts_total": 0,
                                "delivery_message_ids": [],
                                "delivery_batch_id": None,
                            }
                        )
                    elif delivery_status == "SENDING":
                        update_fields["delivery_update_pending"] = True
                    updated += 1
                    escalations += int(severity_escalation)
                    outcomes.append({
                        "alert_id": alert_id,
                        "identifier": str(alert.get("identifier") or alert_id),
                        "severity": str(alert.get("severity") or ""),
                        "outcome": (
                            "queued_escalation"
                            if severity_escalation
                            else "queued_update"
                        ),
                    })
                else:
                    suppressed += 1
                    outcomes.append({
                        "alert_id": alert_id,
                        "identifier": str(alert.get("identifier") or alert_id),
                        "severity": str(alert.get("severity") or ""),
                        "outcome": (
                            "suppressed_cooldown"
                            if existing.get("delivery_status") == "SENT"
                            and within_cooldown
                            else "suppressed_duplicate"
                        ),
                    })
                pending_existing_updates.append((alert_id, update_fields))
                if meaningful_update:
                    red += int(alert.get("severity") == "RED")
                    orange += int(alert.get("severity") == "ORANGE")
                    blue += int(alert.get("severity") == "BLUE")
                    green += int(alert.get("severity") == "GREEN")
                continue

            document = {
                **alert,
                "created_at": now,
                "delivery_status": "PENDING",
                "delivery_attempts": 0,
                "next_retry_at": now,
            }
            document.pop("_id", None)
            try:
                result = self.security_alerts.update_one(
                    {"alert_id": alert_id},
                    {"$setOnInsert": document},
                    upsert=True,
                )
            except DuplicateKeyError:
                duplicates += 1
                suppressed += 1
                outcomes.append({
                    "alert_id": alert_id,
                    "identifier": str(alert.get("identifier") or alert_id),
                    "severity": str(alert.get("severity") or ""),
                    "outcome": "suppressed_duplicate",
                })
                continue
            if result.upserted_id is None:
                duplicates += 1
                suppressed += 1
                outcomes.append({
                    "alert_id": alert_id,
                    "identifier": str(alert.get("identifier") or alert_id),
                    "severity": str(alert.get("severity") or ""),
                    "outcome": "suppressed_duplicate",
                })
                continue
            enqueued += 1
            outcomes.append({
                "alert_id": alert_id,
                "identifier": str(alert.get("identifier") or alert_id),
                "severity": str(alert.get("severity") or ""),
                "outcome": "queued_new",
            })
            red += int(alert.get("severity") == "RED")
            orange += int(alert.get("severity") == "ORANGE")
            blue += int(alert.get("severity") == "BLUE")
            green += int(alert.get("severity") == "GREEN")
        if pending_existing_updates:
            bulk_write = getattr(self.security_alerts, "bulk_write", None)
            if callable(bulk_write):
                from pymongo import UpdateOne

                bulk_write(
                    [
                        UpdateOne({"alert_id": aid}, {"$set": fields})
                        for aid, fields in pending_existing_updates
                    ],
                    ordered=False,
                )
            else:
                for aid, fields in pending_existing_updates:
                    self.security_alerts.update_one(
                        {"alert_id": aid},
                        {"$set": fields},
                    )
        self._last_security_enqueue_outcomes = outcomes
        return {
            "enqueued": enqueued,
            "duplicates": duplicates,
            "updated": updated,
            "severity_escalated": escalations,
            "suppressed": suppressed,
            "red": red,
            "orange": orange,
            "blue": blue,
            "green": green,
        }

    def enqueue_security_digest_items(self, items: list[dict]) -> dict[str, int]:
        """Persist MEDIUM security items for daily/weekly digests without immediate alerting."""
        enqueued = duplicates = 0
        now = utc_now()
        for item in items:
            alert_id = item.get("alert_id")
            if not alert_id:
                continue
            document = {
                **item,
                "created_at": now,
                "delivery_status": "DIGEST_ONLY",
                "delivery_attempts": 0,
            }
            document.pop("_id", None)
            try:
                result = self.security_alerts.update_one(
                    {"alert_id": alert_id},
                    {"$setOnInsert": document},
                    upsert=True,
                )
            except DuplicateKeyError:
                duplicates += 1
                continue
            if getattr(result, "upserted_id", None) is not None:
                enqueued += 1
            else:
                duplicates += 1
        return {"enqueued": enqueued, "duplicates": duplicates}

    def claim_pending_security_alerts(
        self,
        limit: int = 20,
        *,
        now: datetime | None = None,
        lease_seconds: int = 900,
        max_attempts: int = 5,
        max_pending_age_days: int | None = None,
    ) -> list[dict]:
        if limit < 1:
            return []
        if lease_seconds < 1 or max_attempts < 1:
            raise ValueError("Alert lease and retry limit must be positive")
        now = now or utc_now()
        if max_pending_age_days is None:
            max_pending_age_days = max(
                1,
                int(os.getenv("SECURITY_ALERT_PENDING_MAX_AGE_DAYS", "14")),
            )
        expiry_cutoff = now - timedelta(days=max_pending_age_days)
        expired_or_missing_lease = {
            "$or": [
                {"delivery_lease_until": {"$type": "date", "$lte": now}},
                {"delivery_lease_until": {"$exists": False}},
                {"delivery_lease_until": None},
                {"delivery_lease_until": {"$not": {"$type": "date"}}},
            ]
        }
        self.security_alerts.update_many(
            {
                "$and": [
                    {"delivery_status": "SENDING"},
                    expired_or_missing_lease,
                    {"delivery_attempts": {"$gte": max_attempts}},
                ]
            },
            {
                "$set": {
                    "delivery_status": "FAILED",
                    "last_delivery_error": "delivery lease expired after retry limit",
                    "failed_at": now,
                },
                "$unset": {"delivery_lease_until": ""},
            },
        )
        self.security_alerts.update_many(
            {
                "$and": [
                    {"delivery_status": {"$in": ["PENDING", "RETRY"]}},
                    {"delivery_attempts": {"$gte": max_attempts}},
                ]
            },
            {
                "$set": {
                    "delivery_status": "FAILED",
                    "last_delivery_error": "delivery retry limit exhausted",
                    "failed_at": now,
                },
                "$unset": {"delivery_lease_until": ""},
            },
        )
        self.security_alerts.update_many(
            {
                "$and": [
                    {"delivery_status": {"$in": ["PENDING", "RETRY"]}},
                    {"severity": {"$ne": "RED"}},
                    {"created_at": {"$type": "date", "$lt": expiry_cutoff}},
                    {
                        "$or": [
                            {"last_seen_at": {"$exists": False}},
                            {"last_seen_at": None},
                            {"last_seen_at": {"$type": "date", "$lt": expiry_cutoff}},
                        ]
                    },
                ]
            },
            {
                "$set": {
                    "delivery_status": "EXPIRED",
                    "expired_at": now,
                    "expired_reason": f"obsolete_pending_backlog_exceeded_{max_pending_age_days}d",
                },
                "$unset": {"delivery_lease_until": ""},
            },
        )
        eligible = {
            "$and": [
                {
                    "$or": [
                        {
                            "$and": [
                                {
                                    "delivery_status": {
                                        "$in": ["PENDING", "RETRY"]
                                    }
                                },
                                {
                                    "$or": [
                                        {"next_retry_at": {"$lte": now}},
                                        {"next_retry_at": {"$exists": False}},
                                        {"next_retry_at": None},
                                    ]
                                },
                            ]
                        },
                        {
                            "$and": [
                                {"delivery_status": "SENDING"},
                                expired_or_missing_lease,
                            ]
                        },
                    ]
                },
                {
                    "$or": [
                        {"delivery_attempts": {"$lt": max_attempts}},
                        {"delivery_attempts": {"$exists": False}},
                    ]
                },
            ]
        }
        claimed = []
        for _ in range(limit):
            alert = self.security_alerts.find_one_and_update(
                eligible,
                {
                    "$set": {
                        "delivery_status": "SENDING",
                        "delivery_lease_until": now
                        + timedelta(seconds=lease_seconds),
                    },
                    "$inc": {"delivery_attempts": 1},
                },
                sort=[("created_at", ASCENDING)],
                return_document=ReturnDocument.AFTER,
            )
            if alert is None:
                break
            claimed.append(alert)
        return claimed

    def release_pending_security_alerts(
        self,
        alert_ids: list[str],
        *,
        now: datetime | None = None,
    ) -> int:
        if not alert_ids:
            return 0
        now = now or utc_now()
        result = self.security_alerts.update_many(
            {
                "alert_id": {"$in": alert_ids},
                "delivery_status": "SENDING",
            },
            {
                "$set": {
                    "delivery_status": "PENDING",
                    "next_retry_at": now,
                },
                "$inc": {"delivery_attempts": -1},
                "$unset": {"delivery_lease_until": ""},
            },
        )
        return int(getattr(result, "modified_count", 0))

    def record_security_alert_progress(
        self,
        alert_ids: list[str],
        *,
        batch_id: str,
        next_part_index: int,
        total_parts: int,
        message_ids: list[int],
        now: datetime | None = None,
    ) -> int:
        if not alert_ids:
            return 0
        if not batch_id or next_part_index < 0 or total_parts < 1:
            raise ValueError("Security delivery progress is invalid")
        if next_part_index > total_parts or len(message_ids) != next_part_index:
            raise ValueError("Security delivery progress does not match sent parts")
        result = self.security_alerts.update_many(
            {
                "alert_id": {"$in": alert_ids},
                "delivery_status": "SENDING",
            },
            {
                "$set": {
                    "delivery_batch_id": batch_id,
                    "delivery_part_index": next_part_index,
                    "delivery_parts_total": total_parts,
                    "delivery_message_ids": message_ids,
                    "last_delivery_progress_at": now or utc_now(),
                }
            },
        )
        return int(getattr(result, "matched_count", 0))

    def finish_security_alert(
        self,
        alert_id: str,
        *,
        succeeded: bool,
        attempts: int = 1,
        error: str | None = None,
        message_ids: list[int] | None = None,
        parts_sent: int | None = None,
        parts_total: int | None = None,
        now: datetime | None = None,
        max_attempts: int = 5,
        retry_base_seconds: int = 300,
        retry_max_seconds: int = 21600,
    ) -> str:
        if attempts < 1 or max_attempts < 1:
            raise ValueError("Alert attempts and retry limit must be positive")
        now = now or utc_now()
        pending_update = self.security_alerts.update_one(
            {
                "alert_id": alert_id,
                "delivery_update_pending": True,
            },
            {
                "$set": {
                    "delivery_status": "PENDING",
                    "delivery_attempts": 0,
                    "next_retry_at": now,
                    "last_delivery_error": None,
                    "delivery_part_index": 0,
                    "delivery_parts_total": 0,
                    "delivery_message_ids": [],
                    "delivery_batch_id": None,
                },
                "$unset": {
                    "delivery_lease_until": "",
                    "delivery_update_pending": "",
                },
            },
        )
        if getattr(pending_update, "matched_count", 0):
            return "PENDING"
        if succeeded:
            status = "SENT"
            fields = {
                "delivery_status": status,
                "sent_at": now,
                "last_delivery_error": None,
                "delivery_message_ids": message_ids or [],
                "delivery_parts_sent": parts_sent or 0,
                "delivery_parts_total": parts_total or 0,
            }
        elif attempts < max_attempts:
            status = "RETRY"
            delay = min(
                retry_max_seconds,
                retry_base_seconds * (2 ** (attempts - 1)),
            )
            fields = {
                "delivery_status": status,
                "next_retry_at": now + timedelta(seconds=delay),
                "last_delivery_error": error or "Telegram delivery failed",
            }
        else:
            status = "FAILED"
            fields = {
                "delivery_status": status,
                "failed_at": now,
                "last_delivery_error": error or "Telegram delivery failed",
            }
        self.security_alerts.update_one(
            {"alert_id": alert_id},
            {
                "$set": fields,
                "$unset": {
                    "delivery_lease_until": "",
                    "delivery_update_pending": "",
                },
            },
        )
        return status

    def get_security_alerts_audit(
        self,
        *,
        statuses: tuple[str, ...] = ("PENDING", "RETRY", "SENDING", "FAILED"),
        limit: int = 100,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> list[dict]:
        """Read-only inspection of security alerts including bilingual validation status."""
        from services.security_alert_renderer import format_security_alerts

        now = now or utc_now()
        cursor = self.security_alerts.find(
            {"delivery_status": {"$in": list(statuses)}},
        )
        sort = getattr(cursor, "sort", None)
        if not isinstance(cursor, list) and callable(sort):
            cursor = sort("created_at", ASCENDING)
        lim = getattr(cursor, "limit", None)
        if callable(lim):
            cursor = lim(limit)
        records = []
        for item in cursor:
            lease = item.get("delivery_lease_until")
            if isinstance(lease, datetime) and lease.tzinfo is None:
                lease = lease.replace(tzinfo=timezone.utc)
            validation_error = None
            bilingual_valid = True
            try:
                format_security_alerts([item])
            except Exception as exc:
                bilingual_valid = False
                validation_error = f"{type(exc).__name__}: {exc}"
            records.append({
                "alert_id": item.get("alert_id"),
                "incident_fingerprint": item.get("incident_fingerprint"),
                "identifier": item.get("identifier"),
                "severity": item.get("severity"),
                "severity_label": item.get("severity_label"),
                "confidence_status": item.get("confidence_status"),
                "delivery_status": item.get("delivery_status"),
                "delivery_attempts": int(item.get("delivery_attempts") or 0),
                "max_attempts": max_attempts,
                "last_delivery_error": item.get("last_delivery_error"),
                "next_retry_at": item.get("next_retry_at"),
                "delivery_lease_until": item.get("delivery_lease_until"),
                "lease_expired": (
                    isinstance(lease, datetime) and lease <= now
                    if item.get("delivery_status") == "SENDING"
                    else False
                ),
                "created_at": item.get("created_at"),
                "sent_at": item.get("sent_at"),
                "recovery_count": int(item.get("recovery_count") or 0),
                "bilingual_valid": bilingual_valid,
                "validation_error": validation_error,
            })
        return records

    def get_pending_security_alerts_audit(
        self,
        *,
        limit: int = 100,
        now: datetime | None = None,
    ) -> list[dict]:
        """Read-only inspection of pending/retry/sending security alerts."""
        return self.get_security_alerts_audit(
            statuses=("PENDING", "RETRY", "SENDING"),
            limit=limit,
            now=now,
        )

    def recover_recoverable_failed_security_alerts(
        self,
        *,
        limit: int = 20,
        max_attempts: int = 5,
        dry_run: bool = True,
        now: datetime | None = None,
    ) -> dict[str, object]:
        """Safely and idempotently recover FAILED security alerts that pass validation.

        Never touches already-sent alerts, never exceeds one bounded recovery cycle,
        and leaves permanently invalid alerts as FAILED with their validation reason.
        """
        now = now or utc_now()
        failed_records = self.get_security_alerts_audit(
            statuses=("FAILED",),
            limit=limit,
            max_attempts=max_attempts,
            now=now,
        )
        recoverable = []
        permanently_invalid = []
        already_sent_or_recovered = []
        for record in failed_records:
            alert_id = record.get("alert_id")
            if record.get("sent_at") is not None or record.get("recovery_count", 0) >= 1:
                already_sent_or_recovered.append(alert_id)
                continue
            if not record.get("bilingual_valid"):
                permanently_invalid.append({
                    "alert_id": alert_id,
                    "reason": record.get("validation_error") or "validation_failed",
                })
                if not dry_run and alert_id:
                    self.security_alerts.update_one(
                        {"alert_id": alert_id, "delivery_status": "FAILED"},
                        {
                            "$set": {
                                "permanently_invalid": True,
                                "validation_error": record.get("validation_error"),
                            }
                        },
                    )
                continue
            recoverable.append(alert_id)
            if not dry_run and alert_id:
                self.security_alerts.update_one(
                    {
                        "alert_id": alert_id,
                        "delivery_status": "FAILED",
                        "sent_at": None,
                        "$or": [
                            {"recovery_count": {"$exists": False}},
                            {"recovery_count": {"$lt": 1}},
                        ],
                    },
                    {
                        "$set": {
                            "delivery_status": "PENDING",
                            "delivery_attempts": max(0, max_attempts - 1),
                            "next_retry_at": now,
                            "recovery_count": 1,
                            "recovered_at": now,
                            "last_recovery_reason": (
                                "validated_recoverable_after_transient_or_batch_failure"
                            ),
                        },
                        "$unset": {"delivery_lease_until": ""},
                    },
                )
        return {
            "dry_run": dry_run,
            "inspected": len(failed_records),
            "recoverable": len(recoverable),
            "recoverable_alert_ids": recoverable,
            "permanently_invalid": len(permanently_invalid),
            "permanently_invalid_details": permanently_invalid,
            "skipped_already_sent_or_recovered": len(already_sent_or_recovered),
        }

    def get_security_alert_metrics(
        self,
        *,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> dict[str, int]:
        if max_attempts < 1:
            raise ValueError("Security alert retry limit must be positive")
        now = now or utc_now()
        metrics = {
            status.lower(): self.security_alerts.count_documents(
                {"delivery_status": status}
            )
            for status in ("PENDING", "SENDING", "RETRY", "SENT", "FAILED")
        }
        metrics["expired"] = self.security_alerts.count_documents(
            {"$and": [{"delivery_status": "EXPIRED"}]}
        )
        due_retry = {
            "$and": [
                {"delivery_status": {"$in": ["PENDING", "RETRY"]}},
                {
                    "$or": [
                        {"next_retry_at": {"$lte": now}},
                        {"next_retry_at": {"$exists": False}},
                        {"next_retry_at": None},
                    ]
                },
                {
                    "$or": [
                        {"delivery_attempts": {"$lt": max_attempts}},
                        {"delivery_attempts": {"$exists": False}},
                    ]
                },
            ]
        }
        expired_lease = {
            "$and": [
                {"delivery_status": "SENDING"},
                {
                    "$or": [
                        {"delivery_lease_until": {"$type": "date", "$lte": now}},
                        {"delivery_lease_until": {"$exists": False}},
                        {"delivery_lease_until": None},
                        {"delivery_lease_until": {"$not": {"$type": "date"}}},
                    ]
                },
            ]
        }
        metrics["exhausted_pending"] = self.security_alerts.count_documents(
            {
                "delivery_status": {"$in": ["PENDING", "RETRY"]},
                "delivery_attempts": {"$gte": max_attempts},
            }
        )
        metrics["retry_eligible"] = self.security_alerts.count_documents(
            due_retry
        )
        metrics["expired_processing_leases"] = (
            self.security_alerts.count_documents(expired_lease)
        )
        return metrics

    @staticmethod
    def _freshness_period_query(
        period_start: datetime,
        period_end: datetime,
    ) -> dict:
        period_range = {"$gte": period_start, "$lt": period_end}
        no_eligibility_timestamp = {
            "$or": [
                {"digest_eligible_at": {"$exists": False}},
                {"digest_eligible_at": None},
                {"digest_eligible_at": {"$not": {"$type": "date"}}},
            ]
        }
        no_reference_timestamp = {
            "$or": [
                {"freshness_reference_at": {"$exists": False}},
                {"freshness_reference_at": None},
                {"freshness_reference_at": {"$not": {"$type": "date"}}},
            ]
        }
        return {
            "$or": [
                {"digest_eligible_at": period_range},
                {
                    "$and": [
                        no_eligibility_timestamp,
                        {"freshness_reference_at": period_range},
                    ]
                },
                {
                    "$and": [
                        no_eligibility_timestamp,
                        no_reference_timestamp,
                        {"published_at": period_range},
                    ]
                },
                {
                    "$and": [
                        no_eligibility_timestamp,
                        no_reference_timestamp,
                        {"published_at": {"$not": {"$type": "date"}}},
                        {"source_updated_at": period_range},
                    ]
                },
                {
                    "$and": [
                        no_eligibility_timestamp,
                        no_reference_timestamp,
                        {"published_at": {"$not": {"$type": "date"}}},
                        {"source_updated_at": {"$not": {"$type": "date"}}},
                        {"updated_at": period_range},
                    ]
                },
                {
                    "$and": [
                        no_eligibility_timestamp,
                        # Legacy DIGEST records were persisted when analyzed.
                        {"created_at": period_range},
                    ]
                },
            ]
        }

    def get_articles_for_period(
        self,
        period_start: datetime,
        period_end: datetime,
        limit: int = 100,
        digest_type: str | None = None,
    ) -> list[dict]:
        period_start = normalize_datetime(period_start)
        period_end = normalize_datetime(period_end)
        if period_start >= period_end:
            raise ValueError(
                "period_start must be earlier than period_end"
            )

        query = {
            "notification_decision": "DIGEST",
            **self._freshness_period_query(period_start, period_end),
        }
        if digest_type is not None:
            if digest_type not in {"daily", "weekly"}:
                raise ValueError("digest_type must be 'daily' or 'weekly'")
            query[f"{digest_type}_digest_status"] = {
                "$nin": ["sent", "SENT"]
            }

        return list(
            self.articles.find(query)
            .sort(
                [
                    ("digest_eligible_at", DESCENDING),
                    ("freshness_reference_at", DESCENDING),
                ]
            )
            .limit(limit)
        )

    def get_digest_exclusion_counts_for_period(
        self,
        period_start: datetime,
        period_end: datetime,
        *,
        digest_type: str,
    ) -> dict[str, int]:
        if digest_type not in {"daily", "weekly"}:
            raise ValueError("digest_type must be 'daily' or 'weekly'")
        period_start = normalize_datetime(period_start)
        period_end = normalize_datetime(period_end)
        if period_start >= period_end:
            raise ValueError("period_start must be earlier than period_end")

        query = {
            "$and": [
                self._freshness_period_query(period_start, period_end),
                {
                    f"{digest_type}_digest_status": {
                        "$nin": ["sent", "SENT"]
                    }
                },
            ]
        }
        projection = {
            "_id": 0,
            "notification_decision": 1,
            "notification_decision_reason": 1,
        }
        counts: dict[str, int] = {}
        for article in self.articles.find(query, projection):
            decision = str(
                article.get("notification_decision") or ""
            ).upper()
            if decision == "DIGEST":
                continue
            if decision == "IMMEDIATE":
                reason = "immediate_classification"
            elif decision == "SKIP":
                reason = str(
                    article.get("notification_decision_reason")
                    or "skip_without_reason"
                )
            else:
                reason = "classification_missing"
            counts[reason] = counts.get(reason, 0) + 1
        return counts

    def update_article_analysis(
        self,
        article_id_value: str,
        updates: dict,
    ) -> bool:
        result = self.articles.update_one(
            {"article_id": article_id_value},
            {"$set": updates},
        )
        if not getattr(result, "acknowledged", True):
            return False
        return int(
            getattr(
                result,
                "matched_count",
                getattr(result, "modified_count", 0),
            )
        ) > 0

    def get_article_by_id(self, article_id_value: str) -> dict | None:
        return self.articles.find_one({"article_id": article_id_value})

    def get_security_alerts_for_period(
        self,
        period_start: datetime,
        period_end: datetime,
        limit: int = 100,
    ) -> list[dict]:
        if period_start >= period_end:
            raise ValueError("period_start must be earlier than period_end")
        query = {
            "$or": [
                {"published_at": {"$gte": period_start, "$lt": period_end}},
                {"created_at": {"$gte": period_start, "$lt": period_end}},
            ]
        }
        alerts = list(
            self.security_alerts.find(query)
            .sort("created_at", DESCENDING)
            .limit(limit)
        )
        return alerts

    # --------------------------------------------------
    # IMMEDIATE NOTIFICATIONS
    # --------------------------------------------------

    def get_pending_notifications(
        self,
        limit: int = 40,
    ) -> list[dict]:
        self._fail_exhausted_notification_leases()
        notifications = list(
            self.notifications.find(
                self._pending_notification_query(now=utc_now())
            )
            .sort([
                ("created_at", ASCENDING),
            ])
            .limit(limit)
        )
        article_ids = [
            notification["article_id"]
            for notification in notifications
            if notification.get("article_id")
        ]
        if not article_ids:
            return []
        articles_by_id = {
            article["article_id"]: article
            for article in self.articles.find(
                {"article_id": {"$in": article_ids}},
                {
                    "_id": 0,
                },
            )
        }
        return [
            articles_by_id[notification["article_id"]]
            for notification in notifications
            if notification.get("article_id") in articles_by_id
        ]

    @staticmethod
    def _pending_notification_query(
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> dict:
        now = now or utc_now()
        return {
            "$and": [
                {"notification_type": "immediate"},
                {
                    "$or": [
                        {
                            "delivery_status": {
                                "$in": [
                                    "pending",
                                    "retry_pending",
                                    "failed",
                                ]
                            }
                        },
                        {
                            "$and": [
                                {
                                    "delivery_status": {
                                        "$in": [
                                            "processing",
                                            "sending",
                                        ]
                                    }
                                },
                                {
                                    "$or": [
                                        {"lease_until": {"$lte": now}},
                                        {"lease_until": {"$exists": False}},
                                        {"lease_until": None},
                                        {
                                            "lease_until": {
                                                "$not": {"$type": "date"}
                                            }
                                        },
                                    ]
                                },
                            ]
                        },
                    ]
                },
                {
                    "$or": [
                        {"attempts": {"$exists": False}},
                        {"attempts": {"$lt": max_attempts}},
                    ]
                },
                {
                    "$or": [
                        {"next_retry_at": {"$exists": False}},
                        {"next_retry_at": None},
                        {"next_retry_at": {"$lte": now}},
                    ]
                },
            ],
        }

    def _fail_exhausted_notification_leases(
        self,
        max_attempts: int = 5,
        now: datetime | None = None,
    ) -> None:
        update_many = getattr(self.notifications, "update_many", None)
        if update_many is None:
            return
        now = now or utc_now()
        result = update_many(
            {
                "$and": [
                    {"notification_type": "immediate"},
                    {"delivery_status": {"$in": ["processing", "sending"]}},
                    {"attempts": {"$gte": max_attempts}},
                    {
                        "$or": [
                            {"lease_until": {"$lte": now}},
                            {"lease_until": {"$exists": False}},
                            {"lease_until": None},
                            {"lease_until": {"$not": {"$type": "date"}}},
                        ]
                    },
                ]
            },
            {
                "$set": {
                    "delivery_status": "failed",
                    "last_error": "processing lease expired after retry limit",
                    "last_failed_at": now,
                    "updated_at": now,
                },
                "$unset": {"lease_until": ""},
            },
        )
        if not getattr(result, "acknowledged", True):
            raise RuntimeError(
                "MongoDB did not acknowledge exhausted notification recovery"
            )

    def get_pending_notification_count(self) -> int:
        return self.notifications.count_documents(
            self._pending_notification_query(now=utc_now())
        )


    def find_similar_articles(
        self,
        article: dict,
        limit: int = 100,
    ) -> list[dict]:

        category_aliases = _category_aliases(article.get("category"))
        query = {"category": {"$in": category_aliases}}

        projection = {
            "article_id": 1,
            "title": 1,
            "category": 1,
            "published_at": 1,
            "normalized_url": 1,
            "content_hash": 1,
        }
        documents = list(
            self.articles.find(
                query,
                projection,
            )
            .sort("created_at", DESCENDING)
            .limit(limit)
        )
        fingerprint_find = getattr(
            self.dedup_fingerprints,
            "find",
            None,
        )
        if fingerprint_find:
            documents.extend(
                fingerprint_find(
                    {
                        "category": {"$in": category_aliases},
                        "expires_at": {"$gt": utc_now()},
                    },
                    {
                        "title": 1,
                        "category": 1,
                        "published_at": 1,
                        "url_hash": 1,
                        "discovery_url_hash": 1,
                        "content_hash": 1,
                    },
                )
                .sort("created_at", DESCENDING)
                .limit(limit)
            )
        return documents

    def known_article_urls(
        self,
        normalized_urls: list[str],
    ) -> set[str]:

        if not normalized_urls:
            return set()

        known = {
            url
            for document in self.articles.find(
                {
                    "$or": [
                        {
                            "normalized_url": {
                                "$in": normalized_urls,
                            }
                        },
                        {
                            "discovery_url": {
                                "$in": normalized_urls,
                            }
                        },
                    ]
                },
                {
                    "normalized_url": 1,
                    "discovery_url": 1,
                },
            )
            for url in (
                document.get("normalized_url"),
                document.get("discovery_url"),
            )
            if url
        }
        fingerprint_find = getattr(
            self.dedup_fingerprints,
            "find",
            None,
        )
        if fingerprint_find:
            by_hash = {
                url_fingerprint(url): url
                for url in normalized_urls
            }
            fingerprints = fingerprint_find(
                {
                    "$or": [
                        {"url_hash": {"$in": list(by_hash)}},
                        {
                            "discovery_url_hash": {
                                "$in": list(by_hash),
                            }
                        },
                    ],
                    "expires_at": {"$gt": utc_now()},
                },
                {
                    "url_hash": 1,
                    "discovery_url_hash": 1,
                },
            )
            for fingerprint in fingerprints:
                for field in ("url_hash", "discovery_url_hash"):
                    if fingerprint.get(field) in by_hash:
                        known.add(by_hash[fingerprint[field]])
        queue_find = getattr(self.article_queue, "find", None)
        if queue_find:
            known.update(
                document["normalized_url"]
                for document in queue_find(
                    {"normalized_url": {"$in": normalized_urls}},
                    {"normalized_url": 1},
                )
                if document.get("normalized_url")
            )
        return known

    def persist_immediate_notification(
        self,
        article: dict,
    ) -> tuple[dict | None, bool]:
        """Idempotently persist a General News immediate notification."""
        article_id_value = str(article.get("article_id") or "").strip()
        if not article_id_value:
            return None, False
        now = utc_now()
        notification_id = f"immediate:{article_id_value}"
        document = {
            "_id": notification_id,
            "article_id": article_id_value,
            "notification_type": "immediate",
            "delivery_status": "created",
            "category": _category_for_notification(article.get("category")),
            "created_at": now,
            "updated_at": now,
            "attempts": 0,
        }

        def ensure_pending(persisted: dict | None) -> dict:
            if persisted is None:
                raise RuntimeError(
                    f"Notification document was not visible after persistence: {article_id_value}"
                )
            status = persisted.get("delivery_status")
            normalized_status = (
                str(status).strip().lower()
                if status is not None
                else None
            )
            valid_statuses = {
                "created",
                "pending",
                "processing",
                "sending",
                "retry_pending",
                "sent",
                "failed",
            }
            if status is None or normalized_status not in valid_statuses:
                if status is not None:
                    raise RuntimeError(
                        f"Invalid notification state for {article_id_value}: {status}"
                    )
                target_status = "pending"
            elif normalized_status == "created":
                target_status = "pending"
            elif status != normalized_status:
                target_status = normalized_status
            else:
                target_status = None

            if target_status:
                transition_result = self.notifications.update_one(
                    ({
                        "article_id": article_id_value,
                        "notification_type": "immediate",
                        "delivery_status": status,
                    } if status is not None else {
                        "article_id": article_id_value,
                        "notification_type": "immediate",
                        "delivery_status": None,
                    }),
                    {
                        "$set": {
                            "delivery_status": target_status,
                            "updated_at": utc_now(),
                        }
                    },
                )
                if not getattr(transition_result, "acknowledged", True):
                    raise RuntimeError(
                        "MongoDB did not acknowledge notification PENDING transition"
                    )
                persisted = self.notifications.find_one(
                    {
                        "article_id": article_id_value,
                        "notification_type": "immediate",
                    }
                )
            final_status = str(
                (persisted or {}).get("delivery_status") or ""
            ).strip().lower()
            if final_status not in valid_statuses - {"created"}:
                raise RuntimeError(
                    f"Notification did not reach PENDING state: {article_id_value}"
                )
            return persisted

        try:
            result = self.notifications.update_one(
                {
                    "article_id": article_id_value,
                    "notification_type": "immediate",
                },
                {
                    "$setOnInsert": document,
                    "$set": {
                        "notification_id": notification_id,
                    },
                },
                upsert=True,
            )
            acknowledged = getattr(result, "acknowledged", True)
            if not acknowledged:
                raise RuntimeError("MongoDB did not acknowledge notification persistence")
            persisted = ensure_pending(
                self.notifications.find_one(
                    {
                        "article_id": article_id_value,
                        "notification_type": "immediate",
                    }
                )
            )
            inserted = persisted is not None and (
                getattr(result, "upserted_id", None) is not None
                or getattr(result, "matched_count", 0) == 0
            )
            return persisted or document, bool(inserted)
        except DuplicateKeyError:
            persisted = self.notifications.find_one(
                {
                    "article_id": article_id_value,
                    "notification_type": "immediate",
                }
            )
            return ensure_pending(persisted), False

    def reserve_notification(
        self,
        article_id_value: str,
        notification_type: str = "immediate",
        max_attempts: int = 5,
        lease_seconds: int = 600,
    ) -> bool:

        now = utc_now()
        self._fail_exhausted_notification_leases(
            max_attempts=max_attempts,
            now=now,
        )

        try:
            upsert_result = self.notifications.update_one(
                {
                    "article_id": article_id_value,
                    "notification_type": notification_type,
                },
                {
                    "$setOnInsert": {
                        "article_id": article_id_value,
                        "notification_type": notification_type,
                        "delivery_status": "pending",
                        "created_at": now,
                        "notification_id": f"{notification_type}:{article_id_value}",
                        "attempts": 0,
                    }
                },
                upsert=True,
            )
            if not getattr(upsert_result, "acknowledged", True):
                raise RuntimeError("MongoDB did not acknowledge notification claim setup")

        except DuplicateKeyError:
            pass

        claimed = self.notifications.find_one_and_update(
            {
                "article_id": article_id_value,
                "notification_type": notification_type,
                "$and": [
                    {
                        "$or": [
                            {"attempts": {"$exists": False}},
                            {"attempts": {"$lt": max_attempts}},
                        ]
                    },
                    {
                        "$or": [
                            {
                                "delivery_status": {
                                    "$in": ["pending", "failed", "retry_pending"],
                                }
                            },
                            {
                                "$and": [
                                    {
                                        "delivery_status": {
                                            "$in": ["sending", "processing"]
                                        }
                                    },
                                    {
                                        "$or": [
                                            {"lease_until": {"$lte": now}},
                                            {"lease_until": {"$exists": False}},
                                            {"lease_until": None},
                                            {
                                                "lease_until": {
                                                    "$not": {"$type": "date"}
                                                }
                                            },
                                        ]
                                    },
                                ]
                            },
                        ]
                    },
                    {
                        "$or": [
                            {"next_retry_at": {"$exists": False}},
                            {"next_retry_at": None},
                            {"next_retry_at": {"$lte": now}},
                        ]
                    },
                ],
            },
            {
                "$set": {
                    "delivery_status": "processing",
                    "lease_until": now + timedelta(seconds=lease_seconds),
                    "last_attempted_at": now,
                },
                "$inc": {"attempts": 1},
            },
            return_document=ReturnDocument.AFTER,
        )

        return claimed is not None

    def get_notification_attempt_count(
        self,
        article_id_value: str,
        notification_type: str = "immediate",
    ) -> int:
        find_notification = getattr(self.notifications, "find_one", None)
        notification = (
            find_notification(
                {
                    "article_id": article_id_value,
                    "notification_type": notification_type,
                },
                {"attempts": 1},
            )
            if find_notification
            else None
        )
        return int((notification or {}).get("attempts", 0))

    def update_notification(
        self,
        article_id_value: str,
        notification_type: str,
        status: str,
        message_ids=None,
        error: str | None = None,
        max_attempts: int = 5,
    ) -> None:

        now = utc_now()
        find_notification = getattr(self.notifications, "find_one", None)
        notification = (
            find_notification(
                {
                    "article_id": article_id_value,
                    "notification_type": notification_type,
                },
                {"attempts": 1},
            )
            if find_notification
            else None
        )
        attempts = int((notification or {}).get("attempts", 0))
        persisted_status = status
        if status == "failed" and attempts < max_attempts:
            persisted_status = "retry_pending"
        elif status == "failed":
            persisted_status = "failed"
        update = {
            "$set": {
                "delivery_status": persisted_status,
                "sent_at": (
                    now
                    if status == "sent"
                    else None
                ),
                "telegram_message_ids": message_ids or [],
                "telegram_message_id": (
                    message_ids[0]
                    if message_ids
                    else None
                ),
                "updated_at": now,
            },
            "$unset": {
                "lease_until": "",
            },
        }
        if status == "failed":
            update["$set"]["last_error"] = error
            update["$set"]["last_failed_at"] = now
            if persisted_status == "retry_pending":
                base_delay = min(3600, 60 * (2 ** max(0, attempts - 1)))
                delay_seconds = max(1, int(base_delay * random.uniform(0.8, 1.2)))
                update["$set"]["next_retry_at"] = now + timedelta(seconds=delay_seconds)
        elif status == "sent":
            update["$unset"]["last_error"] = ""

        result = self.notifications.update_one(
            {
                "article_id": article_id_value,
                "notification_type": notification_type,
            },
            update,
        )
        if not getattr(result, "acknowledged", True):
            raise RuntimeError("MongoDB did not acknowledge notification status update")
        if (
            hasattr(result, "matched_count")
            and int(result.matched_count) == 0
        ):
            raise RuntimeError(
                f"Notification status update matched no record: {article_id_value}"
            )

        try:
            article_result = self.articles.update_one(
                {
                    "article_id": article_id_value,
                },
                {
                    "$set": {
                        "notification_status": persisted_status,
                        "immediate_notification_status": persisted_status,
                    }
                },
            )
            if not getattr(article_result, "acknowledged", True):
                LOG.error(
                    "[NOTIFICATION] Article status mirror was not acknowledged "
                    "article_id=%s notification_status=%s",
                    article_id_value,
                    persisted_status,
                )
        except Exception as exc:
            LOG.error(
                "[NOTIFICATION] Article status mirror failed article_id=%s "
                "notification_status=%s error=%s",
                article_id_value,
                persisted_status,
                type(exc).__name__,
            )

    # --------------------------------------------------
    # BOT STATE
    # --------------------------------------------------

    def set_state(self, key: str, value) -> None:

        self.bot_state.update_one(
            {"_id": key},
            {
                "$set": {
                    "value": value,
                    "updated_at": utc_now(),
                }
            },
            upsert=True,
        )

    def get_state(self, key: str, default=None):

        doc = self.bot_state.find_one(
            {"_id": key}
        )

        return (
            doc.get("value", default)
            if doc
            else default
        )

    def is_gemini_circuit_open(self) -> bool:
        state = self.get_state("gemini_circuit_state", {})
        if not isinstance(state, dict):
            return False
        open_until = state.get("open_until")
        if isinstance(open_until, str):
            open_until = parse_date(open_until)
        if not isinstance(open_until, datetime):
            return False
        if open_until.tzinfo is None:
            open_until = open_until.replace(tzinfo=utc_now().tzinfo)
        return open_until > utc_now()

    def record_gemini_failure(
        self,
        *,
        threshold: int = 4,
        cooldown_seconds: int = 600,
    ) -> None:
        if threshold < 1 or cooldown_seconds < 1:
            raise ValueError("Circuit threshold and cooldown must be positive")
        now = utc_now()
        state = self.get_state("gemini_circuit_state", {})
        if not isinstance(state, dict):
            state = {}
        open_until = state.get("open_until")
        if isinstance(open_until, str):
            open_until = parse_date(open_until)
        if isinstance(open_until, datetime):
            if open_until.tzinfo is None:
                open_until = open_until.replace(tzinfo=now.tzinfo)
            if open_until > now:
                return
        failures = int(state.get("consecutive_failures", 0) or 0) + 1
        self.set_state(
            "gemini_circuit_state",
            {
                "consecutive_failures": failures,
                "last_failure_at": now,
                "open_until": (
                    now + timedelta(seconds=cooldown_seconds)
                    if failures >= threshold
                    else None
                ),
            },
        )

    def reset_gemini_circuit(self) -> None:
        self.set_state(
            "gemini_circuit_state",
            {
                "consecutive_failures": 0,
                "last_success_at": utc_now(),
                "open_until": None,
            },
        )

    def reserve_telegram_update(self, update_id: int) -> bool:
        try:
            self.telegram_updates.insert_one(
                {
                    "_id": str(update_id),
                    "created_at": utc_now(),
                }
            )
        except DuplicateKeyError:
            return False
        return True

    def remove_telegram_update(self, update_id: int) -> None:
        self.telegram_updates.delete_one({"_id": str(update_id)})

    def acquire_execution_lock(
        self,
        key: str,
        lease_seconds: int = EXECUTION_LOCK_LEASE_SECONDS,
        owner_id: str | None = None,
    ) -> str | None:
        if not key:
            raise ValueError("Execution lock key is required")
        if lease_seconds < 1:
            raise ValueError("Execution lock lease must be positive")

        now = utc_now()
        token = uuid4().hex
        lock_id = f"execution_lock:{key}"
        lease_until = now + timedelta(seconds=lease_seconds)
        lock_fields = {
            "lease_token": token,
            "lease_until": lease_until,
            "updated_at": now,
        }
        if owner_id:
            lock_fields["owner_id"] = owner_id
        previous_lock = self.bot_state.find_one({"_id": lock_id}) or {}

        # Reclaim only a lock whose lease is already expired (or a legacy
        # lock without a lease). The conditional update is the ownership gate.
        try:
            expired_lock = self.bot_state.find_one_and_update(
                {
                    "_id": lock_id,
                    "$or": [
                        {"lease_until": {"$lte": now}},
                        {"lease_until": {"$exists": False}},
                    ],
                },
                {"$set": lock_fields},
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            expired_lock = None

        if expired_lock and expired_lock.get("lease_token") == token:
            LOG.warning(
                "Expired execution lock detected key=%s owner_id=%s "
                "expired_lease_until=%s",
                key,
                owner_id,
                previous_lock.get("lease_until"),
            )
            LOG.warning(
                "Recovered expired execution lock key=%s owner_id=%s "
                "new_lease_until=%s",
                key,
                owner_id,
                lease_until,
            )
            return token

        # Create a new lock atomically. Using only _id in this upsert avoids
        # turning a concurrent active lock into a successful upsert attempt.
        try:
            lock = self.bot_state.find_one_and_update(
                {"_id": lock_id},
                {
                    "$setOnInsert": {
                        "_id": lock_id,
                        **lock_fields,
                    }
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            lock = self.bot_state.find_one({"_id": lock_id})

        if lock and lock.get("lease_token") == token:
            LOG.info(
                "Acquired execution lock key=%s owner_id=%s lease_until=%s",
                key,
                owner_id,
                lease_until,
            )
            return token

        # A conflicting insert can race with expiration. Make one final
        # conditional claim attempt; active owners still cannot be displaced.
        try:
            recovered_lock = self.bot_state.find_one_and_update(
                {
                    "_id": lock_id,
                    "$or": [
                        {"lease_until": {"$lte": now}},
                        {"lease_until": {"$exists": False}},
                    ],
                },
                {"$set": lock_fields},
                return_document=ReturnDocument.AFTER,
            )
        except DuplicateKeyError:
            recovered_lock = None
        if recovered_lock and recovered_lock.get("lease_token") == token:
            LOG.warning(
                "Expired execution lock detected key=%s owner_id=%s "
                "expired_lease_until=%s",
                key,
                owner_id,
                previous_lock.get("lease_until"),
            )
            LOG.warning(
                "Recovered expired execution lock key=%s owner_id=%s "
                "new_lease_until=%s",
                key,
                owner_id,
                lease_until,
            )
            return token

        lock = self.bot_state.find_one({"_id": lock_id}) or lock or {}
        current_lease = lock.get("lease_until")
        if isinstance(current_lease, datetime) and current_lease.tzinfo is None:
            current_lease = current_lease.replace(tzinfo=timezone.utc)
        remaining_lease_seconds = (
            max(0, (current_lease - now).total_seconds())
            if isinstance(current_lease, datetime)
            else 0
        )
        LOG.info(
            "Execution lock not acquired key=%s owner_id=%s reason=%s "
            "lease_until=%s remaining_lease_seconds=%.1f",
            key,
            lock.get("owner_id"),
            (
                "another run holds an unexpired lease"
                if remaining_lease_seconds > 0
                else "lock state changed during acquisition"
            ),
            current_lease,
            remaining_lease_seconds,
        )
        return None

    def get_execution_lock_status(self, key: str) -> dict:
        if not key:
            raise ValueError("Execution lock key is required")
        now = utc_now()
        lock = self.bot_state.find_one({"_id": f"execution_lock:{key}"})
        if not lock:
            return {
                "exists": False,
                "active": False,
                "lease_until": None,
                "remaining_lease_seconds": 0.0,
                "owner_id": None,
            }
        lease_until = lock.get("lease_until")
        if isinstance(lease_until, datetime):
            if lease_until.tzinfo is None:
                lease_until = lease_until.replace(tzinfo=timezone.utc)
            else:
                lease_until = lease_until.astimezone(timezone.utc)
        remaining = (
            max(0.0, (lease_until - now).total_seconds())
            if isinstance(lease_until, datetime)
            else 0.0
        )
        return {
            "exists": True,
            "active": remaining > 0,
            "lease_until": lease_until,
            "remaining_lease_seconds": remaining,
            "owner_id": lock.get("owner_id"),
        }

    def renew_execution_lock(
        self,
        key: str,
        token: str,
        lease_seconds: int = EXECUTION_LOCK_LEASE_SECONDS,
    ) -> bool:
        if not key or not token:
            raise ValueError("Execution lock key and token are required")
        if lease_seconds < 1:
            raise ValueError("Execution lock lease must be positive")
        now = utc_now()
        renewed = self.bot_state.find_one_and_update(
            {
                "_id": f"execution_lock:{key}",
                "lease_token": token,
                "lease_until": {"$gt": now},
            },
            {
                "$max": {
                    "lease_until": now + timedelta(seconds=lease_seconds),
                },
                "$set": {
                    "updated_at": now,
                }
            },
            return_document=ReturnDocument.AFTER,
        )
        if renewed and renewed.get("lease_token") == token:
            LOG.info(
                "Renewed execution lock key=%s owner_id=%s lease_until=%s",
                key,
                renewed.get("owner_id"),
                renewed.get("lease_until"),
            )
            return True
        LOG.warning(
            "Execution lock renewal rejected key=%s reason=owner_mismatch_or_expired",
            key,
        )
        return False

    def release_execution_lock(
        self,
        key: str,
        token: str,
        owner_id: str | None = None,
    ) -> None:
        if not key or not token:
            raise ValueError("Execution lock key and token are required")

        query = {
            "_id": f"execution_lock:{key}",
            "lease_token": token,
        }
        if owner_id:
            query["owner_id"] = owner_id
        result = self.bot_state.delete_one(query)
        if getattr(result, "deleted_count", 0):
            LOG.info(
                "Released execution lock key=%s owner_id=%s",
                key,
                owner_id,
            )
        else:
            LOG.warning(
                "Execution lock release skipped key=%s owner_id=%s "
                "reason=owner_mismatch_or_expired",
                key,
                owner_id,
            )

    # --------------------------------------------------
    # DIGESTS
    # --------------------------------------------------

    def reserve_digest(
        self,
        digest_type: str,
        period_key: datetime,
    ) -> bool:

        now = utc_now()

        try:
            self.digests.update_one(
                {
                    "digest_type": digest_type,
                    "period_key": period_key,
                },
                {
                    "$setOnInsert": {
                        "digest_type": digest_type,
                        "period_key": period_key,
                        "delivery_status": "pending",
                        "created_at": now,
                    }
                },
                upsert=True,
            )

        except DuplicateKeyError:
            pass

        claimed = self.digests.find_one_and_update(
            {
                "digest_type": digest_type,
                "period_key": period_key,
                "$or": [
                    {
                        "delivery_status": {
                            "$in": ["pending", "failed"],
                        }
                    },
                    {
                        "delivery_status": "sending",
                        "lease_until": {
                            "$lt": now,
                        },
                    },
                ],
            },
            {
                "$set": {
                    "delivery_status": "sending",
                    "lease_until": now + timedelta(minutes=10),
                }
            },
            return_document=ReturnDocument.AFTER,
        )

        return claimed is not None

    def update_digest(
        self,
        digest_type: str,
        period_key: datetime,
        period_start: datetime,
        period_end: datetime,
        article_ids: list[str],
        status: str,
        text: str = "",
        messages: list[str] | None = None,
        eligible_article_count: int | None = None,
        selected_article_count: int | None = None,
        included_article_count: int | None = None,
        digest_metrics: dict | None = None,
    ) -> None:

        digest_update = {
            "period_start": period_start,
            "period_end": period_end,
            "article_ids": article_ids,
            "delivery_status": status,
            "text": text,
            "generated_at": utc_now(),
        }
        if messages is not None:
            digest_update["messages"] = messages
        if eligible_article_count is not None:
            digest_update["eligible_article_count"] = eligible_article_count
        if selected_article_count is not None:
            digest_update["selected_article_count"] = selected_article_count
        if included_article_count is not None:
            digest_update["included_article_count"] = included_article_count
        if digest_metrics:
            digest_update.update(digest_metrics)

        self.digests.update_one(
            {
                "digest_type": digest_type,
                "period_key": period_key,
            },
            {
                "$set": digest_update,
                "$unset": {
                    "lease_until": "",
                },
            },
        )

    def record_digest_delivery_attempt(
        self,
        digest_type: str,
        period_key: datetime,
    ) -> int:
        if digest_type not in {"daily", "weekly"}:
            raise ValueError("digest_type must be 'daily' or 'weekly'")
        field = f"{digest_type}_digest_delivery_attempted"
        result = self.digests.update_one(
            {
                "digest_type": digest_type,
                "period_key": period_key,
                "delivery_status": "sending",
            },
            {
                "$inc": {field: 1},
                "$set": {"last_delivery_attempt_at": utc_now()},
            },
        )
        if not getattr(result, "acknowledged", True):
            raise RuntimeError(
                "MongoDB did not acknowledge the digest delivery attempt"
            )
        if int(getattr(result, "matched_count", 0)) != 1:
            raise RuntimeError(
                "Digest delivery attempt was not recorded for the reserved period"
            )
        return int(getattr(result, "modified_count", 0))

    def get_digest(
        self,
        digest_type: str,
        period_key: datetime,
    ) -> dict | None:
        return self.digests.find_one(
            {
                "digest_type": digest_type,
                "period_key": period_key,
            }
        )

    def latest_digest(
        self,
        digest_type: str,
    ) -> dict | None:

        return self.digests.find_one(
            {"digest_type": digest_type},
            sort=[("period_end", DESCENDING)],
        )

    def latest_successful_digest(
        self,
        digest_type: str,
    ) -> dict | None:
        return self.digests.find_one(
            {
                "digest_type": digest_type,
                "delivery_status": "sent",
            },
            sort=[("period_end", DESCENDING)],
        )

    def mark_digest_articles(
        self,
        article_ids: list[str],
        digest_type: str = "daily",
    ) -> int:

        if digest_type not in {"daily", "weekly"}:
            raise ValueError("digest_type must be 'daily' or 'weekly'")
        if not article_ids:
            return 0
        result = self.articles.update_many(
            {
                "article_id": {
                    "$in": article_ids,
                }
            },
            {
                "$set": {
                    f"{digest_type}_digest_status": "sent",
                }
            },
        )
        if not getattr(result, "acknowledged", True):
            raise RuntimeError("MongoDB did not acknowledge digest inclusion")
        return int(getattr(result, "matched_count", 0))

    # --------------------------------------------------
    # SOURCE HEALTH
    # --------------------------------------------------

    def record_source_health(
        self,
        record: dict,
    ) -> None:

        source_id = record["source_id"]

        checked_at = utc_now()
        source_fields = {
            "last_check": checked_at,
            "last_checked_at": checked_at,
            "last_error": record["error"],
            "article_count": record["count"],
            "record_kind": record.get("record_kind", "integration"),
            "source_name": record.get("source_name"),
            "description": record.get("description"),
            "organization_name": record.get(
                "organization_name",
                record.get("source_name"),
            ),
            "official_domain": record.get("official_domain"),
            "category": record.get("category"),
            "supported_categories": record.get(
                "supported_categories",
                [record.get("category")] if record.get("category") else [],
            ),
            "country": record.get("country", "Unknown"),
            "region": record.get("region", "Unknown"),
            "language": record.get("language", "Unknown"),
            "feed_type": record.get("feed_type"),
            "feed_url": record.get("feed_url"),
            "api_endpoint": record.get("api_endpoint"),
            "authentication_required": record.get(
                "authentication_required",
                False,
            ),
            "verification_status": record.get(
                "verification_status",
                "PENDING_VERIFICATION",
            ),
            "verification_method": record.get("verification_method"),
            "source_url": record.get("source_url"),
            "source_type": record.get("source_type"),
            "source_tier": record.get("source_tier"),
            "enabled": record.get("enabled", True),
            "expected_interval_hours": record.get(
                "expected_interval_hours",
                24,
            ),
            "etag": record.get("etag"),
            "last_modified": record.get("last_modified"),
            "http_status": record.get("status_code"),
            "updated_at": checked_at,
        }
        if record.get("last_published_article_at") is not None:
            source_fields["last_published_article_at"] = record[
                "last_published_article_at"
            ]

        update = {
            "$set": {
                **source_fields,
            },
            "$setOnInsert": {
                "created_at": utc_now(),
            },
        }

        if record["ok"]:
            update["$set"]["consecutive_failures"] = 0
            update["$set"]["last_successful_fetch"] = checked_at
            update["$set"]["last_successful_fetch_at"] = checked_at
            update["$set"]["last_successful_processing"] = utc_now()
        else:
            update["$inc"] = {
                "consecutive_failures": 1,
            }

        self.sources.update_one(
            {"source_id": source_id},
            update,
            upsert=True,
        )

    def get_source_cache(
        self,
        source_id: str,
    ) -> dict:

        return self.sources.find_one(
            {"source_id": source_id},
            {
                "etag": 1,
                "last_modified": 1,
                "last_checked_at": 1,
                "last_successful_fetch_at": 1,
                "last_check": 1,
                "last_successful_fetch": 1,
                "consecutive_failures": 1,
                "next_retry_at": 1,
            },
        ) or {}

    def register_source(self, source: dict) -> None:
        source_id = source["source_id"]
        now = utc_now()
        fields = {
            key: source.get(key)
            for key in (
                "organization_name",
                "description",
                "official_domain",
                "source_url",
                "source_type",
                "supported_categories",
                "category",
                "country",
                "region",
                "language",
                "feed_type",
                "feed_url",
                "api_endpoint",
                "authentication_required",
                "source_tier",
                "verification_status",
                "verification_method",
                "enabled",
                "expected_interval_hours",
            )
        }
        fields.update(
            {
                "source_id": source_id,
                "record_kind": "news_source",
                "registry_status": "configured",
                "source_name": source.get("name") or source["organization_name"],
                "updated_at": now,
            }
        )
        self.sources.update_one(
            {"source_id": source_id},
            {
                "$set": fields,
                "$setOnInsert": {"created_at": now},
            },
            upsert=True,
        )

    def sync_source_registry(self, sources: list[dict]) -> None:
        for source in sources:
            self.register_source(source)
        source_ids = [source["source_id"] for source in sources]
        self.sources.update_many(
            {
                "record_kind": "news_source",
                "source_id": {"$nin": source_ids},
            },
            {
                "$set": {
                    "enabled": False,
                    "registry_status": "retired",
                    "updated_at": utc_now(),
                }
            },
        )

    def set_source_enabled(
        self,
        source_id: str,
        source_name: str,
        enabled: bool,
    ) -> None:

        self.sources.update_one(
            {"source_id": source_id},
            {
                "$set": {
                    "source_name": source_name,
                    "enabled": enabled,
                    "configuration_updated_at": utc_now(),
                },
                "$setOnInsert": {
                    "created_at": utc_now(),
                },
            },
            upsert=True,
        )

    def get_source_health(self) -> list[dict]:

        return list(
            self.sources.find(
                {},
                {
                    "source_id": 1,
                    "source_name": 1,
                    "organization_name": 1,
                    "description": 1,
                    "official_domain": 1,
                    "source_url": 1,
                    "source_type": 1,
                    "supported_categories": 1,
                    "category": 1,
                    "country": 1,
                    "region": 1,
                    "language": 1,
                    "feed_type": 1,
                    "feed_url": 1,
                    "api_endpoint": 1,
                    "authentication_required": 1,
                    "source_tier": 1,
                    "verification_status": 1,
                    "verification_method": 1,
                    "registry_status": 1,
                    "last_check": 1,
                    "last_checked_at": 1,
                    "last_successful_fetch": 1,
                    "last_successful_fetch_at": 1,
                    "last_published_article_at": 1,
                    "last_successful_processing": 1,
                    "last_error": 1,
                    "http_status": 1,
                    "article_count": 1,
                    "consecutive_failures": 1,
                    "expected_interval_hours": 1,
                    "updated_at": 1,
                    "enabled": 1,
                },
            ).sort("source_name", ASCENDING).limit(1000)
        )

    def get_registered_sources(self) -> list[dict]:
        cursor = self.sources.find(
            {"record_kind": {"$in": ["news_source", "security_source"]}},
            {
                "source_id": 1,
                "source_name": 1,
                "organization_name": 1,
                "description": 1,
                "official_domain": 1,
                "source_url": 1,
                "source_type": 1,
                "supported_categories": 1,
                "category": 1,
                "country": 1,
                "region": 1,
                "language": 1,
                "feed_type": 1,
                "feed_url": 1,
                "api_endpoint": 1,
                "authentication_required": 1,
                "source_tier": 1,
                "verification_status": 1,
                "verification_method": 1,
                "registry_status": 1,
                "last_check": 1,
                "last_checked_at": 1,
                "last_successful_fetch": 1,
                "last_successful_fetch_at": 1,
                "last_published_article_at": 1,
                "last_error": 1,
                "http_status": 1,
                "article_count": 1,
                "consecutive_failures": 1,
                "expected_interval_hours": 1,
                "enabled": 1,
            },
        )
        cursor = cursor.sort("source_name", ASCENDING)
        if hasattr(cursor, "batch_size"):
            cursor = cursor.batch_size(250)
        return list(cursor)

    # --------------------------------------------------
    # CONNECTION
    # --------------------------------------------------

    def close(self) -> None:
        self.client.close()