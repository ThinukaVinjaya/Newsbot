import pytest

from services.importance_service import (
    classify_notification,
    priority_for_importance,
    score_importance,
)


def important_article(category, title, source_tier=1):
    return {
        "title": title,
        "description": (
            "The announcement describes a substantial, verified development "
            "with concrete technical details, available capabilities, and "
            "relevant implications for users and researchers. "
        ) * 3,
        "category": category,
        "source_tier": source_tier,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        "importance": "HIGH",
        "importance_score": 7,
        "freshness_status": "fresh",
    }


def test_major_ai_model_release_is_immediate():
    article = important_article(
        "Artificial Intelligence",
        "OpenAI launches its new frontier model",
    )
    assert classify_notification(article)["decision"] == "IMMEDIATE"


def test_major_technology_release_is_immediate():
    article = important_article(
        "Technology",
        "Chipmaker releases its new processor",
    )
    assert classify_notification(article)["decision"] == "IMMEDIATE"


def test_major_automation_deployment_is_immediate():
    article = important_article(
        "Automation",
        "Company announces first commercial deployment of humanoid robots",
    )
    assert classify_notification(article)["decision"] == "IMMEDIATE"


def test_important_astronomy_discovery_is_immediate():
    article = important_article(
        "Astronomy and Space",
        "NASA confirms a new exoplanet discovery",
    )
    assert classify_notification(article)["decision"] == "IMMEDIATE"


def test_ordinary_relevant_story_is_digest():
    article = important_article(
        "Artificial Intelligence",
        "AI research group publishes its weekly progress update",
    )
    article.update(
        importance="MEDIUM",
        importance_score=4,
        description="A routine status update about the team's ongoing work.",
    )
    decision = classify_notification(article)
    assert decision["decision"] == "DIGEST"
    assert decision["intelligence_classification"] == "STANDARD"
    assert classify_notification(article)["priority"] == "P2"


def test_fresh_p3_relevant_story_is_immediately_eligible():
    article = important_article(
        "Astronomy and Space",
        "NASA confirms a new exoplanet discovery",
    )
    article.update(
        importance="LOW",
        importance_score=3,
        freshness_status="fresh",
    )
    decision = classify_notification(article)
    assert decision["decision"] == "IMMEDIATE"
    assert decision["priority"] == "P3"


def test_missing_priority_does_not_block_relevant_news():
    article = important_article(
        "Technology",
        "Technology platform releases its new operating system",
    )
    article.pop("importance", None)
    article.pop("importance_score", None)
    decision = classify_notification(article)
    assert decision["decision"] == "IMMEDIATE"
    assert decision["priority"] in {"P2", "P3"}


def test_relevant_metadata_only_story_remains_digest_eligible():
    decision = classify_notification({
        "title": "Generative AI and the future of writing",
        "description": (
            "A report discusses generative AI, human creativity, and how "
            "language tools are changing creative work across industries."
        ),
        "category": "AI",
        "source_tier": 4,
        "content_status": "metadata_only",
        "verification_status": "INSUFFICIENT_CONTENT",
        "importance": "LOW",
        "freshness_status": "fresh",
    })

    assert decision["decision"] == "DIGEST"
    assert decision["priority"] == "P3"
    assert decision["primary_category"] == "AI"
    assert decision["evidence_confidence"] == "LOW"


def test_promotional_automation_services_are_skipped():
    decision = classify_notification({
        "title": "Festo offers industrial automation consulting services",
        "description": (
            "The contractor offers factory control services for manufacturers. "
            "Request a demo to review packages and pricing. "
        ) * 3,
        "category": "Automation & Robotics",
        "source_tier": 1,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        "freshness_status": "fresh",
        "importance": "MEDIUM",
    })

    assert decision["decision"] == "SKIP"
    assert decision["reason"] == "promotional_or_shopping_content"


@pytest.mark.parametrize(
    "title",
    [
        "Free online AI security course opens for enrollment",
        "AI security team is hiring: join our team",
    ],
)
def test_promotional_courses_and_recruitment_are_skipped(title):
    article = {
        "title": title,
        "category": "AI",
        "source_tier": 2,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        "freshness_status": "fresh",
        "description": (
            "The organization invites people to enroll in its new program."
        ),
        "content": (
            "The announcement describes an opportunity to participate. "
            "This is not a research result or substantial technical release."
        ),
    }

    decision = classify_notification(article)

    assert decision["decision"] == "SKIP"
    assert decision["reason"] == "promotional_or_shopping_content"


def test_routine_solstice_calendar_story_is_not_digest_news():
    article = {
        "title": "Winter solstice 2026 marks the shortest day of the year",
        "category": "Astronomy & Space",
        "source_tier": 2,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        "freshness_status": "fresh",
        "description": (
            "The annual solstice marks the shortest day and longest night."
        ),
        "content": (
            "The seasonal event occurs each year as Earth's axial tilt "
            "changes the amount of daylight."
        ),
    }

    decision = classify_notification(article)

    assert decision["decision"] == "SKIP"
    assert decision["reason"] == "low_value_routine_content"


