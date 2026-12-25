from datetime import datetime, timedelta, timezone
from threading import Barrier, Lock, Thread
from types import SimpleNamespace

import pytest

from services.deduplication_service import url_fingerprint
from services.mongodb_service import MongoDBService
from utils.date_utils import utc_now
from utils.url_utils import article_id


class Collection:
    def __init__(self):
        self.indexes = []
        self.existing = {}
        self.documents = []
        self.updates = []
        self.dropped_indexes = []

    def create_index(self, *args, **kwargs):
        self.indexes.append((args, kwargs))

    def index_information(self):
        return self.existing

    def find(self, *_args, **_kwargs):
        return self.documents

    def update_one(self, *args, **kwargs):
        self.updates.append((args, kwargs))
        return SimpleNamespace(upserted_id="fingerprint")

    def drop_index(self, name):
        self.dropped_indexes.append(name)
        del self.existing[name]


class Database:
    def __init__(self):
        self.collections = {}
        self.commands = []

    def __getitem__(self, name):
        self.collections.setdefault(name, Collection())
        return self.collections[name]

    def command(self, *args, **kwargs):
        self.commands.append((args, kwargs))


class Client:
    def __init__(self):
        self.database = Database()

    def __getitem__(self, name):
        return self.database


def test_initialize_installs_ttl_indexes_for_ephemeral_records():
    client = Client()
    service = MongoDBService("", "test", client=client)
    service.initialize()
    article_indexes = client.database.collections["articles"].indexes
    queue_indexes = client.database.collections["article_queue"].indexes
    notification_indexes = client.database.collections["notifications"].indexes
    digest_indexes = client.database.collections["digests"].indexes
    assert any(index[1].get("expireAfterSeconds") == 14 * 86400 for index in article_indexes)
    assert not any(
        index[1].get("expireAfterSeconds") is not None
        for index in notification_indexes
    )
    assert not any(
        index[1].get("expireAfterSeconds") is not None
        for index in digest_indexes
    )
    assert any(index[1].get("unique") and index[0][0] == [("normalized_url", 1)] for index in article_indexes)
    assert any(index[1].get("unique") and index[0][0] == [("discovery_url", 1)] for index in article_indexes)
    assert any(
        index[1].get("unique")
        and index[0][0] == [("article_id", 1), ("notification_type", 1)]
        for index in notification_indexes
    )
    assert any(
        index[1].get("unique")
        and index[0][0] == [("digest_type", 1), ("period_key", 1)]
        for index in digest_indexes
    )
    assert any(index[0][0] == [("content_hash", 1)] and not index[1].get("unique") for index in article_indexes)
    assert any(
        index[1].get("unique")
        and index[0][0] == [("normalized_url", 1)]
        for index in queue_indexes
    )
    assert any(
        index[1].get("expireAfterSeconds") == 14 * 86400
        and index[1].get("partialFilterExpression")
        == {"processing_status": "PROCESSED"}
        for index in queue_indexes
    )
    assert any(
        index[1].get("expireAfterSeconds") == 14 * 86400
        and index[1].get("partialFilterExpression")
        == {"processing_status": "FAILED"}
        for index in queue_indexes
    )
    assert any(
        index[0][0] == [("queued_at", 1)]
        and index[1].get("expireAfterSeconds") is None
        for index in queue_indexes
    )
    assert not any(
        index[0][0] == [("queued_at", 1)]
        and index[1].get("expireAfterSeconds") is not None
        for index in queue_indexes
    )
    assert any(
        index[1].get("expireAfterSeconds") == 0
        for index in client.database.collections["dedup_fingerprints"].indexes
    )
    assert not any(
        index[1].get("expireAfterSeconds") is not None
        for index in client.database.collections["security_alerts"].indexes
    )


def test_initialize_removes_legacy_queue_ttl_and_backfills_fingerprints():
    client = Client()
    queue = client.database["article_queue"]
    queue.existing["queued_at_1"] = {
        "key": [("queued_at", 1)],
        "expireAfterSeconds": 7 * 86400,
    }
    queue.documents = [
        {
            "url": "https://example.com/old-pending",
            "queued_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
        }
    ]

    service = MongoDBService("", "test", client=client)
    service.initialize()

    fingerprints = client.database.collections["dedup_fingerprints"]
    assert queue.dropped_indexes == ["queued_at_1"]
    assert any(
        index[0][0] == [("queued_at", 1)]
        and index[1].get("expireAfterSeconds") is None
        for index in queue.indexes
    )
    assert fingerprints.updates
    assert "$max" not in fingerprints.updates[0][0][1]
    assert fingerprints.updates[0][0][1]["$setOnInsert"]["expires_at"] == (
        datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(days=90)
    )


def test_initialize_removes_unconditional_notification_ttl():
    client = Client()
    notifications = client.database["notifications"]
    notifications.existing["created_at_1"] = {
        "key": [("created_at", 1)],
        "expireAfterSeconds": 30 * 86400,
    }

    service = MongoDBService("", "test", client=client)
    service.initialize()

    assert notifications.dropped_indexes == ["created_at_1"]
    assert any(
        index[0][0] == [("created_at", 1)]
        and index[1].get("expireAfterSeconds") is None
        for index in notifications.indexes
    )


def test_known_url_lookup_includes_publisher_and_discovery_urls():
    class Articles:
        def find(self, query, projection):
            return [{
                "normalized_url": "https://publisher.example/story",
                "discovery_url": "https://news.google.com/rss/articles/id",
            }]

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    known = service.known_article_urls(["https://news.google.com/rss/articles/id"])
    assert known == {
        "https://publisher.example/story",
        "https://news.google.com/rss/articles/id",
    }


def test_known_url_lookup_includes_persisted_queue_entries():
    class Articles:
        def find(self, _query, _projection):
            return []

    class Queue:
        def find(self, query, _projection):
            assert query == {
                "normalized_url": {"$in": ["https://example.com/queued"]}
            }
            return [{"normalized_url": "https://example.com/queued"}]

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    service.article_queue = Queue()
    assert service.known_article_urls(["https://example.com/queued"]) == {
        "https://example.com/queued"
    }


def test_known_url_lookup_uses_persistent_fingerprint_hashes():
    url = "https://example.com/expired-story"

    class Articles:
        def find(self, _query, _projection):
            return []

    class Fingerprints:
        def find(self, query, _projection):
            assert query["$or"][0]["url_hash"]["$in"] == [
                url_fingerprint(url)
            ]
            return [{"url_hash": url_fingerprint(url)}]

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    service.dedup_fingerprints = Fingerprints()

    assert service.known_article_urls([url]) == {url}


