from __future__ import annotations

import re


CANONICAL_GENERAL_CATEGORIES = (
    "AI",
    "Technology",
    "Automation & Robotics",
    "Astronomy & Space",
)
CANONICAL_CATEGORIES = (*CANONICAL_GENERAL_CATEGORIES, "Cybersecurity")

_CATEGORY_ALIASES = {
    "ai": "AI",
    "artificial intelligence": "AI",
    "technology": "Technology",
    "automation": "Automation & Robotics",
    "automation & robotics": "Automation & Robotics",
    "automation and robotics": "Automation & Robotics",
    "astronomy": "Astronomy & Space",
    "astronomy & space": "Astronomy & Space",
    "astronomy and space": "Astronomy & Space",
    "cybersecurity": "Cybersecurity",
}

_CATEGORY_VARIANTS = {
    "AI": ("AI", "Artificial Intelligence"),
    "Technology": ("Technology",),
    "Automation & Robotics": (
        "Automation",
        "Automation & Robotics",
        "Automation and Robotics",
    ),
    "Astronomy & Space": (
        "Astronomy",
        "Astronomy & Space",
        "Astronomy and Space",
        "Astronomy and  Space",
    ),
    "Cybersecurity": ("Cybersecurity",),
}


def normalize_category(value: object) -> str | None:
    normalized = " ".join(str(value or "").strip().casefold().split())
    return _CATEGORY_ALIASES.get(normalized)


def category_aliases(value: object) -> list[str]:
    canonical = normalize_category(value)
    if canonical is None:
        raw = str(value or "").strip()
        return [raw] if raw else []
    return list(_CATEGORY_VARIANTS[canonical])


ASTRO_PATTERN = re.compile(
    r"\b(space\s*(agency|mission)|moon|mars|lunar|orbit|"
    r"spacecraft|rocket|satellite|astronomy|astronomical|exoplanet|"
    r"telescope|galaxy|black hole|planetary science|solar storm|space weather|"
    r"jwst|asteroid|space exploration)\b",
    re.I,
)
ROBOTICS_PATTERN = re.compile(
    r"\b(robotics|robotic|humanoid|industrial robot|robot arm|"
    r"autonomous manufacturing|sim-to-real|robot control|robot perception|"
    r"robot manipulation|physical ai|autonomous robotic)\b",
    re.I,
)
AUTOMATION_PATTERN = re.compile(
    r"\b(industrial automation|factory automation|manufacturing automation|"
    r"autonomous system|autonomous systems|process automation)\b",
    re.I,
)
AI_PATTERN = re.compile(
    r"\b(artificial intelligence|generative ai|machine learning|deep learning|"
    r"frontier model|foundation model|language model|large language model|"
    r"llm|ai model|ai research|ai agent|ai safety|reasoning model|"
    r"neural network|model training|model release|model evaluation)\b",
    re.I,
)
TECHNOLOGY_PATTERN = re.compile(
    r"\b(software|software package|package release|packages?|operating system|hardware|semiconductor|processor|chip|"
    r"cloud computing|internet infrastructure|developer tool|platform|"
    r"cybersecurity|technology product|data center)\b",
    re.I,
)
CONSUMER_APP_PATTERN = re.compile(
    r"\b(astrology|dating app|astrology app)\b",
    re.I,
)


def infer_primary_category(
    title: object = "",
    description: object = "",
    content: object = "",
    source_category: object = None,
) -> str | None:
    """Choose a category from subject evidence; source metadata cannot override content."""
    text = " ".join(str(value or "") for value in (title, description, content))
    if CONSUMER_APP_PATTERN.search(text):
        return None
    category_patterns = {
        "AI": AI_PATTERN,
        "Technology": TECHNOLOGY_PATTERN,
        "Automation & Robotics": re.compile(
            rf"(?:{ROBOTICS_PATTERN.pattern})|(?:{AUTOMATION_PATTERN.pattern})",
            re.I,
        ),
        "Astronomy & Space": ASTRO_PATTERN,
    }
    sections = (
        (str(title or ""), 4),
        (str(description or ""), 2),
        (str(content or ""), 1),
    )
    scores = {
        category: sum(
            weight
            for section, weight in sections
            if pattern.search(section)
        )
        for category, pattern in category_patterns.items()
    }
    for category in (
        "AI",
        "Automation & Robotics",
        "Astronomy & Space",
    ):
        if scores[category]:
            scores[category] += 1
    best_score = max(scores.values(), default=0)
    if best_score == 0:
        return None
    best = [
        category
        for category, score in scores.items()
        if score == best_score
    ]
    if len(best) != 1:
        return None
    return best[0]
