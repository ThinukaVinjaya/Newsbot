from __future__ import annotations

import re
from urllib.parse import urlsplit

from utils.telegram_utils import (
    CONTINUATION_RESERVE,
    SAFE_MESSAGE_LIMIT,
    escape_telegram_html,
    telegram_text_length,
    validated_telegram_url,
)

SEVERITY_HEADINGS = {
    "RED": "🚨 CRITICAL CYBERSECURITY ALERT",
    "ORANGE": "⚠️ HIGH PRIORITY SECURITY ALERT",
    "BLUE": "ℹ️ CYBERSECURITY INFORMATION",
    "GREEN": "✅ SECURITY INCIDENT UPDATE — RESOLVED",
}
DISCLAIMER_EN = (
    "This advisory is not evidence that your device or account is compromised. "
    "Confirm exposure and remediation with the linked official source."
)
DISCLAIMER_SI = (
    "මෙම දැනුම්දීමෙන් ඔබගේ උපාංගය හෝ ගිණුම හැක් වී ඇති බව තහවුරු නොවේ. "
    "බලපෑම සහ නිවැරදි කිරීම සබැඳි නිල මූලාශ්‍රයෙන් තහවුරු කරන්න."
)
DEVELOPER_ACTION_EN = (
    "Check whether your application uses the affected product, dependency, and "
    "version. Apply only a maintainer-confirmed fixed version or mitigation."
)
DEVELOPER_ACTION_SI = (
    "ඔබගේ යෙදුමේ බලපෑමට ලක්විය හැකි නිෂ්පාදනය, dependency එක සහ අනුවාදය "
    "භාවිත කරනවාදැයි පරීක්ෂා කරන්න. නඩත්තුකරු තහවුරු කළ නිවැරදි අනුවාදය හෝ "
    "mitigation පමණක් යොදන්න."
)
UNKNOWN_EN = "Not confirmed in the available official source material."
UNKNOWN_SI = "ලබාගත හැකි නිල මූලාශ්‍රවලින් මෙය තවමත් තහවුරු කර නැත."
SINHALA_SCRIPT = re.compile(r"[\u0D80-\u0DFF]")
OFFICIAL_SOURCE_DOMAINS = {
    "cisa": ("cisa.gov",),
    "cisa_kev": ("cisa.gov",),
    "nvd_cve": ("nist.gov",),
    "cert_cc": ("cert.org",),
    "slcert": ("slcert.gov.lk",),
    "github_advisories": ("github.com",),
}


class BilingualAlertValidationError(ValueError):
    """Raised when an alert lacks the Sinhala content required for delivery."""


def _text(value: object) -> str:
    return " ".join(str(value or "").split()).strip()


def _items(value: object, limit: int = 8) -> list[str]:
    if not isinstance(value, list):
        return []
    return [
        item.strip()
        for item in value[:limit]
        if isinstance(item, str) and item.strip()
    ]


def _official_url(source_id: str, url: str) -> bool:
    parsed = urlsplit(url)
    domains = OFFICIAL_SOURCE_DOMAINS.get(
        source_id,
        tuple(
            domain
            for configured in OFFICIAL_SOURCE_DOMAINS.values()
            for domain in configured
        ),
    )
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and any(
        hostname == domain or hostname.endswith("." + domain)
        for domain in domains
    )


def _sources(alert: dict) -> list[tuple[str, str]]:
    sources = alert.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("Security alerts require at least one source link")
    result = []
    for source in sources[:8]:
        if not isinstance(source, dict):
            raise ValueError("Security source entries must be objects")
        raw_url = str(source.get("url") or "").strip()
        source_id = str(source.get("source_id") or "").lower()
        if not _official_url(source_id, raw_url):
            raise ValueError("Security source links must use a trusted official domain")
        url = validated_telegram_url(raw_url, max_length=1600)
        name = escape_telegram_html(
            source.get("name") or source.get("source_id") or "Official source",
            150,
        )
        result.append((name, url))
    return result