def test_fingerprint_storage_keeps_compact_dedup_fields_only():
    class Fingerprints:
        def update_one(self, query, update, upsert):
            self.call = (query, update, upsert)

    service = MongoDBService("", "test", client=Client())
    fingerprints = Fingerprints()
    service.dedup_fingerprints = fingerprints
    queued_at = datetime(2026, 12, 18, tzinfo=timezone.utc)
    article = {
        "url": "https://example.com/story",
        "discovery_url": "https://news.example.com/story",
        "title": "A" * 600,
        "category": "Technology",
        "content": "Article body " * 30,
        "published_at": datetime(2026, 12, 17, tzinfo=timezone.utc),
        "queued_at": queued_at,
    }

    service.record_article_fingerprint(article)

    query, update, upsert = fingerprints.call
    assert query["_id"] == article_id(article["url"])
    assert upsert is True
    assert update["$set"]["url_hash"] == url_fingerprint(article["url"])
    assert len(update["$set"]["title"]) == 512
    assert update["$set"]["published_at"] == article["published_at"]
    assert "content" not in update["$set"]
    assert update["$setOnInsert"]["expires_at"] == queued_at + timedelta(days=90)


def test_similar_article_lookup_queries_category_aliases_and_publication_date():
    class Cursor:
        def sort(self, *_args):
            return self

        def limit(self, _limit):
            return []

    class Articles:
        def find(self, query, projection):
            assert query["category"]["$in"] == ["AI", "Artificial Intelligence"]
            assert projection["published_at"] == 1
            return Cursor()

    class Fingerprints:
        def find(self, query, projection):
            assert query["category"]["$in"] == ["AI", "Artificial Intelligence"]
            assert projection["published_at"] == 1
            return Cursor()

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    service.dedup_fingerprints = Fingerprints()

    assert service.find_similar_articles({"category": "Artificial Intelligence"}) == []


def test_enqueue_articles_persists_all_candidates_idempotently():
    class Queue:
        def __init__(self):
            self.documents = {}

        def update_one(self, query, update, upsert=False):
            normalized = query["normalized_url"]
            if normalized in self.documents:
                return SimpleNamespace(upserted_id=None)
            assert upsert is True
            self.documents[normalized] = update["$setOnInsert"]
            return SimpleNamespace(upserted_id="inserted")

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    articles = [
        {
            "title": "Article one",
            "url": "https://example.com/one",
            "category": "Automation",
            "published_at": utc_now() - timedelta(minutes=10),
        },
        {
            "title": "Article two",
            "url": "https://example.com/two",
            "published_at": utc_now() - timedelta(minutes=10),
        },
    ]

    result = service.enqueue_articles(articles)
    duplicate_result = service.enqueue_articles([articles[0]])

    assert result == {
        "enqueued": 2,
        "inserted": 2,
        "existing": 0,
        "updated": 0,
        "duplicates": 0,
        "rejected": 0,
        "by_category": {
            "Automation & Robotics": {
                "enqueued": 1,
                "updated": 0,
                "existing": 0,
                "duplicates": 0,
                "rejected": 0,
            },
            "Uncategorized": {
                "enqueued": 1,
                "updated": 0,
                "existing": 0,
                "duplicates": 0,
                "rejected": 0,
            },
        },
    }
    assert duplicate_result == {
        "enqueued": 0,
        "inserted": 0,
        "existing": 1,
        "updated": 0,
        "duplicates": 1,
        "rejected": 0,
        "by_category": {
            "Automation & Robotics": {
                "enqueued": 0,
                "updated": 0,
                "existing": 1,
                "duplicates": 1,
                "rejected": 0,
            },
        },
    }
    assert len(service.article_queue.documents) == 2
    assert all(
        document["processing_status"] == "PENDING"
        for document in service.article_queue.documents.values()
    )
    queued_one = service.article_queue.documents["https://example.com/one"]
    assert queued_one["published_at"].tzinfo == timezone.utc
    assert queued_one["freshness_timestamp"] == queued_one["published_at"]
    assert queued_one["freshness_reference_type"] == "publication"
    assert (
        service.article_queue.documents["https://example.com/one"]["category"]
        == "Automation & Robotics"
    )


def test_enqueue_articles_rejects_undated_and_stale_candidates():
    class Queue:
        def update_one(self, *_args, **_kwargs):
            raise AssertionError("Ineligible candidate reached MongoDB insertion")

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    now = utc_now()

    result = service.enqueue_articles([
        {"title": "Undated", "url": "https://example.com/undated"},
        {
            "title": "Old",
            "url": "https://example.com/old",
            "published_at": now - timedelta(days=3),
        },
    ])

    assert result["enqueued"] == 0
    assert result["rejected"] == 2


def test_claim_queue_recovers_expired_leases_and_increments_attempts():
    class Queue:
        def __init__(self):
            self.update_many_calls = []
            self.claim_call = None

        def update_many(self, query, update):
            self.update_many_calls.append((query, update))

        def find_one_and_update(self, query, update, **kwargs):
            self.claim_call = (query, update, kwargs)
            return {
                "article_id": "queued-1",
                "url": "https://example.com/queued",
                "queued_at": datetime(2026, 12, 18, tzinfo=timezone.utc),
                "processing_attempts": 2,
            }

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)

    claimed = service.claim_queued_articles(1, now=now, lease_seconds=60)

    assert claimed[0]["article_id"] == "queued-1"
    assert any(
        update["$set"]["processing_status"] == "FAILED"
        and query["processing_status"] == "PROCESSING"
        for query, update in service.article_queue.update_many_calls
    )
    query, update, kwargs = service.article_queue.claim_call
    eligible_query = query["$and"][0]["$and"][1]
    pending_query = eligible_query["$or"][0]["$and"]
    assert pending_query[0]["processing_status"]["$in"] == [
        "PENDING",
        "RETRY",
        "RETRY_PENDING",
    ]
    assert pending_query[1]["$or"][-1] == {"next_retry_at": None}
    assert kwargs["sort"][0][0] == "freshness_timestamp"
    assert kwargs["sort"][0][1] == -1
    processing_query = eligible_query["$or"][1]["$and"]
    assert processing_query[0] == {"processing_status": "PROCESSING"}
    assert processing_query[1]["$or"][0] == {
        "processing_lease_until": {"$type": "date", "$lte": now}
    }
    assert update["$inc"]["processing_attempts"] == 1
    assert update["$set"]["processing_lease_until"] == now + timedelta(seconds=60)
    assert kwargs["sort"] == [
        ("freshness_timestamp", -1),
        ("published_at", -1),
        ("queued_at", 1),
    ]
    recovery_query = service.article_queue.update_many_calls[1][0]
    assert recovery_query["$or"][1] == {"processing_lease_until": {"$exists": False}}


