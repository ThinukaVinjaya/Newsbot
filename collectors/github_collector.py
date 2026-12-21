from __future__ import annotations

import logging

import requests

from utils.date_utils import parse_date

LOG = logging.getLogger(__name__)

REPOSITORIES = (
    "huggingface/transformers",
    "pytorch/pytorch",
    "tensorflow/tensorflow",
    "ros2/ros2",
    "astral-sh/uv",
)


def collect_releases(token: str = "", repositories: tuple[str, ...] = REPOSITORIES) -> list[dict]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "PersonalAINewsAssistant/1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    output = []
    failures = []
    for repository in repositories:
        try:
            response = requests.get(
                f"https://api.github.com/repos/{repository}/releases",
                params={"per_page": 5},
                headers=headers,
                timeout=(5, 20),
            )
            response.raise_for_status()
            releases = response.json()
            if not isinstance(releases, list):
                raise ValueError("Unexpected release API response")
            for release in releases:
                if release.get("draft") or release.get("prerelease"):
                    continue
                output.append(
                    {
                        "title": release.get("name") or release.get("tag_name", ""),
                        "url": release.get("html_url", ""),
                        "publisher": repository,
                        "category": (
                            "Automation & Robotics"
                            if "ros" in repository
                            else "Technology"
                        ),
                        "source_tier": 1,
                        "source_type": "github_release",
                        "description": release.get("body", "")[:4000],
                        "content": release.get("body", "")[:12000],
                        "published_at": parse_date(release.get("published_at")),
                        "source_updated_at": parse_date(release.get("updated_at")),
                        "content_status": "partial",
                    }
                )
        except (requests.RequestException, ValueError, TypeError) as exc:
            failures.append(repository)
            LOG.warning("GitHub release fetch failed for %s (%s)", repository, type(exc).__name__)
    if failures and not output:
        raise RuntimeError("GitHub release collection failed for every repository")
    return output

