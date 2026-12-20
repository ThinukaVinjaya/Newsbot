from __future__ import annotations

import re
from urllib.parse import urlsplit

from services.category_service import (
    CANONICAL_CATEGORIES,
    normalize_category,
)
from utils.url_utils import normalize_url

SUPPORTED_CATEGORIES = set(CANONICAL_CATEGORIES)
SUPPORTED_SOURCE_TYPES = {
    "rss",
    "atom",
    "api",
    "official_research_repository",
    "official_press_release",
    "security_advisory",
    "research_publication",
    "specialist_publication",
}
VERIFICATION_STATUSES = {"VERIFIED", "PENDING_VERIFICATION"}


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", value.casefold()).strip("_")


def normalize_source(source: dict) -> dict:
    if not isinstance(source, dict):
        raise ValueError("Each source registry entry must be an object")
    organization = str(
        source.get("organization_name") or source.get("name") or ""
    ).strip()
    if not organization:
        raise ValueError("A source must have an organization_name")

    source_type = str(source.get("source_type") or "").casefold()
    if source_type not in SUPPORTED_SOURCE_TYPES:
        raise ValueError(f"Unsupported source type: {source_type or 'missing'}")
    if source.get("enabled") and source_type not in {"rss", "atom"}:
        raise ValueError(
            f"No active collector is configured for source type: {source_type}"
        )

    source_url = str(
        source.get("source_url")
        or source.get("feed_url")
        or source.get("api_endpoint")
        or ""
    ).strip()
    if source_url:
        normalize_url(source_url)
    elif source.get("enabled"):
        raise ValueError("An enabled source must provide a source_url")

    parsed_host = urlsplit(source_url).hostname if source_url else None
    official_domain = str(
        source.get("official_domain") or parsed_host or ""
    ).strip().lower()
    if source_url and not official_domain:
        raise ValueError("A source URL must have an official_domain")
    if parsed_host and not (
        parsed_host.lower() == official_domain
        or parsed_host.lower().endswith("." + official_domain)
    ):
        raise ValueError(
            "The source URL host must match or be a subdomain of official_domain"
        )

    category = source.get("category")
    supported_categories = source.get("supported_categories")
    if not isinstance(supported_categories, list):
        supported_categories = [category] if category else []
    normalized_categories = [
        normalize_category(category) for category in supported_categories
    ]
    invalid_categories = {
        category
        for category, normalized in zip(supported_categories, normalized_categories)
        if normalized is None
    }
    if invalid_categories:
        raise ValueError(
            "Unsupported source categories: "
            + ", ".join(sorted(invalid_categories))
        )
    supported_categories = list(dict.fromkeys(normalized_categories))
    if source.get("enabled") and not supported_categories:
        raise ValueError("An enabled source must support at least one category")

    verification_status = str(
        source.get("verification_status")
        or "PENDING_VERIFICATION"
    ).upper()
    if verification_status not in VERIFICATION_STATUSES:
        raise ValueError("Invalid source verification_status")
    enabled = bool(source.get("enabled")) and verification_status == "VERIFIED"
    if source.get("enabled") and not enabled:
        raise ValueError(
            "A source must be verified before it can be enabled"
        )

    source_id = str(source.get("source_id") or _slug(organization)).strip()
    if not source_id:
        raise ValueError("A source must have a stable source_id")
    feed_url = source.get("feed_url")
    if feed_url is None and source_type in {"rss", "atom"}:
        feed_url = source_url
    api_endpoint = source.get("api_endpoint")
    if api_endpoint:
        normalize_url(str(api_endpoint))

    return {
        **source,
        "source_id": source_id,
        "name": organization,
        "organization_name": organization,
        "official_domain": official_domain,
        "source_url": source_url,
        "source_type": source_type,
        "supported_categories": supported_categories,
        "category": normalize_category(category)
        or (supported_categories[0] if supported_categories else None),
        "country": str(source.get("country") or "Unknown"),
        "region": str(source.get("region") or "Unknown"),
        "language": str(source.get("language") or "Unknown"),
        "feed_type": source.get("feed_type") or (
            source_type if source_type in {"rss", "atom"} else None
        ),
        "feed_url": feed_url,
        "api_endpoint": api_endpoint,
        "authentication_required": bool(source.get("authentication_required", False)),
        "source_tier": int(source.get("source_tier", 4)),
        "verification_status": verification_status,
        "verification_method": source.get(
            "verification_method",
            (
                "operator_config"
                if verification_status == "VERIFIED"
                else "pending_operator_approval"
            ),
        ),
        "enabled": enabled,
    }


def normalize_sources(sources: list[dict]) -> list[dict]:
    result = [normalize_source(source) for source in sources]
    ids = [source["source_id"] for source in result]
    if len(ids) != len(set(ids)):
        raise ValueError("Source registry source_id values must be unique")
    urls = [
        normalize_url(source["source_url"])
        for source in result
        if source["source_url"]
    ]
    if len(urls) != len(set(urls)):
        raise ValueError("Source registry source URLs must be unique")
    return result