def test_queue_freshness_query_does_not_let_recent_source_updates_override_publication():
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    freshness_query = MongoDBService._trusted_queue_freshness_query(
        now - timedelta(hours=48),
        now + timedelta(hours=6),
    )

    def matches(document, query):
        for field, condition in query.items():
            if field == "$and":
                if not all(matches(document, clause) for clause in condition):
                    return False
                continue
            if field == "$or":
                if not any(matches(document, clause) for clause in condition):
                    return False
                continue
            value = document.get(field)
            if isinstance(condition, dict):
                for operator, expected in condition.items():
                    if operator == "$exists" and (field in document) != expected:
                        return False
                    if operator == "$type":
                        is_date = isinstance(value, datetime)
                        if (expected == "date") != is_date:
                            return False
                    if operator == "$not":
                        if "$type" in expected and isinstance(value, datetime):
                            return False
                    if operator == "$gte" and (
                        not isinstance(value, datetime) or value < expected
                    ):
                        return False
                    if operator == "$lte" and (
                        not isinstance(value, datetime) or value > expected
                    ):
                        return False
            elif value != condition:
                return False
        return True

    assert not matches(
        {
            "freshness_timestamp": now - timedelta(days=3),
            "published_at": now - timedelta(days=3),
            "source_updated_at": now,
        },
        freshness_query,
    )
    assert not matches(
        {
            "freshness_timestamp": now - timedelta(days=3),
            "published_at": now,
            "source_updated_at": now,
        },
        freshness_query,
    )
    assert matches(
        {
            "published_at": now - timedelta(hours=2),
            "source_updated_at": now - timedelta(days=3),
        },
        freshness_query,
    )
    assert matches(
        {
            "published_at": None,
            "source_updated_at": now - timedelta(hours=2),
        },
        freshness_query,
    )


def test_queue_claims_round_robin_categories_with_rotating_start():
    class Queue:
        def __init__(self):
            self.remaining = {
                category: [{
                    "article_id": category,
                    "url": f"https://example.com/{category}",
                    "category": category,
                    "queued_at": datetime(2026, 12, 18, tzinfo=timezone.utc),
                    "processing_attempts": 0,
                }]
                for category in (
                    "Artificial Intelligence",
                    "Technology",
                    "Automation & Robotics",
                    "Astronomy & Space",
                )
            }
            self.claimed = []

        def update_many(self, *_args, **_kwargs):
            return None

        def find_one_and_update(self, query, _update, **_kwargs):
            category = query.get("category")
            if "$and" in query:
                category = next(
                    (
                        item.get("category")
                        for item in query["$and"]
                        if "category" in item
                    ),
                    None,
                )
            if isinstance(category, dict):
                variants = category.get("$in", [])
                for variant in variants:
                    if variant in self.remaining and self.remaining[variant]:
                        document = self.remaining[variant].pop()
                        self.claimed.append(variant)
                        return document
            elif category and self.remaining.get(category):
                document = self.remaining[category].pop()
                self.claimed.append(category)
                return document
            return None

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()

    claimed = service.claim_queued_articles(4, category_start=2)

    assert [article["category"] for article in claimed] == [
        "Automation & Robotics",
        "Astronomy & Space",
        "Artificial Intelligence",
        "Technology",
    ]


def test_read_only_queue_audit_reconciles_categories_and_reports_recovery_state():
    class Cursor(list):
        def sort(self, field, direction):
            return Cursor(sorted(
                self,
                key=lambda item: item.get(field) or datetime.max.replace(
                    tzinfo=timezone.utc
                ),
                reverse=direction < 0,
            ))

        def limit(self, limit):
            return Cursor(self[:limit])

    def matches(document, query):
        for field, condition in query.items():
            if field == "$and":
                if not all(matches(document, item) for item in condition):
                    return False
            elif field == "$or":
                if not any(matches(document, item) for item in condition):
                    return False
            else:
                value = document.get(field)
                if isinstance(condition, dict):
                    for operator, operand in condition.items():
                        if operator == "$in" and value not in operand:
                            return False
                        if operator == "$nin" and value in operand:
                            return False
                        if operator == "$lte" and (
                            value is None
                            or not isinstance(value, type(operand))
                            or value > operand
                        ):
                            return False
                        if operator == "$lt" and (
                            value is None
                            or not isinstance(value, type(operand))
                            or value >= operand
                        ):
                            return False
                        if operator == "$exists" and (
                            (field in document) is not operand
                        ):
                            return False
                        if operator == "$type" and (
                            operand == "date"
                            and not isinstance(value, datetime)
                        ):
                            return False
                        if operator == "$not" and matches(
                            document, {field: operand}
                        ):
                            return False
                elif value != condition:
                    return False
        return True

    class Queue:
        def __init__(self):
            self.documents = [
                {
                    "category": "AI",
                    "processing_status": "PENDING",
                    "queued_at": datetime(2026, 12, 21, 12, tzinfo=timezone.utc),
                },
                {
                    "category": "misc",
                    "processing_status": "PENDING",
                    "queued_at": datetime(2026, 12, 21, 9, tzinfo=timezone.utc),
                },
                {
                    "category": "Technology",
                    "processing_status": "PROCESSING",
                    "processing_lease_until": datetime(2026, 12, 21, 14, tzinfo=timezone.utc),
                },
                {
                    "category": "Technology",
                    "processing_status": "PROCESSING",
                    "processing_lease_until": "invalid",
                },
                {
                    "category": "Astronomy & Space",
                    "processing_status": "RETRY",
                    "processing_attempts": 1,
                    "next_retry_at": datetime(2026, 12, 21, 14, tzinfo=timezone.utc),
                },
                {
                    "category": "Automation & Robotics",
                    "processing_status": "FAILED",
                },
            ]

        def count_documents(self, query):
            return sum(matches(document, query) for document in self.documents)

        def find(self, query):
            return Cursor(
                document
                for document in self.documents
                if matches(document, query)
            )

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    now = datetime(2026, 12, 21, 15, tzinfo=timezone.utc)

    report = service.get_article_queue_audit(now=now)

    assert report["totals"]["pending"] == 2
    assert report["category_total"]["pending"] == 2
    assert report["category_total"]["processing"] == 2
    assert report["category_total"]["retry"] == 1
    assert report["category_total"]["failed"] == 1
    assert report["oldest_pending_age_seconds"] == 6 * 60 * 60
    assert report["expired_processing_leases"] == 2
    assert report["eligible_for_retry"] == 1


def test_queue_failures_transition_to_retry_then_terminal_failed():
    class Queue:
        def __init__(self):
            self.updates = []

        def update_one(self, query, update):
            self.updates.append((query, update))

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)

    retry_status = service.finish_queued_article(
        "article-1",
        succeeded=False,
        attempts=2,
        error="RuntimeError",
        now=now,
        retry_base_seconds=60,
    )
    failed_status = service.finish_queued_article(
        "article-1",
        succeeded=False,
        attempts=5,
        error="RuntimeError",
        now=now,
    )

    assert retry_status == "RETRY"
    retry_at = service.article_queue.updates[0][1]["$set"]["next_retry_at"]
    assert now + timedelta(seconds=96) <= retry_at <= now + timedelta(seconds=144)
    assert failed_status == "FAILED"
    assert service.article_queue.updates[1][1]["$set"]["failed_at"] == now