def _header(alert: dict, sources: list[dict]) -> tuple[str, str]:
    severity = str(alert.get("severity") or "").upper()
    heading = SEVERITY_HEADINGS.get(severity)
    if not heading:
        raise ValueError("Security alert severity must be RED, ORANGE, BLUE, or GREEN")
    if severity == "RED":
        source_id = str(alert.get("active_exploitation_source_id") or "").lower()
        if (
            alert.get("active_exploitation_verified") is not True
            or source_id not in {"cisa", "cisa_kev", "cert_cc"}
            or not any(
                isinstance(source, dict)
                and str(source.get("source_id") or "").lower() == source_id
                and _official_url(source_id, str(source.get("url") or ""))
                for source in sources
            )
        ):
            raise ValueError(
                "RED alerts require verified active-exploitation evidence"
            )
    if severity == "GREEN" and (
        alert.get("resolved_verified") is not True or not alert.get("what_changed")
    ):
        raise ValueError("GREEN alerts require verified resolution evidence")

    identifier = _text(alert.get("identifier") or alert.get("threat")) or "Unknown"
    incident_id = _text(
        alert.get("incident_id")
        or alert.get("incident_fingerprint")
        or alert.get("alert_id")
    )[:16]
    priority = {
        "RED": "P0",
        "ORANGE": "P1",
        "BLUE": "P2",
        "GREEN": "P3",
    }[severity]
    relevance = str(
        alert.get("personal_relevance")
        or alert.get("relevance")
        or "GENERAL AWARENESS"
    ).upper()
    allowed_relevance = {
        "DIRECTLY RELEVANT",
        "POTENTIALLY RELEVANT",
        "GENERAL AWARENESS",
        "NOT APPLICABLE",
    }
    if relevance not in allowed_relevance:
        relevance = "GENERAL AWARENESS"
    header = (
        f"<b>{heading}</b>\n"
        f"<b>{escape_telegram_html(alert.get('threat') or identifier, 280)}</b>\n"
        f"<b>Severity:</b> {severity} · <b>Priority:</b> {priority}\n"
        f"<b>Relevance:</b> {relevance}\n"
        f"<b>Alert ID:</b> {escape_telegram_html(identifier, 100)}"
    )
    if incident_id:
        header += f"\n<b>Incident ID:</b> {escape_telegram_html(incident_id, 24)}"
    if alert.get("delivery_update_kind"):
        header += "\n<i>Verified incident update</i>"
    return severity, header


def _confidence(alert: dict) -> tuple[str, str]:
    allowed = {"VERIFIED", "CORROBORATED", "UNCONFIRMED", "DISPUTED"}
    label = str(
        alert.get("confidence_status") or alert.get("confidence") or "UNCONFIRMED"
    ).upper()
    if label not in allowed:
        label = "VERIFIED" if label.startswith("OFFICIAL") else "UNCONFIRMED"
    basis = _text(
        alert.get("confidence_basis")
        or alert.get("confidence")
        or "No additional verification basis was recorded."
    )
    return label, basis


def _exploitation(alert: dict) -> tuple[str, str]:
    if alert.get("active_exploitation_verified") is True:
        source = _text(alert.get("active_exploitation_source_id")) or "official source"
        return (
            f"Verified active exploitation reported by {source}.",
            f"{source} නිල මූලාශ්‍රය සක්‍රීයව භාවිත කරන බව තහවුරු කර ඇත.",
        )
    if alert.get("cisa_known_exploited") is True:
        return (
            "CISA KEV records known exploitation; the listing alone does not "
            "establish that attacks are ongoing now.",
            "CISA KEV නාමාවලියෙහි මෙම අවදානම භාවිත කළ බව සටහන් වේ. "
            "එම සටහනෙන් මේ මොහොතේ ප්‍රහාර සිදුවන බව තහවුරු නොවේ.",
        )
    return _text(alert.get("exploitation_status")) or UNKNOWN_EN, UNKNOWN_SI


def _date(value: object) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return _text(value)


