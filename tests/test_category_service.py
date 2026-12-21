from services.category_service import (
    CANONICAL_GENERAL_CATEGORIES,
    category_aliases,
    infer_primary_category,
    normalize_category,
)


def test_category_aliases_resolve_to_one_canonical_label():
    assert normalize_category("AI") == "AI"
    assert normalize_category("automation") == "Automation & Robotics"
    assert normalize_category("Astronomy and  Space") == "Astronomy & Space"
    assert category_aliases("AI") == ["AI", "Artificial Intelligence"]


def test_general_category_set_contains_all_four_canonical_categories():
    assert CANONICAL_GENERAL_CATEGORIES == (
        "AI",
        "Technology",
        "Automation & Robotics",
        "Astronomy & Space",
    )


def test_category_inference_uses_primary_subject():
    assert infer_primary_category(
        "NASA detects solar storm",
        "A solar storm is approaching Earth",
    ) == "Astronomy & Space"
    assert infer_primary_category(
        "Humanoid robot completes factory task",
        "An industrial robot learns manipulation",
    ) == "Automation & Robotics"
    assert infer_primary_category(
        "OpenAI launches frontier model",
        "The AI research team released a language model",
    ) == "AI"
    assert infer_primary_category(
        "Operating system update improves developer tools",
        "A new software platform launches",
    ) == "Technology"


def test_astrology_ai_app_is_not_automation():
    assert infer_primary_category(
        "In India astrology apps have overtaken dating apps",
        "The consumer apps use AI-powered recommendations",
        source_category="Automation",
    ) is None


def test_ambiguous_package_title_does_not_inherit_astronomy_category():
    assert infer_primary_category(
        "New Packages for Lyrical 2026-12-17",
        "A routine software package release.",
        source_category="Astronomy & Space",
    ) == "Technology"
