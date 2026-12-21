from datetime import datetime, timedelta, timezone

from main import freshness_status, process_article
from utils.date_utils import freshness_reference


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


def test_freshness_does_not_use_first_seen_as_publication_evidence():
    now = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)
    article = {
        "published_at": None,
        "first_seen_at": "2026-12-10T11:00:00+05:30",
    }

    assert freshness_status(article, 48, now) == "undated"
    assert article["published_at"] is None


def test_recent_publication_with_non_utc_offset_is_not_marked_stale():
    assert freshness_status(
        {"published_at": "2026-12-10T07:00:00-05:00"},
        48,
        datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
    ) == "fresh"


def test_freshness_distinguishes_invalid_date_from_missing_date():
    assert freshness_status(
        {"published_at": "not a date"},
        48,
        datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
    ) == "invalid_date"
    assert freshness_status(
        {},
        48,
        datetime(2026, 12, 10, 12, tzinfo=timezone.utc),
    ) == "undated"


def test_freshness_reference_never_falls_back_to_collection_timestamps():
    reference, reference_type = freshness_reference({
        "first_seen_at": "2026-12-10T11:00:00Z",
        "collected_at": "2026-12-10T11:00:00Z",
        "created_at": "2026-12-10T11:00:00Z",
    })
    assert reference is None
    assert reference_type is None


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


def test_article_with_no_trustworthy_timestamp_uses_conservative_unknown_policy():
    class Database:
        saved = None

        def find_similar_articles(self, _article):
            return []

        def save_article(self, article):
            self.saved = dict(article)
            return article, True

    class Gemini:
        def analyze(self, *_args):
            raise AssertionError("Unknown-date items must not be sent as breaking alerts")

    database = Database()
    article = {
        "title": "Article without a date",
        "url": "https://example.com/unknown-date",
        "publisher": "Example",
        "category": "Technology",
        "source_tier": 2,
        "source_type": "rss",
        "content": "Source material without any trustworthy timestamp. " * 4,
        "published_at": "invalid",
    }

    assert process_article(article, database, Gemini(), 48) is False
    assert database.saved["freshness_status"] == "invalid_date"
    assert database.saved["notification_status"] == "invalid_date"
    assert database.saved["notification_decision"] == "SKIP"
    assert database.saved["published_at"] is None
