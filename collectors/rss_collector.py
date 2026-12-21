from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin

import feedparser
import requests

from collectors.article_extractor import validate_public_http_url
from utils.date_utils import normalize_datetime, parse_date, utc_now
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
    output = []
    collected_at = utc_now()
    for entry in parsed.entries:
        link = entry.get("link")
        if not link:
            continue
        published = (
            entry.get("published")
            or entry.get("published_parsed")
        )
        if not isinstance(published, str):
            published = None
        published_at = parse_date(published)
        if published_at is None:
            published_at = normalize_datetime(
                entry.get("published_parsed") or entry.get("updated_parsed")
            )
        updated = entry.get("updated") or entry.get("updated_parsed")
        if not isinstance(updated, str):
            updated = None
        updated_at = parse_date(updated)
        if updated_at is None:
            updated_at = normalize_datetime(entry.get("updated_parsed"))
        summary = clean_text(entry.get("summary", ""))
        content = clean_text(
            " ".join(item.get("value", "") for item in entry.get("content", []))
        )
        output.append(
            {
                "title": clean_text(entry.get("title", "")),
                "url": urljoin(source["source_url"], link),
                "publisher": source.get("name", parsed.feed.get("title", "")),
                "category": source.get("category", "Technology"),
                "source_tier": int(source.get("source_tier", 2)),
                "source_type": source.get("source_type", "rss"),
                "description": summary,
                "content": content,
                "published_at": published_at,
                "updated_at": updated_at,
                "collected_at": collected_at,
                "first_seen_at": collected_at,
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