def test_gemini_analysis_cache_is_persisted_only_for_claimed_queue_article():
    class Queue:
        def __init__(self):
            self.update = None

        def update_one(self, query, update):
            self.update = (query, update)
            return SimpleNamespace(acknowledged=True, matched_count=1)

    service = MongoDBService("", "test", client=Client())
    service.article_queue = Queue()
    analysis = {"english_summary": "Summary", "sinhala_summary": "සාරාංශය"}

    service.persist_queue_gemini_analysis("article-1", analysis, "source-hash")

    query, update = service.article_queue.update
    assert query == {
        "article_id": "article-1",
        "processing_status": "PROCESSING",
    }
    assert update["$set"]["gemini_analysis_cache"] == analysis
    assert update["$set"]["gemini_analysis_content_hash"] == "source-hash"


def test_security_alert_enqueue_is_idempotent_and_tracks_severity():
    class Alerts:
        def __init__(self):
            self.documents = {}

        def find_one(self, query):
            return self.documents.get(query["alert_id"])

        def update_one(self, query, update, upsert=False):
            alert_id = query["alert_id"]
            if alert_id in self.documents and "$set" in update:
                self.documents[alert_id].update(update["$set"])
                return SimpleNamespace(upserted_id=None)
            if alert_id in self.documents:
                return SimpleNamespace(upserted_id=None)
            assert upsert is True
            self.documents[alert_id] = update["$setOnInsert"]
            return SimpleNamespace(upserted_id=alert_id)

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()
    alerts = [
        {"alert_id": "cve-1", "severity": "RED"},
        {"alert_id": "cve-2", "severity": "ORANGE"},
    ]

    assert service.enqueue_security_alerts(alerts) == {
        "enqueued": 2,
        "duplicates": 0,
        "updated": 0,
        "severity_escalated": 0,
        "suppressed": 0,
        "red": 1,
        "orange": 1,
        "blue": 0,
        "green": 0,
    }
    assert service.enqueue_security_alerts(alerts) == {
        "enqueued": 0,
        "duplicates": 2,
        "updated": 0,
        "severity_escalated": 0,
        "suppressed": 2,
        "red": 0,
        "orange": 0,
        "blue": 0,
        "green": 0,
    }
    assert {
        document["delivery_status"]
        for document in service.security_alerts.documents.values()
    } == {"PENDING"}


def test_security_claim_recovers_missing_leases_and_missing_retry_dates():
    class Alerts:
        def __init__(self):
            self.updates = []
            self.claim_query = None

        def update_many(self, query, update):
            self.updates.append((query, update))
            return SimpleNamespace(acknowledged=True, modified_count=0)

        def find_one_and_update(self, query, _update, **_kwargs):
            self.claim_query = query
            return None

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    assert service.claim_pending_security_alerts(
        1,
        now=now,
        max_attempts=3,
    ) == []

    exhausted_query = service.security_alerts.updates[0][0]
    expired_clause = exhausted_query["$and"][1]["$or"]
    assert {"delivery_lease_until": {"$exists": False}} in expired_clause
    assert {"delivery_lease_until": None} in expired_clause

    claim_query = service.security_alerts.claim_query
    pending_clause = claim_query["$and"][0]["$or"][0]["$and"]
    due_dates = pending_clause[1]["$or"]
    assert {"next_retry_at": {"$exists": False}} in due_dates
    assert {"next_retry_at": None} in due_dates
    assert {"delivery_attempts": {"$exists": False}} in claim_query["$and"][1]["$or"]


def test_releasing_unattempted_security_alerts_restores_claim_attempt():
    class Alerts:
        update = None

        def update_many(self, query, update):
            self.update = (query, update)
            return SimpleNamespace(modified_count=1)

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()

    assert service.release_pending_security_alerts(["unselected"]) == 1

    query, update = service.security_alerts.update
    assert query == {
        "alert_id": {"$in": ["unselected"]},
        "delivery_status": "SENDING",
    }
    assert update["$inc"]["delivery_attempts"] == -1


def test_cisa_evidence_escalates_existing_cvss_alert_without_losing_deduplication():
    class Alerts:
        def __init__(self):
            self.document = {
                "alert_id": "cve-id",
                "severity": "ORANGE",
                "delivery_status": "SENT",
                "delivery_attempts": 1,
                "cisa_known_exploited": False,
                "sources": [
                    {"name": "NVD", "url": "https://nvd.nist.gov/record"}
                ],
            }

        def find_one(self, _query):
            return self.document

        def update_one(self, _query, update):
            self.document.update(update["$set"])

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()
    result = service.enqueue_security_alerts(
        [
            {
                "alert_id": "cve-id",
                "severity": "ORANGE",
                "cisa_known_exploited": True,
                "what_happened": "CISA documents known exploitation.",
                "sources": [
                    {"name": "CISA", "url": "https://www.cisa.gov/kev"}
                ],
            }
        ]
    )

    assert result == {
        "enqueued": 0,
        "duplicates": 1,
        "updated": 1,
        "severity_escalated": 0,
        "suppressed": 0,
        "red": 0,
        "orange": 1,
        "blue": 0,
        "green": 0,
    }
    assert service.security_alerts.document["delivery_status"] == "PENDING"
    assert service.security_alerts.document["cisa_known_exploited"] is True
    assert len(service.security_alerts.document["sources"]) == 2


