from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import main


NOW = datetime(2026, 12, 21, 16, 44, tzinfo=timezone.utc)


class DigestDatabase:
    def __init__(self):
        self.article = {
            "article_id": "digest-article-1",
            "title": "Enterprise technology team documents a verified development",
            "category": "Technology",
            "importance": "MEDIUM",
            "notification_decision": "DIGEST",
            "notification_decision_reason": "relevant_routine_development",
            "analysis_status": "analyzed",
            "content_status": "full",
            "freshness_status": "fresh",
            "description": (
                "The enterprise technology team describes the verified update."
            ),
            "content": (
                "The software platform adds deployment controls, audit logs, "
                "and compatibility for enterprise workloads. "
            ) * 2,
            "english_summary": "A verified English summary.",
            "sinhala_summary": "තහවුරු කළ සිංහල සාරාංශය.",
            "why_it_matters_en": "The development has technical implications.",
            "why_it_matters_si": "මෙම සංවර්ධනයට තාක්ෂණික බලපෑම් ඇත.",
            "published_at": datetime(2026, 12, 21, 14, 30, tzinfo=timezone.utc),
            "original_url": "https://example.com/story",
        }
        self.digest_requests = []
        self.digest_updates = []
        self.marked = []
        self.operations = []
        self.delivery_attempts = []

    def initialize(self):
        pass

    def close(self):
        pass

    def reserve_digest(self, digest_type, period_key):
        self.digest_requests.append((digest_type, period_key))
        return True

    def get_articles_for_period(self, start, end, *, limit, digest_type):
        assert limit == 100
        self.digest_requests.append((digest_type, start, end))
        article = dict(self.article)
        article["published_at"] = start + timedelta(hours=2)
        return [article]

    def get_security_alerts_for_period(self, *_args, **_kwargs):
        return []

    def update_digest(self, *args, **kwargs):
        self.operations.append(("update", args[5]))
        self.digest_updates.append((args, kwargs))

    def record_digest_delivery_attempt(self, digest_type, period_key):
        self.delivery_attempts.append((digest_type, period_key))

    def mark_digest_articles(self, article_ids, *, digest_type):
        self.marked.append((list(article_ids), digest_type))
        self.operations.append(("mark", digest_type))
        return len(article_ids)

    def set_state(self, *_args):
        pass

    def record_source_health(self, *_args):
        pass


class RecordingTelegram:
    def __init__(self, *, fail=False):
        self.messages = []
        self.fail = fail

    def send_html_messages(self, messages):
        if self.fail:
            raise RuntimeError("Telegram unavailable")
        self.messages.extend(messages)
        return [101]


def settings():
    return SimpleNamespace(
        mongodb_uri="mongodb://unused",
        mongodb_database="personal_ai_news",
        article_retention_days=14,
        dedup_retention_days=90,
        telegram_bot_token="unused",
        telegram_chat_id="unused",
        gemini_api_key="",
        gemini_model="",
    )


@pytest.mark.parametrize("digest_type", ["daily", "weekly"])
def test_digest_pipeline_delivers_persisted_digest_articles_by_period(
    monkeypatch,
    digest_type,
):
    database = DigestDatabase()
    database.get_digest_exclusion_counts_for_period = (
        lambda *_args, **_kwargs: {"promotional_or_shopping_content": 2}
    )
    telegram = RecordingTelegram()
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(
        main,
        "MongoDBService",
        lambda *_args, **_kwargs: database,
    )
    monkeypatch.setattr(
        main,
        "TelegramService",
        lambda *_args, **_kwargs: telegram,
    )

    result = main.run_digest(settings(), digest_type)

    assert result["status"] == "succeeded"
    assert result["article_count"] == 1
    assert result["eligible_article_count"] == 1
    assert result["selected_article_count"] == 1
    assert result["included_article_count"] == 1
    assert telegram.messages
    assert database.marked == [(["digest-article-1"], digest_type)]
    assert database.digest_updates[-1][0][5] == "sent"
    assert database.digest_updates[-1][1]["eligible_article_count"] == 1
    assert database.digest_updates[-1][1]["included_article_count"] == 1
    metrics = database.digest_updates[-1][1]["digest_metrics"]
    assert metrics["digest_articles_eligible"] == 1
    assert metrics[f"{digest_type}_digest_articles_selected"] == 1
    assert metrics[f"{digest_type}_digest_articles_sent"] == 1
    assert metrics[f"{digest_type}_digest_articles_included"] == 1
    assert metrics["digest_articles_selected"] == 1
    assert metrics["digest_articles_included"] == 1
    assert metrics[f"{digest_type}_digest_delivery_attempted"] == 1
    assert metrics[f"{digest_type}_digest_delivery_succeeded"] == 1
    assert database.delivery_attempts == [
        (digest_type, main.digest_period(digest_type, NOW)[1])
    ]
    assert metrics["digest_articles_excluded_by_reason"] == {
        "promotional_or_shopping_content": 2
    }
    assert database.operations.index(("update", "sent")) < database.operations.index(
        ("mark", digest_type)
    )


