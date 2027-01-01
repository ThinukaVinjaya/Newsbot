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
    "RED": "🔴 SEVERITY: CRITICAL",
    "ORANGE": "🟠 SEVERITY: HIGH",
    "BLUE": "🔵 SEVERITY: MEDIUM",
    "GREEN": "🟢 SEVERITY: RESOLVED",
}
ALERT_BANNER = "🛡️ <b>NEXORA AI | CYBERSECURITY ALERT</b>"
ALERT_FOOTER = "<i>NEXORA AI | See Beyond. Know More. Stay Ahead.</i>"
UNKNOWN_EN = "Not confirmed in the available official source material."
UNKNOWN_SI = "ලබාගත හැකි නිල මූලාශ්‍රවලින් මෙය තවමත් තහවුරු කර නැත."
SINHALA_SCRIPT = re.compile(r"[\u0D80-\u0DFF]")
OFFICIAL_SOURCE_DOMAINS = {
    "cisa": ("cisa.gov",),
    "cisa_kev": ("cisa.gov",),
    "cisa_advisories": ("cisa.gov",),
    "nvd_cve": ("nist.gov",),
    "cert_cc": ("cert.org",),
    "slcert": ("slcert.gov.lk",),
    "github_advisories": ("github.com",),
    "bleepingcomputer": ("bleepingcomputer.com",),
    "the_record": ("therecord.media",),
    "securityweek": ("securityweek.com",),
    "the_hacker_news": ("thehackernews.com", "feeds.feedburner.com"),
    "microsoft_security": ("microsoft.com",),
    "google_security": ("security.googleblog.com", "blog.google"),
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
    id_parts = [f"<b>Alert ID:</b> {escape_telegram_html(identifier, 100)}"]
    if incident_id:
        id_parts.append(f"<b>Incident ID:</b> {escape_telegram_html(incident_id, 24)}")
    if alert.get("delivery_update_kind"):
        id_parts.append("<i>Verified update</i>")
    headline = escape_telegram_html(alert.get("threat") or identifier, 240)
    threat_type = _text(alert.get("attack_type_label") or alert.get("attack_type"))
    threat_type_line = (
        f"\n⚠️ <b>THREAT TYPE:</b> {escape_telegram_html(threat_type, 80)}"
        if threat_type
        else ""
    )
    header = (
        f"{ALERT_BANNER}\n\n"
        f"<b>{heading}</b>{threat_type_line}\n"
        + " · ".join(id_parts)
        + f"\n\n📌 <b>HEADLINE</b>\n{headline}"
    )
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
            f"CONFIRMED ACTIVE EXPLOITATION (reported by {source}).",
            f"{source} නිල මූලාශ්‍රය සක්‍රීයව භාවිත කරන බව තහවුරු කර ඇත.",
        )
    if alert.get("cisa_known_exploited") is True:
        return (
            "CONFIRMED ACTIVE EXPLOITATION (listed in CISA KEV).",
            "CISA KEV නාමාවලියෙහි මෙම අවදානම භාවිත කළ බව සටහන් වේ.",
        )
    raw = _text(alert.get("exploitation_status"))
    if raw:
        return raw, UNKNOWN_SI
    return "NO CONFIRMED EXPLOITATION IN REVIEWED SOURCES.", UNKNOWN_SI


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


def _clip(value: object, limit: int) -> str:
    text = _text(value)
    if len(text) <= limit:
        return text
    clipped = text[: max(1, limit - 1)].rsplit(" ", 1)[0].strip()
    return (clipped or text[: max(1, limit - 1)]) + "…"


