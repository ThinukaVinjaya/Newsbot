from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET

import requests

from utils.date_utils import parse_date
from utils.text_utils import clean_text

API_URL = "https://export.arxiv.org/api/query"
NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}
LOG = logging.getLogger(__name__)


def parse_arxiv(xml_text: str, category: str | None = None) -> list[dict]:
    root = ET.fromstring(xml_text)
    papers = []
    for entry in root.findall("atom:entry", NS):
        categories = [node.get("term", "") for node in entry.findall("atom:category", NS)]
        title = clean_text(entry.findtext("atom:title", default="", namespaces=NS))
        abstract = clean_text(entry.findtext("atom:summary", default="", namespaces=NS))
        link = next(
            (node.get("href") for node in entry.findall("atom:link", NS) if node.get("rel") == "alternate"),
            entry.findtext("atom:id", default="", namespaces=NS),
        )
        if category:
            mapped_category = category
        elif any(item.startswith("astro-ph") for item in categories):
            mapped_category = "Astronomy & Space"
        elif "cs.RO" in categories:
            mapped_category = "Automation & Robotics"
        elif any(
            item.startswith(("q-bio", "physics", "cond-mat", "chem-ph", "quant-ph"))
            for item in categories
        ):
            mapped_category = "Science & Research"
        else:
            mapped_category = "AI"
        papers.append(
            {
                "title": title,
                "url": link,
                "publisher": "arXiv",
                "category": mapped_category,
                "source_tier": 1,
                "source_type": "arxiv",
                "description": abstract,
                "content": abstract,
                "published_at": parse_date(entry.findtext("atom:published", namespaces=NS)),
                "source_updated_at": parse_date(
                    entry.findtext("atom:updated", namespaces=NS)
                ),
                "content_status": "research_abstract",
                "authors": [clean_text(a.findtext("atom:name", default="", namespaces=NS)) for a in entry.findall("atom:author", NS)],
                "arxiv_id": entry.findtext("atom:id", default="", namespaces=NS).rsplit("/", 1)[-1],
                "categories": categories,
                "peer_reviewed": False,
            }
        )
    return papers


def collect_arxiv(
    categories: tuple[str, ...] = (
        "cs.AI",
        "cs.LG",
        "cs.RO",
        "astro-ph",
        "q-bio",
        "physics",
    ),
) -> list[dict]:
    papers_by_id = {}
    failures = []
    try:
        max_results = int(os.getenv("ARXIV_MAX_RESULTS_PER_CATEGORY", "5"))
    except ValueError:
        max_results = 5
    max_results = max(1, min(max_results, 50))
    for index, category in enumerate(categories):
        if index:
            time.sleep(3)
        try:
            response = requests.get(
                API_URL,
                params={
                    "search_query": f"cat:{category}",
                    "sortBy": "submittedDate",
                    "sortOrder": "descending",
                    "max_results": max_results,
                },
                headers={"User-Agent": "PersonalAINewsAssistant/1.0 (personal news reader)"},
                timeout=(4, 15),
            )
            response.raise_for_status()
            papers_by_id.update(
                (paper["arxiv_id"], paper)
                for paper in parse_arxiv(response.text)
            )
        except (requests.RequestException, ET.ParseError, ValueError) as exc:
            failures.append(category)
            LOG.warning("arXiv category %s failed (%s)", category, type(exc).__name__)
    if failures and not papers_by_id:
        raise RuntimeError("arXiv collection failed for every requested category")
    return list(papers_by_id.values())

