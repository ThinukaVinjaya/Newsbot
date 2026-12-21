from datetime import datetime, timezone

from collectors.rss_collector import collect_feed


class Response:
    status_code = 200
    content = b"""<?xml version="1.0"?>
    <rss version="2.0"><channel><title>Test</title>
      <item><title>New model</title><link>https://example.com/news?id=1</link>
      <description>Details available</description><pubDate>Wed, 10 Dec 2025 12:00:00 GMT</pubDate></item>
    </channel></rss>"""
    headers = {"ETag": "abc"}

    def raise_for_status(self):
        pass


class Session:
    def get(self, *args, **kwargs):
        return Response()


def test_collect_feed_parses_rss_and_metadata(monkeypatch):
    monkeypatch.setattr("collectors.rss_collector.validate_public_http_url", lambda url: None)
    article = collect_feed(
        {"name": "Example", "source_url": "https://example.com/feed", "category": "Technology"},
        Session(),
    )[0]
    assert article["title"] == "New model"
    assert article["publisher"] == "Example"
    assert article["content_status"] == "metadata_only"
    assert article["etag"] == "abc"
    assert article["published_at"] == datetime(2025, 12, 10, 12, tzinfo=timezone.utc)
    assert article["discovered_at"].tzinfo == timezone.utc
    assert article["collected_at"].tzinfo == timezone.utc


def test_feed_updated_timestamp_never_becomes_publication_timestamp(monkeypatch):
    class AtomResponse(Response):
        content = b"""<?xml version="1.0"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <title>Example</title>
          <entry>
            <title>Updated article</title>
            <id>https://example.com/article</id>
            <link href="https://example.com/article"/>
            <updated>2026-12-20T12:00:00Z</updated>
          </entry>
        </feed>"""

    class AtomSession:
        def get(self, *args, **kwargs):
            return AtomResponse()

    monkeypatch.setattr("collectors.rss_collector.validate_public_http_url", lambda url: None)
    article = collect_feed(
        {"name": "Example", "source_url": "https://example.com/feed", "category": "Technology"},
        AtomSession(),
    )[0]
    assert article["published_at"] is None
    assert article["source_updated_at"] == datetime(2026, 12, 20, 12, tzinfo=timezone.utc)

