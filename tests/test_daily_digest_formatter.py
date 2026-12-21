from datetime import datetime, timedelta, timezone

from reports.daily_digest_formatter import format_daily_digest
from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length


START = datetime(2026, 12, 17, 15, 30, tzinfo=timezone.utc)
END = START + timedelta(days=1)


def article(
    title,
    category="Technology",
    *,
    url=None,
    score=3,
    **values,
):
    return {
        "article_id": title,
        "title": title,
        "category": category,
        "importance": "MEDIUM",
        "importance_score": score,
        "publisher": "Collected Source",
        "original_url": url or f"https://example.com/{title.replace(' ', '-')}",
        "published_at": START + timedelta(hours=1),
        "english_summary": f"Source-grounded summary of {title}.",
        "sinhala_summary": f"{title} පිළිබඳ සිංහල සාරාංශය.",
        "why_it_matters_en": f"The development in {title} may affect its field.",
        "key_details": [f"Collected detail about {title}."],
        **values,
    }


def format_articles(articles):
    return format_daily_digest(articles, START, END)


def test_daily_digest_has_required_sections_and_real_category_counts():
    digest = format_articles([
        article(
            "AI story",
            "Artificial Intelligence",
            score=8,
            detailed_explanation_en="This explains the broader reported context.",
            detailed_explanation_si="මෙය වාර්තා කළ පුළුල් පසුබිම පැහැදිලි කරයි.",
            technical_terms=[{
                "term": "model",
                "definition_en": "A simplified representation.",
                "definition_si": "සරල කළ නිරූපණයකි.",
            }],
        ),
        article("Tech story", "Technology", score=7),
        article("Automation story", "Automation", score=6),
        article("Space story", "Astronomy and Space", score=5),
    ])
    text = digest.text
    for section in (
        "NEWSBOT — DAILY NEWS BRIEFING",
        "TODAY'S OVERVIEW",
        "TOP STORIES",
        "සිංහල සාරාංශය",
        "KEY TAKEAWAYS",
        "Your Personal AI News Assistant",
    ):
        assert section in text
    assert "Total new articles: 4" in text
    assert text.count("The development in AI story may affect its field.") == 1
    for category in (
        "AI: 1",
        "Technology: 1",
        "Automation & Robotics: 1",
        "Astronomy & Space: 1",
    ):
        assert category in text
    assert "Cybersecurity developments: 0" in text
    assert "සරල කළ නිරූපණයකි." in text
    assert digest.articles[0]["title"] == "AI story"


def test_missing_summaries_get_clear_fallbacks_and_sinhala_remains_separate():
    digest = format_articles([
        article(
            "Incomplete story",
            english_summary="",
            sinhala_summary="",
            why_it_matters_en="",
        )
    ])
    assert "A summary is not available in the collected analysis." in digest.text
    assert "The collected analysis does not state why this story matters." in digest.text
    assert "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක." in digest.text
    assert "Incomplete story පිළිබඳ සිංහල සාරාංශය." not in digest.text


def test_articles_without_usable_source_urls_are_not_included():
    digest = format_articles([
        article("No source", url="javascript:alert(1)"),
        article("Usable source", url="https://example.com/real"),
    ])
    assert len(digest.articles) == 1
    assert digest.articles[0]["title"] == "Usable source"
    assert "No source" not in digest.text


def test_html_escapes_article_content_but_preserves_original_clickable_url():
    digest = format_articles([
        article(
            "<AI & news>",
            url="https://example.com/story?a=1&b=2",
            publisher="Source <One>",
        )
    ])
    rendered = digest.messages[0]
    assert "&lt;AI &amp; news&gt;" in rendered
    assert "Source &lt;One&gt;" in rendered
    assert 'href="https://example.com/story?a=1&amp;b=2"' in rendered
    assert "<AI & news>" not in rendered


def test_html_escaping_expansion_still_respects_message_limits():
    digest = format_articles([
        article(
            "Story & " * 30,
            english_summary="& " * 500,
            sinhala_summary="& " * 500,
            why_it_matters_en="& " * 500,
            publisher="& " * 200,
            key_details=["& " * 300 for _ in range(8)],
        )
    ])
    assert all(
        telegram_text_length(message) <= SAFE_MESSAGE_LIMIT
        for message in digest.messages
    )


def test_duplicate_urls_are_only_included_once_and_freshest_wins():
    digest = format_articles([
        article(
            "Earlier duplicate",
            url="https://example.com/story?utm_source=feed",
            published_at=START + timedelta(hours=1),
        ),
        article(
            "Best duplicate",
            url="https://example.com/story",
            published_at=START + timedelta(hours=3),
        ),
    ])
    assert len(digest.articles) == 1
    assert digest.articles[0]["title"] == "Best duplicate"
    assert digest.text.count("https://example.com/story") == 1


def test_empty_daily_digest_uses_clean_no_articles_message():
    digest = format_articles([])
    assert "No new relevant articles were found" in digest.text
    assert "Reporting period:" in digest.text
    assert "AI: 0" in digest.text
    assert "No important security developments" in digest.text
    assert len(digest.messages) == 1


def test_daily_digest_includes_security_developments_without_news():
    digest = format_daily_digest(
        [],
        START,
        END,
        security_events=[{
            "severity": "RED",
            "threat": "Verified security development",
        }],
    )

    assert "Cybersecurity developments: 1" in digest.text
    assert "RED: Verified security development" in digest.text
    assert "Verified security development" in digest.messages[0]


def test_long_digest_splits_between_article_sections_with_continuation_labels():
    digest = format_articles([
        article(f"Story {index}", score=20 - index, english_summary="A detailed source-grounded summary. " * 8)
        for index in range(20)
    ])
    assert len(digest.messages) > 1
    assert "PART 1 OF" in digest.messages[0]
    assert "CONTINUED — PART 2 OF" in digest.messages[1]
    assert all(telegram_text_length(message) <= SAFE_MESSAGE_LIMIT for message in digest.messages)
    for index in range(20):
        headline = f"<b>Story {index}</b>" if index >= 3 else f"<b>{index + 1}. Story {index}</b>"
        assert sum(headline in message for message in digest.messages) == 1