def _entries(alert: dict, *, max_section_chars: int | None = None) -> list[tuple[str, str]]:
    severity, header = _header(alert, alert.get("sources") or [])
    sources = _sources(alert)
    sinhala_what = _text(
        alert.get("sinhala_what_happened") or alert.get("sinhala_explanation")
    )
    if not sinhala_what or not SINHALA_SCRIPT.search(sinhala_what):
        raise BilingualAlertValidationError(
            "Security alert requires a Sinhala explanation"
        )
    if (
        alert.get("active_exploitation_verified") is not True
        and alert.get("cisa_known_exploited") is not True
        and any(
            phrase in sinhala_what
            for phrase in ("සක්‍රීයව භාවිත කෙරේ", "සක්‍රීය ප්‍රහාරයක් තහවුරු")
        )
    ):
        raise BilingualAlertValidationError(
            "Sinhala explanation must not claim confirmed active exploitation without evidence"
        )

    confidence, _basis = _confidence(alert)
    exploitation_en, _exploitation_si = _exploitation(alert)
    affected = _items(alert.get("affected_systems") or alert.get("affected_products"), 5)
    affected_versions = _text(alert.get("affected_versions"))
    if affected:
        affected_en = ", ".join(affected)
        if affected_versions:
            affected_en = f"{affected_en} ({affected_versions})"
    elif affected_versions:
        affected_en = affected_versions
    else:
        affected_en = "Not specified in the official advisory."

    what_en = _text(alert.get("what_happened") or alert.get("summary_en")) or UNKNOWN_EN
    impact_en = _text(
        alert.get("potential_impact_en")
        or alert.get("impact_en")
        or alert.get("why_it_matters")
    ) or UNKNOWN_EN
    if severity == "GREEN" and _text(alert.get("what_changed")):
        what_en = f"{what_en} Update: {_text(alert.get('what_changed'))}"

    actions_en = _items(
        alert.get("recommended_actions_users_en") or alert.get("protective_actions"),
        3,
    )
    mitigation = _text(
        alert.get("mitigation") or alert.get("required_action") or alert.get("patch_status")
    )
    if mitigation and mitigation not in actions_en:
        actions_en.append(mitigation)
    if not actions_en:
        actions_en = ["Review the linked official advisory and apply confirmed updates or mitigations."]

    actions_si = _text(
        alert.get("recommended_actions_users_si") or alert.get("sinhala_actions")
    )
    if not actions_si or not SINHALA_SCRIPT.search(actions_si):
        actions_si = (
            "සබැඳි නිල උපදේශනය පරීක්ෂා කර තහවුරු කළ යාවත්කාලීන හෝ ආරක්ෂක පියවර යොදන්න."
        )

    if max_section_chars is not None:
        what_en = _clip(what_en, max_section_chars)
        affected_en = _clip(affected_en, max(120, max_section_chars // 2))
        impact_en = _clip(impact_en, max_section_chars)
        exploitation_en = _clip(exploitation_en, max(140, max_section_chars // 2))
        actions_en = [_clip(item, max(120, max_section_chars // 2)) for item in actions_en[:2]]
        sinhala_what = _clip(sinhala_what, max_section_chars)
        actions_si = _clip(actions_si, max(140, max_section_chars // 2))

    entries: list[tuple[str, str]] = [(header, header)]
    _add(entries, header, "⚠️ WHAT HAPPENED", what_en)
    _add(entries, header, "🎯 WHO IS AFFECTED", affected_en)
    _add(entries, header, "📊 IMPACT", impact_en)
    cvss_score = alert.get("cvss_score")
    if cvss_score is not None:
        cvss_sev = _text(alert.get("cvss_severity"))
        cvss_line = f"CVSS {cvss_score}" + (f" ({cvss_sev})" if cvss_sev else "")
        _add(entries, header, "📊 CVSS", cvss_line)
    _add(entries, header, "🔍 VERIFICATION STATUS", confidence)
    _add(
        entries,
        header,
        "🚨 EXPLOITATION STATUS",
        exploitation_en,
    )
    actions_block = "\n".join(f"• {escape_telegram_html(item, 350)}" for item in actions_en)
    entries.append((header, f"<b>🛠️ WHAT TO DO</b>\n{actions_block}"))
    _add(entries, header, "🇱🇰 සිංහල සාරාංශය", sinhala_what)
    _add(entries, header, "🔐 ආරක්ෂක උපදෙස්", actions_si)

    source_lines = [f'• <a href="{url}">{name}</a>' for name, url in sources[:3]]
    entries.append((header, "<b>🔗 SOURCE</b>\n" + "\n".join(source_lines)))
    entries.append((header, ALERT_FOOTER))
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
    for budget in (None, 420, 280, 180):
        chunks = _paginate(_entries(alert, max_section_chars=budget))
        if len(chunks) == 1:
            return chunks
    return _paginate(_entries(alert, max_section_chars=None))


def format_security_alerts(alerts: list[dict]) -> list[str]:
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= 2:
        raise ValueError("A consolidated security notification requires 1 or 2 events")
    messages: list[str] = []
    for alert in alerts:
        messages.extend(format_security_alert(alert))
    return messages
