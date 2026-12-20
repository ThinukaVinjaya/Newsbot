from __future__ import annotations

import re

CATEGORY_ALIASES = {
    "ai": "Artificial Intelligence",
    "artificial intelligence": "Artificial Intelligence",
    "technology": "Technology",
    "automation": "Automation",
    "automation & robotics": "Automation",
    "automation and robotics": "Automation",
    "astronomy": "Astronomy and Space",
    "astronomy & space": "Astronomy and Space",
    "astronomy and space": "Astronomy and Space",
    "cybersecurity": "Cybersecurity",
}

CATEGORY_RELEVANCE_PATTERNS = {
    "Artificial Intelligence": re.compile(
        r"\b(ai|artificial intelligence|machine learning|deep learning|"
        r"neural network|language model|llm|foundation model|openai|"
        r"deepmind|gemini|claude|gpt|hugging face)\b",
        re.I,
    ),
    "Technology": re.compile(
        r"\b(technology|software|hardware|semiconductor|chip|processor|"
        r"operating system|cybersecurity|computer|smartphone|internet|"
        r"quantum computing|data center|cloud platform)\b",
        re.I,
    ),
    "Automation": re.compile(
        r"\b(robot|robotics|automation|autonomous|industrial system|"
        r"factory|ros 2|ros2|humanoid|robotic arm)\b",
        re.I,
    ),
    "Astronomy and Space": re.compile(
        r"\b(astronomy|astronomical|space|nasa|esa|jwst|telescope|"
        r"exoplanet|planet|asteroid|lunar|moon|mars|orbit|spacecraft|"
        r"rocket|satellite|cosmic|galaxy)\b",
        re.I,
    ),
    "Cybersecurity": re.compile(
        r"\b(cybersecurity|cyber security|vulnerability|zero[- ]day|"
        r"ransomware|malware|security patch|data breach|"
        r"actively exploited|security advisory|cve-\d{4}-\d+)\b",
        re.I,
    ),
}

CATEGORY_MAJOR_PATTERNS = {
    "Artificial Intelligence": re.compile(
        r"\b(frontier model|foundation model|reasoning breakthrough|"
        r"state[- ]of[- ]the[- ]art|major model release|"
        r"safety evaluation|ai safety|"
        r"(?:releases?|launches?|unveils?|announces?)\s+"
        r"(?:its\s+)?(?:new\s+)?(?:frontier\s+)?"
        r"(?:model|gpt|gemini|claude)\b)\b",
        re.I,
    ),
    "Technology": re.compile(
        r"\b(critical vulnerability|zero[- ]day|"
        r"quantum computing breakthrough|major software release|"
        r"major hardware release|first commercial|"
        r"regulatory approval|"
        r"(?:launches?|unveils?|releases?)\s+"
        r"(?:its\s+)?(?:new\s+)?(?:chip|processor|platform|operating system)\b)",
        re.I,
    ),
    "Automation": re.compile(
        r"\b(robotics breakthrough|autonomous system deployment|"
        r"industrial deployment|commercial deployment|"
        r"humanoid robot|factory deployment|"
        r"(?:first|large[- ]scale)\s+(?:commercial\s+)?deployment)\b",
        re.I,
    ),
    "Astronomy and Space": re.compile(
        r"\b(confirmed discovery|first detection|mission success|"
        r"mission failure|planetary defense|lunar landing|"
        r"asteroid interception|"
        r"(?:confirms?|confirmed).{0,40}"
        r"(?:new\s+)?(?:exoplanet|planet|asteroid|galaxy|black hole)"
        r".{0,30}discovery|"
        r"(?:confirms?|discovers?|detects?)\s+"
        r"(?:the\s+)?(?:first\s+)?(?:new\s+)?"
        r"(?:exoplanet|planet|asteroid|galaxy|black hole)\b|"
        r"(?:launches?|lands?)\s+(?:a\s+)?(?:major\s+)?"
        r"(?:mission|spacecraft|lunar lander)\b)",
        re.I,
    ),
    "Cybersecurity": re.compile(
        r"\b(actively exploited|critical vulnerability|zero[- ]day|"
        r"ransomware campaign|major data breach|"
        r"emergency security update|security patch for|"
        r"critical security advisory)\b",
        re.I,
    ),
}

