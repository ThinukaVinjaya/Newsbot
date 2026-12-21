from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import main


NOW = datetime(2026, 12, 21, 16, 44, tzinfo=timezone.utc)


class DigestDatabase:
    def __init__(self):
        self.article = {
            "article_id": "digest-article-1",
            "title": "Verified technology development",
            "category": "Technology",
            "importance": "MEDIUM",
            "notification_decision": "DIGEST",
            "analysis_status": "analyzed",
            "content_status": "full",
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
        self.digest_updates.append((args, kwargs))

    def mark_digest_articles(self, article_ids, *, digest_type):
        self.marked.append((list(article_ids), digest_type))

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