def test_severity_escalation_and_verified_resolution_are_requeued_as_updates():
    class Alerts:
        def __init__(self):
            self.document = {
                "alert_id": "cve-id",
                "severity": "ORANGE",
                "delivery_status": "SENT",
                "delivery_attempts": 2,
                "delivery_part_index": 3,
                "delivery_parts_total": 3,
                "delivery_message_ids": [11, 12, 13],
                "delivery_batch_id": "old-batch",
                "confidence_status": "CORROBORATED",
                "confidence_basis": "CISA and NIST records corroborate the CVE.",
                "affected_systems": ["Vendor product"],
                "protective_actions": ["Apply the vendor's mitigation."],
                "required_action": "Apply the vendor's mitigation.",
                "sources": [{"url": "https://www.cisa.gov/advisories/example"}],
            }

        def find_one(self, _query):
            return self.document

        def update_one(self, _query, update):
            self.document.update(update["$set"])

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()
    common = {
        "alert_id": "cve-id",
        "sources": [{"url": "https://www.cisa.gov/advisories/example"}],
    }

    escalated = service.enqueue_security_alerts(
        [{
            **common,
            "severity": "RED",
            "active_exploitation_verified": True,
            "active_exploitation_source_id": "cisa",
            "what_happened": "Officially verified active exploitation.",
        }]
    )
    assert escalated["severity_escalated"] == 1
    assert service.security_alerts.document["delivery_status"] == "PENDING"
    assert service.security_alerts.document["delivery_update_kind"] == "severity_escalation"
    assert service.security_alerts.document["delivery_part_index"] == 0
    assert service.security_alerts.document["delivery_message_ids"] == []

    service.enqueue_security_alerts(
        [{
            **common,
            "severity": "BLUE",
            "confidence_status": "VERIFIED",
            "what_happened": "A lower-priority source-only observation.",
            "affected_systems": [],
            "protective_actions": [],
            "required_action": None,
            "sources": [
                {"url": "https://nvd.nist.gov/record"},
            ],
        }]
    )
    assert service.security_alerts.document["severity"] == "RED"
    assert service.security_alerts.document["what_happened"] == (
        "Officially verified active exploitation."
    )
    assert service.security_alerts.document["active_exploitation_verified"] is True
    assert service.security_alerts.document["confidence_status"] == "CORROBORATED"
    assert "CISA and NIST" in service.security_alerts.document["confidence_basis"]
    assert service.security_alerts.document["affected_systems"] == ["Vendor product"]
    assert service.security_alerts.document["protective_actions"] == [
        "Apply the vendor's mitigation."
    ]

    service.security_alerts.document["delivery_status"] = "SENT"
    resolved = service.enqueue_security_alerts(
        [{
            **common,
            "severity": "GREEN",
            "resolved_verified": True,
            "resolution_status": "VERIFIED_RESOLVED",
            "what_changed": "The vendor confirms the fix is available.",
        }]
    )
    assert resolved["updated"] == 1
    assert service.security_alerts.document["delivery_status"] == "PENDING"
    assert service.security_alerts.document["delivery_update_kind"] == "resolution_update"


def test_security_delivery_progress_persists_parts_and_message_ids():
    class Alerts:
        def __init__(self):
            self.document = {
                "alert_id": "alert-1",
                "delivery_status": "SENDING",
            }

        def update_many(self, query, update):
            assert query["alert_id"]["$in"] == ["alert-1"]
            assert query["delivery_status"] == "SENDING"
            self.document.update(update["$set"])
            return SimpleNamespace(matched_count=1)

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()

    matched = service.record_security_alert_progress(
        ["alert-1"],
        batch_id="batch-123",
        next_part_index=2,
        total_parts=3,
        message_ids=[41, 42],
    )

    assert matched == 1
    assert service.security_alerts.document["delivery_part_index"] == 2
    assert service.security_alerts.document["delivery_parts_total"] == 3
    assert service.security_alerts.document["delivery_message_ids"] == [41, 42]


def test_new_incident_update_during_send_is_requeued_even_if_old_send_fails():
    class Alerts:
        def __init__(self):
            self.document = {
                "alert_id": "alert-1",
                "delivery_status": "SENDING",
                "delivery_attempts": 4,
                "delivery_update_pending": True,
            }

        def update_one(self, query, update):
            if query.get("delivery_update_pending") is True:
                self.document.update(update["$set"])
                self.document.pop("delivery_update_pending", None)
                return SimpleNamespace(matched_count=1)
            self.document.update(update["$set"])
            return SimpleNamespace(matched_count=1)

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()

    status = service.finish_security_alert(
        "alert-1",
        succeeded=False,
        attempts=4,
        error="RuntimeError",
    )

    assert status == "PENDING"
    assert service.security_alerts.document["delivery_status"] == "PENDING"
    assert service.security_alerts.document["delivery_attempts"] == 0
    assert service.security_alerts.document["delivery_part_index"] == 0


def test_security_alert_delivery_failure_is_scheduled_for_retry():
    class Alerts:
        update = None

        def update_one(self, query, update):
            self.update = (query, update)

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)

    status = service.finish_security_alert(
        "alert-1",
        succeeded=False,
        attempts=2,
        error="RuntimeError",
        now=now,
        retry_base_seconds=60,
    )

    assert status == "RETRY"
    assert service.security_alerts.update[1]["$set"]["next_retry_at"] == (
        now + timedelta(seconds=120)
    )


def test_gemini_circuit_breaker_persists_failures_and_resets_after_success():
    class State:
        def __init__(self):
            self.values = {}

        def update_one(self, query, update, upsert):
            self.values[query["_id"]] = update["$set"]["value"]

        def find_one(self, query):
            value = self.values.get(query["_id"])
            return {"value": value} if value is not None else None

    service = MongoDBService("", "test", client=Client())
    service.bot_state = State()

    for _ in range(3):
        service.record_gemini_failure()
        assert not service.is_gemini_circuit_open()
    service.record_gemini_failure()
    assert service.is_gemini_circuit_open()
    service.reset_gemini_circuit()
    assert not service.is_gemini_circuit_open()
    assert service.get_state("gemini_circuit_state")["consecutive_failures"] == 0


def test_initialize_migrates_unique_content_hash_index_without_deleting_articles():
    client = Client()
    articles = client.database.collections.setdefault("articles", Collection())
    articles.existing["content_hash_1"] = {
        "key": [("content_hash", 1)],
        "unique": True,
    }
    service = MongoDBService("", "test", client=client)
    service.initialize()
    assert "content_hash_1" not in articles.existing
    assert any(
        index[0][0] == [("content_hash", 1)] and not index[1].get("unique")
        for index in articles.indexes
    )


def test_initialize_backfills_fingerprints_before_reducing_article_ttl(
    monkeypatch,
):
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    monkeypatch.setattr("services.mongodb_service.utc_now", lambda: now)
    client = Client()
    service = MongoDBService("", "test", client=client)
    articles = client.database.collections.get("articles")
    if articles is None:
        articles = client.database["articles"]
    created_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    articles.existing["created_at_1"] = {
        "key": [("created_at", 1)],
        "expireAfterSeconds": 30 * 86400,
    }
    articles.documents = [{
        "_id": "article-doc",
        "url": "https://example.com/old-story",
        "title": "Old story",
        "category": "Technology",
        "created_at": created_at,
    }]

    service.initialize()

    fingerprint_updates = (
        client.database.collections["dedup_fingerprints"].updates
    )
    assert len(fingerprint_updates) == 1
    assert fingerprint_updates[0][1]["upsert"] is True
    assert fingerprint_updates[0][0][1]["$setOnInsert"]["expires_at"] == (
        created_at + timedelta(days=90)
    )
    assert client.database.commands[0][0][:2] == (
        "collMod",
        "articles",
    )


