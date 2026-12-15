from collectors.github_collector import collect_releases


class Response:
    def __init__(self, status_code, releases=None):
        self.status_code = status_code
        self.releases = releases or []

    def raise_for_status(self):
        if self.status_code >= 400:
            import requests
            raise requests.HTTPError(response=self)

    def json(self):
        return self.releases


def test_release_collection_continues_after_one_repository_fails(monkeypatch):
    def fake_get(url, **kwargs):
        if "/bad/" in url:
            return Response(503)
        return Response(200, [{
            "name": "Version 1",
            "tag_name": "v1",
            "html_url": "https://github.com/good/project/releases/v1",
            "body": "Release notes",
            "published_at": "2026-12-10T00:00:00Z",
        }])

    monkeypatch.setattr("collectors.github_collector.requests.get", fake_get)
    releases = collect_releases(repositories=("bad/project", "good/project"))
    assert len(releases) == 1
    assert releases[0]["publisher"] == "good/project"
    assert releases[0]["published_at"].isoformat() == "2026-12-10T00:00:00+00:00"

