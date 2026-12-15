from datetime import datetime, timedelta, timezone

from main import freshness_status, process_article


def test_freshness_policy_handles_recent_stale_undated_and_future_articles():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    assert freshness_status(
        {"published_at": now - timedelta(hours=12)},
        48,
        now,
    ) == "fresh"
    assert freshness_status(
        {"published_at": now - timedelta(days=3)},
        48,
        now,
    ) == "stale"
    assert freshness_status({}, 48, now) == "undated"
    assert freshness_status(
        {"published_at": now + timedelta(days=1)},
        48,
        now,
    ) == "future_dated"


def test_freshness_policy_parses_iso_date_strings():
    assert freshness_status(
        {"published_at": "2026-12-10T11:00:00Z"},
        48,
        datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
    ) == "fresh"


def test_stale_article_is_persisted_without_calling_gemini_or_becoming_pending():
    class Database:
        saved = None

        def find_similar_articles(self, article):
            return []

        def save_article(self, article):
            self.saved = dict(article)
            return article, True

    class Gemini:
        def analyze(self, *args):
            raise AssertionError("Gemini must not process stale articles")

    database = Database()
    article = {
        "title": "Old research update",
        "url": "https://arxiv.org/abs/2601.01234",
        "publisher": "arXiv",
        "category": "Artificial Intelligence",
        "source_tier": 1,
        "source_type": "arxiv",
        "content_status": "research_abstract",
        "published_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
        "content": "Research abstract with enough details to summarize safely. " * 8,
    }
    assert process_article(article, database, Gemini(), 48) is False
    assert database.saved["freshness_status"] == "stale"
    assert database.saved["notification_status"] == "stale"
