from __future__ import annotations

from urllib.parse import parse_qs, quote_plus, urlsplit

import feedparser
import requests

from utils.date_utils import normalize_datetime, utc_now
from utils.text_utils import clean_text
from utils.url_utils import normalize_url

SEARCH_TERMS = {
    "AI": [
        "new AI models OR AI research OR machine learning OR deep learning",
        "large language models OR AI agents OR generative AI OR multimodal AI",
    ],
    "Technology": [
        "emerging technology OR developer tools OR software engineering",
        "cloud computing OR cybersecurity OR programming frameworks OR semiconductors",
    ],
    "Automation": [
        "robotics breakthroughs OR industrial automation OR autonomous systems",
        "open-source robotics OR robot learning OR AI automation",
    ],
    "Astronomy and Space": [
        "astronomy discoveries OR exoplanets OR black holes OR astrophysics",
        "James Webb telescope OR space missions OR rocket launches OR gravitational waves",
    ],
    "Science & Research": [
        "peer-reviewed scientific discovery OR physics breakthrough OR biology research",
        "medical research breakthrough OR materials science OR climate science study",
    ],
}


def google_news_url(query: str, language: str = "en", region: str = "US") -> str:
    return (
        "https://news.google.com/rss/search?q="
        + quote_plus(query)
        + f"&hl={language}&gl={region}&ceid={region}:{language}"
    )


def is_google_news_url(url: str) -> bool:
    hostname = (urlsplit(url).hostname or "").lower()
    return hostname == "news.google.com" or hostname.endswith(".news.google.com")


def extract_embedded_publisher_url(url: str) -> str | None:
    if not is_google_news_url(url):
        return None
    for key in ("url", "u", "target"):
        for candidate in parse_qs(urlsplit(url).query).get(key, []):
            parts = urlsplit(candidate)
            if parts.scheme in {"http", "https"} and parts.hostname and not is_google_news_url(candidate):
                try:
                    normalize_url(candidate)
                except ValueError:
                    continue
                return candidate
    return None


def collect_google_news(
    category: str,
    session: requests.Session | None = None,
    language: str = "en",
    region: str = "US",
) -> list[dict]:
    client = session or requests.Session()
    found: dict[str, dict] = {}
    queries = SEARCH_TERMS.get(category, [])
    if not queries:
        return []
    query = " OR ".join(f"({item})" for item in queries)
    response = client.get(
        google_news_url(query, language, region),
        headers={"User-Agent": "PersonalAINewsAssistant/1.0"},
        timeout=(4, 12),
    )
    response.raise_for_status()
    feed = feedparser.parse(response.content)
    if feed.bozo and not feed.entries:
        raise ValueError(f"Google News returned an invalid feed for {category}")
    for entry in feed.entries[:20]:
        link = entry.get("link")
        if not link:
            continue
        try:
            key = normalize_url(link)
        except ValueError:
            continue
        source_info = entry.get("source") or {}
        publisher = source_info.get("title", "Google News") if isinstance(source_info, dict) else "Google News"
        published_at = (
            normalize_datetime(entry.get("published"))
            or normalize_datetime(entry.get("published_parsed"))
        )
        source_updated_at = (
            normalize_datetime(entry.get("updated"))
            or normalize_datetime(entry.get("updated_parsed"))
        )
        found[key] = {
            "title": clean_text(entry.get("title", "")),
            "url": link,
            "publisher": clean_text(publisher),
            "category": category,
            "source_tier": 2,
            "source_type": "google_news",
            "description": clean_text(entry.get("summary", "")),
            "content": "",
            "published_at": published_at,
            "source_updated_at": source_updated_at,
            "collected_at": utc_now(),
            "discovered_at": utc_now(),
            "content_status": "metadata_only",
        }
    return list(found.values())

