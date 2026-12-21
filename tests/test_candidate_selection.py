from datetime import timedelta
from types import SimpleNamespace

import main
from main import _merge_candidates, _select_diverse_candidates
from utils.date_utils import utc_now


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
        "AI",
        "Astronomy & Space",
        "Automation & Robotics",
        "Technology",
    }


def test_candidate_screening_infers_subject_category_without_priority_gate():
    article = {
        "title": "OpenAI releases its new frontier model",
        "url": "https://example.com/frontier-model",
        "publisher": "OpenAI",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 1,
        "published_at": utc_now() - timedelta(minutes=5),
        "description": (
            "The model introduces a substantial capability with independent "
            "evaluation details and implications for users. "
        ) * 3,
        "content": (
            "The frontier model improves reasoning and was evaluated against "
            "existing systems using published technical benchmarks. "
        ) * 3,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
    }

    qualified, counts, _by_category = main._screen_general_candidates(
        [article],
        digest_max_count=10,
    )

    assert len(qualified) == 1
    assert qualified[0]["category"] == "AI"
    assert qualified[0]["notification_decision"] == "SEND_NOW"
    assert counts["SEND_NOW"] == 1
    assert "priority" not in qualified[0]
    assert "importance_score" not in qualified[0]


def test_current_technology_story_can_qualify_for_the_candidate_queue():
    article = {
        "title": "Enterprise technology team updates its private cloud platform",
        "url": "https://example.com/enterprise-cloud-update",
        "publisher": "Example Enterprise",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 1,
        "published_at": utc_now() - timedelta(minutes=10),
        "description": (
            "The routine platform update adds deployment controls, audit logs, "
            "and compatibility for enterprise workloads."
        ),
        "content": (
            "The software engineering team documented the new controls and "
            "migration guidance. Existing customers can update through the "
            "supported release channel without changing their infrastructure."
        ),
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
    }

    qualified, _counts, by_category = main._screen_general_candidates(
        [article],
        digest_max_count=10,
    )

    assert len(qualified) == 1
    assert qualified[0]["category"] == "Technology"
    assert by_category["Technology"] == 1


def test_siri_ai_agent_story_is_qualified_as_ai_without_brand_based_inference():
    article = {
        "title": "Apple is building Siri AI agents to run on your device",
        "url": "https://example.com/siri-agents",
        "publisher": "Example Technology News",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 2,
        "published_at": utc_now() - timedelta(minutes=10),
        "description": (
            "The on-device artificial intelligence agents are designed to "
            "complete tasks using context from applications."
        ),
        "content": (
            "The report describes a technical change to the Siri assistant, "
            "including local model execution and agent coordination. "
        ) * 3,
        "content_status": "full",
        "verification_status": "CONFIGURED_SOURCE",
    }

    qualified, _counts, by_category = main._screen_general_candidates(
        [article],
        digest_max_count=10,
    )

    assert len(qualified) == 1
    assert qualified[0]["category"] == "AI"
    assert by_category["AI"] == 1


def test_promotional_technology_rejection_records_its_reason():
    article = {
        "title": "Software platform offers a limited-time discount",
        "url": "https://example.com/software-discount",
        "publisher": "Example Software",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 2,
        "published_at": utc_now() - timedelta(minutes=10),
        "description": "A software platform is available at a discounted price.",
        "content": "The offer includes a coupon and a limited-time discount.",
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
    }

    qualified, _counts, _by_category = main._screen_general_candidates(
        [article],
        digest_max_count=10,
    )

    assert qualified == []
    assert article["category"] == "Technology"
    assert article["notification_decision"] == "SKIP"
    assert article["notification_decision_reason"] == (
        "promotional_or_shopping_content"
    )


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


