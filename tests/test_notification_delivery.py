from datetime import timedelta
from types import SimpleNamespace

import main
import pytest
from main import deliver_pending_notifications
from services.importance_service import classify_notification
from services.mongodb_service import MongoDBService
from utils.date_utils import utc_now


class FakeDB:
    def __init__(self):
        self.articles = [
            {"article_id": "one", "title": "Delivered", "importance": "HIGH"},
            {"article_id": "two", "title": "Retry later", "importance": "CRITICAL"},
        ]
        self.statuses = {}
        self.states = {}
        self.attempts = {}

    def get_pending_notifications(self, limit):
        pending = [
            article
            for article in self.articles
            if self.statuses.get(article["article_id"]) != "sent"
            and self.statuses.get(article["article_id"]) != "sending"
        ]
        return pending[:limit]

    def reserve_notification(self, article_id, notification_type):
        self.attempts[article_id] = self.attempts.get(article_id, 0) + 1
        self.statuses[article_id] = "sending"
        return True

    def get_notification_attempt_count(self, article_id, _notification_type):
        return self.attempts.get(article_id, 0)

    def update_notification(
        self,
        article_id,
        notification_type,
        status,
        message_ids=None,
        error=None,
    ):
        self.statuses[article_id] = status

    def get_pending_notification_count(self):
        return sum(status == "failed" for status in self.statuses.values())

    def set_state(self, key, value):
        self.states[key] = value


class FakeTelegram:
    def send_article(self, article):
        if article["article_id"] == "two":
            raise RuntimeError("delivery error")
        return [101]


def test_telegram_metrics_separate_notification_units_from_message_parts():
    totals = main._telegram_delivery_totals(
        general_notifications_sent=1,
        general_messages_sent=3,
        general_message_parts_sent=2,
        general_notifications_failed=3,
        security_incidents_sent=2,
        security_incidents_failed=1,
        security_batches_sent=1,
        security_messages_sent=4,
        security_message_parts_sent=4,
    )

    assert totals["telegram_notifications_sent"] == 3
    assert totals["telegram_messages_sent"] == 7
    assert totals["telegram_message_parts_sent"] == 6
    assert totals["telegram_notifications_failed"] == 4
    assert totals["general_article_notifications_sent"] == 1
    assert totals["general_article_telegram_messages_sent"] == 3
    assert totals["security_incidents_delivered"] == 2
    assert totals["security_telegram_messages_sent"] == 4
    assert totals["security_notification_batches_sent"] == 1


def test_confirmed_telegram_send_is_counted_when_status_persistence_fails():
    class PersistenceFailureDB(FakeDB):
        def update_notification(
            self,
            article_id,
            notification_type,
            status,
            message_ids=None,
            error=None,
        ):
            if status == "sent":
                raise RuntimeError("database unavailable")
            super().update_notification(
                article_id,
                notification_type,
                status,
                message_ids,
                error,
            )

    db = PersistenceFailureDB()
    db.articles = [{"article_id": "one", "title": "Delivered", "importance": "HIGH"}]

    assert deliver_pending_notifications(db, FakeTelegram()) == 0
    assert db.states["last_notification_delivery_messages_sent"] == 1
    assert db.states["last_notification_delivery_failed"] == 1
    assert db.states["last_notification_delivery_state_update_failures"] == 1


def test_notification_failures_are_recorded_and_retried_without_stopping_batch():
    db = FakeDB()
    delivered = deliver_pending_notifications(db, FakeTelegram())
    assert delivered == 1
    assert db.statuses == {"one": "sent", "two": "failed"}
    assert "last_telegram_success" in db.states
    assert db.states["last_notification_delivery_attempts"] == 2
    assert db.states["last_notification_delivery_failed"] == 1
    assert db.states["last_notification_delivery_pending"] == 1


def test_failed_article_notification_is_retried_without_resending_success():
    db = FakeDB()
    deliver_pending_notifications(db, FakeTelegram())

    class Telegram:
        def __init__(self):
            self.sent = []

        def send_article(self, article):
            self.sent.append(article["article_id"])
            return [202]

    telegram = Telegram()
    assert deliver_pending_notifications(db, telegram) == 1
    assert telegram.sent == ["two"]
    assert db.statuses == {"one": "sent", "two": "sent"}
    assert db.states["last_notification_delivery_retried"] == 1


