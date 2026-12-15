from services.importance_service import score_importance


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
