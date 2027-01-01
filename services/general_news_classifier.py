from __future__ import annotations

import re

from services.category_service import (
    CANONICAL_GENERAL_CATEGORIES,
    CONSUMER_APP_PATTERN,
    category_subject_match,
    infer_primary_category,
    normalize_category,
)

# Priority-free General News classifier.
# Decisions are strictly: SEND_NOW, DIGEST, or SKIP.
# No P0/P1/P2/P3, priority scores, importance scores, or severity gates exist here.

PROMOTIONAL_PATTERN = re.compile(
    r"\b(best deal|buy now|flash sale|discount|coupon|shopping guide|"
    r"price drop|black friday|cyber monday|affiliate|promo code|"
    r"limited[- ]time offer|free trial|request (?:a )?demo|book (?:a )?demo|"
    r"contact (?:our|the) sales team|request (?:a )?quote|sponsored post|"
    r"paid partnership|we(?:'|’)re hiring|job opening|career opportunity|"
    r"apply now|join our team|free (?:online )?(?:course|training|"
    r"class|webinar|masterclass|certification)|"
    r"(?:enrol|enroll|register) (?:now|for|in))\b",
    re.I,
)

LOW_VALUE_ROUTINE_PATTERN = re.compile(
    r"\b(on this day(?: in history)?|this day in history|"
    r"from the archives|historical retrospective|throwback|"
    r"winter solstice.{0,80}(?:shortest day|longest night)|"
    r"shortest day of the year)\b",
    re.I,
)

SIGNIFICANT_DEVELOPMENT_PATTERN = re.compile(
    r"\b(launches?|launched|releases?|released|unveils?|unveiled|announces?|announced|"
    r"introduces?|introduced|discovers?|discovered|confirms?|confirmed|detects?|detected|"
    r"deploys?|deployed|deployment|breakthrough|milestone|first|new model|new chip|"
    r"new processor|operating system|open[- ]sources?|open[- ]weights?|research paper|"
    r"benchmark|mission|orbit|landing|asteroid|exoplanet|black hole|telescope|"
    r"humanoid|autonomous|regulation|policy|governance|infrastructure|acquisition|"
    r"acquires|partnership|funding|approval|major update|production|availability)\b",
    re.I,
)

ROUTINE_UPDATE_PATTERN = re.compile(
    r"\b(weekly (?:progress )?update|monthly roundup|status update|"
    r"routine (?:software )?update|minor (?:bug|maintenance)|maintenance release|"
    r"community digest|office hours|newsletter)\b",
    re.I,
)
POLITICAL_CEREMONIAL_PATTERN = re.compile(
    r"\b(applauds president|signing bipartisan|bipartisan \d{4} authorization act|"
    r"congratulates (?:the )?president|commends congress)\b",
    re.I,
)

VALID_DECISIONS = {"SEND_NOW", "DIGEST", "SKIP"}
LEGACY_DECISION_MAP = {
    "IMMEDIATE": "SEND_NOW",
    "SEND_NOW": "SEND_NOW",
    "DIGEST": "DIGEST",
    "SKIP": "SKIP",
}


def normalize_general_decision(value: object) -> str | None:
    return LEGACY_DECISION_MAP.get(str(value or "").strip().upper())


def _evidence_text(article: dict) -> str:
    return " ".join(
        str(article.get(field) or "")
        for field in ("description", "content")
    ).strip()


def _full_text(article: dict) -> str:
    return " ".join(
        str(article.get(field) or "")
        for field in ("title", "description", "content")
    ).strip()


