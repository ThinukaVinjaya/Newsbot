from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

from utils.date_utils import utc_now


LOG = logging.getLogger(__name__)


class MongoDBCleanupService:
    BATCH_SIZE = 200
    STORAGE_WARNING_THRESHOLDS = (70, 85, 95)

    def __init__(self, database_service, settings):
        self.database_service = database_service
        self.settings = settings
        self.db = database_service.db

    def _record_error(self, errors: list[str], operation: str, exc: Exception) -> None:
        message = f"{operation} failed ({type(exc).__name__})"
        errors.append(message)
        LOG.error("MongoDB cleanup %s", message)

    def _delete_in_batches(
        self,
        collection,
        query: dict,
        *,
        projection: dict | None = None,
        before_delete=None,
    ) -> int:
        deleted = 0
        while True:
            cursor = collection.find(query, projection or {"_id": 1})
            limit = getattr(cursor, "limit", None)
            if limit:
                cursor = limit(self.BATCH_SIZE)
            documents = list(cursor)[: self.BATCH_SIZE]
            if not documents:
                break

            if before_delete:
                for document in documents:
                    before_delete(document)

            identifiers = [
                document["_id"]
                for document in documents
                if "_id" in document
            ]
            if not identifiers:
                break
            result = collection.delete_many(
                {
                    "$and": [
                        query,
                        {"_id": {"$in": identifiers}},
                    ]
                }
            )
            deleted_in_batch = result.deleted_count
            deleted += deleted_in_batch
            if deleted_in_batch == 0:
                break
        return deleted

    def _run_delete(
        self,
        name: str,
        collection,
        query: dict,
        errors: list[str],
        *,
        projection: dict | None = None,
        before_delete=None,
        count_expired_articles: bool = False,
        dry_run: bool = False,
    ) -> tuple[int, int]:
        try:
            eligible_count = (
                collection.count_documents(query)
                if dry_run or count_expired_articles
                else 0
            )
            if dry_run:
                LOG.info(
                    "MongoDB cleanup %s dry run: would delete %d",
                    name,
                    eligible_count,
                )
                return 0, eligible_count
            deleted = self._delete_in_batches(
                collection,
                query,
                projection=projection,
                before_delete=before_delete,
            )
            LOG.info("MongoDB cleanup %s: deleted %d", name, deleted)
            return deleted, eligible_count
        except Exception as exc:
            self._record_error(errors, name, exc)
            return 0, 0

    def _scrub_digests(
        self,
        cutoff: datetime,
        errors: list[str],
        *,
        dry_run: bool = False,
    ) -> int:
        scrubbed = 0
        for digest_type in ("daily", "weekly"):
            query = {
                "digest_type": digest_type,
                "created_at": {"$type": "date", "$lte": cutoff},
                "$or": [
                    {"text": {"$exists": True}},
                    {"messages": {"$exists": True}},
                ],
            }
            try:
                if dry_run:
                    count = self.db["digests"].count_documents(query)
                    LOG.info(
                        "MongoDB cleanup %s digest dry run: "
                        "would redact %d",
                        digest_type,
                        count,
                    )
                    scrubbed += count
                    continue
                while True:
                    cursor = self.db["digests"].find(
                        query,
                        {"_id": 1},
                    )
                    limit = getattr(cursor, "limit", None)
                    if limit:
                        cursor = limit(self.BATCH_SIZE)
                    documents = list(cursor)[: self.BATCH_SIZE]
                    identifiers = [
                        document["_id"]
                        for document in documents
                        if "_id" in document
                    ]
                    if not identifiers:
                        break
                    result = self.db["digests"].update_many(
                        {"_id": {"$in": identifiers}},
                        {
                            "$unset": {
                                "text": "",
                                "messages": "",
                            }
                        },
                    )
                    scrubbed += result.modified_count
                    if result.matched_count == 0 or result.modified_count == 0:
                        break
            except Exception as exc:
                self._record_error(errors, f"{digest_type} digest redaction", exc)
        LOG.info("MongoDB cleanup digest documents redacted: %d", scrubbed)
        return scrubbed

    def _storage_snapshot(self) -> dict:
        try:
            database_stats = self.db.command("dbStats", scale=1)
            collection_stats = []
            for name in self.db.list_collection_names():
                item = {
                    "name": name,
                    "document_count": self.db[name].count_documents({}),
                }
                try:
                    stats = self.db.command("collStats", name, scale=1)
                    item.update(
                        {
                            "data_bytes": int(stats.get("size", 0)),
                            "allocated_bytes": int(
                                stats.get("storageSize", 0)
                                + stats.get("totalIndexSize", 0)
                            ),
                        }
                    )
                except Exception as exc:
                    item["stats_error"] = type(exc).__name__
                collection_stats.append(item)

            collection_stats.sort(
                key=lambda item: item.get("allocated_bytes", 0),
                reverse=True,
            )
            data_bytes = int(database_stats.get("dataSize", 0))
            allocated_bytes = int(
                database_stats.get("storageSize", 0)
                + database_stats.get("indexSize", 0)
            )
            return {
                "available": True,
                "data_bytes": data_bytes,
                "allocated_bytes": allocated_bytes,
                "document_count": int(database_stats.get("objects", 0)),
                "collection_count": int(
                    database_stats.get("collections", len(collection_stats))
                ),
                "largest_collections": collection_stats[:5],
            }
        except Exception as exc:
            return {
                "available": False,
                "error": type(exc).__name__,
            }

    def _storage_warnings(self, snapshot: dict) -> list[str]:
        if not snapshot.get("available"):
            return []
        limit_bytes = self.settings.mongodb_storage_limit_mb * 1_000_000
        allocated_bytes = snapshot["allocated_bytes"]
        percentage = allocated_bytes / limit_bytes * 100
        warnings = []
        for threshold in self.STORAGE_WARNING_THRESHOLDS:
            if percentage >= threshold:
                message = (
                    f"MongoDB allocated storage is at {percentage:.1f}% "
                    f"of the configured limit ({threshold}% warning threshold)."
                )
                warnings.append(message)
                LOG.warning(message)
        return warnings

    def run(
        self,
        now: datetime | None = None,
        *,
        dry_run: bool = False,
    ) -> dict:
        started = time.perf_counter()
        now = now or utc_now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=utc_now().tzinfo)
        now = now.astimezone(utc_now().tzinfo)
        errors: list[str] = []
        deleted_by_collection = {
            "articles": 0,
            "article_queue": 0,
            "dedup_fingerprints": 0,
            "notifications": 0,
            "security_alerts": 0,
            "sources_integration_health": 0,
            "telegram_webhook_updates": 0,
        }
        would_delete_by_collection = {
            name: 0 for name in deleted_by_collection
        }
        expired_articles = 0
        digest_documents_scrubbed = 0

        try:
            self.database_service.client.admin.command("ping")
        except Exception as exc:
            self._record_error(errors, "MongoDB connectivity check", exc)
            return self._report(
                started,
                now,
                deleted_by_collection,
                expired_articles,
                digest_documents_scrubbed,
                errors,
                {},
                {},
                [],
                dry_run=dry_run,
                would_delete_by_collection=would_delete_by_collection,
            )

        storage_before = self._storage_snapshot()
        article_cutoff = now - timedelta(
            days=self.settings.article_retention_days
        )
        dedup_cutoff = now

        def persist_article_fingerprint(document: dict) -> None:
            timestamp = document.get("created_at") or document.get("queued_at")
            if not isinstance(timestamp, datetime):
                raise ValueError("article has no valid retention timestamp")
            self.database_service.record_article_fingerprint(
                document,
                retained_from=timestamp,
            )

        articles_deleted, article_count = self._run_delete(
            "articles",
            self.db["articles"],
            {
                "created_at": {
                    "$type": "date",
                    "$lte": article_cutoff,
                }
            },
            errors,
            projection={
                "_id": 1,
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
            before_delete=persist_article_fingerprint,
            count_expired_articles=True,
            dry_run=dry_run,
        )
        expired_articles = article_count
        deleted_by_collection["articles"] = articles_deleted
        would_delete_by_collection["articles"] = article_count

        queue_deleted, queue_count = self._run_delete(
            "article queue",
            self.db["article_queue"],
            {
                "$or": [
                    {
                        "processing_status": "PROCESSED",
                        "processed_at": {
                            "$type": "date",
                            "$lte": article_cutoff,
                        },
                    },
                    {
                        "processing_status": "FAILED",
                        "failed_at": {
                            "$type": "date",
                            "$lte": article_cutoff,
                        },
                    },
                ],
            },
            errors,
            projection={
                "_id": 1,
                "article_id": 1,
                "url": 1,
                "original_url": 1,
                "normalized_url": 1,
                "discovery_url": 1,
                "content_hash": 1,
                "title": 1,
                "category": 1,
                "queued_at": 1,
                "processing_status": 1,
                "processed_at": 1,
                "failed_at": 1,
            },
            before_delete=persist_article_fingerprint,
            dry_run=dry_run,
        )
        deleted_by_collection["article_queue"] = queue_deleted
        would_delete_by_collection["article_queue"] = queue_count

        fingerprints_deleted, fingerprint_count = self._run_delete(
            "deduplication fingerprints",
            self.db["dedup_fingerprints"],
            {
                "expires_at": {
                    "$type": "date",
                    "$lte": dedup_cutoff,
                }
            },
            errors,
            dry_run=dry_run,
        )
        deleted_by_collection["dedup_fingerprints"] = fingerprints_deleted
        would_delete_by_collection["dedup_fingerprints"] = fingerprint_count

        notifications_deleted, notification_count = self._run_delete(
            "notifications",
            self.db["notifications"],
            {
                "created_at": {
                    "$type": "date",
                    "$lte": now - timedelta(days=30),
                },
                "delivery_status": {
                    "$nin": [
                        "pending",
                        "sending",
                        "retry",
                        "PENDING",
                        "SENDING",
                        "RETRY",
                    ]
                },
            },
            errors,
            dry_run=dry_run,
        )
        deleted_by_collection["notifications"] = notifications_deleted
        would_delete_by_collection["notifications"] = notification_count

        alert_retention_cutoff = now - timedelta(
            days=self.settings.security_alert_retention_days
        )
        resolved_cutoff = now - timedelta(
            days=self.settings.resolved_incident_retention_days
        )
        alerts_deleted, alert_count = self._run_delete(
            "security alerts",
            self.db["security_alerts"],
            {
                "delivery_status": {
                    "$nin": ["PENDING", "SENDING", "RETRY"]
                },
                "$or": [
                    {
                        "severity": {"$in": ["RED", "ORANGE"]},
                        "resolved_at": {
                            "$type": "date",
                            "$lte": resolved_cutoff,
                        },
                    },
                    {
                        "severity": {"$in": ["BLUE", "GREEN"]},
                        "$or": [
                            {
                                "resolved_at": {
                                    "$type": "date",
                                    "$lte": alert_retention_cutoff,
                                }
                            },
                            {
                                "resolved_at": {"$exists": False},
                                "created_at": {
                                    "$type": "date",
                                    "$lte": alert_retention_cutoff,
                                },
                            },
                        ],
                    },
                ]
            },
            errors,
            dry_run=dry_run,
        )
        deleted_by_collection["security_alerts"] = alerts_deleted
        would_delete_by_collection["security_alerts"] = alert_count

        source_health_deleted, source_health_count = self._run_delete(
            "source health",
            self.db["sources"],
            {
                "record_kind": "integration",
                "updated_at": {
                    "$type": "date",
                    "$lte": now
                    - timedelta(days=self.settings.source_health_retention_days),
                },
            },
            errors,
            dry_run=dry_run,
        )
        deleted_by_collection["sources_integration_health"] = (
            source_health_deleted
        )
        would_delete_by_collection["sources_integration_health"] = (
            source_health_count
        )

        webhook_updates_deleted, webhook_update_count = self._run_delete(
            "Telegram webhook updates",
            self.db["telegram_webhook_updates"],
            {
                "created_at": {
                    "$type": "date",
                    "$lte": now - timedelta(days=7),
                }
            },
            errors,
            dry_run=dry_run,
        )
        deleted_by_collection["telegram_webhook_updates"] = (
            webhook_updates_deleted
        )
        would_delete_by_collection["telegram_webhook_updates"] = (
            webhook_update_count
        )

        digest_count = self._scrub_digests(
            article_cutoff,
            errors,
            dry_run=dry_run,
        )
        digest_documents_scrubbed = 0 if dry_run else digest_count
        storage_after = self._storage_snapshot()
        available_snapshots = [
            snapshot
            for snapshot in (storage_before, storage_after)
            if snapshot.get("available")
        ]
        highest_snapshot = max(
            available_snapshots,
            key=lambda snapshot: snapshot["allocated_bytes"],
            default={},
        )
        warnings = self._storage_warnings(highest_snapshot)
        if not storage_before.get("available"):
            LOG.warning(
                "MongoDB storage statistics unavailable (%s)",
                storage_before.get("error", "unknown error"),
            )
        if not storage_after.get("available"):
            LOG.warning(
                "Post-cleanup MongoDB storage statistics unavailable (%s)",
                storage_after.get("error", "unknown error"),
            )

        return self._report(
            started,
            now,
            deleted_by_collection,
            expired_articles,
            digest_documents_scrubbed,
            errors,
            storage_before,
            storage_after,
            warnings,
            dry_run=dry_run,
            would_delete_by_collection=would_delete_by_collection,
            would_scrub_digests=digest_count if dry_run else 0,
        )

    @staticmethod
    def _report(
        started: float,
        now: datetime,
        deleted_by_collection: dict,
        expired_articles: int,
        digest_documents_scrubbed: int,
        errors: list[str],
        storage_before: dict,
        storage_after: dict,
        warnings: list[str],
        *,
        dry_run: bool = False,
        would_delete_by_collection: dict | None = None,
        would_scrub_digests: int = 0,
    ) -> dict:
        would_delete_by_collection = (
            would_delete_by_collection or {}
        )
        return {
            "success": not errors,
            "dry_run": dry_run,
            "started_at": now.isoformat(),
            "execution_seconds": round(time.perf_counter() - started, 3),
            "expired_articles": expired_articles,
            "deleted_documents": sum(deleted_by_collection.values()),
            "deleted_by_collection": deleted_by_collection,
            "would_delete_documents": sum(
                would_delete_by_collection.values()
            ),
            "would_delete_by_collection": would_delete_by_collection,
            "digest_documents_scrubbed": digest_documents_scrubbed,
            "would_scrub_digests": would_scrub_digests,
            "system_logs_deleted": 0,
            "system_logs_note": "No MongoDB system-error-log collection exists.",
            "storage_before": storage_before,
            "storage_after": storage_after,
            "storage_warnings": warnings,
            "storage_note": (
                "Document deletion does not guarantee immediate release of "
                "allocated MongoDB storage."
            ),
            "errors": errors,
        }
