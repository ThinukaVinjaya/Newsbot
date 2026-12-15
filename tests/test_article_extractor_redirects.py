from contextlib import contextmanager

from collectors.article_extractor import extract_article
from main import _extract_if_needed


class FakeResponse:
    def __init__(self, status, headers, body=b""):
        self.status_code = status
        self.status = status
        self.headers = headers
        self.body = body
        self.is_redirect = 300 <= status < 400

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP failure")

    def iter_content(self, chunk_size):
        yield self.body

    def stream(self, chunk_size, decode_content=True):
        yield self.body

    def close(self):
        pass


def test_article_extractor_validates_redirect_and_returns_publisher_url(monkeypatch):
    seen_urls = []
    responses = iter(
        [
            FakeResponse(302, {"Location": "https://publisher.example/story"}),
            FakeResponse(
                200,
                {"Content-Type": "text/html", "ETag": "etag"},
                b"<html><article>" + b"Relevant article content. " * 80 + b"</article></html>",
            ),
        ]
    )
    @contextmanager
    def open_url(url, headers, timeout):
        seen_urls.append(url)
        yield next(responses)

    monkeypatch.setattr("collectors.article_extractor._open_pinned_url", open_url)

    article = extract_article("https://news.google.com/rss/articles/id")

    assert seen_urls == [
        "https://news.google.com/rss/articles/id",
        "https://publisher.example/story",
    ]
    assert article["final_url"] == "https://publisher.example/story"
    assert article["status"] == "full"


def test_extractor_pins_connection_to_public_ip_used_for_validation(monkeypatch):
    seen_ips = []
    resolver_calls = []

    class Pool:
        def __init__(self, host, port, **kwargs):
            seen_ips.append(host)
            self.kwargs = kwargs

        def urlopen(self, method, path, **kwargs):
            return FakeResponse(200, {"Content-Type": "text/html"}, b"<article>Test</article>")

        def close(self):
            pass

    def resolve(host, port, type):
        resolver_calls.append(host)
        return [(None, None, None, None, ("93.184.216.34", port))]

    monkeypatch.setattr("collectors.article_extractor.socket.getaddrinfo", resolve)
    monkeypatch.setattr("collectors.article_extractor.urllib3.HTTPSConnectionPool", Pool)
    article = extract_article("https://publisher.example/story")
    assert article["final_url"] == "https://publisher.example/story"
    assert resolver_calls == ["publisher.example"]
    assert seen_ips == ["93.184.216.34"]


def test_extractor_does_not_follow_redirects_to_private_addresses(monkeypatch):
    opened_hosts = []
    resolver_hosts = []

    class Pool:
        def __init__(self, host, port, **kwargs):
            opened_hosts.append(host)

        def urlopen(self, method, path, **kwargs):
            return FakeResponse(302, {"Location": "http://internal.example/admin"})

        def close(self):
            pass

    def resolve(host, port, *args, **kwargs):
        resolver_hosts.append(host)
        address = "93.184.216.34" if host == "public.example" else "127.0.0.1"
        return [(None, None, None, None, (address, port))]

    monkeypatch.setattr("collectors.article_extractor.socket.getaddrinfo", resolve)
    monkeypatch.setattr("collectors.article_extractor.urllib3.HTTPConnectionPool", Pool)

    try:
        extract_article("http://public.example/story")
    except ValueError as error:
        assert "Private and non-public" in str(error)
    else:
        raise AssertionError("Expected the private redirect to be rejected")
    assert opened_hosts == ["93.184.216.34"]
    assert resolver_hosts == ["public.example", "internal.example"]


def test_google_news_article_keeps_discovery_url_after_publisher_resolution(monkeypatch):
    discovery_url = "https://news.google.com/rss/articles/example"
    monkeypatch.setattr(
        "main.extract_article",
        lambda url: {
            "content": "Publisher article content. " * 80,
            "status": "full",
            "final_url": "https://publisher.example/article",
        },
    )
    article = _extract_if_needed({
        "title": "A story",
        "url": discovery_url,
        "discovery_url": discovery_url,
        "publisher": "Publisher",
        "source_type": "google_news",
        "description": "RSS summary",
        "content": "",
    })
    assert article["url"] == "https://publisher.example/article"
    assert article["discovery_url"] == discovery_url
    assert "source_link_note" not in article


def test_unresolved_google_news_link_is_identified_when_extraction_fails(monkeypatch):
    def fail(_url):
        raise ValueError("unresolvable wrapper")

    monkeypatch.setattr("main.extract_article", fail)
    article = _extract_if_needed({
        "title": "A story",
        "url": "https://news.google.com/rss/articles/example",
        "source_type": "google_news",
        "description": "RSS summary with sufficient detail to preserve.",
    })
    assert article["url"] == "https://news.google.com/rss/articles/example"
    assert "Google News discovery link" in article["source_link_note"]
    assert article["content_status"] == "metadata_only"