def _split_text(value: object, max_chars: int = 400) -> list[str]:
    text = _text(value)
    if not text:
        return []
    chunks = []
    current = ""
    for sentence in re.split(r"(?<=[.!?।])\s+", text):
        if len(sentence) <= max_chars:
            candidate = f"{current} {sentence}".strip()
            if current and len(candidate) > max_chars:
                chunks.append(current)
                current = sentence
            else:
                current = candidate
            continue
        if current:
            chunks.append(current)
            current = ""
        for word in sentence.split():
            candidate = f"{current} {word}".strip()
            if current and len(candidate) > max_chars:
                chunks.append(current)
                current = word
            else:
                current = candidate
    if current:
        chunks.append(current)
    return chunks


def _add(
    entries: list[tuple[str, str]],
    header: str,
    label: str,
    value: object,
) -> None:
    for index, chunk in enumerate(_split_text(value)):
        prefix = f"<b>{escape_telegram_html(label, 100)}</b>\n" if index == 0 else ""
        entries.append((header, prefix + escape_telegram_html(chunk)))


def _unknowns(alert: dict, affected: list[str]) -> tuple[str, str]:
    english = []
    sinhala = []
    if not affected:
        english.append("Affected product and version scope is not specified.")
        sinhala.append("බලපෑමට ලක්වූ නිෂ්පාදන හෝ අනුවාද පරාසය සඳහන් නොවේ.")
    if not alert.get("active_exploitation_verified") and not alert.get("cisa_known_exploited"):
        english.append("Active exploitation has not been confirmed by this record.")
        sinhala.append("සක්‍රීය ප්‍රහාරයක් මෙම වාර්තාවෙන් තහවුරු කර නැත.")
    if not alert.get("mitigation") and not alert.get("patch_status") and not alert.get("cisa_known_exploited"):
        english.append("Patch or mitigation availability is not stated.")
        sinhala.append("patch හෝ mitigation ලබාගත හැකිද යන්න සඳහන් නොවේ.")
    if not alert.get("technical_details") and not alert.get("attack_vector"):
        english.append("Technical attack-path details are not stated.")
        sinhala.append("තාක්ෂණික ප්‍රහාර මාර්ගය පිළිබඳ විස්තර සඳහන් නොවේ.")
    return " ".join(english) or UNKNOWN_EN, " ".join(sinhala) or UNKNOWN_SI


