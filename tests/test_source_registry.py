from main import load_source_config


def test_source_registry_uses_only_the_four_supported_categories():
    config = load_source_config()
    categories = {
        "Technology",
        "Artificial Intelligence",
        "Automation",
        "Astronomy and Space",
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
    } <= {source["name"] for source in sources if source["category"] == "Automation"}