def test_missing_priority_does_not_block_relevant_general_news():
    article = {
        "title": "Technology company releases its new operating system",
        "description": "The company released a new software platform with detailed release notes.",
        "content": (
            "The software platform adds documented developer tools and cloud capabilities "
            "for customers using the service."
        ),
        "category": "Technology",
        "source_tier": 1,
        "content_status": "partial",
        "freshness_status": "fresh",
        "verification_status": "PRIMARY_SOURCE",
    }
    decision = classify_notification(article)
    assert decision["decision"] == "IMMEDIATE"


def test_eight_immediate_classifications_persist_eight_notifications(monkeypatch):
    persisted = []

    class Database:
        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            saved = dict(article)
            saved["article_id"] = f"article-{len(persisted)}"
            return saved, True

        def persist_immediate_notification(self, article):
            notification = {
                "notification_id": f"immediate:{article['article_id']}",
                "article_id": article["article_id"],
                "category": article["category"],
            }
            persisted.append(notification)
            return notification, True

        def set_state(self, *_args):
            pass

    class Gemini:
        def analyze(self, *_args):
            return {
                "importance": "MEDIUM",
                "english_summary": "A relevant software update.",
                "sinhala_summary": "අදාළ මෘදුකාංග යාවත්කාලීනයක්.",
                "why_it_matters_en": "It may affect users.",
                "why_it_matters_si": "එය පරිශීලකයින්ට බලපායි.",
            }

    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)

    for index in range(8):
        article = {
            "title": f"Technology platform releases its new operating system {index}",
            "description": (
                "The company has launched a major operating system release with "
                "documented changes to security, cloud integration, and developer tools. "
            ) * 2,
            "content": (
                "The primary publisher documents a new operating system release and "
                "explains availability, technical changes, and compatibility for users. "
            ) * 3,
            "category": "Technology",
            "source_tier": 1,
            "source_type": "rss",
            "content_status": "partial",
            "published_at": (utc_now() - timedelta(hours=2)).isoformat(),
            "url": f"https://example.com/technology/update-{index}",
        }
        assert main.process_article(article, Database(), Gemini(), 48) is True

    assert len(persisted) == 8


def test_six_persisted_notifications_are_claimed_sent_and_removed_from_pending():
    class Cursor(list):
        def sort(self, *_args, **_kwargs):
            return self

        def limit(self, limit):
            return Cursor(self[:limit])

    class NotificationStore:
        def __init__(self):
            self.documents = {}
            self.last_query = None

        def update_one(self, query, update, upsert=False):
            key = (query["article_id"], query["notification_type"])
            document = self.documents.get(key)
            inserted = document is None and upsert
            if inserted:
                document = dict(update.get("$setOnInsert", {}))
                self.documents[key] = document
            if document is not None:
                document.update(update.get("$set", {}))
                return SimpleNamespace(
                    acknowledged=True,
                    upserted_id=key if inserted else None,
                    matched_count=0 if inserted else 1,
                )
            return SimpleNamespace(acknowledged=True, upserted_id=None, matched_count=0)

        def find_one(self, query, *_args):
            for document in self.documents.values():
                if all(document.get(key) == value for key, value in query.items()):
                    return document
            return None

        def find(self, query):
            self.last_query = query
            now = utc_now()
            return Cursor([
                document
                for document in self.documents.values()
                if document.get("notification_type") == "immediate"
                and document.get("delivery_status") in {"pending", "retry_pending", "failed"}
                and int(document.get("attempts", 0)) < 5
                and (
                    not document.get("next_retry_at")
                    or document["next_retry_at"] <= now
                )
            ])

        def count_documents(self, _query):
            return sum(
                document.get("notification_type") == "immediate"
                and document.get("delivery_status") in {
                    "pending",
                    "retry_pending",
                    "failed",
                }
                and int(document.get("attempts", 0)) < 5
                for document in self.documents.values()
            )

        def find_one_and_update(self, query, update, **_kwargs):
            key = (query["article_id"], query["notification_type"])
            document = self.documents.get(key)
            if (
                document is None
                or document.get("delivery_status") not in {
                    "pending",
                    "retry_pending",
                    "failed",
                }
                or int(document.get("attempts", 0)) >= 5
            ):
                return None
            document.update(update["$set"])
            for field, amount in update.get("$inc", {}).items():
                document[field] = document.get(field, 0) + amount
            return document

    class ArticleStore:
        def __init__(self):
            self.documents = {}

        def find(self, query, *_args):
            article_ids = query["article_id"]["$in"]
            return [
                self.documents[article_id]
                for article_id in article_ids
                if article_id in self.documents
            ]

        def update_one(self, *_args, **_kwargs):
            return SimpleNamespace(acknowledged=True, matched_count=1)

    class Client:
        def __init__(self):
            self.database = {}

        def __getitem__(self, _name):
            return self.database

    client = Client()
    for collection_name in (
        "articles",
        "article_queue",
        "notifications",
        "security_alerts",
        "digests",
        "sources",
        "bot_state",
        "telegram_webhook_updates",
        "dedup_fingerprints",
    ):
        client.database[collection_name] = object()

    service = MongoDBService("", "test", client=client)
    notifications = NotificationStore()
    articles = ArticleStore()
    service.notifications = notifications
    service.articles = articles
    service.set_state = lambda *_args: None
    service.record_source_health = lambda *_args, **_kwargs: None
    for index in range(6):
        article = {
            "article_id": f"article-{index}",
            "category": "Technology",
            "priority": "P3",
            "priority_rank": 0,
            "title": f"News {index}",
        }
        articles.documents[article["article_id"]] = article
        notification, created = service.persist_immediate_notification(article)
        assert notification is not None
        assert created is True

    existing, created = service.persist_immediate_notification(
        articles.documents["article-0"]
    )
    assert existing is not None
    assert created is False
    assert len(notifications.documents) == 6

    pending = service.get_pending_notifications(10)
    assert len(pending) == 6
    assert notifications.last_query["$and"][0] == {
        "notification_type": "immediate"
    }
    assert notifications.last_query["$and"][1]["$or"][0]["delivery_status"]["$in"] == [
        "pending",
        "retry_pending",
        "failed",
    ]

    class Telegram:
        def __init__(self):
            self.sent = []

        def send_article(self, article):
            self.sent.append(article["article_id"])
            return [100 + len(self.sent)]

    telegram = Telegram()
    assert deliver_pending_notifications(service, telegram) == 6
    assert len(telegram.sent) == 6
    assert notifications.documents[("article-0", "immediate")][
        "delivery_status"
    ] == "sent"
    assert notifications.documents[("article-0", "immediate")][
        "telegram_message_ids"
    ] == [101]
    assert all(
        notification["delivery_status"] == "sent"
        for notification in notifications.documents.values()
    )


