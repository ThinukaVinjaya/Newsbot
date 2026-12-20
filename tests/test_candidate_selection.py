from types import SimpleNamespace

import main
from main import _merge_candidates, _select_diverse_candidates


def test_candidate_selection_round_robins_categories_and_publishers():
    candidates = [
        {"title": "AI 1", "category": "Artificial Intelligence", "publisher": "A", "source_tier": 2},
        {"title": "AI 2", "category": "Artificial Intelligence", "publisher": "A", "source_tier": 2},
        {"title": "AI 3", "category": "Artificial Intelligence", "publisher": "B", "source_tier": 2},
        {"title": "Space", "category": "Astronomy and Space", "publisher": "C", "source_tier": 2},
        {"title": "Robotics", "category": "Automation", "publisher": "D", "source_tier": 2},
        {"title": "Tech", "category": "Technology", "publisher": "E", "source_tier": 2},
    ]
    selected = _select_diverse_candidates(candidates, 4)
    assert {item["category"] for item in selected} == {
        "Artificial Intelligence",
        "Astronomy & Space",
        "Automation & Robotics",
        "Technology",
    }


def test_candidate_merge_keeps_best_original_source_and_all_references():
    candidates = [
        {
            "title": "Story",
            "url": "https://example.com/news?utm_source=feed",
            "publisher": "Google News",
            "source_type": "google_news",
            "source_tier": 2,
        },
        {
            "title": "Story",
            "url": "https://example.com/news",
            "publisher": "Original publisher",
            "source_type": "rss",
            "source_tier": 1,
        },
    ]
    merged = _merge_candidates(candidates)
    assert len(merged) == 1
    assert merged[0]["publisher"] == "Original publisher"
    assert merged[0]["source_tier"] == 1
    assert {item["publisher"] for item in merged[0]["source_references"]} == {
        "Google News", "Original publisher"
    }


def test_candidate_merge_does_not_overwrite_tier_one_with_google_link():
    merged = _merge_candidates([
        {"title": "Story", "url": "https://example.com/story", "publisher": "Primary", "source_tier": 1},
        {"title": "Story", "url": "https://example.com/story", "publisher": "Google News", "source_tier": 2},
    ])
    assert merged[0]["publisher"] == "Primary"


def test_category_can_produce_multiple_selected_candidates_without_a_fixed_cap():
    candidates = [
        {
            "title": f"AI story {index}",
            "category": "Artificial Intelligence",
            "publisher": "A",
            "source_tier": 1,
        }
        for index in range(4)
    ] + [
        {
            "title": "Technology story",
            "category": "Technology",
            "publisher": "B",
            "source_tier": 1,
        }
    ]
    selected = _select_diverse_candidates(candidates, 5)
    ai_count = sum(
        item["category"] == "Artificial Intelligence"
        for item in selected
    )
    assert ai_count == 4


def test_collect_news_handles_empty_results_without_unbound_selected(monkeypatch):
    class Database:
        def __init__(self):
            self.state = {}

        def sync_source_registry(self, _sources):
            pass

        def get_source_cache(self, _source_id):
            return {}

        def known_article_urls(self, _urls):
            return set()

        def enqueue_articles(self, _articles):
            return {"enqueued": 0, "duplicates": 0, "rejected": 0}

        def record_source_health(self, _record):
            pass

        def set_state(self, key, value):
            self.state[key] = value

        def get_state(self, key, default=None):
            return self.state.get(key, default)

    monkeypatch.setattr(main, "collect_all", lambda _sources: ([], []))
    monkeypatch.setattr(main, "collect_releases", lambda *_args: [])

    settings = SimpleNamespace(
        max_articles_per_run=8,
        max_article_age_hours=48,
        news_digest_candidate_max_count=100,
        github_token="",
    )
    config = {
        "sources": [],
        "google_news": {"enabled": False},
        "arxiv": {"enabled": False},
    }

    selected, health = main.collect_news(config, settings, Database())
    assert selected == []
    assert health == []


def test_collect_news_ignores_malformed_article_urls(monkeypatch):
    class Database:
        def sync_source_registry(self, _sources):
            pass

        def get_source_cache(self, _source_id):
            return {}

        def known_article_urls(self, _urls):
            return set()

        def enqueue_articles(self, articles):
            assert articles == []
            return {"enqueued": 0, "duplicates": 0, "rejected": 0}

        def record_source_health(self, _record):
            pass

        def set_state(self, _key, _value):
            pass

        def get_state(self, key, default=None):
            return default

    monkeypatch.setattr(
        main,
        "collect_all",
        lambda _sources: ([{"title": "Bad", "url": "file:///tmp/news"}], []),
    )
    monkeypatch.setattr(main, "collect_releases", lambda *_args: [])

    settings = SimpleNamespace(
        max_articles_per_run=8,
        max_article_age_hours=48,
        news_digest_candidate_max_count=100,
        github_token="",
    )
    config = {
        "sources": [],
        "google_news": {"enabled": False},
        "arxiv": {"enabled": False},
    }

    selected, health = main.collect_news(config, settings, Database())
    assert selected == []

