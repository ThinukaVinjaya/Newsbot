from urllib.parse import parse_qs, urlsplit

from collectors.google_news_collector import (
    extract_embedded_publisher_url,
    google_news_url,
)


def test_google_news_url_encodes_query_and_region():
    url = google_news_url('AI OR "machine learning"', language="en", region="IN")
    parsed = urlsplit(url)
    assert parsed.netloc == "news.google.com"
    query = parse_qs(parsed.query)
    assert query["hl"] == ["en"]
    assert query["gl"] == ["IN"]
    assert 'machine learning' in query["q"][0]


def test_google_news_wrapper_exposes_only_http_publisher_urls():
    url = (
        "https://news.google.com/rss/articles/id?url="
        "https%3A%2F%2Fpublisher.example%2Fstory"
    )
    assert extract_embedded_publisher_url(url) == "https://publisher.example/story"
    assert extract_embedded_publisher_url(
        "https://news.google.com/rss/articles/id?url=javascript%3Aalert%281%29"
    ) is None

