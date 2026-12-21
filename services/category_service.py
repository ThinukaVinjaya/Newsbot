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
    r"\b(nasa|esa|isro|space\s*(agency|mission)|moon|mars|lunar|orbit|"
    r"spacecraft|rocket|satellite|astronomy|astronomical|exoplanet|"
    r"telescope|galaxy|black hole|planetary|solar storm|space weather|"
    r"jwst|asteroid|space exploration|launch)\b",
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
    r"frontier model|language model|llm|ai model|ai research|ai agent|"
    r"ai safety|openai|anthropic|deepmind|gemini|claude|gpt)\b",
    re.I,
)
TECHNOLOGY_PATTERN = re.compile(
    r"\b(software|operating system|hardware|semiconductor|processor|chip|"
    r"cloud computing|internet infrastructure|developer tool|platform|"
    r"cybersecurity|technology product|data center)\b",
    re.I,
)
CONSUMER_APP_PATTERN = re.compile(
    r"\b(astrology|dating app|astrology app|consumer app|mobile app)\b",
    re.I,
)


def infer_primary_category(title: object = "", description: object = "", content: object = "", source_category: object = None) -> str | None:
    """Infer a primary category from strong subject signals, not source names or a single AI mention."""
    text = " ".join(str(value or "") for value in (title, description, content))

    if ASTRO_PATTERN.search(text):
        return "Astronomy & Space"
    if ROBOTICS_PATTERN.search(text) or AUTOMATION_PATTERN.search(text):
        return "Automation & Robotics"
    if CONSUMER_APP_PATTERN.search(text):
        return None
    if AI_PATTERN.search(text):
        return "AI"
    if TECHNOLOGY_PATTERN.search(text):
        return "Technology"

    return normalize_category(source_category)
