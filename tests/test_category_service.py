from services.category_service import (
    CANONICAL_GENERAL_CATEGORIES,
    category_aliases,
    normalize_category,
)


def test_category_aliases_resolve_to_one_canonical_label():
    assert normalize_category("AI") == "Artificial Intelligence"
    assert normalize_category("automation") == "Automation & Robotics"
    assert normalize_category("Astronomy and  Space") == "Astronomy & Space"
    assert category_aliases("AI") == ["AI", "Artificial Intelligence"]


def test_general_category_set_contains_all_four_canonical_categories():
    assert CANONICAL_GENERAL_CATEGORIES == (
        "Artificial Intelligence",
        "Technology",
        "Automation & Robotics",
        "Astronomy & Space",
    )
