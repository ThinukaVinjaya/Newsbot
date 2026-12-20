import pytest

from services.deduplication_service import (
    content_hash,
    find_duplicate,
    title_similarity,
    url_fingerprint,
)
from utils.url_utils import article_id, normalize_url


def test_normalize_url_drops_tracking_and_fragment():
    assert normalize_url("HTTPS://Example.com/a/?utm_source=x#part") == "https://example.com/a"


def test_invalid_or_non_http_url_is_rejected():
    with pytest.raises(ValueError):
        normalize_url("file:///etc/passwd")


def test_duplicate_uses_normalized_url_and_similar_titles():
    existing = [{
        "normalized_url": "https://example.com/story",
        "title": "New AI model announced",
        "category": "Artificial Intelligence",
        "published_at": "2026-12-20T08:00:00Z",
    }]
    by_url = find_duplicate({"url": "https://example.com/story?utm_medium=rss"}, existing)
    by_title = find_duplicate(
        {
            "url": "https://other.example/story",
            "title": "New AI model announced",
            "category": "AI",
            "published_at": "2026-12-20T09:00:00Z",
        },
        existing,
    )
    assert by_url is existing[0]
    assert by_title is existing[0]
    assert title_similarity("New AI model announced", "New AI model announced") == 1


def test_similar_headline_follow_up_after_three_days_is_not_a_duplicate():
    article = {
        "url": "https://new.example/ai-model-follow-up",
        "title": "New AI model announced",
        "category": "Artificial Intelligence",
        "published_at": "2026-12-20T09:00:00Z",
    }
    earlier = {
        "normalized_url": "https://old.example/ai-model",
        "title": "New AI model announced",
        "category": "Artificial Intelligence",
        "published_at": "2026-12-15T09:00:00Z",
    }

    assert find_duplicate(article, [earlier]) is None


def test_duplicate_matches_compact_persisted_url_fingerprint():
    article = {"url": "https://example.com/story?utm_source=feed"}
    fingerprint = {
        "url_hash": url_fingerprint("https://example.com/story"),
        "category": "Technology",
        "title": "Original title",
    }

    assert find_duplicate(article, [fingerprint]) is fingerprint


def test_empty_or_short_content_does_not_produce_a_shared_duplicate_hash():
    assert content_hash({"title": "Different story", "content": ""}) is None
    assert content_hash({"content": "short"}) is None


def test_queue_fingerprint_does_not_mark_its_own_article_as_duplicate():
    url = "https://example.com/already-queued?utm_source=rss"
    normalized = normalize_url(url)
    article = {
        "article_id": article_id(normalized),
        "url": url,
        "title": "A newly queued article",
        "category": "Technology",
    }
    own_fingerprint = {
        "_id": article["article_id"],
        "url_hash": url_fingerprint(normalized),
        "category": "Technology",
        "title": article["title"],
    }

    assert find_duplicate(article, [own_fingerprint]) is None


def test_identical_extracted_text_does_not_merge_unrelated_headlines():
    shared = "A standard publisher footer and generic article text. " * 8
    article = {
        "url": "https://one.example/story",
        "title": "New telescope finds distant exoplanet",
        "category": "Astronomy and Space",
        "content": shared,
    }
    existing = [{
        "normalized_url": "https://two.example/story",
        "title": "Robotics firm opens regional research center",
        "category": "Astronomy and Space",
        "content_hash": content_hash({"content": shared}),
    }]
    assert find_duplicate(article, existing) is None


def test_exact_repeated_boston_dynamics_story_is_deduplicated():
    article = {
        "url": "https://example.com/robotics/boston-dynamics?utm_source=rss",
        "title": "Boston Dynamics unveils Atlas production robot",
        "category": "Automation & Robotics",
    }
    existing = [{
        "normalized_url": "https://example.com/robotics/boston-dynamics",
        "title": "Boston Dynamics unveils Atlas production robot",
        "category": "Automation & Robotics",
    }]
    assert find_duplicate(article, existing) is existing[0]
    assert find_duplicate(article, existing * 5) is existing[0]


def test_exact_repeated_chatgpt_windows_story_is_deduplicated():
    article = {
        "url": "https://example.com/software/chatgpt-windows",
        "title": "ChatGPT arrives on Windows",
        "category": "Technology",
    }
    existing = [{
        "normalized_url": "https://example.com/software/chatgpt-windows",
        "title": "ChatGPT arrives on Windows",
        "category": "Technology",
    }]
    assert find_duplicate(article, existing) is existing[0]