def test_reclaimed_analyzed_queue_article_reuses_unchanged_stored_analysis(monkeypatch):
    source_content = "Verified source details. " * 20
    existing = {
        "article_id": "stored-article",
        "category": "Astronomy & Space",
        "analysis_status": "analyzed",
        "notification_decision": "IMMEDIATE",
        "content": source_content,
        "analysis_content_hash": main.content_hash({"content": source_content}),
        "english_summary": "A verified astronomy finding.",
        "sinhala_summary": "තහවුරු කළ තාරකා විද්‍යාත්මක සොයාගැනීමක්.",
    }
    monkeypatch.setattr(main, "_extract_if_needed", lambda article: article)

    class Database:
        persisted = []

        def find_similar_articles(self, _article):
            return []

        def get_article_by_id(self, _article_id):
            return existing

        def persist_immediate_notification(self, article):
            record = {
                "notification_id": f"immediate:{article['article_id']}",
                "delivery_status": "pending",
            }
            self.persisted.append(record)
            return record, True

    class Gemini:
        def analyze(self, *_args):
            raise AssertionError("Stored analysis must be reused")

    article = {
        "article_id": "stored-article",
        "url": "https://example.com/stored",
        "title": "A verified astronomy finding",
        "category": "Astronomy & Space",
        "content": source_content,
    }
    database = Database()

    assert main.process_article(article, database, Gemini()) is True
    assert article["notification_persisted"] is True
    assert database.persisted == [{
        "notification_id": "immediate:stored-article",
        "delivery_status": "pending",
    }]