def test_failed_digest_delivery_remains_retryable_without_marking_articles(
    monkeypatch,
):
    database = DigestDatabase()
    telegram = RecordingTelegram(fail=True)
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(
        main,
        "MongoDBService",
        lambda *_args, **_kwargs: database,
    )
    monkeypatch.setattr(
        main,
        "TelegramService",
        lambda *_args, **_kwargs: telegram,
    )

    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        main.run_digest(settings(), "daily")

    assert database.marked == []
    assert database.digest_updates[-1][0][5] == "failed"
    assert database.digest_updates[-1][1]["eligible_article_count"] == 1
    assert database.digest_updates[-1][1]["selected_article_count"] == 1
    assert database.digest_updates[-1][1]["included_article_count"] == 0
    metrics = database.digest_updates[-1][1]["digest_metrics"]
    assert metrics["daily_digest_articles_sent"] == 0
    assert metrics["daily_digest_articles_included"] == 0
    assert metrics["daily_digest_delivery_attempted"] == 1
    assert metrics["daily_digest_delivery_succeeded"] == 0
    assert metrics["digest_articles_selected"] == 1
    assert metrics["digest_articles_included"] == 0
    assert database.delivery_attempts


def test_digest_revalidates_legacy_category_before_selecting_article(monkeypatch):
    database = DigestDatabase()
    database.article.update(
        {
            "title": "The US is supercharging car dependency",
            "category": "AI",
            "description": "A transportation policy analysis.",
            "content": (
                "The article mentions an AI navigation feature, but discusses "
                "highway investment and car dependency."
            ),
        }
    )
    telegram = RecordingTelegram()
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(main, "MongoDBService", lambda *_args, **_kwargs: database)
    monkeypatch.setattr(main, "TelegramService", lambda *_args, **_kwargs: telegram)

    result = main.run_digest(settings(), "daily")

    assert result["eligible_article_count"] == 0
    assert result["digest_articles_excluded_by_reason"][
        "category_subject_mismatch"
    ] == 1
    assert database.marked == [([], "daily")]
    assert result["digest_articles_selected"] == 0


def test_digest_revalidates_legacy_routine_classification(monkeypatch):
    database = DigestDatabase()
    database.article.update(
        {
            "title": "Winter solstice 2026 marks the shortest day of the year",
            "category": "Astronomy & Space",
            "description": (
                "The annual solstice marks the shortest day and longest night."
            ),
            "content": (
                "The seasonal event occurs each year as Earth's axial tilt "
                "changes the amount of daylight."
            ),
        }
    )
    telegram = RecordingTelegram()
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(main, "MongoDBService", lambda *_args, **_kwargs: database)
    monkeypatch.setattr(main, "TelegramService", lambda *_args, **_kwargs: telegram)

    result = main.run_digest(settings(), "daily")

    assert result["eligible_article_count"] == 0
    assert result["digest_articles_excluded_by_reason"][
        "low_value_routine_content"
    ] == 1
    assert database.marked == [([], "daily")]


def test_digest_inclusion_failure_does_not_relabel_delivered_digest_failed(
    monkeypatch,
):
    database = DigestDatabase()
    telegram = RecordingTelegram()

    def fail_marking(*_args, **_kwargs):
        raise RuntimeError("MongoDB inclusion update failed")

    database.mark_digest_articles = fail_marking
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(main, "MongoDBService", lambda *_args, **_kwargs: database)
    monkeypatch.setattr(main, "TelegramService", lambda *_args, **_kwargs: telegram)

    with pytest.raises(RuntimeError, match="inclusion update failed"):
        main.run_digest(settings(), "daily")

    assert telegram.messages
    assert database.digest_updates[-1][0][5] == "sent"
    assert database.digest_updates[-1][1]["included_article_count"] == 0


def test_sent_digest_reconciles_article_inclusion_without_resending(
    monkeypatch,
):
    database = DigestDatabase()
    database.get_digest = lambda *_args: {
        "delivery_status": "sent",
        "article_ids": ["digest-article-1"],
        "period_start": NOW - timedelta(days=1),
        "period_end": NOW,
        "text": "Previously delivered digest",
        "selected_article_count": 1,
        "eligible_article_count": 1,
        "digest_articles_eligible": 1,
        "daily_digest_articles_selected": 1,
        "daily_digest_articles_sent": 1,
        "daily_digest_articles_included": 0,
    }
    telegram = RecordingTelegram()
    monkeypatch.setattr(main, "utc_now", lambda: NOW)
    monkeypatch.setattr(main, "MongoDBService", lambda *_args, **_kwargs: database)
    monkeypatch.setattr(main, "TelegramService", lambda *_args, **_kwargs: telegram)

    result = main.run_digest(settings(), "daily")

    assert result["status"] == "already_processed"
    assert result["included_article_count"] == 1
    assert result["digest_delivery_succeeded"] == 1
    assert result["daily_digest_delivery_succeeded"] == 1
    assert telegram.messages == []
    assert database.marked == [(["digest-article-1"], "daily")]
    assert database.digest_updates[-1][0][5] == "sent"
    assert database.digest_updates[-1][1]["digest_metrics"][
        "daily_digest_delivery_succeeded"
    ] == 1
