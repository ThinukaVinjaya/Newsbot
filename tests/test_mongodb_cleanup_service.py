from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services.mongodb_cleanup_service import MongoDBCleanupService


class Cursor(list):
    def limit(self, count):
        return Cursor(self[:count])


def _matches(document, query):
    for key, condition in query.items():
        if key == "$or":
            if not any(_matches(document, clause) for clause in condition):
                return False
            continue
        if key == "$and":
            if not all(_matches(document, clause) for clause in condition):
                return False
            continue
        value = document.get(key)
        if isinstance(condition, dict):
            for operator, expected in condition.items():
                if operator == "$type":
                    if expected == "date" and not isinstance(value, datetime):
                        return False
                elif operator == "$lt":
                    if not isinstance(value, datetime) or not value < expected:
                        return False
                elif operator == "$lte":
                    if not isinstance(value, datetime) or not value <= expected:
                        return False
                elif operator == "$gte":
                    if not isinstance(value, datetime) or not value >= expected:
                        return False
                elif operator == "$gt":
                    if not isinstance(value, datetime) or not value > expected:
                        return False
                elif operator == "$in":
                    if value not in expected:
                        return False
                elif operator == "$nin":
                    if value in expected:
                        return False
                elif operator == "$exists":
                    if (key in document) is not expected:
                        return False
                else:
                    raise AssertionError(f"Unsupported query operator: {operator}")
        elif value != condition:
            return False
    return True


class MemoryCollection:
    def __init__(self, documents=None):
        self.documents = [deepcopy(doc) for doc in documents or []]
        self.fail_find = False

    def find(self, query=None, projection=None):
        if self.fail_find:
            raise RuntimeError("simulated collection outage")
        query = query or {}
        return Cursor(
            deepcopy(doc)
            for doc in self.documents
            if _matches(doc, query)
        )

    def count_documents(self, query):
        return sum(_matches(doc, query) for doc in self.documents)

    def delete_many(self, query):
        retained = [
            doc for doc in self.documents
            if not _matches(doc, query)
        ]
        deleted = len(self.documents) - len(retained)
        self.documents = retained
        return SimpleNamespace(deleted_count=deleted)

    def update_many(self, query, update):
        matched = modified = 0
        for document in self.documents:
            if not _matches(document, query):
                continue
            matched += 1
            document_modified = False
            for key in update.get("$unset", {}):
                if key in document:
                    del document[key]
                    document_modified = True
            if document_modified:
                modified += 1
        return SimpleNamespace(matched_count=matched, modified_count=modified)


class MemoryDatabase:
    def __init__(self, collections=None, allocated_bytes=100_000_000):
        self.collections = {
            name: MemoryCollection(documents)
            for name, documents in (collections or {}).items()
        }
        self.allocated_bytes = allocated_bytes

    def __getitem__(self, name):
        return self.collections.setdefault(name, MemoryCollection())

    def list_collection_names(self):
        return list(self.collections)

    def command(self, command, collection=None, **_kwargs):
        if command == "dbStats":
            return {
                "dataSize": self.allocated_bytes // 2,
                "storageSize": self.allocated_bytes * 3 // 4,
                "indexSize": self.allocated_bytes // 4,
                "objects": sum(
                    len(item.documents) for item in self.collections.values()
                ),
                "collections": len(self.collections),
            }
        if command == "collStats":
            return {
                "size": 1,
                "storageSize": 10,
                "totalIndexSize": 5,
            }
        raise AssertionError(command)


class MemoryClient:
    def __init__(self, fail_ping=False):
        self.admin = SimpleNamespace(
            command=lambda name: self._command(name, fail_ping)
        )

    @staticmethod
    def _command(name, fail_ping):
        if fail_ping:
            raise ConnectionError("simulated MongoDB outage")
        assert name == "ping"


