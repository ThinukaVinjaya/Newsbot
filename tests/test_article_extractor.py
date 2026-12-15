import pytest

from collectors.article_extractor import validate_public_http_url


def test_private_destination_is_rejected(monkeypatch):
    monkeypatch.setattr(
        "collectors.article_extractor.socket.getaddrinfo",
        lambda *args, **kwargs: [(None, None, None, None, ("127.0.0.1", 80))],
    )
    with pytest.raises(ValueError, match="non-public"):
        validate_public_http_url("http://internal.example/article")


def test_non_http_url_is_rejected():
    with pytest.raises(ValueError, match="HTTP"):
        validate_public_http_url("file:///etc/passwd")

