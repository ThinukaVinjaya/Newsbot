from services.source_health_service import collect_all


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
