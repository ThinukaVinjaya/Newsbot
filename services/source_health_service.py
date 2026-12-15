from __future__ import annotations

import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from collectors.rss_collector import collect_feed

LOG = logging.getLogger(__name__)


def collect_all(sources: list[dict]) -> tuple[list[dict], list[dict]]:
    articles, health = [], []
    def collect_one(source: dict) -> tuple[list[dict], dict]:
        source_name = source.get("name") or source.get("source_url", "unnamed source")
        source_id = source.get("source_id") or source_name
        started = time.perf_counter()
        try:
            found = collect_feed(source)
            LOG.info("[SOURCE] %s fetched %d articles in %.2fs", source_name, len(found), time.perf_counter() - started)
            record = {
                "source_id": source_id, "source_name": source_name,
                "category": source.get("category"), "source_url": source.get("source_url"),
                "source_type": source.get("source_type"), "source_tier": source.get("source_tier"),
                "enabled": source.get("enabled", True), "etag": source.get("etag"),
                "last_modified": source.get("last_modified"), "status_code": source.get("status_code"),
                "ok": True, "count": len(found), "error": None,
            }
            return found, record
        except Exception as exc:
            LOG.warning("[SOURCE] %s failed after %.2fs (%s)", source_id, time.perf_counter() - started, type(exc).__name__)
            return [], {
                "source_id": source_id, "source_name": source_name,
                "category": source.get("category"), "source_url": source.get("source_url"),
                "source_type": source.get("source_type"), "source_tier": source.get("source_tier"),
                "enabled": source.get("enabled", True), "etag": source.get("etag"),
                "last_modified": source.get("last_modified"),
                "status_code": getattr(getattr(exc, "response", None), "status_code", source.get("status_code")),
                "ok": False, "count": 0, "error": str(exc),
            }

    if not sources:
        return articles, health
    with ThreadPoolExecutor(max_workers=min(10, len(sources))) as executor:
        futures = [executor.submit(collect_one, source) for source in sources]
        for future in as_completed(futures):
            found, record = future.result()
            articles.extend(found)
            health.append(record)
    return articles, health

