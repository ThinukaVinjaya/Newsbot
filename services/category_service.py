from __future__ import annotations

import re


CANONICAL_GENERAL_CATEGORIES = (
    "AI",
    "Technology",
    "Automation & Robotics",
    "Astronomy & Space",
    "Science & Research",
)
CANONICAL_CATEGORIES = (*CANONICAL_GENERAL_CATEGORIES, "Cybersecurity")

CATEGORY_DISPLAY_NAMES = {
    "AI": "Artificial Intelligence",
    "Technology": "Technology",
    "Automation & Robotics": "Automation & Robotics",
    "Astronomy & Space": "Astronomy & Space",
    "Science & Research": "Science & Research",
    "Cybersecurity": "Cybersecurity",
}

_CATEGORY_ALIASES = {
    "ai": "AI",
    "artificial intelligence": "AI",
    "technology": "Technology",
    "tech": "Technology",
    "automation": "Automation & Robotics",
    "robotics": "Automation & Robotics",
    "automation & robotics": "Automation & Robotics",
    "automation and robotics": "Automation & Robotics",
    "astronomy": "Astronomy & Space",
    "space": "Astronomy & Space",
    "astronomy & space": "Astronomy & Space",
    "astronomy and space": "Astronomy & Space",
    "science": "Science & Research",
    "research": "Science & Research",
    "science & research": "Science & Research",
    "science and research": "Science & Research",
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
    "Science & Research": (
        "Science",
        "Research",
        "Science & Research",
        "Science and Research",
    ),
    "Cybersecurity": ("Cybersecurity",),
}


def normalize_category(value: object) -> str | None:
    normalized = " ".join(str(value or "").strip().casefold().split())
    return _CATEGORY_ALIASES.get(normalized)


def category_display_name(value: object) -> str:
    canonical = normalize_category(value)
    if canonical:
        return CATEGORY_DISPLAY_NAMES[canonical]
    return str(value or "General News").strip() or "General News"


def category_aliases(value: object) -> list[str]:
    canonical = normalize_category(value)
    if canonical is None:
        raw = str(value or "").strip()
        return [raw] if raw else []
    return list(_CATEGORY_VARIANTS[canonical])