def classify_general_news(
    article: dict,
    *,
    gemini_decision: str | None = None,
    gemini_reason: str | None = None,
    credibility_status: str | None = None,
    pre_extraction: bool = False,
) -> dict[str, object]:
    """Classify a General News article purely by category relevance and usefulness.

    NEVER reads, requires, or outputs priority, P0/P1/P2/P3, importance_score,
    or cybersecurity severity.
    """
    raw_category = article.get("category")
    category = normalize_category(raw_category)
    text = _full_text(article)
    evidence = _evidence_text(article)

    if category not in CANONICAL_GENERAL_CATEGORIES:
        inferred = infer_primary_category(
            article.get("title"),
            article.get("description"),
            article.get("content"),
            raw_category,
        )
        category = inferred

    if category not in CANONICAL_GENERAL_CATEGORIES:
        return {
            "decision": "SKIP",
            "reason": "unsupported_category",
            "category": str(raw_category or "unknown"),
            "primary_category": None,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    freshness = article.get("freshness_status")
    if freshness and freshness != "fresh":
        return {
            "decision": "SKIP",
            "reason": f"article_{freshness}",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    model_decision = normalize_general_decision(
        gemini_decision or article.get("gemini_delivery_decision")
    )
    if CONSUMER_APP_PATTERN.search(text):
        return {
            "decision": "SKIP",
            "reason": "unsupported_consumer_app",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }
    relevant = bool(
        model_decision in {"SEND_NOW", "DIGEST"}
        or article.get("category_source_fallback") is True
        or category_subject_match(category, text)
    )
    if not relevant:
        return {
            "decision": "SKIP",
            "reason": "category_content_mismatch",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    if PROMOTIONAL_PATTERN.search(text):
        return {
            "decision": "SKIP",
            "reason": "promotional_or_shopping_content",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    has_significant_signal = bool(SIGNIFICANT_DEVELOPMENT_PATTERN.search(text))
    if LOW_VALUE_ROUTINE_PATTERN.search(text) and not has_significant_signal:
        return {
            "decision": "SKIP",
            "reason": "low_value_routine_content",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    normalized_credibility = str(
        credibility_status or article.get("credibility_status") or ""
    ).strip().upper()
    verification = str(article.get("verification_status") or "UNKNOWN").upper()
    if verification == "DISPUTED":
        return {
            "decision": "SKIP",
            "reason": "disputed_source_claim",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "LOW",
        }

    # Prefer Gemini's structured content-based decision when available.
    if model_decision == "SKIP":
        return {
            "decision": "SKIP",
            "reason": gemini_reason or "gemini_classified_not_useful",
            "category": category,
            "primary_category": category,
            "relevant": False,
            "content_usefulness": "LOW",
        }

    if model_decision == "SEND_NOW":
        if POLITICAL_CEREMONIAL_PATTERN.search(text):
            return {
                "decision": "DIGEST",
                "reason": "ceremonial_political_announcement",
                "category": category,
                "primary_category": category,
                "relevant": True,
                "content_usefulness": "MEDIUM",
            }
        if len(evidence) >= 50 or len(str(article.get("title") or "").strip()) >= 20:
            if normalized_credibility == "UNCONFIRMED" and len(evidence) < 80:
                return {
                    "decision": "DIGEST",
                    "reason": "unconfirmed_limited_evidence",
                    "category": category,
                    "primary_category": category,
                    "relevant": True,
                    "content_usefulness": "MEDIUM",
                }
            return {
                "decision": "SEND_NOW",
                "reason": gemini_reason or "relevant_useful_development",
                "category": category,
                "primary_category": category,
                "relevant": True,
                "content_usefulness": "HIGH",
            }

    if model_decision == "DIGEST":
        if len(evidence) >= 40:
            return {
                "decision": "DIGEST",
                "reason": gemini_reason or "relevant_routine_development",
                "category": category,
                "primary_category": category,
                "relevant": True,
                "content_usefulness": "MEDIUM",
            }
        return {
            "decision": "SKIP",
            "reason": "insufficient_evidence",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "LOW",
        }

    # Deterministic fallback when Gemini has not yet run (e.g., pre-screening or fallback tests).
    if len(evidence) < 50:
        if pre_extraction:
            return {
                "decision": "DIGEST",
                "reason": "pending_content_extraction",
                "category": category,
                "primary_category": category,
                "relevant": True,
                "content_usefulness": "MEDIUM",
            }
        return {
            "decision": "SKIP",
            "reason": "insufficient_evidence",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "LOW",
        }

    is_routine = bool(ROUTINE_UPDATE_PATTERN.search(text))
    if verification in {"UNVERIFIED"}:
        return {
            "decision": "SKIP",
            "reason": "unverified_source",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "LOW",
        }

    if is_routine and not has_significant_signal:
        return {
            "decision": "DIGEST",
            "reason": "relevant_routine_development",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "MEDIUM",
        }

    # Relevant, fresh, non-promotional, non-routine development with usable evidence -> SEND_NOW.
    if has_significant_signal and not is_routine and verification != "INSUFFICIENT_CONTENT":
        return {
            "decision": "SEND_NOW",
            "reason": "relevant_useful_development",
            "category": category,
            "primary_category": category,
            "relevant": True,
            "content_usefulness": "HIGH",
        }

    return {
        "decision": "DIGEST",
        "reason": (
            "relevant_metadata_only"
            if verification == "INSUFFICIENT_CONTENT"
            else "relevant_routine_development"
        ),
        "category": category,
        "primary_category": category,
        "relevant": True,
        "content_usefulness": "MEDIUM",
    }
