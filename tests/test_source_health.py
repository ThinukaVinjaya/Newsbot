from datetime import datetime, timedelta, timezone

from services.source_health_service import collect_all
from services.source_health_service import source_coverage_report, source_health_status


def test_source_failure_is_isolated_from_other_feed_results(monkeypatch):
    def fake_collect(source):
        if source["name"] == "broken":
            raise RuntimeError("feed is unavailable")
        return [{"title": "collected"}]

    monkeypatch.setattr("services.source_health_service.collect_feed", fake_collect)
    articles, health = collect_all([
        {"name": "broken", "source_url": "https://broken.example/feed"},
        {"name": "healthy", "source_url": "https://healthy.example/feed"},
    ])
    assert articles == [{"title": "collected"}]
    assert {item["source_name"]: item["ok"] for item in health} == {
        "broken": False,
        "healthy": True,
    }


def test_source_health_states_use_verification_failures_and_fetch_age():
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    verified = {
        "enabled": True,
        "verification_status": "VERIFIED",
        "last_successful_fetch_at": now,
        "expected_interval_hours": 24,
    }

    assert source_health_status(verified, now) == "HEALTHY"
    assert source_health_status(
        {**verified, "consecutive_failures": 1},
        now,
    ) == "DEGRADED"
    assert source_health_status(
        {**verified, "consecutive_failures": 3},
        now,
    ) == "UNAVAILABLE"
    assert source_health_status(
        {
            **verified,
            "last_successful_fetch_at": now - timedelta(days=4),
        },
        now,
    ) == "STALE"
    assert source_health_status(
        {
            **verified,
            "last_published_article_at": now - timedelta(days=4),
        },
        now,
    ) == "STALE"
    assert source_health_status({**verified, "enabled": False}, now) == "DISABLED"
    assert source_health_status(
        {**verified, "verification_status": "PENDING_VERIFICATION"},
        now,
    ) == "PENDING_VERIFICATION"


def test_source_coverage_report_counts_real_registry_metadata():
    now = datetime(2026, 12, 18, tzinfo=timezone.utc)
    report = source_coverage_report(
        [
            {
                "enabled": True,
                "verification_status": "VERIFIED",
                "supported_categories": ["Artificial Intelligence", "Technology"],
                "country": "United States",
                "region": "North America",
                "language": "en",
                "last_successful_fetch_at": now,
            },
            {
                "enabled": False,
                "verification_status": "PENDING_VERIFICATION",
                "category": "Automation",
            },
        ],
        last_global_collection=now,
        new_articles=3,
        duplicates_rejected=2,
        now=now,
    )

    assert report["total_registered"] == 2
    assert report["enabled"] == 1
    assert report["verified"] == 1
    assert report["verified_active"] == 1
    assert report["statuses"]["HEALTHY"] == 1
    assert report["statuses"]["DISABLED"] == 1
    assert report["by_category"]["Artificial Intelligence"] == 1
    assert report["by_category"]["Technology"] == 1
    assert report["by_category"]["Automation & Robotics"] == 0
    assert report["by_country"] == {"United States": 1}
    assert report["new_articles_collected"] == 3
    assert report["duplicate_articles_rejected"] == 2