ASTRO_PATTERN = re.compile(
    r"\b(space\s*(agency|mission|launch|station|shuttle|flight|telescope|probe|exploration)|"
    r"human spaceflight|rocket launch|lunar mission|mars mission|"
    r"astronauts?|cosmonauts?|orbiter|lander|rover|"
    r"moon|mars|lunar|jupiter|saturn|uranus|neptune|europa|titan|enceladus|"
    r"orbit(?:al)?|spacecraft|rocket|satellite|astronomy|"
    r"astronomical|astrophysics|exoplanets?|planets?|telescopes?|galax(?:y|ies)|"
    r"black holes?|neutron stars?|pulsars?|quasars?|dark matter|dark energy|"
    r"cosmolog(?:y|ical)|early universe|cosmic rays?|interstellar|near-earth objects?|"
    r"planetary science|planetary defense|astrobiology|extraterrestrial|biosignatures?|habitable zone|"
    r"solar storm|solar flare|space weather|meteor showers?|celestial events?|"
    r"jwst|james webb|hubble|nancy grace roman|roman space telescope|chandra|"
    r"euclid|tess|gaia|vera\s*(?:c\.\s*)?rubin|alma|eso observatory|"
    r"starship|starlink|artemis|falcon\s*9|blue origin|mars rover|"
    r"asteroids?|comets?|nebulas?|nebulae|supernovas?|supernovae|cosmos|cosmic|"
    r"eclipse|meteors?|solstice|northern lights|aurora(?:e)?|geomagnetic storm|"
    r"gravitational waves?|gamma-ray bursts?|fast radio bursts?)\b",
    re.I,
)
ASTRO_ORGANIZATION_PATTERN = re.compile(
    r"\b(nasa|esa|isro|spacex|jaxa|cnsa|jpl|eso|roscosmos|rocket lab)\b",
    re.I,
)
ASTRO_SUBJECT_CONTEXT_PATTERN = re.compile(
    r"\b(space|rocket|launch|orbit|satellite|moon|lunar|mars|planet|telescope|"
    r"astronaut|spacecraft|capsule|mission|starship|falcon|artemis|galaxy|cosmos|"
    r"astro|exoplanet|nebula|supernova|black hole|neutron star|dark matter|dark energy|"
    r"cosmolog|rover|lander|orbiter|probe|observatory|solar|spaceflight|payload|space station)\b",
    re.I,
)
ASTRO_CYBER_EXCLUDE_PATTERN = re.compile(
    r"\b(cve-\d{4}-\d+|vulnerability|zero-day|0-day|ransomware|malware|"
    r"cyberattack|cyber\s*attack|data breach|exploit(?:ed|ation)?|rce|phishing|"
    r"threat actor|botnet|trojan)\b",
    re.I,
)
ASTRO_TECH_EXCLUDE_PATTERN = re.compile(
    r"\b(satellite (?:imagery|analytics|data|fleet) (?:software|platform|saas|api)|"
    r"commercial satellite software)\b",
    re.I,
)
ASTRO_DISCOVERY_OVERRIDE_PATTERN = re.compile(
    r"\b(exoplanets?|galax(?:y|ies)|telescopes?|nebulas?|nebulae|"
    r"supernovas?|supernovae|black holes?|astronomy|astrophysics|cosmology)\b",
    re.I,
)
ROBOTICS_PATTERN = re.compile(
    r"\b(robots?|robotics|robotic|humanoid|industrial robot|robot arm|"
    r"robotic arm|robotics framework|robot software framework|"
    r"robot operating system|ros\s*2|ros2|autonomous manufacturing|"
    r"sim-to-real|robot control|robot perception|robot manipulation|"
    r"physical ai|autonomous robotic|drone swarm|autonomous vehicle|"
    r"autonomous driving|self-driving|waymo|boston dynamics|quadruped|"
    r"lidar|actuator|manipulator|dexterous hand)\b",
    re.I,
)
AUTOMATION_PATTERN = re.compile(
    r"\b(industrial automation|factory automation|manufacturing automation|"
    r"autonomous system|autonomous systems|process automation|"
    r"automation platform|automation technology|industrial control|"
    r"programmable logic controller|pneumatic actuator|factory equipment|"
    r"warehouse automation|robotic automation|cobots?|collaborative robot)\b",
    re.I,
)
AI_PATTERN = re.compile(
    r"\b(artificial intelligence|generative ai|machine learning|deep learning|"
    r"frontier model|foundation model|language model|large language model|"
    r"multimodal model|multimodal ai|vision[- ]language|llm|vlm|"
    r"ai model|ai research|ai security|ai applications?|ai system|"
    r"ai policy|ai governance|ai regulation|ai chip|ai infrastructure|"
    r"ai and human development|ai in social life|ai[- ]agents?|agentic ai|"
    r"ai[- ]powered|ai safety|reasoning model|diffusion model|"
    r"neural network|transformer model|model training|model release|"
    r"model evaluation|open[- ]weights?|fine[- ]tuning|benchmark|"
    r"reinforcement learning|computer vision|nlp|inference|"
    r"speech recognition|asr|nemotron|whisper|synthetic data|embeddings|"
    r"retrieval-augmented|text-to-speech|tts|voice model|"
    r"claude|gemini|gpt(?:-[\w.]+)?|llama|deepseek|qwen|mistral|grok)\b",
    re.I,
)
AI_ORGANIZATION_PATTERN = re.compile(
    r"\b(anthropic|openai|deepmind|mistral ai|hugging face|xai|cohere|stability ai)\b",
    re.I,
)
AI_SUBJECT_CONTEXT_PATTERN = re.compile(
    r"\b(ai|artificial intelligence|model|language|llm|research|safety|"
    r"agents?|training|reasoning|inference|neural network|generative|"
    r"benchmark|weights|token|multimodal|assistant|chatbot)\b",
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
    r"hardware|semiconductor|processor|microchip|chipmaker|chips?|gpu|cpu|tpu|"
    r"tsmc|2nm|3nm|risc-v|webassembly|linux|kernel|windows|macos|android|ios|"
    r"quantum computing|cloud computing|cloud platform|cloud service|aws|azure|cloudflare|"
    r"platform (?:release|update|service|launch)|new platform|service (?:release|update|launch)|"
    r"internet infrastructure|developer tools?|developer platform|api|firmware|server|"
    r"software engineering|software development|enterprise technology|outage|"
    r"enterprise software|business software|programming language|browser|firefox|chrome|"
    r"open[- ]source|database system|software framework|application framework|"
    r"web browser|smartphone|laptop|silicon|data center|it infrastructure|"
    r"technology product|tech company|telecom|5g|6g|cybersecurity)\b",
    re.I,
)
CONSUMER_APP_PATTERN = re.compile(
    r"\b(astrology|dating app|astrology app|horoscope)\b",
    re.I,
)
SCIENCE_RESEARCH_PATTERN = re.compile(
    r"\b(peer[- ]reviewed|scientific discovery|scientific study|researchers? discovered|"
    r"laboratory experiment|clinical trial|physics|particle physics|quantum physics|"
    r"quantum science|quantum computing research|quantum research|quantum mechanics|"
    r"quantum entanglement|qubit|"
    r"chemistry|biochemistry|biology|biotechnology|genetics|genomics|crispr|"
    r"microbiology|immunology|synthetic biology|evolutionary biology|cell biology|"
    r"ecology|biodiversity|ecosystems?|zoology|entomology|species|wildlife biology|wildlife conservation|conservation biology|marine biology|botany|soil science|soil organic carbon|"
    r"neuroscience|medical research|biomedical research|drug discovery|vaccine research|materials science|nanotechnology|"
    r"geolog(?:y|ical)|geophysics|volcanology|seismology|oceanography|paleontology|anthropology|applied mathematics|mathematical discovery|"
    r"superconductor|nuclear fusion|fusion energy|climate science|environmental science|"
    r"archaeolog(?:y|ical)|molecular biology|journal nature|journal science|preprint|"
    r"experimental (?:study|research|experiment)|university researchers?|"
    r"scientists? (?:discover|discovered|find|found|develop|developed)|"
    r"research (?:paper|study|study group|findings|breakthrough)|"
    r"study (?:finds|suggests|shows|reports|published)|findings?\s+(?:show|suggest|reveal))\b",
    re.I,
)