class MemoryDatabaseService:
    def __init__(self, collections=None, fail_ping=False, allocated_bytes=100_000_000):
        self.db = MemoryDatabase(collections, allocated_bytes)
        self.client = MemoryClient(fail_ping)
        self.recorded_fingerprints = []

    def record_article_fingerprint(self, article, *, retained_from=None):
        if not article.get("url") and not article.get("normalized_url"):
            raise ValueError("missing article URL")
        self.recorded_fingerprints.append(
            (article["_id"], retained_from)
        )


def _settings(**overrides):
    values = {
        "article_retention_days": 7,
        "dedup_retention_days": 90,
        "resolved_incident_retention_days": 90,
        "security_alert_retention_days": 90,
        "notification_history_retention_days": 0,
        "digest_history_retention_days": 0,
        "source_health_retention_days": 30,
        "system_log_retention_days": 30,
        "mongodb_storage_limit_mb": 500,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _date(now, days=0, seconds=0):
    return now - timedelta(days=days, seconds=seconds)


def test_cleanup_respects_seven_day_boundary_and_preserves_deduplication():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    collections = {
        "articles": [
            {"_id": "expired", "url": "https://example.com/expired",
             "created_at": _date(now, days=7, seconds=1)},
            {"_id": "boundary", "url": "https://example.com/boundary",
             "created_at": _date(now, days=7)},
            {"_id": "new", "url": "https://example.com/new",
             "created_at": _date(now, days=6)},
            {"_id": "missing-date", "url": "https://example.com/missing"},
            {"_id": "invalid-date", "url": "https://example.com/invalid",
             "created_at": "not-a-date"},
        ],
        "dedup_fingerprints": [
            {"_id": "old-fingerprint", "expires_at": _date(now, seconds=1)},
            {"_id": "boundary-fingerprint", "expires_at": now},
            {"_id": "new-fingerprint", "expires_at": now + timedelta(days=1)},
        ],
    }
    database = MemoryDatabaseService(collections)

    report = MongoDBCleanupService(database, _settings()).run(now=now)

    assert report["success"] is True
    assert report["expired_articles"] == 2
    assert report["deleted_by_collection"]["articles"] == 2
    assert report["deleted_by_collection"]["dedup_fingerprints"] == 2
    assert [doc["_id"] for doc in database.db["articles"].documents] == [
        "new", "missing-date", "invalid-date"
    ]
    assert [doc["_id"] for doc in database.db["dedup_fingerprints"].documents] == [
        "new-fingerprint"
    ]
    assert database.recorded_fingerprints == [
        ("expired", _date(now, days=7, seconds=1)),
        ("boundary", _date(now, days=7)),
    ]


def test_cleanup_removes_only_old_terminal_queue_records():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    database = MemoryDatabaseService({
        "article_queue": [
            {"_id": "processed", "url": "https://example.com/processed",
             "queued_at": _date(now, days=8),
             "processing_status": "PROCESSED",
             "processed_at": _date(now, days=8)},
            {"_id": "failed", "url": "https://example.com/failed",
             "queued_at": _date(now, days=8),
             "processing_status": "FAILED",
             "failed_at": _date(now, days=8)},
            {"_id": "pending", "url": "https://example.com/pending",
             "queued_at": _date(now, days=30),
             "processing_status": "PENDING"},
            {"_id": "retry", "url": "https://example.com/retry",
             "queued_at": _date(now, days=30),
             "processing_status": "RETRY"},
            {"_id": "processing", "url": "https://example.com/processing",
             "queued_at": _date(now, days=30),
             "processing_status": "PROCESSING"},
            {"_id": "recent", "url": "https://example.com/recent",
             "queued_at": _date(now, days=6),
             "processing_status": "PROCESSED",
             "processed_at": _date(now, days=6)},
            {"_id": "missing", "url": "https://example.com/missing"},
        ]
    })

    report = MongoDBCleanupService(database, _settings()).run(now=now)

    assert report["deleted_by_collection"]["article_queue"] == 2
    assert {doc["_id"] for doc in database.db["article_queue"].documents} == {
        "pending", "retry", "processing", "recent", "missing"
    }
    assert database.recorded_fingerprints == [
        ("processed", _date(now, days=8)),
        ("failed", _date(now, days=8)),
    ]


def test_cleanup_dry_run_reports_candidates_without_mutating_data():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    original = {
        "articles": [
            {"_id": "old-article", "url": "https://example.com/old",
             "created_at": _date(now, days=8)},
        ],
        "article_queue": [
            {"_id": "old-pending", "url": "https://example.com/pending",
             "queued_at": _date(now, days=30),
             "processing_status": "PENDING"},
            {"_id": "old-finished", "url": "https://example.com/finished",
             "queued_at": _date(now, days=30),
             "processing_status": "PROCESSED",
             "processed_at": _date(now, days=8)},
        ],
        "notifications": [
            {"_id": "pending", "created_at": _date(now, days=31),
             "delivery_status": "pending"},
            {"_id": "sent", "created_at": _date(now, days=31),
             "delivery_status": "sent"},
        ],
        "digests": [
            {"_id": "old-digest", "digest_type": "daily",
             "created_at": _date(now, days=8), "text": "old summary"},
        ],
    }
    database = MemoryDatabaseService(original)

    report = MongoDBCleanupService(
        database,
        _settings(notification_history_retention_days=30),
    ).run(
        now=now,
        dry_run=True,
    )

    assert report["success"] is True
    assert report["dry_run"] is True
    assert report["deleted_documents"] == 0
    assert report["would_delete_by_collection"]["articles"] == 1
    assert report["would_delete_by_collection"]["article_queue"] == 1
    assert report["would_delete_by_collection"]["notifications"] == 1
    assert report["would_delete_documents"] == 3
    assert report["digest_documents_scrubbed"] == 0
    assert report["would_scrub_digests"] == 0
    assert report["would_delete_digests"] == 0
    assert database.recorded_fingerprints == []
    assert database.db["articles"].documents == original["articles"]
    assert database.db["article_queue"].documents == original["article_queue"]
    assert database.db["notifications"].documents == original["notifications"]
    assert database.db["digests"].documents == original["digests"]


def test_cleanup_preserves_pending_notifications():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    database = MemoryDatabaseService({
        "notifications": [
            {"_id": "pending", "created_at": _date(now, days=31),
             "delivery_status": "pending"},
            {"_id": "retry", "created_at": _date(now, days=31),
             "delivery_status": "RETRY"},
            {"_id": "sent", "created_at": _date(now, days=31),
             "delivery_status": "sent"},
        ]
    })

    report = MongoDBCleanupService(
        database,
        _settings(notification_history_retention_days=30),
    ).run(now=now)

    assert report["deleted_by_collection"]["notifications"] == 1
    assert {item["_id"] for item in database.db["notifications"].documents} == {
        "pending",
        "retry",
    }


def test_cleanup_preserves_unresolved_critical_alerts_and_source_registry():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    collections = {
        "security_alerts": [
            {"_id": "red-unresolved", "severity": "RED",
             "created_at": _date(now, days=120)},
            {"_id": "orange-unresolved", "severity": "ORANGE",
             "created_at": _date(now, days=120)},
            {"_id": "red-resolved-expired", "severity": "RED",
             "resolved_at": _date(now, days=91)},
            {"_id": "red-resolved-boundary", "severity": "RED",
             "resolved_at": _date(now, days=90)},
            {"_id": "blue-expired", "severity": "BLUE",
             "created_at": _date(now, days=91),
             "delivery_status": "SENT"},
            {"_id": "blue-pending", "severity": "BLUE",
             "created_at": _date(now, days=91),
             "delivery_status": "PENDING"},
        ],
        "sources": [
            {"_id": "registry", "record_kind": "news_source",
             "updated_at": _date(now, days=365)},
            {"_id": "security-registry", "record_kind": "security_source",
             "updated_at": _date(now, days=365)},
            {"_id": "health-old", "record_kind": "integration",
             "updated_at": _date(now, days=31)},
            {"_id": "health-current", "record_kind": "integration",
             "updated_at": _date(now, days=29)},
        ],
    }
    database = MemoryDatabaseService(collections)

    report = MongoDBCleanupService(database, _settings()).run(now=now)

    assert report["deleted_by_collection"]["security_alerts"] == 2
    assert {doc["_id"] for doc in database.db["security_alerts"].documents} == {
        "red-unresolved", "orange-unresolved", "blue-expired", "blue-pending"
    }
    assert report["deleted_by_collection"]["sources_integration_health"] == 1
    assert {doc["_id"] for doc in database.db["sources"].documents} == {
        "registry", "security-registry", "health-current"
    }


def test_cleanup_preserves_digest_history_by_default():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    database = MemoryDatabaseService({
        "digests": [
            {"_id": "old-daily", "digest_type": "daily",
             "created_at": _date(now, days=8), "text": "old summary",
             "messages": ["old message"], "article_ids": ["id-1"]},
            {"_id": "current-weekly", "digest_type": "weekly",
             "created_at": _date(now, days=6), "text": "current summary"},
        ]
    })
    cleaner = MongoDBCleanupService(database, _settings())

    first = cleaner.run(now=now)
    second = cleaner.run(now=now)

    old_digest = next(
        item for item in database.db["digests"].documents
        if item["_id"] == "old-daily"
    )
    assert first["digest_documents_scrubbed"] == 0
    assert old_digest["text"] == "old summary"
    assert old_digest["messages"] == ["old message"]
    assert old_digest["article_ids"] == ["id-1"]
    assert second["deleted_documents"] == 0
    assert second["digest_documents_scrubbed"] == 0


def test_cleanup_continues_after_partial_failure_and_reports_failure():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    database = MemoryDatabaseService({
        "articles": [
            {"_id": "old", "url": "https://example.com/old",
             "created_at": _date(now, days=8)}
        ],
        "article_queue": [],
    })
    database.db["article_queue"].fail_find = True

    report = MongoDBCleanupService(database, _settings()).run(now=now)

    assert report["success"] is False
    assert report["deleted_by_collection"]["articles"] == 1
    assert any("article queue failed" in item for item in report["errors"])


def test_cleanup_connection_failure_does_not_mutate_collections():
    now = datetime(2026, 12, 18, 3, tzinfo=timezone.utc)
    database = MemoryDatabaseService(
        {
            "articles": [
                {"_id": "old", "url": "https://example.com/old",
                 "created_at": _date(now, days=8)}
            ]
        },
        fail_ping=True,
    )

    report = MongoDBCleanupService(database, _settings()).run(now=now)

    assert report["success"] is False
    assert report["deleted_documents"] == 0
    assert len(database.db["articles"].documents) == 1


@pytest.mark.parametrize(
    ("allocated_bytes", "expected_warnings"),
    (
        (350_000_000, 1),
        (425_000_000, 2),
        (475_000_000, 3),
    ),
)
def test_cleanup_reports_usage_thresholds_and_storage_caveat(
    allocated_bytes,
    expected_warnings,
):
    database = MemoryDatabaseService(
        {},
        allocated_bytes=allocated_bytes,
    )

    report = MongoDBCleanupService(database, _settings()).run()

    assert len(report["storage_warnings"]) == expected_warnings
    assert "70% warning threshold" in report["storage_warnings"][0]
    if expected_warnings > 1:
        assert "85% warning threshold" in report["storage_warnings"][1]
    if expected_warnings > 2:
        assert "95% warning threshold" in report["storage_warnings"][2]
    assert all(
        item["document_count"] == 0
        for item in report["storage_after"]["largest_collections"]
    )
    assert "does not guarantee immediate release" in report["storage_note"]