NOVELTY_PATTERN = re.compile(
    r"\b(new|first|launch(?:es|ed)?|announc\w*|discover\w*|release\w*)\b",
    re.I,
)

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

SUBSTANTIAL_CONTENT_MIN_LENGTH = 150
IMMEDIATE_SCORE_THRESHOLD = 6


def priority_for_importance(importance: object) -> str:
    normalized = str(importance or "").upper()
    return {
        "CRITICAL": "P0",
        "HIGH": "P1",
        "MEDIUM": "P2",
        "LOW": "P3",
    }.get(normalized, "P3")


def priority_rank(priority: object) -> int:
    return {
        "P0": 40,
        "P1": 30,
        "P2": 20,
        "P3": 10,
        "SKIP": 0,
    }.get(str(priority or "").upper(), 0)


def _category_name(value: object) -> str | None:
    return CATEGORY_ALIASES.get(str(value or "").strip().casefold())


def score_importance(article: dict) -> dict:
    title = str(article.get("title", ""))
    description = str(article.get("description", ""))
    content = str(article.get("content", ""))

    text = f"{title} {description} {content}".lower()
    evidence = f"{description} {content}".strip()

    novelty = (
        1
        if NOVELTY_PATTERN.search(f"{title} {description}")
        else 0
    )

    try:
        source_tier = int(article.get("source_tier", 3))
    except (TypeError, ValueError):
        source_tier = 4

    source_tier = min(max(source_tier, 1), 4)
    source_score = max(0, 3 - source_tier)

    category = _category_name(article.get("category"))
    relevance = 2 if category in CATEGORY_MAJOR_PATTERNS else 0

    major_development = bool(
        category in CATEGORY_MAJOR_PATTERNS
        and CATEGORY_MAJOR_PATTERNS[category].search(text)
    )
    impact = (
        2
        if (
            major_development
            or any(term in text for term in HIGH_IMPACT_TERMS)
        )
        else 0
    )

    research = (
        1
        if article.get("source_type") == "arxiv"
        else 0
    )

    score = (
        relevance
        + novelty
        + impact
        + source_score
        + research
    )

    substantial_content = (
        article.get("content_status")
        in {"full", "partial", "research_abstract"}
        and len(evidence) >= SUBSTANTIAL_CONTENT_MIN_LENGTH
    )

    evidence_lower = evidence.lower()

    critical_evidence = (
        source_tier <= 2
        and substantial_content
        and (
            (
                "planetary defense" in evidence_lower
                and re.search(
                    r"(changed|altered|shifted).{0,80}(orbit|trajectory)",
                    evidence,
                    re.I,
                )
            )
            or (
                "first confirmed detection" in evidence_lower
                and "exoplanet" in evidence_lower
                and "atmospher" in evidence_lower
            )
        )
    )

    level = (
        "CRITICAL"
        if score >= 7 and critical_evidence
        else "HIGH"
        if (
            score >= IMMEDIATE_SCORE_THRESHOLD
            and substantial_content
            and impact > 0
            and not research
        )
        else "MEDIUM"
        if score >= 3
        else "LOW"
    )

    # Preliminary research remains MEDIUM rather than HIGH/CRITICAL.
    if research and level in {"HIGH", "CRITICAL"}:
        level = "MEDIUM"

    return {
        "importance": level,
        "priority": priority_for_importance(level),
        "priority_rank": priority_rank(priority_for_importance(level)),
        "importance_score": score,
        "major_development": major_development,
        "score_components": {
            "relevance": relevance,
            "novelty": novelty,
            "potential_impact": impact,
            "source_quality": source_score,
            "preliminary_research": research,
        },
    }