def test_digest_article_query_uses_inclusive_start_and_exclusive_end():
    class Cursor:
        def sort(self, *args):
            return self

        def limit(self, *args):
            return self

        def __iter__(self):
            return iter([])

    class Articles:
        query = None

        def find(self, query):
            self.query = query
            return Cursor()

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    start = datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
    service.get_articles_for_period(start, end)
    assert service.articles.query["notification_decision"] == "DIGEST"
    assert {
        "digest_eligible_at": {"$gte": start, "$lt": end}
    } in service.articles.query["$or"]
    assert any(
        "$and" in clause
        and {"created_at": {"$gte": start, "$lt": end}} in clause["$and"]
        for clause in service.articles.query["$or"]
    )
    service.get_articles_for_period(start, end, digest_type="weekly")
    assert service.articles.query["weekly_digest_status"] == {
        "$nin": ["sent", "SENT"]
    }


@pytest.mark.parametrize(
    ("decision", "expected_status"),
    [("DIGEST", "eligible"), ("SKIP", "excluded"), ("IMMEDIATE", "excluded")],
)
def test_saved_articles_have_explicit_daily_and_weekly_digest_eligibility(
    decision,
    expected_status,
):
    class Articles:
        def insert_one(self, document):
            self.document = document
            return SimpleNamespace(acknowledged=True)

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    service.dedup_fingerprints = SimpleNamespace(
        update_one=lambda *_args, **_kwargs: None
    )

    service.save_article(
        {
            "url": "https://example.com/story",
            "title": "Article",
            "notification_decision": decision,
        }
    )

    assert service.articles.document["daily_digest_status"] == expected_status
    assert service.articles.document["weekly_digest_status"] == expected_status
    assert (
        isinstance(service.articles.document["digest_eligible_at"], datetime)
        if decision == "DIGEST"
        else service.articles.document["digest_eligible_at"] is None
    )


def test_record_digest_delivery_attempt_is_persisted_before_send():
    class Digests:
        update = None

        def update_one(self, query, update):
            self.query = query
            self.update = update
            return SimpleNamespace(
                acknowledged=True,
                matched_count=1,
                modified_count=1,
            )

    service = MongoDBService("", "test", client=Client())
    service.digests = Digests()
    period = datetime(2026, 12, 21, tzinfo=timezone.utc)

    assert service.record_digest_delivery_attempt("daily", period) == 1
    assert service.digests.query == {
        "digest_type": "daily",
        "period_key": period,
        "delivery_status": "sending",
    }
    assert service.digests.update["$inc"] == {
        "daily_digest_delivery_attempted": 1
    }
    assert isinstance(
        service.digests.update["$set"]["last_delivery_attempt_at"],
        datetime,
    )


def test_mark_digest_articles_returns_acknowledged_article_count():
    class Articles:
        def update_many(self, query, update):
            self.query = query
            self.update = update
            return SimpleNamespace(acknowledged=True, matched_count=2)

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()

    assert service.mark_digest_articles(["one", "two"], "weekly") == 2
    assert service.articles.update["$set"] == {"weekly_digest_status": "sent"}


def test_digest_exclusion_metrics_count_decisions_without_reading_notifications():
    class Articles:
        def find(self, query, projection):
            self.query = query
            self.projection = projection
            return [
                {
                    "notification_decision": "SKIP",
                    "notification_decision_reason": "promotional_or_shopping_content",
                },
                {"notification_decision": "IMMEDIATE"},
                {"notification_decision": "DIGEST"},
            ]

    service = MongoDBService("", "test", client=Client())
    service.articles = Articles()
    start = datetime(2026, 12, 21, tzinfo=timezone.utc)
    end = start + timedelta(days=1)

    counts = service.get_digest_exclusion_counts_for_period(
        start,
        end,
        digest_type="daily",
    )

    assert counts == {
        "promotional_or_shopping_content": 1,
        "immediate_classification": 1,
    }
    assert service.articles.projection["notification_decision"] == 1
    assert service.articles.query["$and"][1] == {
        "daily_digest_status": {"$nin": ["sent", "SENT"]}
    }


def test_security_queue_metrics_report_exhausted_pending_without_mutating_records():
    class Alerts:
        def __init__(self):
            self.queries = []

        def count_documents(self, query):
            self.queries.append(query)
            status = query.get("delivery_status")
            if status == "PENDING":
                return 20
            if status == "SENDING":
                return 0
            if status == "RETRY":
                return 0
            if status == "SENT":
                return 13
            if status == "FAILED":
                return 0
            if (
                status == {"$in": ["PENDING", "RETRY"]}
                and query.get("delivery_attempts") == {"$gte": 5}
            ):
                return 20
            if isinstance(query.get("$and"), list):
                return 0
            raise AssertionError(f"Unexpected security metrics query: {query}")

        def update_many(self, *_args, **_kwargs):
            raise AssertionError("Queue metrics must be read-only")

    service = MongoDBService("", "test", client=Client())
    service.security_alerts = Alerts()

    metrics = service.get_security_alert_metrics(
        now=datetime(2026, 12, 21, tzinfo=timezone.utc),
        max_attempts=5,
    )

    assert metrics["pending"] == 20
    assert metrics["sent"] == 13
    assert metrics["exhausted_pending"] == 20
    assert metrics["retry_eligible"] == 0
    assert metrics["expired_processing_leases"] == 0


def test_digest_update_persists_formatted_message_chunks():
    class Digests:
        update = None

        def update_one(self, query, update):
            self.update = (query, update)

    service = MongoDBService("", "test", client=Client())
    service.digests = Digests()
    start = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    messages = ["<b>Daily briefing</b>", "<i>Continued</i>"]

    service.update_digest(
        "daily",
        end,
        start,
        end,
        ["article-1"],
        "sent",
        text="Readable copy",
        messages=messages,
    )

    assert service.digests.update[1]["$set"]["messages"] == messages


def test_pending_notification_count_uses_same_eligibility_filter():
    class Notifications:
        query = None

        def count_documents(self, query):
            self.query = query
            return 7

    service = MongoDBService("", "test", client=Client())
    notifications = Notifications()
    service.notifications = notifications

    assert service.get_pending_notification_count() == 7
    assert "$and" in notifications.query
    assert {"notification_type": "immediate"} in notifications.query["$and"]
    pending_status_clause = {
        "delivery_status": {
            "$in": ["pending", "retry_pending", "failed"]
        }
    }
    assert pending_status_clause in notifications.query["$and"][1]["$or"]


