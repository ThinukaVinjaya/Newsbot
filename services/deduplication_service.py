from __future__ import annotations

import hashlib
import re
from difflib import SequenceMatcher
from datetime import datetime, timezone

from utils.date_utils import parse_date
from utils.url_utils import normalize_url


def url_fingerprint(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()


def content_hash(article: dict) -> str | None:
    # Content hashes are useful match hints, but must not be a unique article key:
    # distinct publishers can legitimately syndicate identical text.
    material = re.sub(r"\W+", " ", str(article.get("content", "")).lower()).strip()
    if len(material) < 200:
        return None
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def title_similarity(left: str, right: str) -> float:
    def tokens(text: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", text.lower()))

    a, b = tokens(left), tokens(right)
    if not a or not b:
        return 0.0
    jaccard = len(a & b) / len(a | b)
    sequence = SequenceMatcher(None, left.lower(), right.lower()).ratio()
    return max(jaccard, sequence)


def _published_at_utc(article: dict) -> datetime | None:
    value = article.get("published_at")
    if isinstance(value, str):
        value = parse_date(value)
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalized_category(article: dict) -> str:
    value = str(article.get("category") or "").strip().casefold()
    return {
        "ai": "artificial intelligence",
        "artificial intelligence": "artificial intelligence",
        "automation": "automation & robotics",
        "automation & robotics": "automation & robotics",
        "automation and robotics": "automation & robotics",
        "astronomy": "astronomy & space",
        "astronomy & space": "astronomy & space",
        "astronomy and space": "astronomy & space",
    }.get(value, value)


def find_duplicate(article: dict, existing: list[dict], threshold: float = 0.88) -> dict | None:
    normalized = normalize_url(article["url"])
    url_hash = url_fingerprint(normalized)
    digest = content_hash(article)
    article_published = _published_at_utc(article)
    article_category = _normalized_category(article)
    for candidate in existing:
        if (
            article.get("article_id")
            and candidate.get("article_id") == article.get("article_id")
        ):
            continue
        if (
            article.get("article_id")
            and candidate.get("_id") == article.get("article_id")
        ):
            continue
        if (
            candidate.get("normalized_url") == normalized
            or candidate.get("url_hash") == url_hash
            or candidate.get("discovery_url_hash") == url_hash
        ):
            return candidate
        if (
            digest
            and candidate.get("content_hash") == digest
            and _normalized_category(candidate) == article_category
            and title_similarity(article.get("title", ""), candidate.get("title", "")) >= 0.65
        ):
            return candidate
        candidate_published = _published_at_utc(candidate)
        if (
            _normalized_category(candidate) == article_category
            and article_published is not None
            and candidate_published is not None
            and abs((article_published - candidate_published).total_seconds())
            <= 72 * 60 * 60
            and title_similarity(article.get("title", ""), candidate.get("title", "")) >= threshold
        ):
            return candidate
    return None

