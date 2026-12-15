from __future__ import annotations

import re

RELEVANT_CATEGORIES = {
    "Artificial Intelligence",
    "Technology",
    "Automation",
    "Astronomy and Space",
}
NOVELTY_PATTERN = re.compile(r"\b(new|first|launch(?:es|ed)?|announc\w*|discover\w*|release\w*)\b", re.I)
HIGH_IMPACT_TERMS = (
    "operational deployment",
    "regulatory approval",
    "mission success",
    "mission failure",
    "planetary defense",
    "first confirmed detection",
    "confirmed discovery",
    "independent replication",
    "production availability",
)
def score_importance(article: dict) -> dict:
    title = str(article.get("title", ""))
    description = str(article.get("description", ""))
    content = str(article.get("content", ""))
    text = f"{title} {description} {content}".lower()
    evidence = f"{description} {content}".strip()
    novelty = 1 if NOVELTY_PATTERN.search(f"{title} {description}") else 0
    impact = 2 if any(term in text for term in HIGH_IMPACT_TERMS) else 0
    try:
        source_tier = int(article.get("source_tier", 3))
    except (TypeError, ValueError):
        source_tier = 4
    source_tier = min(max(source_tier, 1), 4)
    source_score = max(0, 3 - source_tier)
    relevance = 2 if article.get("category") in RELEVANT_CATEGORIES else 0
    research = 1 if article.get("source_type") == "arxiv" else 0
    score = relevance + novelty + impact + source_score + research
    substantial_content = (
        article.get("content_status") in {"full", "partial", "research_abstract"}
        and len(evidence) >= 200
    )
    critical_evidence = (
        source_tier <= 2
        and substantial_content
        and (
            (
                "planetary defense" in evidence.lower()
                and re.search(
                    r"(changed|altered|shifted).{0,80}(orbit|trajectory)",
                    evidence,
                    re.I,
                )
            )
            or (
                "first confirmed detection" in evidence.lower()
                and "exoplanet" in evidence.lower()
                and "atmospher" in evidence.lower()
            )
        )
    )
    level = (
        "CRITICAL" if score >= 7 and critical_evidence
        else "HIGH" if score >= 7 and substantial_content and impact > 0 and not research
        else "MEDIUM" if score >= 3
        else "LOW"
    )
    if research and level in {"HIGH", "CRITICAL"}:
        level = "MEDIUM"
    return {
        "importance": level,
        "importance_score": score,
        "score_components": {
            "relevance": relevance,
            "novelty": novelty,
            "potential_impact": impact,
            "source_quality": source_score,
            "preliminary_research": research,
        },
    }

