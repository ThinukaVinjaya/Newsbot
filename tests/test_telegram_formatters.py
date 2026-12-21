import pytest

from services.telegram_formatters import (
    format_breaking_news,
    format_security_alert,
    format_security_alerts,
)
from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length


def _security_alert(severity="BLUE"):
    alert = {
        "severity": severity,
        "identifier": "CVE-2026-12345",
        "incident_fingerprint": "incident-fingerprint-1234",
        "threat": "Threat <example>",
        "what_happened": "Verified source details.",
        "why_it_matters": "Some systems may be affected.",
        "confidence_status": "CORROBORATED",
        "confidence_basis": "CISA and NIST records corroborate the CVE details.",
        "affected_systems": ["Product 1 version 2"],
        "protective_actions": ["Check the vendor advisory."],
        "sinhala_explanation": "අදාළ නිෂ්පාදනයේ අවදානම පිළිබඳ තහවුරු කළ තොරතුරු.",
        "sinhala_why_it_matters": "අදාළ පද්ධති බලපෑමට ලක්විය හැකි බැවින් නිල උපදෙස් පරීක්ෂා කරන්න.",
        "sinhala_actions": "නිල උපදෙස් පරීක්ෂා කර යාවත්කාලීන කරන්න.",
        "detection_time": "2026-12-18 10:00 UTC",
        "published_at": "2026-12-17T09:30:00+00:00",
        "source_updated_at": "2026-12-18T10:00:00+00:00",
        "sources": [
            {
                "source_id": "cisa",
                "name": "CISA advisory",
                "url": "https://www.cisa.gov/advisory?a=1&b=2",
            }
        ],
    }
    if severity == "RED":
        alert["active_exploitation_verified"] = True
        alert["active_exploitation_source_id"] = "cisa"
    if severity == "GREEN":
        alert["resolved_verified"] = True
        alert["what_changed"] = "The vendor has released a verified patch."
    return alert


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
    assert "NEXORA AI — GENERAL NEWS" in rendered
    assert "Category:" in rendered
    assert "Technology" in rendered
    assert "English Summary" in rendered
    assert "සිංහල සාරාංශය" in rendered
    assert "Why It Matters" in rendered
    assert "Priority:" not in rendered
    assert "Importance:" not in rendered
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
        ("RED", "CRITICAL CYBERSECURITY ALERT"),
        ("ORANGE", "HIGH PRIORITY SECURITY ALERT"),
        ("BLUE", "CYBERSECURITY INFORMATION"),
        ("GREEN", "SECURITY INCIDENT UPDATE — RESOLVED"),
    ],
)
def test_security_alert_templates_include_evidence_and_safe_links(severity, label):
    alert = _security_alert(severity)
    alert["english_explanation"] = "No device scanning was performed."
    messages = format_security_alert(alert)
    rendered = "\n".join(messages)
    assert label in rendered
    assert "Threat &lt;example&gt;" in rendered
    assert "Alert ID:" in rendered
    assert "Incident ID:" in rendered
    assert "CORROBORATED" in rendered
    assert "Severity:" in rendered
    assert "Priority:" in rendered
    assert "Relevance:" in rendered
    assert "PROTECT YOUR PERSONAL DEVICES" in rendered
    assert "PROTECT YOUR DEVELOPMENT ENVIRONMENT" in rendered
    assert "Check the vendor advisory." in rendered
    assert "සිංහල පැහැදිලි කිරීම" in rendered
    assert "සාමාන්‍ය පරිශීලකයන් කළ යුත්තේ කුමක්ද?" in rendered
    assert 'href="https://www.cisa.gov/advisory?a=1&amp;b=2"' in rendered
    assert "device scanning was performed" in rendered
    assert "Safety notice" in rendered
    assert "ආරක්ෂක සටහන" in rendered
    assert "Published:" in rendered
    assert "Last updated:" in rendered
    assert all(telegram_text_length(message) <= SAFE_MESSAGE_LIMIT for message in messages)


def test_security_alert_requires_source_evidence_and_valid_severity():
    with pytest.raises(ValueError, match="require at least one source"):
        format_security_alert({"severity": "BLUE"})
    with pytest.raises(ValueError, match="severity"):
        format_security_alert({"severity": "URGENT", "sources": [{"url": "https://example.com"}]})
    with pytest.raises(ValueError, match="verified active-exploitation"):
        format_security_alert(_security_alert("RED") | {"active_exploitation_verified": False})
    with pytest.raises(ValueError, match="verified active-exploitation"):
        format_security_alert(
            _security_alert("RED")
            | {"active_exploitation_source_id": "nvd_cve"}
        )
    with pytest.raises(ValueError, match="verified resolution"):
        format_security_alert(_security_alert("GREEN") | {"resolved_verified": False})


def test_long_security_alert_is_split_at_section_boundaries():
    alert = _security_alert("RED")
    alert.update({
        "threat": "Critical report",
        "what_happened": "Evidence. " * 400,
        "why_it_matters": "Impact. " * 250,
        "protective_actions": ["Check official instructions. " * 100],
        "sinhala_explanation": "පැහැදිලි කිරීම. " * 500,
        "mitigation": "Use the official mitigation. " * 300,
    })
    messages = format_security_alert(alert)
    assert len(messages) > 1
    assert "PART 1 OF" in messages[0]
    assert all("CRITICAL CYBERSECURITY ALERT" in message for message in messages)
    assert all("Incident ID:" in message for message in messages)
    assert all(telegram_text_length(message) <= SAFE_MESSAGE_LIMIT for message in messages)


def test_consolidated_alerts_keep_each_incident_identity_and_bilingual_content():
    first = _security_alert("BLUE")
    second = _security_alert("ORANGE")
    second.update({
        "identifier": "CVE-2026-98765",
        "incident_fingerprint": "another-incident-abcdef",
    })

    messages = format_security_alerts([first, second])
    rendered = "\n".join(messages)

    assert "CVE-2026-12345" in rendered
    assert "CVE-2026-98765" in rendered
    assert "CYBERSECURITY INFORMATION" in rendered
    assert "HIGH PRIORITY SECURITY ALERT" in rendered
    assert rendered.count("සිංහල පැහැදිලි කිරීම") == 2


def test_missing_sinhala_explanation_fails_validation():
    alert = _security_alert()
    alert["sinhala_explanation"] = ""

    with pytest.raises(ValueError, match="requires a Sinhala explanation"):
        format_security_alert(alert)


def test_security_alert_rejects_nonofficial_source_domains():
    alert = _security_alert()
    alert["sources"] = [{
        "source_id": "cisa",
        "name": "Imposter advisory",
        "url": "https://cisa.gov.attacker.example/advisory",
    }]

    with pytest.raises(ValueError, match="trusted official domain"):
        format_security_alert(alert)
