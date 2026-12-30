import pytest

from config.source_registry import normalize_source
from main import load_source_config


def test_source_registry_uses_only_the_four_supported_categories():
    config = load_source_config()
    categories = {
        "Technology",
        "AI",
        "Automation & Robotics",
        "Astronomy & Space",
        "Science & Research",
    }
    sources = config["sources"]
    assert sources
    assert {source["category"] for source in sources} == categories
    enabled_urls = [source["source_url"] for source in sources if source["enabled"]]
    assert len(enabled_urls) == len(set(enabled_urls))
    assert all(url.startswith("https://") for url in enabled_urls)
    esa = next(source for source in sources if source["name"] == "European Space Agency")
    assert esa["enabled"] is False
    assert {
        "Open Robotics Robotics Tag",
        "Open Robotics ROS 2 Tag",
        "The Robot Report",
        "Robohub",
    } <= {
        source["name"]
        for source in sources
        if source["category"] == "Automation & Robotics"
    }
    assert all(
        source["verification_status"] == "VERIFIED"
        for source in sources
        if source["enabled"]
    )
    assert all(
        source["verification_method"] == "operator_config"
        for source in sources
        if source["enabled"]
    )


def test_new_source_requires_explicit_approval_before_enablement():
    candidate = {
        "name": "New Publisher",
        "category": "Technology",
        "source_url": "https://publisher.example/feed.xml",
        "source_type": "rss",
        "enabled": False,
    }

    normalized = normalize_source(candidate)

    assert normalized["verification_status"] == "PENDING_VERIFICATION"
    assert normalized["enabled"] is False
    with pytest.raises(ValueError, match="verified before it can be enabled"):
        normalize_source({**candidate, "enabled": True})


def test_source_types_without_a_collector_cannot_be_enabled():
    with pytest.raises(ValueError, match="No active collector"):
        normalize_source({
            "name": "Research API",
            "category": "Artificial Intelligence",
            "source_url": "https://research.example/api",
            "source_type": "api",
            "verification_status": "VERIFIED",
            "enabled": True,
        })


def test_source_registry_normalizes_legacy_category_aliases():
    source = normalize_source({
        "name": "Legacy robotics publisher",
        "category": "Automation",
        "source_url": "https://publisher.example/feed.xml",
        "source_type": "rss",
        "verification_status": "VERIFIED",
        "enabled": True,
    })

    assert source["category"] == "Automation & Robotics"
    assert source["supported_categories"] == ["Automation & Robotics"]