def test_changed_source_content_does_not_reuse_stale_analysis(monkeypatch):
    old_content = "Previously analyzed source details. " * 12
    new_content = "Updated publisher source details. " * 12
    existing = {
        "article_id": "stored-article",
        "category": "Technology",
        "analysis_status": "analyzed",
        "analysis_content_hash": main.content_hash({"content": old_content}),
        "english_summary": "Old summary.",
        "sinhala_summary": "පැරණි සාරාංශය.",
    }
    monkeypatch.setattr(main, "_extract_if_needed", lambda article: article)
    monkeypatch.setattr(main, "verification_status", lambda _article: "PRIMARY_SOURCE")

    class Database:
        def find_similar_articles(self, _article):
            return []

        def get_article_by_id(self, _article_id):
            return existing

        def save_article(self, article):
            return dict(article), True

        def persist_immediate_notification(self, article):
            return {
                "notification_id": f"immediate:{article['article_id']}",
                "category": article["category"],
            }, True

        def set_state(self, *_args):
            pass

    class Gemini:
        calls = 0

        def analyze(self, *_args):
            self.calls += 1
            return {
                "english_summary": "Updated summary.",
                "sinhala_summary": "යාවත්කාලීන සාරාංශය.",
                "why_it_matters_en": "The source changed.",
                "why_it_matters_si": "මූලාශ්‍රය වෙනස් විය.",
            }

    article = {
        "article_id": "stored-article",
        "url": "https://example.com/stored",
        "title": "Technology company releases its new operating system",
        "category": "Technology",
        "source_tier": 1,
        "source_type": "rss",
        "content_status": "partial",
        "published_at": (utc_now() - timedelta(hours=2)).isoformat(),
        "content": new_content,
    }
    gemini = Gemini()

    assert main.process_article(article, Database(), gemini, 48) is True
    assert gemini.calls == 1
    assert article["analysis_content_hash"] == main.content_hash({"content": new_content})


def test_duplicate_is_rejected_before_article_extraction(monkeypatch):
    class Database:
        def find_similar_articles(self, _article):
            return [{
                "article_id": "earlier-article",
                "normalized_url": "https://example.com/repeated",
                "category": "Technology",
                "title": "Repeated technology story",
            }]

    def unexpected_extraction(_article):
        raise AssertionError("Duplicate articles must be rejected before extraction")

    monkeypatch.setattr(main, "_extract_if_needed", unexpected_extraction)
    article = {
        "url": "https://example.com/repeated?utm_source=feed",
        "title": "Repeated technology story",
        "category": "Technology",
    }

    assert main.process_article(article, Database(), object()) is False


def test_stale_pending_article_is_persisted_without_expensive_extraction(monkeypatch):
    class Database:
        def __init__(self):
            self.saved = []

        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            self.saved.append(dict(article))
            return None, True

    def unexpected_extraction(_article):
        raise AssertionError("Stale queue work must not trigger extraction")

    monkeypatch.setattr(main, "_extract_if_needed", unexpected_extraction)
    article = {
        "article_id": "old-queue-item",
        "url": "https://example.com/old",
        "title": "Old robotics story",
        "category": "Automation",
        "published_at": utc_now() - timedelta(days=5),
        "description": "A previously collected robotics development.",
    }
    database = Database()

    assert main.process_article(article, database, object()) is False
    assert len(database.saved) == 1
    assert database.saved[0]["notification_decision"] == "SKIP"
    assert database.saved[0]["notification_decision_reason"] == "article_stale"


@pytest.mark.parametrize("decision", ["DIGEST", "SKIP"])
def test_non_immediate_classifications_do_not_persist_immediate_notifications(
    monkeypatch,
    decision,
):
    class Database:
        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            saved = dict(article)
            saved["article_id"] = "non-immediate"
            return saved, True

        def persist_immediate_notification(self, _article):
            raise AssertionError("Only IMMEDIATE classifications create notifications")

        def set_state(self, *_args):
            pass

    class Gemini:
        def analyze(self, *_args):
            return {
                "importance": "MEDIUM",
                "english_summary": "A verified technology update.",
                "sinhala_summary": "තහවුරු කළ තාක්ෂණික යාවත්කාලීනයක්.",
                "why_it_matters_en": "It may affect users.",
                "why_it_matters_si": "එය පරිශීලකයින්ට බලපායි.",
            }

    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)
    monkeypatch.setattr(
        main,
        "classify_general_news",
        lambda *_args, **_kwargs: {
            "decision": decision,
            "reason": "test decision",
            "content_usefulness": "MEDIUM",
        },
    )
    article = {
        "title": "A documented technology update",
        "description": "Detailed release notes describe a new software platform.",
        "content": (
            "Detailed source information explains the new software platform and "
            "its documented capabilities for current users."
        ),
        "category": "Technology",
        "source_tier": 1,
        "source_type": "rss",
        "content_status": "full",
        "published_at": utc_now(),
        "url": "https://example.com/non-immediate",
    }

    assert main.process_article(article, Database(), Gemini()) is True
    assert article["notification_decision"] == decision


