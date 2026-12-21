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
    r"jwst|asteroid|space exploration|solstice|northern lights|aurora(?:e)?|"
    r"geomagnetic storm)\b",
    re.I,
)
ROBOTICS_PATTERN = re.compile(
    r"\b(robotics|robotic|humanoid|industrial robot|robot arm|"
    r"robotics framework|robot software framework|robot operating system|"
    r"autonomous manufacturing|sim-to-real|robot control|robot perception|"
    r"robot manipulation|physical ai|autonomous robotic)\b",
    re.I,
)
AUTOMATION_PATTERN = re.compile(
    r"\b(industrial automation|factory automation|manufacturing automation|"
    r"autonomous system|autonomous systems|process automation|"
    r"automation platform|automation technology|industrial control|"
    r"programmable logic controller|pneumatic actuator|factory equipment)\b",
    re.I,
)
AI_PATTERN = re.compile(
    r"\b(artificial intelligence|generative ai|machine learning|deep learning|"
    r"frontier model|foundation model|language model|large language model|"
    r"llm|ai model|ai research|ai security|ai applications?|"
    r"ai policy|ai governance|"
    r"ai and human development|ai in social life|ai[- ]agents?|agentic ai|"
    r"ai[- ]powered agents?|ai safety|reasoning model|"
    r"neural network|model training|model release|model evaluation|"
    r"claude|gemini|gpt(?:-[\w.]+)?)\b",
    re.I,
)
AI_ORGANIZATION_PATTERN = re.compile(
    r"\b(anthropic|openai|deepmind|mistral ai|hugging face)\b",
    re.I,
)
AI_SUBJECT_CONTEXT_PATTERN = re.compile(
    r"\b(ai|artificial intelligence|model|language|llm|research|safety|"
        r"agents?|training|reasoning|inference|neural network|generative)\b",
    re.I,
)
FESTO_PATTERN = re.compile(r"\bfesto\b", re.I)
FESTO_AUTOMATION_CONTEXT_PATTERN = re.compile(
    r"\b(automation|robot|industrial|factory|manufacturing|pneumatic|"
    r"motion control|programmable logic controller|plc)\b",
    re.I,
)
TECHNOLOGY_PATTERN = re.compile(
    r"\b(software|software package|package release|packages?|operating system|"
        r"hardware|semiconductor|processor|chip|cloud computing|cloud platform|"
        r"cloud service|internet infrastructure|developer tools?|developer "
        r"platform|software engineering|software development|enterprise "
        r"technology|enterprise software|business software|programming language|"
        r"database system|software framework|application framework|"
        r"cybersecurity|technology product|data center|it infrastructure)\b",
    re.I,
)
CONSUMER_APP_PATTERN = re.compile(
    r"\b(astrology|dating app|astrology app)\b",
    re.I,
)


def category_subject_match(category: str, text: object) -> bool:
    """Match article subject evidence without treating an organization as proof."""
    subject = str(text or "")
    if category == "AI":
        return bool(
            AI_PATTERN.search(subject)
            or (
                AI_ORGANIZATION_PATTERN.search(subject)
                and AI_SUBJECT_CONTEXT_PATTERN.search(subject)
            )
        )
    if category == "Automation & Robotics":
        return bool(
            ROBOTICS_PATTERN.search(subject)
            or AUTOMATION_PATTERN.search(subject)
            or (
                FESTO_PATTERN.search(subject)
                and FESTO_AUTOMATION_CONTEXT_PATTERN.search(subject)
            )
        )
    pattern = {
        "Technology": TECHNOLOGY_PATTERN,
        "Astronomy & Space": ASTRO_PATTERN,
    }.get(category)
    return bool(pattern and pattern.search(subject))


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
    sections = (
        (str(title or ""), 4),
        (str(description or ""), 2),
        (str(content or ""), 1),
    )
    scores = {
        category: sum(
            weight
            for section, weight in sections
            if category_subject_match(category, section)
        )
        for category in (
            "AI",
            "Technology",
            "Automation & Robotics",
            "Astronomy & Space",
        )
    }
    subject_sections = (str(title or ""), str(description or ""))
    for category in (
        "AI",
        "Automation & Robotics",
        "Astronomy & Space",
    ):
        if scores[category] and any(
            category_subject_match(category, section)
            for section in subject_sections
        ):
            scores[category] += 1
    best_score = max(scores.values(), default=0)
    if best_score < 2:
        return None
    best = [
        category
        for category, score in scores.items()
        if score == best_score
    ]
    if len(best) != 1:
        return None
    return best[0]
