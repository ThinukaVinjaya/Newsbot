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
        "Science & Research",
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


def test_publisher_names_do_not_override_article_subject():
    assert infer_primary_category(
        "NASA launches a new developer-support program",
        "The technology program provides software resources for researchers.",
        source_category="Astronomy & Space",
    ) == "Technology"
    assert infer_primary_category(
        "OpenAI reports quarterly revenue",
        "The company reported financial results and executive changes.",
        source_category="AI",
    ) is None


def test_ai_company_and_model_coverage_requires_ai_subject_context():
    assert infer_primary_category(
        "Anthropic introduces Claude 4.5 reasoning model",
        "The model adds a new reasoning capability.",
    ) == "AI"
    assert infer_primary_category(
        "OpenAI announces executive changes",
        "The company reports corporate changes and quarterly results.",
        source_category="AI",
    ) is None


def test_festo_industrial_automation_coverage_uses_subject_evidence():
    assert infer_primary_category(
        "Festo launches a pneumatic actuator for factory automation",
        "The control system supports manufacturing equipment.",
    ) == "Automation & Robotics"
    assert infer_primary_category(
        "Festo publishes its annual financial report",
        "The company reports revenue and executive changes.",
        source_category="Automation",
    ) is None


def test_specific_scientific_and_robotics_subjects_are_classified():
    assert infer_primary_category(
        "Robot manipulation research improves warehouse automation",
        "Researchers trained a robotic arm for precise object handling.",
    ) == "Automation & Robotics"
    assert infer_primary_category(
        "Astronomers confirm a new exoplanet",
        "The space telescope measured the planet's orbit.",
    ) == "Astronomy & Space"
    assert infer_primary_category(
        "A community event mentions AI art",
        "The event describes a local creative gathering without technical details.",
    ) is None


def test_ai_agent_coverage_uses_subject_evidence_not_apple_brand():
    assert infer_primary_category(
        "Apple is building Siri AI agents to run on your device",
        "The agents use on-device artificial intelligence to complete tasks.",
        source_category="Technology",
    ) == "AI"
    assert infer_primary_category(
        "Apple announces quarterly earnings",
        "The company reported revenue and executive changes.",
        source_category="AI",
    ) is None


def test_enterprise_technology_and_software_engineering_are_classified():
    assert infer_primary_category(
        "Enterprise technology team deploys a private cloud platform",
        "The service runs internal workloads on a managed cloud platform.",
    ) == "Technology"
    assert infer_primary_category(
        "Software engineering release improves dependency management",
        "The programming tool adds package resolution and build diagnostics.",
    ) == "Technology"


def test_robotics_framework_automation_and_space_mission_subjects_are_classified():
    assert infer_primary_category(
        "Robotics framework adds motion planning for factory arms",
        "The robot software framework targets industrial automation.",
    ) == "Automation & Robotics"
    assert infer_primary_category(
        "Space mission discovers a new exoplanet",
        "Astronomers confirmed the planet with telescope observations.",
    ) == "Astronomy & Space"


def test_aurora_and_ai_human_development_subjects_are_classified():
    assert infer_primary_category(
        "Northern lights forecast signals a strong aurora",
        "Geomagnetic activity is expected to produce aurorae.",
    ) == "Astronomy & Space"
    assert infer_primary_category(
        "UNGA 81 closes the UN AI and Human Development series",
        "The series examined AI applications in public services.",
    ) == "AI"
    assert infer_primary_category(
        "AI applications in social life raise new questions",
        "Researchers examined the impact of artificial intelligence.",
    ) == "AI"


def test_incidental_body_keyword_does_not_determine_primary_category():
    assert infer_primary_category(
        "The US is supercharging car dependency",
        "A transportation policy analysis examines highway investment.",
        "The article briefly mentions an AI navigation feature.",
    ) is None


def test_ai_category_requires_article_subject_evidence_not_body_only_match():
    assert infer_primary_category(
        "A city expands its public transport service",
        "The transit plan adds routes and lowers fares.",
        "The report briefly mentions machine learning in unrelated research.",
        source_category="AI",
    ) is None