def test_immediate_notification_persistence_errors_are_not_silenced(monkeypatch):
    class Database:
        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            saved = dict(article)
            saved["article_id"] = "persist-failure"
            return saved, True

        def persist_immediate_notification(self, _article):
            raise RuntimeError("notification database write failed")

        def set_state(self, *_args):
            pass

    class Gemini:
        def analyze(self, *_args):
            return {
                "importance": "MEDIUM",
                "english_summary": "A verified technology update.",
                "sinhala_summary": "තහවුරු කළ තාක්ෂණික යාවත්කාලීනයක්.",
                "why_it_matters_en": "It may affect users.",
                "why_it_matters_si": "එය පරිශීලකයින්ට බලපායි.",
            }

    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)
    monkeypatch.setattr(
        main,
        "classify_general_news",
        lambda *_args, **_kwargs: {
            "decision": "SEND_NOW",
            "reason": "test send now",
            "content_usefulness": "HIGH",
        },
    )
    article = {
        "title": "A documented technology update",
        "description": "Detailed release notes describe a new software platform.",
        "content": (
            "Detailed source information explains the new software platform and "
            "its documented capabilities for current users."
        ),
        "category": "Technology",
        "source_tier": 1,
        "source_type": "rss",
        "content_status": "full",
        "published_at": utc_now(),
        "url": "https://example.com/notification-write-failure",
    }

    with pytest.raises(RuntimeError, match="notification database write failed"):
        main.process_article(article, Database(), Gemini())


def test_process_article_queues_eligible_category_major_news(monkeypatch):
    class Database:
        saved = None

        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            self.saved = article.copy()
            return article, True

        def persist_immediate_notification(self, article):
            notification = {
                "notification_id": f"immediate:{article.get('article_id', 'test')}",
                "category": article.get("category"),
            }
            return notification, True

        def set_state(self, *_args):
            pass

    class Gemini:
        def analyze(self, *_args):
            return {
                "importance": "MEDIUM",
                "english_summary": "A verified model release.",
                "sinhala_summary": "තහවුරු කළ ආකෘති නිකුතුවක්.",
                "why_it_matters_en": "It introduces a new capability.",
                "why_it_matters_si": "එය නව හැකියාවක් හඳුන්වා දෙයි.",
            }

    article = {
        "title": "OpenAI launches its new frontier model",
        "description": (
            "The release describes a substantial model with new capabilities, "
            "technical evaluation, and information for users and researchers. "
        ) * 3,
        "content": (
            "The new frontier model has documented capabilities and evaluation "
            "results with implications for developers and researchers. "
        ) * 2,
        "category": "Artificial Intelligence",
        "source_tier": 1,
        "publisher": "OpenAI",
        "source_type": "rss",
        "content_status": "full",
        "published_at": (utc_now() - timedelta(hours=2)).isoformat(),
        "url": "https://example.com/frontier-model",
    }
    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)
    database = Database()

    assert main.process_article(article, database, Gemini()) is True
    assert database.saved["notification_decision"] == "SEND_NOW"
    assert database.saved["immediate_notification_status"] == "pending"
    assert database.saved["daily_digest_status"] == "excluded"
    assert database.saved["weekly_digest_status"] == "excluded"
    assert "priority" not in database.saved
    assert "importance_score" not in database.saved


def test_undated_recently_collected_article_is_excluded_without_inventing_published_at(
    monkeypatch,
):
    class Database:
        saved = None

        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            self.saved = dict(article)
            self.saved["article_id"] = "recent-undated"
            return self.saved, True

        def set_state(self, *_args):
            pass

    class Gemini:
        def analyze(self, *_args):
            return {
                "english_summary": "A verified technology update.",
                "sinhala_summary": "තහවුරු කළ තාක්ෂණික යාවත්කාලීනයක්.",
                "why_it_matters_en": "It may affect users.",
                "why_it_matters_si": "එය පරිශීලකයින්ට බලපායි.",
            }

    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)
    monkeypatch.setattr(main, "verification_status", lambda _article: "PRIMARY_SOURCE")
    monkeypatch.setattr(
        main,
        "classify_general_news",
        lambda *_args, **_kwargs: {
            "decision": "DIGEST",
            "reason": "recently collected, publication date unknown",
            "content_usefulness": "MEDIUM",
        },
    )
    article = {
        "title": "A recent technology update",
        "content": "Detailed source information about the technology update. " * 4,
        "category": "Technology",
        "source_tier": 1,
        "source_type": "rss",
        "first_seen_at": utc_now(),
        "url": "https://example.com/recent-undated",
    }
    database = Database()

    assert main.process_article(article, database, Gemini()) is False
    assert database.saved["freshness_status"] == "undated"
    assert database.saved["analysis_status"] == "excluded"
    assert database.saved.get("published_at") is None
