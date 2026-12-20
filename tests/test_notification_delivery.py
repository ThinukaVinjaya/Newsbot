import main
from main import deliver_pending_notifications
from services.importance_service import classify_notification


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
        "title": "Technology company releases an upgraded software platform",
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
            "title": f"Technology update {index}",
            "description": "A documented technology update with reliable release information.",
            "content": (
                "The technology platform released a new software update with "
                "documented features and source details."
            ),
            "category": "Technology",
            "source_tier": 1,
            "source_type": "rss",
            "content_status": "partial",
            "published_at": "2026-12-20T20:00:00Z",
            "url": f"https://example.com/technology/update-{index}",
        }
        assert main.process_article(article, Database(), Gemini(), 48) is True

    assert len(persisted) == 8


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
        "published_at": "2026-12-19T07:00:00Z",
        "url": "https://example.com/frontier-model",
    }
    monkeypatch.setattr(main, "_extract_if_needed", lambda value: value)
    database = Database()

    assert main.process_article(article, database, Gemini()) is True
    assert database.saved["notification_decision"] == "IMMEDIATE"
    assert database.saved["immediate_notification_status"] == "pending"
    assert database.saved["daily_digest_status"] == "eligible"
