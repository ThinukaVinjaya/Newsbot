import pytest

from services.telegram_formatters import (
    format_breaking_news,
    format_security_alert,
)
from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length


def test_breaking_news_template_escapes_text_and_validates_original_link():
    messages = format_breaking_news({
        "title": "A <headline>",
        "category": "Technology",
        "importance": "HIGH",
        "publisher": "Publisher & Co",
        "published_at": "2026-12-18T10:00:00Z",
        "english_summary": "An <important> update.",
        "why_it_matters_en": "It changes a capability.",
        "why_it_matters_si": "එය පවතින හැකියාවක් වෙනස් කරයි.",
        "sinhala_summary": "සිංහල සාරාංශය",
        "url": "https://example.com/news?a=1&b=2",
    })
    rendered = "\n".join(messages)
    assert "NEWSBOT — IMPORTANT NEWS ALERT" in rendered
    assert "Importance: HIGH" in rendered
    assert "practical implications" in rendered
    assert "&lt;headline&gt;" in rendered
    assert "Publisher &amp; Co" in rendered
    assert 'href="https://example.com/news?a=1&amp;b=2"' in rendered
    assert "සිංහල සාරාංශය" in rendered
    assert "පවතින හැකියාවක්" in rendered
    assert "<important>" not in rendered


def test_breaking_news_rejects_missing_or_unsafe_source_url():
    with pytest.raises(ValueError):
        format_breaking_news({"title": "Missing link"})
    with pytest.raises(ValueError):
        format_breaking_news({
            "title": "Unsafe link",
            "url": "javascript:alert(1)",
        })


@pytest.mark.parametrize(
    ("severity", "label"),
    [
        ("RED", "RED ALERT — CRITICAL"),
        ("ORANGE", "HIGH PRIORITY"),
        ("BLUE", "CYBERSECURITY UPDATE"),
        ("GREEN", "RESOLVED / MITIGATED"),
    ],
)
def test_security_alert_templates_include_evidence_and_safe_links(severity, label):
    messages = format_security_alert({
        "severity": severity,
        "threat": "Threat <example>",
        "what_happened": "Verified source details.",
        "why_it_matters": "Some systems may be affected.",
        "confidence": "CORROBORATED",
        "affected_systems": ["Product 1 version 2"],
        "protective_actions": ["Check the vendor advisory."],
        "english_explanation": "No device scanning was performed.",
        "sinhala_explanation": "තහවුරු කළ තොරතුරු.",
        "detection_time": "2026-12-18 10:00 UTC",
        "sources": [
            {"name": "Vendor advisory", "url": "https://example.com/advisory?a=1&b=2"}
        ],
        **(
            {"what_changed": "The vendor has released a verified patch."}
            if severity == "GREEN"
            else {}
        ),
    })
    rendered = "\n".join(messages)
    assert label in rendered
    assert "Threat &lt;example&gt;" in rendered
    assert "CORROBORATED" in rendered
    assert "Check the vendor advisory." in rendered
    assert "තහවුරු කළ තොරතුරු." in rendered
    assert 'href="https://example.com/advisory?a=1&amp;b=2"' in rendered
    assert "device scanning was performed" in rendered
    assert all(telegram_text_length(message) <= SAFE_MESSAGE_LIMIT for message in messages)


def test_security_alert_requires_source_evidence_and_valid_severity():
    with pytest.raises(ValueError, match="require at least one source"):
        format_security_alert({
            "severity": "RED",
            "detection_time": "2026-12-18 10:00 UTC",
        })
    with pytest.raises(ValueError, match="severity"):
        format_security_alert({"severity": "URGENT", "sources": [{"url": "https://example.com"}]})


def test_long_security_alert_is_split_at_section_boundaries():
    messages = format_security_alert({
        "severity": "RED",
        "threat": "Critical report",
        "detection_time": "2026-12-18 10:00 UTC",
        "what_happened": "Evidence. " * 400,
        "why_it_matters": "Impact. " * 250,
        "protective_actions": ["Check official instructions. " * 100],
        "english_explanation": "Explanation. " * 500,
        "sinhala_explanation": "පැහැදිලි කිරීම. " * 500,
        "mitigation": "Use the official mitigation. " * 300,
        "sources": [{"name": "Official source", "url": "https://example.com/advisory"}],
    })
    assert len(messages) > 1
    assert "PART 1 OF" in messages[0]
    assert all(telegram_text_length(message) <= SAFE_MESSAGE_LIMIT for message in messages)