def test_genuine_automation_product_announcement_is_digest_not_advertisement():
    decision = classify_notification({
        "title": "Festo launches a new automation platform",
        "description": (
            "The platform integrates programmable controllers and pneumatic "
            "actuators for industrial production lines. "
        ) * 3,
        "category": "Automation & Robotics",
        "source_tier": 1,
        "content_status": "full",
        "verification_status": "PRIMARY_SOURCE",
        "freshness_status": "fresh",
        "importance": "MEDIUM",
    })

    assert decision["decision"] == "DIGEST"


def test_irrelevant_story_is_skipped():
    article = important_article(
        "Artificial Intelligence",
        "Local football club wins the weekend match",
    )
    assert classify_notification(article)["decision"] == "SKIP"


def test_security_alert_keeps_its_separate_immediate_route():
    decision = classify_notification({
        "category": "Cybersecurity",
        "alert_id": "incident-1",
        "severity": "ORANGE",
    })
    assert decision == {
        "decision": "IMMEDIATE",
        "reason": "security_alert_uses_dedicated_delivery",
        "category": "Cybersecurity",
        "priority": "P1",
        "priority_rank": 30,
    }


def test_major_cybersecurity_article_is_immediate_without_changing_alert_route():
    article = important_article(
        "Cybersecurity",
        "Researchers confirm an actively exploited zero-day vulnerability",
    )
    decision = classify_notification(article)
    assert decision["decision"] == "IMMEDIATE"


def test_major_development_scores_high_for_category_specific_evidence():
    article = important_article(
        "Technology",
        "Chipmaker releases its new processor",
        source_tier=2,
    )
    result = score_importance(article)
    assert result["importance"] == "HIGH"
    assert result["major_development"] is True


def test_important_official_development_can_rank_critical_with_body_evidence():
    result = score_importance({
        "title": "Astronomers confirm first detection of an exoplanet atmosphere",
        "description": (
            "The observatory team confirmed the first confirmed detection of this "
            "atmospheric compound in an exoplanet. " * 4
        ),
        "category": "Astronomy and Space",
        "source_tier": 1,
        "content_status": "full",
    })
    assert result["importance"] == "CRITICAL"
    assert result["importance_score"] >= 7


def test_routine_item_does_not_rank_critical():
    result = score_importance({
        "title": "Weekly updates",
        "description": "Routine status update",
        "category": "Technology",
        "source_tier": 3,
    })
    assert result["importance"] != "CRITICAL"


def test_dramatic_breakthrough_headline_alone_does_not_rank_critical():
    result = score_importance({
        "title": "New breakthrough changes everything",
        "description": "A breakthrough has been announced.",
        "category": "Artificial Intelligence",
        "source_tier": 1,
        "content_status": "full",
    })
    assert result["importance"] in {"LOW", "MEDIUM"}


def test_routine_robotics_and_preprint_research_do_not_rank_high():
    routine = score_importance({
        "title": "Robotics team announces a routine software update",
        "description": "Routine update notes with no major capability changes. " * 5,
        "category": "Automation",
        "source_tier": 1,
        "content_status": "partial",
    })
    research = score_importance({
        "title": "New machine learning method",
        "description": "A preliminary arXiv paper proposes an approach. " * 8,
        "category": "Artificial Intelligence",
        "source_tier": 1,
        "source_type": "arxiv",
        "content_status": "research_abstract",
    })
    assert routine["importance"] in {"LOW", "MEDIUM"}
    assert research["importance"] == "MEDIUM"


def test_mission_failure_headline_alone_does_not_rank_critical():
    result = score_importance({
        "title": "Mission failure reported",
        "description": "The mission failed. " * 20,
        "category": "Astronomy and Space",
        "source_tier": 1,
        "content_status": "full",
    })
    assert result["importance"] != "CRITICAL"


def test_importance_can_return_all_four_levels_conservatively():
    critical = score_importance({
        "title": "New planetary defense mission succeeds",
        "description": "The planetary defense test changed the asteroid's orbit. " * 8,
        "category": "Astronomy and Space",
        "source_tier": 1,
        "content_status": "full",
    })
    high = score_importance({
        "title": "New AI system enters production availability",
        "description": "Production availability begins after independent evaluation. " * 8,
        "category": "Artificial Intelligence",
        "source_tier": 1,
        "content_status": "full",
    })
    medium = score_importance({
        "title": "New astronomy instrument announced",
        "description": "The observatory described the design and planned capabilities. " * 5,
        "category": "Astronomy and Space",
        "source_tier": 2,
        "content_status": "partial",
    })
    low = score_importance({
        "title": "Routine weekly update",
        "description": "Routine status update.",
        "category": "Technology",
        "source_tier": 4,
        "content_status": "metadata_only",
    })
    assert [item["importance"] for item in (critical, high, medium, low)] == [
        "CRITICAL", "HIGH", "MEDIUM", "LOW"
    ]


def test_priority_mapping_is_explicit_and_deterministic():
    assert {
        "CRITICAL": "P0",
        "HIGH": "P1",
        "MEDIUM": "P2",
        "LOW": "P3",
    } == {
        importance: priority_for_importance(importance)
        for importance in ("CRITICAL", "HIGH", "MEDIUM", "LOW")
    }
