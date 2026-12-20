import pytest

from collectors.article_extractor import validate_public_http_url


def test_private_destination_is_rejected(monkeypatch):
    monkeypatch.setattr(
        "collectors.article_extractor._resolve_host_addresses",
        lambda _hostname, **_kwargs: ["127.0.0.1"],
    )
    with pytest.raises(ValueError, match="non-public"):
        validate_public_http_url("http://internal.example/article")


def test_non_http_url_is_rejected():
    with pytest.raises(ValueError, match="HTTP"):
        validate_public_http_url("file:///etc/passwd")


def test_dns_resolution_has_a_strict_lifetime(monkeypatch):
    import dns.exception

    calls = []

    class Resolver:
        timeout = None

        def resolve(self, hostname, record_type, **kwargs):
            calls.append((hostname, record_type, self.timeout, kwargs["lifetime"]))
            raise dns.exception.Timeout

    monkeypatch.setattr(
        "collectors.article_extractor.dns.resolver.Resolver",
        Resolver,
    )

    with pytest.raises(TimeoutError, match="DNS resolution"):
        validate_public_http_url("https://slow-dns.example/article")

    assert len(calls) == 1
    assert calls[0][:3] == ("slow-dns.example", "A", 1.0)
    assert 0 < calls[0][3] <= 3.0