def test_source_registration_upserts_metadata_without_touching_health_fields():
    class Sources:
        update = None

        def update_one(self, query, update, upsert):
            self.update = (query, update, upsert)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    source = {
        "source_id": "nasa",
        "name": "NASA",
        "organization_name": "NASA",
        "official_domain": "nasa.gov",
        "source_url": "https://www.nasa.gov/news/feed/",
        "source_type": "rss",
        "supported_categories": ["Astronomy and Space"],
        "category": "Astronomy and Space",
        "country": "United States",
        "region": "North America",
        "language": "en",
        "feed_type": "rss",
        "feed_url": "https://www.nasa.gov/news/feed/",
        "authentication_required": False,
        "source_tier": 1,
        "verification_status": "VERIFIED",
        "verification_method": "operator_config",
        "enabled": True,
    }

    service.register_source(source)

    query, update, upsert = service.sources.update
    assert query == {"source_id": "nasa"}
    assert upsert is True
    assert update["$set"]["record_kind"] == "news_source"
    assert update["$set"]["verification_method"] == "operator_config"
    assert update["$setOnInsert"]["created_at"]
    assert "last_successful_fetch" not in update["$set"]


def test_source_registry_sync_retires_entries_removed_from_configuration():
    class Sources:
        def __init__(self):
            self.updates = []
            self.retirement = None

        def update_one(self, query, update, upsert):
            self.updates.append((query, update, upsert))

        def update_many(self, query, update):
            self.retirement = (query, update)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    service.sync_source_registry([
        {
            "source_id": "nasa",
            "name": "NASA",
            "organization_name": "NASA",
        }
    ])

    assert service.sources.updates[0][0] == {"source_id": "nasa"}
    query, update = service.sources.retirement
    assert query == {
        "record_kind": "news_source",
        "source_id": {"$nin": ["nasa"]},
    }
    assert update["$set"]["enabled"] is False
    assert update["$set"]["registry_status"] == "retired"


def test_source_health_updates_track_fetch_timestamps_and_keep_last_article_date():
    class Sources:
        update = None

        def update_one(self, query, update, upsert):
            self.update = (query, update, upsert)

    service = MongoDBService("", "test", client=Client())
    service.sources = Sources()
    article_date = datetime(2026, 12, 17, tzinfo=timezone.utc)
    service.record_source_health({
        "source_id": "nasa",
        "source_name": "NASA",
        "record_kind": "news_source",
        "ok": True,
        "count": 2,
        "error": None,
        "last_published_article_at": article_date,
    })

    query, update, upsert = service.sources.update
    fields = update["$set"]
    assert query == {"source_id": "nasa"}
    assert upsert is True
    assert fields["last_checked_at"] == fields["last_check"]
    assert fields["last_successful_fetch_at"] == fields["last_successful_fetch"]
    assert fields["last_published_article_at"] == article_date
    assert fields["consecutive_failures"] == 0


def test_notification_reservation_is_an_atomic_lease_claim():
    class Notifications:
        query = None
        update = None

        def update_one(self, query, update, upsert):
            self.update = update

        def find_one_and_update(self, query, update, return_document):
            self.query = query
            self.claim_update = update
            return {"delivery_status": "sending"}

    service = MongoDBService("", "test", client=Client())
    service.notifications = Notifications()
    assert service.reserve_notification("article-1")
    filters = service.notifications.query["$and"][1]["$or"]
    assert filters[0] == {
        "delivery_status": {
            "$in": ["pending", "failed", "retry_pending"],
        }
    }
    lease_until = service.notifications.claim_update["$set"]["lease_until"]
    expired_processing = filters[1]["$and"]
    assert expired_processing[0]["delivery_status"] == {
        "$in": ["sending", "processing"]
    }
    assert expired_processing[1]["$or"][0]["lease_until"]["$lte"] + timedelta(
        seconds=600
    ) == lease_until
    assert {"lease_until": {"$exists": False}} in expired_processing[1]["$or"]
    assert service.notifications.claim_update["$inc"] == {"attempts": 1}


def test_pending_notification_query_recovers_expired_processing_leases():
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)
    query = MongoDBService._pending_notification_query(now=now)

    expired_processing = query["$and"][1]["$or"][1]["$and"]
    assert expired_processing[0]["delivery_status"] == {
        "$in": ["processing", "sending"]
    }
    assert {"lease_until": {"$lte": now}} in expired_processing[1]["$or"]
    assert {"lease_until": {"$exists": False}} in expired_processing[1]["$or"]


def test_immediate_notification_moves_from_created_to_pending_before_returning():
    class Notifications:
        def __init__(self):
            self.document = None
            self.states = []

        def update_one(self, query, update, upsert=False):
            if self.document is None and upsert:
                self.document = dict(update["$setOnInsert"])
            elif query.get("delivery_status") and (
                self.document.get("delivery_status") != query["delivery_status"]
            ):
                return SimpleNamespace(acknowledged=True, matched_count=0)
            self.document.update(update.get("$set", {}))
            self.states.append(self.document["delivery_status"])
            return SimpleNamespace(
                acknowledged=True,
                upserted_id="new" if upsert else None,
                matched_count=0 if upsert else 1,
            )

        def find_one(self, _query):
            return self.document

    service = MongoDBService("", "test", client=Client())
    notifications = Notifications()
    service.notifications = notifications

    notification, created = service.persist_immediate_notification({
        "article_id": "article-created",
        "category": "Technology",
    })

    assert created is True
    assert notification["delivery_status"] == "pending"
    assert notifications.states == ["created", "pending"]


def test_exhausted_expired_notification_lease_becomes_terminal_failed():
    class Notifications:
        update = None

        def update_many(self, query, update):
            self.query = query
            self.update = update
            return SimpleNamespace(acknowledged=True)

    service = MongoDBService("", "test", client=Client())
    notifications = Notifications()
    service.notifications = notifications
    now = datetime(2026, 12, 21, tzinfo=timezone.utc)

    service._fail_exhausted_notification_leases(now=now)

    assert {"attempts": {"$gte": 5}} in notifications.query["$and"]
    assert notifications.update["$set"]["delivery_status"] == "failed"
    assert "lease_until" in notifications.update["$unset"]


def test_notification_delivery_status_records_errors_without_conflicting_updates():
    class Notifications:
        update = None

        def update_one(self, query, update):
            self.update = update

    class Articles:
        def update_one(self, _query, _update):
            pass

    service = MongoDBService("", "test", client=Client())
    service.notifications = Notifications()
    service.articles = Articles()

    service.update_notification(
        "article-1",
        "immediate",
        "failed",
        error="TelegramError",
    )
    assert service.notifications.update["$set"]["delivery_status"] == "retry_pending"
    assert service.notifications.update["$set"]["next_retry_at"] > datetime.now(
        timezone.utc
    )
    assert service.notifications.update["$set"]["last_error"] == "TelegramError"
    assert "last_error" not in service.notifications.update["$unset"]

    service.update_notification(
        "article-1",
        "immediate",
        "sent",
        [123],
    )
    assert "last_error" not in service.notifications.update["$set"]
    assert service.notifications.update["$unset"]["last_error"] == ""