def test_category_quota_prevents_one_category_from_monopolizing_selection():
    candidates = [
        {
            "title": f"AI story {index}",
            "category": "AI",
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
        item["category"] == "AI"
        for item in selected
    )
    assert ai_count <= 3
    assert any(item["category"] == "Technology" for item in selected)


def test_single_available_category_can_use_the_full_selection_capacity():
    selected = _select_diverse_candidates(
        [
            {
                "title": f"AI story {index}",
                "category": "AI",
                "publisher": "A",
                "source_tier": 1,
            }
            for index in range(5)
        ],
        5,
    )

    assert len(selected) == 5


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
            return {
                "enqueued": 0,
                "inserted": 0,
                "existing": 0,
                "updated": 0,
                "duplicates": 0,
                "rejected": 0,
            }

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


def test_collect_news_never_persists_skip_candidates(monkeypatch):
    class Database:
        def __init__(self):
            self.state = {}
            self.persisted = []
            self.known = set()

        def sync_source_registry(self, _sources):
            pass

        def get_source_cache(self, _source_id):
            return {}

        def known_article_urls(self, _urls):
            return self.known

        def enqueue_articles(self, articles):
            self.persisted = list(articles)
            return {
                "enqueued": len(articles),
                "inserted": len(articles),
                "existing": 0,
                "updated": 0,
                "duplicates": 0,
                "rejected": 0,
                "by_category": {
                    article["category"]: {
                        "enqueued": 1,
                        "updated": 0,
                        "existing": 0,
                        "duplicates": 0,
                        "rejected": 0,
                    }
                    for article in articles
                },
            }

        def record_source_health(self, _record):
            pass

        def set_state(self, key, value):
            self.state[key] = value

        def get_state(self, _key, default=None):
            return default

    now = utc_now()
    valid_article = {
        "title": "A software package improves Python development",
        "url": "https://example.com/software-release",
        "publisher": "Example",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 1,
        "published_at": now - timedelta(minutes=10),
        "description": "A new software package provides a developer tool. " * 4,
        "content": "The package includes updates for software teams. " * 4,
        "content_status": "partial",
        "verification_status": "PRIMARY_SOURCE",
    }
    skip_article = {
        "title": "A local event with an unrelated announcement",
        "url": "https://example.com/unrelated",
        "publisher": "Example",
        "category": "Technology",
        "source_type": "rss",
        "source_tier": 1,
        "published_at": now - timedelta(minutes=5),
        "description": "A community celebration and event announcement.",
        "content": "Details about local attendance and event scheduling.",
        "content_status": "partial",
    }
    known_article = {
        **valid_article,
        "title": "Previously known software engineering report",
        "url": "https://example.com/known",
    }
    monkeypatch.setattr(
        main,
        "collect_all",
        lambda _sources: ([valid_article, skip_article, known_article], []),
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
    db = Database()
    db.known = {"https://example.com/known"}

    selected, _health = main.collect_news(config, settings, db)

    assert len(selected) == 1
    assert selected[0]["url"] == valid_article["url"]
    assert [item["url"] for item in db.persisted] == [valid_article["url"]]
    assert db.state["last_collection_candidates_qualified"] == 1
    category_stages = db.state["last_collection_candidate_stages_by_category"]
    assert sum(stage["discovered"] for stage in category_stages.values()) == 3
    assert sum(stage["normalized_fresh"] for stage in category_stages.values()) == 3
    assert sum(stage["new"] for stage in category_stages.values()) == 2
    assert sum(stage["fresh"] for stage in category_stages.values()) == 2
    assert sum(stage["qualified"] for stage in category_stages.values()) == 1
    assert sum(stage["rejected"] for stage in category_stages.values()) == 1
    assert sum(stage["persisted"] for stage in category_stages.values()) == 1


def test_digest_candidate_limit_excludes_digest_but_not_send_now_candidates():
    now = utc_now()
    digest_candidates = [
        {
            "title": f"Weekly progress update for software team {index}",
            "url": f"https://example.com/package-{index}",
            "publisher": f"Publisher {index}",
            "category": "Technology",
            "source_tier": 1,
            "published_at": now - timedelta(minutes=index + 1),
            "description": "A weekly progress update about routine software maintenance. " * 3,
            "content": "A routine status update about ongoing software engineering work. " * 3,
            "content_status": "partial",
            "verification_status": "PRIMARY_SOURCE",
        }
        for index in range(2)
    ]
    send_now_candidate = {
        "title": "Frontier model launch",
        "url": "https://example.com/model-release",
        "publisher": "Research Lab",
        "category": "AI",
        "source_tier": 1,
        "published_at": now - timedelta(minutes=1),
        "description": "A major AI model release with an independent evaluation. " * 4,
        "content": "The new model reports a substantial research result. " * 4,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
    }

    qualified, counts, _by_category = main._screen_general_candidates(
        [*digest_candidates, send_now_candidate],
        digest_max_count=1,
    )

    assert counts["digest_limit_excluded"] == 1
    assert len([item for item in qualified if item["notification_decision"] == "DIGEST"]) == 1
    assert len([item for item in qualified if item["notification_decision"] == "SEND_NOW"]) == 1

