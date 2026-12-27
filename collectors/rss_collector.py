from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urljoin

import feedparser
import requests

from collectors.article_extractor import validate_public_http_url
from utils.date_utils import normalize_datetime, utc_now
from utils.text_utils import clean_text

LOG = logging.getLogger(__name__)
USER_AGENT = "PersonalAINewsAssistant/1.0 (+https://github.com; feed reader)"


def collect_feed(source: dict[str, Any], session: requests.Session | None = None) -> list[dict[str, Any]]:
    client = session or requests.Session()
    validate_public_http_url(source["source_url"])
    headers = {"User-Agent": USER_AGENT}
    if source.get("etag"):
        headers["If-None-Match"] = source["etag"]
    if source.get("last_modified"):
        headers["If-Modified-Since"] = source["last_modified"]
    response = client.get(source["source_url"], headers=headers, timeout=(4, 12))
    if response.status_code == 304:
        source["status_code"] = response.status_code
        return []
    response.raise_for_status()
    source["status_code"] = response.status_code
    source["etag"] = response.headers.get("ETag", source.get("etag"))
    source["last_modified"] = response.headers.get("Last-Modified", source.get("last_modified"))
    parsed = feedparser.parse(response.content)
    if parsed.bozo and not parsed.entries:
        raise ValueError(f"Invalid feed from {source.get('name', source['source_url'])}")

    def _entry_sort_key(entry: dict) -> float:
        ts = (
            normalize_datetime(entry.get("published"))
            or normalize_datetime(entry.get("published_parsed"))
            or normalize_datetime(entry.get("updated"))
            or normalize_datetime(entry.get("updated_parsed"))
        )
        return ts.timestamp() if ts is not None else 0.0

    try:
        default_max_entries = int(os.getenv("RSS_SOURCE_MAX_ENTRIES", "120"))
    except ValueError:
        default_max_entries = 120
    if default_max_entries < 1:
        default_max_entries = 120
    try:
        max_entries = int(source.get("max_entries") or default_max_entries)
    except (TypeError, ValueError):
        max_entries = default_max_entries
    max_entries = max(1, max_entries)
    entries = sorted(parsed.entries, key=_entry_sort_key, reverse=True)[:max_entries]

    output = []
    collected_at = utc_now()
    for entry in entries:
        link = entry.get("link")
        if not link:
            continue
        published_at = (
            normalize_datetime(entry.get("published"))
            or normalize_datetime(entry.get("published_parsed"))
        )
        source_updated_at = (
            normalize_datetime(entry.get("updated"))
            or normalize_datetime(entry.get("updated_parsed"))
        )
        summary = clean_text(entry.get("summary", ""))
        content = clean_text(
            " ".join(item.get("value", "") for item in entry.get("content", []))
        )
        output.append(
            {
                "title": clean_text(entry.get("title", "")),
                "url": urljoin(source["source_url"], link),
                "source_id": source.get("source_id") or source.get("name", ""),
                "publisher": source.get("name", parsed.feed.get("title", "")),
                "category": source.get("category", "Technology"),
                "source_tier": int(source.get("source_tier", 2)),
                "source_type": source.get("source_type", "rss"),
                "description": summary,
                "content": content,
                "published_at": published_at,
                "source_updated_at": source_updated_at,
                "collected_at": collected_at,
                "discovered_at": utc_now(),
                "content_status": (
                    "full" if len(content) >= 1200
                    else "partial" if content
                    else "metadata_only"
                ),
                "author": clean_text(entry.get("author", "")),
                "etag": response.headers.get("ETag"),
                "last_modified": response.headers.get("Last-Modified"),
            }
        )
    LOG.info("Fetched %d entries from %s", len(output), source.get("name", source["source_url"]))
    return output


def source_health(source: dict[str, Any]) -> dict[str, Any]:
    try:
        articles = collect_feed(source)
        return {"source_id": source.get("source_id", source["name"]), "ok": True, "count": len(articles), "error": None}
    except (requests.RequestException, ValueError, KeyError) as exc:
        LOG.warning("Feed failed for %s: %s", source.get("name", source.get("source_url")), exc)
        return {"source_id": source.get("source_id", source.get("name")), "ok": False, "count": 0, "error": str(exc)}