def category_subject_match(category: str, text: object) -> bool:
    """Match article subject evidence without treating an organization name alone as proof."""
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
    if category == "Astronomy & Space":
        if ASTRO_CYBER_EXCLUDE_PATTERN.search(subject):
            return False
        if (
            ASTRO_TECH_EXCLUDE_PATTERN.search(subject)
            and not ASTRO_DISCOVERY_OVERRIDE_PATTERN.search(subject)
        ):
            return False
        return bool(
            ASTRO_PATTERN.search(subject)
            or (
                ASTRO_ORGANIZATION_PATTERN.search(subject)
                and ASTRO_SUBJECT_CONTEXT_PATTERN.search(subject)
            )
        )
    pattern = {
        "Technology": TECHNOLOGY_PATTERN,
        "Science & Research": SCIENCE_RESEARCH_PATTERN,
    }.get(category)
    return bool(pattern and pattern.search(subject))


def infer_primary_category(
    title: object = "",
    description: object = "",
    content: object = "",
    source_category: object = None,
) -> str | None:
    """Choose a category from subject evidence; use source_category only to break genuine ties."""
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
        for category in CANONICAL_GENERAL_CATEGORIES
    }
    subject_sections = (str(title or ""), str(description or ""))
    for category in (
        "AI",
        "Automation & Robotics",
        "Astronomy & Space",
        "Science & Research",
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
    if len(best) == 1:
        return best[0]
    # Break genuine multi-category ties using the source category if it is among the tied winners.
    # Otherwise use canonical category order only after subject evidence was matched.
    normalized_source = normalize_category(source_category)
    if normalized_source in best:
        return normalized_source
    return next((cat for cat in CANONICAL_GENERAL_CATEGORIES if cat in best), None)