def _entries(alert: dict) -> list[tuple[str, str]]:
    severity, header = _header(alert, alert.get("sources") or [])
    sources = _sources(alert)
    sinhala_what = _text(
        alert.get("sinhala_what_happened") or alert.get("sinhala_explanation")
    )
    if not sinhala_what or not SINHALA_SCRIPT.search(sinhala_what):
        raise BilingualAlertValidationError(
            "Security alert requires a Sinhala explanation"
        )

    confidence, basis = _confidence(alert)
    exploitation_en, exploitation_si = _exploitation(alert)
    affected = _items(alert.get("affected_systems") or alert.get("affected_products"))
    affected_en = (
        "\n".join(f"• {item}" for item in affected)
        if affected
        else "Affected products and versions are not identified in this record."
    )
    affected_si = (
        "බලපෑමට ලක්විය හැකි නිෂ්පාදන: " + ", ".join(affected)
        if affected
        else "බලපෑමට ලක්විය හැකි නිෂ්පාදන හෝ අනුවාද මෙම වාර්තාවේ සඳහන් නොවේ."
    )
    what_en = _text(alert.get("what_happened") or alert.get("summary_en")) or UNKNOWN_EN
    why_en = _text(alert.get("impact_en") or alert.get("why_it_matters")) or UNKNOWN_EN
    why_si = _text(
        alert.get("impact_si")
        or alert.get("sinhala_why_it_matters")
    )
    if not SINHALA_SCRIPT.search(why_si):
        why_si = UNKNOWN_SI
    user_actions_en = _items(
        alert.get("recommended_actions_users_en") or alert.get("protective_actions"),
        5,
    ) or ["Check the linked official advisory for product-specific instructions."]
    user_actions_si = _text(
        alert.get("recommended_actions_users_si") or alert.get("sinhala_actions")
    )
    if not user_actions_si or not SINHALA_SCRIPT.search(user_actions_si):
        user_actions_si = (
            "සබැඳි නිල උපදේශනයෙන් අදාළ නිෂ්පාදනය සහ අනුවාදය පරීක්ෂා කර, "
            "එහි තහවුරු කළ උපදෙස් අනුගමනය කරන්න."
        )
    developer_en = _text(
        alert.get("recommended_actions_developers_en") or alert.get("developer_actions")
    ) or DEVELOPER_ACTION_EN
    developer_si = _text(
        alert.get("recommended_actions_developers_si") or alert.get("developer_actions_si")
    ) or DEVELOPER_ACTION_SI
    if not SINHALA_SCRIPT.search(developer_si):
        developer_si = DEVELOPER_ACTION_SI
    unknown_en, unknown_si = _unknowns(alert, affected)

    entries: list[tuple[str, str]] = [(header, header)]
    entries.append(
        (
            header,
            f"<b>Verification:</b> {confidence} — {escape_telegram_html(basis, 450)}",
        )
    )
    _add(entries, header, "What happened?", what_en)
    _add(entries, header, "Who or what is affected?", affected_en)
    _add(entries, header, "Why is it important?", why_en)
    _add(
        entries,
        header,
        "Potential impact",
        alert.get("potential_impact_en") or UNKNOWN_EN,
    )
    _add(entries, header, "Exploitation status", exploitation_en)
    _add(entries, header, "What remains unknown?", unknown_en)
    _add(
        entries,
        header,
        "How could the threat work?",
        alert.get("attack_vector")
        or alert.get("technical_details")
        or "The available source does not describe the attack path.",
    )
    entries.append((header, "<b>🖥️ PROTECT YOUR PERSONAL DEVICES</b>"))
    for index, action in enumerate(user_actions_en, 1):
        _add(entries, header, f"Immediate action {index}", action)
    entries.append((header, "<b>👨‍💻 PROTECT YOUR DEVELOPMENT ENVIRONMENT</b>"))
    _add(entries, header, "Developer actions", developer_en)
    admin_actions = _text(
        alert.get("recommended_actions_admins_en") or alert.get("administrative_actions")
    )
    if admin_actions:
        _add(entries, header, "Administrator actions", admin_actions)

    technical = []
    for label, value in (
        ("CVSS", alert.get("cvss_score")),
        ("Affected versions", alert.get("affected_versions")),
        ("Technical details", alert.get("technical_details")),
        (
            "Resolution status",
            alert.get("resolution_status") if severity == "GREEN" else None,
        ),
        ("What changed", alert.get("what_changed") if severity == "GREEN" else None),
    ):
        if value is not None and _text(value):
            technical.append(
                f"<b>{escape_telegram_html(label, 50)}:</b> "
                f"{escape_telegram_html(value, 350)}"
            )
    patch_status = _text(
        alert.get("mitigation") or alert.get("required_action") or alert.get("patch_status")
    ) or "Patch or mitigation availability is not confirmed in this source record."
    technical.append(
        f"<b>Patch or mitigation:</b> {escape_telegram_html(patch_status, 350)}"
    )
    if technical:
        entries.append((header, "<b>Technical details</b>\n" + "\n".join(technical)))
    entries.append((header, "<b>Official sources</b>"))
    for name, url in sources:
        entries.append((header, f'• <a href="{url}">{name}</a>'))

    dates = []
    for label, value in (
        ("Published", alert.get("published_at")),
        ("Last updated", alert.get("source_updated_at")),
        ("Detected", alert.get("detection_time")),
    ):
        rendered = _date(value)
        if rendered:
            dates.append(f"<b>{label}:</b> {escape_telegram_html(rendered, 100)}")
    if dates:
        entries.append((header, "\n".join(dates)))

    if severity == "BLUE" and not alert.get("detailed_notification"):
        entries.append((header, "<b>English explanation</b>"))
        _add(
            entries,
            header,
            "Source summary",
            alert.get("english_explanation") or what_en,
        )
    else:
        entries.append((header, "<b>English explanation</b>"))
        for label, value in (
            ("What happened?", what_en),
            ("Who is affected?", affected_en),
            ("Why is it important?", why_en),
            (
                "How could the threat work?",
                alert.get("attack_vector")
                or alert.get("technical_details")
                or UNKNOWN_EN,
            ),
            ("What should users do?", " ".join(user_actions_en)),
            ("What should developers do?", developer_en),
            ("What is still unknown?", unknown_en),
        ):
            _add(entries, header, label, value)
    entries.append((header, "<b>සිංහල පැහැදිලි කිරීම</b>"))
    for label, value in (
        ("සිදුවී තිබෙන්නේ කුමක්ද?", sinhala_what),
        ("බලපෑමට ලක්විය හැක්කේ කාටද?", affected_si),
        ("මෙය වැදගත් වන්නේ ඇයි?", why_si),
        ("සක්‍රීය ප්‍රහාර තත්ත්වය", exploitation_si),
        ("මෙම තර්ජනය ක්‍රියාත්මක විය හැක්කේ කෙසේද?", alert.get("attack_vector_si") or UNKNOWN_SI),
        ("සාමාන්‍ය පරිශීලකයන් කළ යුත්තේ කුමක්ද?", user_actions_si),
        ("Developers කළ යුත්තේ කුමක්ද?", developer_si),
        ("තවමත් තහවුරු වී නොමැති කරුණු මොනවාද?", unknown_si),
    ):
        _add(entries, header, label, value)
    if _text(alert.get("english_explanation")):
        _add(
            entries,
            header,
            "Additional source explanation",
            alert.get("english_explanation"),
        )
    if _text(alert.get("sinhala_explanation")) != sinhala_what:
        _add(
            entries,
            header,
            "අමතර සිංහල මූලාශ්‍ර පැහැදිලි කිරීම",
            alert.get("sinhala_explanation"),
        )
    _add(entries, header, "Safety notice", DISCLAIMER_EN)
    _add(entries, header, "ආරක්ෂක සටහන", DISCLAIMER_SI)
    return entries


