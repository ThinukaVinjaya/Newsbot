from __future__ import annotations


CANONICAL_GENERAL_CATEGORIES = (
    "Artificial Intelligence",
    "Technology",
    "Automation & Robotics",
    "Astronomy & Space",
)
CANONICAL_CATEGORIES = (*CANONICAL_GENERAL_CATEGORIES, "Cybersecurity")

_CATEGORY_ALIASES = {
    "ai": "Artificial Intelligence",
    "artificial intelligence": "Artificial Intelligence",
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
    "Artificial Intelligence": ("AI", "Artificial Intelligence"),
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
