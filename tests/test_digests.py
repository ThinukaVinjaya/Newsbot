from datetime import datetime, timedelta, timezone

import pytest

from reports.digests import build_digest, digest_period


def test_daily_digest_includes_lower_importance_and_bilingual_text():
    text, start, end = build_digest(
        [
            {"importance": "LOW", "title": "Story", "english_summary": "English", "sinhala_summary": "සිංහල", "url": "https://example.com"},
            {
                "importance": "HIGH",
                "title": "Immediate alert",
                "english_summary": "A major verified development.",
                "sinhala_summary": "ප්‍රධාන තහවුරු කළ සංවර්ධනය.",
                "url": "https://example.com/immediate",
            },
        ],
        "daily",
        datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    assert "Story" in text
    assert "සිංහල" in text
    assert "Immediate alert" in text
    assert (end - start).days == 1


def test_weekly_digest_does_not_repeat_immediate_alerts():
    text, _, _ = build_digest(
        [
            {"importance": "CRITICAL", "title": "Already alerted"},
            {"importance": "HIGH", "title": "Already sent"},
            {"importance": "MEDIUM", "title": "Digest story", "english_summary": "English", "sinhala_summary": "සිංහල", "url": "https://example.com"},
        ],
        "weekly",
        datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    assert "Digest story" in text
    assert "Already alerted" not in text
    assert "Already sent" not in text
    assert "WEEKLY INTELLIGENCE REPORT" in text
    assert "Why it matters:" in text


def test_digest_formatters_only_include_classified_digest_articles():
    from reports.daily_digest_formatter import format_daily_digest
    from reports.weekly_digest_formatter import format_weekly_digest

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=7)
    articles = [
        {
            "title": "Digest story",
            "category": "Automation",
            "importance": "LOW",
            "notification_decision": "DIGEST",
            "url": "https://example.com/digest",
        },
        {
            "title": "Skipped story",
            "category": "Automation",
            "importance": "LOW",
            "notification_decision": "SKIP",
            "url": "https://example.com/skipped",
        },
        {
            "title": "Immediate story",
            "category": "Automation",
            "importance": "HIGH",
            "notification_decision": "IMMEDIATE",
            "url": "https://example.com/immediate",
        },
    ]

    daily = format_daily_digest(articles, start, end, filter_by_period=False)
    weekly = format_weekly_digest(articles, start, end)

    assert len(daily.articles) == 1
    assert daily.articles[0]["title"] == "Digest story"
    assert len(weekly.articles) == 1
    assert weekly.articles[0]["title"] == "Digest story"


def test_weekly_digest_formats_html_and_splits_without_duplicate_stories():
    from reports.weekly_digest_formatter import format_weekly_digest

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=7)
    articles = [
        {
            "title": f"Weekly story {index}",
            "category": "Technology",
            "importance": "MEDIUM",
            "importance_score": index,
            "publisher": "Source",
            "english_summary": "A verified summary. " * 20,
            "sinhala_summary": f"සිංහල සාරාංශය {index}",
            "why_it_matters_en": "A supported impact.",
            "url": f"https://example.com/story-{index}",
        }
        for index in range(20)
    ]

    digest = format_weekly_digest(articles, start, end)

    assert len(digest.messages) > 1
    assert "WEEKLY INTELLIGENCE REPORT" in digest.messages[0]
    assert "සිංහල සාරාංශය" in "\n".join(digest.messages)
    assert len(digest.articles) == 20
    assert all(f"Weekly story {index}" in digest.text for index in range(20))
    assert "සිංහල සාරාංශය 16" in digest.text


def test_weekly_digest_includes_cybersecurity_developments_and_bilingual_actions():
    from reports.weekly_digest_formatter import format_weekly_digest

    start = datetime(2026, 12, 1, tzinfo=timezone.utc)
    end = start + timedelta(days=7)
    digest = format_weekly_digest(
        [],
        start,
        end,
        security_events=[{
            "severity": "RED",
            "threat": "Verified security development",
            "english_explanation": "An official source reported an active issue.",
            "sinhala_explanation": "නිල මූලාශ්‍රයක් සක්‍රීය ගැටලුවක් වාර්තා කළේය.",
            "english_actions": "Check the vendor advisory and apply its patch.",
            "sinhala_actions": "වෙළෙන්දාගේ උපදේශනය පරීක්ෂා කර patch එක යොදන්න.",
            "delivery_status": "SENT",
            "sources": [{
                "url": "https://security.example.com/advisory",
            }],
        }],
    )

    assert "Cybersecurity developments: 1" in digest.text
    assert "CYBERSECURITY DEVELOPMENTS" in digest.text
    assert "Previously alerted" in digest.text
    assert "නිල මූලාශ්‍රයක් සක්‍රීය ගැටලුවක් වාර්තා කළේය." in digest.text
    assert "https://security.example.com/advisory" in digest.text


def test_digest_rejects_unknown_period():
    with pytest.raises(ValueError):
        build_digest([], "monthly")


def test_digest_omits_articles_without_valid_source_links():
    text, _, _ = build_digest(
        [
            {"importance": "MEDIUM", "title": "No link", "url": "javascript:alert(1)"},
            {"importance": "LOW", "title": "Has link", "url": "https://example.com/story"},
        ],
        "daily",
        datetime(2026, 12, 10, tzinfo=timezone.utc),
    )
    assert "No link" not in text
    assert "Has link" in text


def test_digest_period_filter_includes_start_and_excludes_end():
    start = datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)
    end = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
    text, actual_start, actual_end = build_digest(
        [
            {"importance": "LOW", "title": "Before", "url": "https://example.com/before",
             "published_at": start - timedelta(seconds=1)},
            {"importance": "LOW", "title": "At start", "url": "https://example.com/start",
             "published_at": start},
            {"importance": "MEDIUM", "title": "At end", "url": "https://example.com/end",
             "published_at": end},
        ],
        "daily",
        period_start=start,
        period_end=end,
    )
    assert actual_start == start
    assert actual_end == end
    assert "At start" in text
    assert "Before" not in text
    assert "At end" not in text


def test_daily_period_uses_previous_completed_colombo_21_hour_boundary():
    start, end = digest_period(
        "daily",
        datetime(2026, 12, 10, 15, 31, tzinfo=timezone.utc),
    )
    assert start == datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)


def test_weekly_period_uses_previous_sunday_22_hour_boundary():
    start, end = digest_period(
        "weekly",
        datetime(2026, 12, 13, 16, 31, tzinfo=timezone.utc),
    )
    assert start == datetime(2026, 12, 6, 16, 30, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 13, 16, 30, tzinfo=timezone.utc)


def test_pre_schedule_run_uses_the_most_recent_completed_period():
    start, end = digest_period(
        "daily",
        datetime(2026, 12, 10, 15, 29, tzinfo=timezone.utc),
    )
    assert start == datetime(2026, 12, 8, 15, 30, tzinfo=timezone.utc)
    assert end == datetime(2026, 12, 9, 15, 30, tzinfo=timezone.utc)