def _paginate(entries: list[tuple[str, str]]) -> list[str]:
    def pack(limit: int) -> list[str]:
        chunks = []
        current = ""
        for header, section in entries:
            candidate = f"{current}\n\n{section}" if current else section
            if telegram_text_length(candidate) <= limit:
                current = candidate
                continue
            if not current:
                raise ValueError("A security alert section exceeds Telegram's message limit")
            chunks.append(current)
            current = section if section == header else f"{header}\n\n{section}"
            if telegram_text_length(current) > limit:
                raise ValueError("A security alert section exceeds Telegram's message limit")
        if current:
            chunks.append(current)
        return chunks

    chunks = pack(SAFE_MESSAGE_LIMIT)
    if len(chunks) == 1:
        return chunks
    chunks = pack(SAFE_MESSAGE_LIMIT - CONTINUATION_RESERVE)
    total = len(chunks)
    messages = [
        f"<i>{'📄 PART' if index == 1 else '⏭ CONTINUED — PART'} "
        f"{index} OF {total}</i>\n\n{chunk}"
        for index, chunk in enumerate(chunks, 1)
    ]
    if any(telegram_text_length(message) > SAFE_MESSAGE_LIMIT for message in messages):
        raise ValueError("Paginated security alert exceeds Telegram's message limit")
    return messages


def format_security_alert(alert: dict) -> list[str]:
    return _paginate(_entries(alert))


def format_security_alerts(alerts: list[dict]) -> list[str]:
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= 2:
        raise ValueError("A consolidated security notification requires 1 or 2 events")
    entries = []
    for alert in alerts:
        entries.extend(_entries(alert))
    return _paginate(entries)