def classify_notification(article: dict) -> dict[str, object]:
    """Classify an analyzed article without conflating news and security alerts."""
    category = _category_name(article.get("category"))
    if category is None:
        return {
            "decision": "SKIP",
            "reason": "unsupported_category",
            "category": str(article.get("category") or "unknown"),
            "priority": "SKIP",
            "priority_rank": 0,
            "intelligence_classification": "LOW_VALUE",
            "classification_confidence": "LOW",
        }
    if category == "Cybersecurity":
        if (
            article.get("alert_id") or article.get("incident_id")
        ) and str(article.get("severity") or "").upper() in {
            "RED",
            "ORANGE",
            "BLUE",
            "GREEN",
        }:
            return {
                "decision": "IMMEDIATE",
                "reason": "security_alert_uses_dedicated_delivery",
                "category": category,
                "priority": "P0" if str(article.get("severity")).upper() == "RED" else "P1",
                "priority_rank": 40 if str(article.get("severity")).upper() == "RED" else 30,
            }

    freshness = article.get("freshness_status")
    if freshness and freshness != "fresh":
        return {
            "decision": "SKIP",
            "reason": f"article_{freshness}",
            "category": category,
            "priority": "SKIP",
            "priority_rank": 0,
            "intelligence_classification": "LOW_VALUE",
            "classification_confidence": "HIGH",
        }

    text = " ".join(
        str(article.get(field) or "")
        for field in ("title", "description", "content")
    )
    if not CATEGORY_RELEVANCE_PATTERNS[category].search(text):
        return {
            "decision": "SKIP",
            "reason": "category_content_mismatch",
            "category": category,
            "priority": "SKIP",
            "priority_rank": 0,
            "intelligence_classification": "LOW_VALUE",
            "classification_confidence": "HIGH",
        }

    try:
        source_tier = int(article.get("source_tier", 4))
    except (TypeError, ValueError):
        source_tier = 4
    content_status = article.get("content_status")
    evidence = " ".join(
        str(article.get(field) or "")
        for field in ("description", "content")
    ).strip()
    has_sufficient_evidence = (
        source_tier <= 2
        and content_status in {"full", "partial", "research_abstract"}
        and len(evidence) >= SUBSTANTIAL_CONTENT_MIN_LENGTH
        and article.get("verification_status") not in {
            "INSUFFICIENT_CONTENT",
            "UNVERIFIED",
        }
        and article.get("source_type") != "arxiv"
    )

    importance = str(article.get("importance") or "").upper()
    major_signal = bool(
        CATEGORY_MAJOR_PATTERNS[category].search(text)
        or article.get("major_development")
    )
    if has_sufficient_evidence and (
        major_signal or importance in {"HIGH", "CRITICAL"}
    ):
        confidence = (
            "HIGH"
            if source_tier == 1
            and len(evidence) >= 500
            and article.get("verification_status")
            in {"PRIMARY_SOURCE", "INDEPENDENTLY_CORROBORATED"}
            else "MEDIUM"
        )
        urgent_signal = bool(
            re.search(
                r"\b(breaking|emergency|actively exploited|mission failure)\b",
                text,
                re.I,
            )
        )
        return {
            "decision": "IMMEDIATE",
            "reason": (
                "evidence_backed_urgent_development"
                if urgent_signal
                else "evidence_backed_important_development"
            ),
            "category": category,
            "priority": priority_for_importance(importance),
            "priority_rank": priority_rank(priority_for_importance(importance)),
            "intelligence_classification": (
                "BREAKING" if urgent_signal else "IMPORTANT"
            ),
            "classification_confidence": confidence,
        }
    priority = "P2" if importance in {"MEDIUM", "HIGH"} else "P3"
    relevant_digest_article = (
        article.get("freshness_status") == "fresh"
        and article.get("verification_status") not in {
            "INSUFFICIENT_CONTENT",
            "UNVERIFIED",
        }
        and source_tier <= 3
        and len(evidence) >= 50
    )
    if relevant_digest_article:
        return {
            "decision": "DIGEST",
            "reason": "relevant_routine_development",
            "category": category,
            "priority": priority,
            "priority_rank": priority_rank(priority),
            "intelligence_classification": "STANDARD",
            "classification_confidence": (
                "MEDIUM" if source_tier <= 2 and len(evidence) >= 200 else "LOW"
            ),
        }
    return {
        "decision": "SKIP",
        "reason": "insufficient_evidence_or_source_trust",
        "category": category,
        "priority": "SKIP",
        "priority_rank": 0,
        "intelligence_classification": "LOW_VALUE",
        "classification_confidence": "LOW",
    }


def should_notify_immediately(article: dict) -> bool:
    return classify_notification(article)["decision"] == "IMMEDIATE"