def test_execution_lock_is_atomic_and_released_only_by_its_owner():
    class Locks:
        def __init__(self):
            self.document = None
            self.queries = []
            self.updates = []
            self.deleted = None

        def find_one_and_update(
            self,
            query,
            update,
            upsert=False,
            return_document=None,
        ):
            self.queries.append(query)
            self.updates.append(update)
            if "$or" in query:
                if self.document is None:
                    return None
                lease_until = self.document.get("lease_until")
                if lease_until is None or lease_until <= query["$or"][0]["lease_until"]["$lte"]:
                    self.document.update(update["$set"])
                    return dict(self.document)
                return None
            assert upsert is True
            if self.document is None:
                self.document = dict(update["$setOnInsert"])
            return dict(self.document)

        def find_one(self, _query):
            return dict(self.document) if self.document else None

        def delete_one(self, query):
            self.deleted = query
            if (
                self.document
                and self.document["_id"] == query["_id"]
                and self.document["lease_token"] == query["lease_token"]
            ):
                self.document = None
                return SimpleNamespace(deleted_count=1)
            return SimpleNamespace(deleted_count=0)

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()

    token = service.acquire_execution_lock("monitor", owner_id="run-A")

    assert token
    assert service.bot_state.queries[0]["_id"] == "execution_lock:monitor"
    assert service.bot_state.queries[0]["$or"] == [
        {"lease_until": {"$lte": service.bot_state.updates[0]["$set"]["updated_at"]}},
        {"lease_until": {"$exists": False}},
    ]
    lease_until = service.bot_state.document["lease_until"]
    assert service.bot_state.document["owner_id"] == "run-A"
    assert lease_until > datetime.now(timezone.utc)
    assert lease_until.tzinfo == timezone.utc

    assert service.acquire_execution_lock("monitor") is None
    assert service.bot_state.document["lease_token"] == token

    service.release_execution_lock("monitor", token)
    assert service.bot_state.deleted == {
        "_id": "execution_lock:monitor",
        "lease_token": token,
    }


def test_execution_lock_reports_an_existing_active_lock():
    class Locks:
        def __init__(self):
            self.document = {
                "_id": "execution_lock:monitor",
                "lease_token": "active-owner",
                "lease_until": datetime.now(timezone.utc) + timedelta(minutes=5),
            }

        def find_one_and_update(self, query, update, **kwargs):
            if "$or" in query:
                return None
            return dict(self.document)

        def find_one(self, _query):
            return dict(self.document)

        def delete_one(self, _query):
            return SimpleNamespace(deleted_count=0)

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()

    assert service.acquire_execution_lock("monitor") is None
    assert service.bot_state.document["lease_token"] == "active-owner"
    service.release_execution_lock("monitor", "not-the-owner")
    assert service.bot_state.document["lease_token"] == "active-owner"


def test_execution_lock_recovers_expired_lease_and_old_owner_cannot_release_it():
    class Locks:
        def __init__(self):
            self.document = {
                "_id": "execution_lock:monitor",
                "lease_token": "old-owner",
                "lease_until": datetime.now(timezone.utc) - timedelta(seconds=1),
            }

        def find_one_and_update(self, query, update, **kwargs):
            if "$or" in query:
                now = query["$or"][0]["lease_until"]["$lte"]
                if self.document["lease_until"] <= now:
                    self.document.update(update["$set"])
                    return dict(self.document)
                return None
            return dict(self.document)

        def find_one(self, _query):
            return dict(self.document)

        def delete_one(self, query):
            if self.document["lease_token"] == query["lease_token"]:
                self.document = None
                return SimpleNamespace(deleted_count=1)
            return SimpleNamespace(deleted_count=0)

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()

    new_token = service.acquire_execution_lock("monitor")

    assert new_token
    assert new_token != "old-owner"
    assert service.bot_state.document["lease_until"].tzinfo == timezone.utc
    service.release_execution_lock("monitor", "old-owner")
    assert service.bot_state.document["lease_token"] == new_token
    service.release_execution_lock("monitor", new_token)
    assert service.bot_state.document is None


def test_execution_lock_renewal_requires_current_owner_and_unexpired_lease():
    class Locks:
        def __init__(self):
            self.document = {
                "_id": "execution_lock:monitor",
                "lease_token": "owner-token",
                "owner_id": "run-1",
                "lease_until": datetime.now(timezone.utc) + timedelta(minutes=1),
            }
            self.queries = []

        def find_one_and_update(self, query, update, **_kwargs):
            self.queries.append(query)
            if (
                self.document["lease_token"] != query["lease_token"]
                or self.document["lease_until"]
                <= query["lease_until"]["$gt"]
            ):
                return None
            self.document["lease_until"] = max(
                self.document["lease_until"],
                update["$max"]["lease_until"],
            )
            self.document.update(update["$set"])
            return dict(self.document)

    service = MongoDBService("", "test", client=Client())
    service.bot_state = Locks()
    before = service.bot_state.document["lease_until"]

    assert service.renew_execution_lock(
        "monitor",
        "owner-token",
        lease_seconds=120,
    )
    assert service.bot_state.document["lease_until"] > before
    assert service.bot_state.document["owner_id"] == "run-1"
    assert not service.renew_execution_lock(
        "monitor",
        "stale-owner",
        lease_seconds=120,
    )
    assert service.bot_state.document["lease_token"] == "owner-token"


def test_concurrent_execution_lock_acquisitions_have_one_winner():
    class AtomicLocks:
        def __init__(self):
            self.document = None
            self.guard = Lock()

        def find_one(self, _query):
            with self.guard:
                return dict(self.document) if self.document else None

        def find_one_and_update(self, query, update, upsert=False, **_kwargs):
            with self.guard:
                if "$or" in query:
                    if not self.document:
                        return None
                    lease_until = self.document.get("lease_until")
                    now = query["$or"][0]["lease_until"]["$lte"]
                    if lease_until is None or lease_until <= now:
                        self.document.update(update["$set"])
                        return dict(self.document)
                    return None
                if upsert and self.document is None:
                    self.document = dict(update["$setOnInsert"])
                return dict(self.document) if self.document else None

    service = MongoDBService("", "test", client=Client())
    service.bot_state = AtomicLocks()
    start = Barrier(3)
    acquired = []

    def attempt(owner_id):
        start.wait()
        acquired.append(
            service.acquire_execution_lock("monitor", owner_id=owner_id)
        )

    workers = [
        Thread(target=attempt, args=("run-A",)),
        Thread(target=attempt, args=("run-B",)),
    ]
    for worker in workers:
        worker.start()
    start.wait()
    for worker in workers:
        worker.join()

    assert sum(token is not None for token in acquired) == 1

