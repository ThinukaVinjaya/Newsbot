from __future__ import annotations

from utils.telegram_utils import (
    escape_telegram_html,
    paginate_html_sections,
    validated_telegram_url,
)


def _list(values: object, limit: int = 4) -> list[str]:
    if not isinstance(values, list):
        return []
    return [
        str(value).strip()
        for value in values[:limit]
        if isinstance(value, str) and value.strip()
    ]


def format_breaking_news(article: dict) -> list[str]:
    source_url = str(article.get("original_url") or article.get("url") or "")
    escaped_url = validated_telegram_url(source_url)
    title = escape_telegram_html(article.get("title") or "Headline unavailable", 250)
    category = escape_telegram_html(article.get("category") or "Not available", 100)
    importance = escape_telegram_html(
        article.get("importance") or "Not available",
        40,
    )
    source = escape_telegram_html(article.get("publisher") or "Not available", 120)
    published = escape_telegram_html(article.get("published_at") or "Not available", 100)
    link_label = (
        "Open available Google News source link"
        if article.get("source_link_note")
        else "Read original publisher article"
    )
    summary = escape_telegram_html(
        article.get("english_summary") or "A summary is not available.",
        1200,
    )
    impact = escape_telegram_html(
        article.get("why_it_matters_en") or "No impact explanation is available.",
        700,
    )
    impact_si = escape_telegram_html(
        article.get("why_it_matters_si")
        or "මෙම පුවතේ ප්‍රායෝගික බලපෑම සඳහන් කර නැත.",
        700,
    )
    sinhala = escape_telegram_html(
        article.get("sinhala_summary")
        or "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
        1000,
    )
    details = _list(article.get("key_details"))
    sections = [
        (
            "<b>📰 NEWSBOT — IMPORTANT NEWS ALERT</b>\n\n"
            f"<b>{title}</b>\n"
            f"<i>Category: {category} · Importance: {importance} · "
            f"Source: {source}</i>\n"
            f"Published: {published}"
        ),
        f"<b>What happened</b>\n{summary}",
        f"<b>Why it matters / practical implications</b>\n{impact}\n\n{impact_si}",
    ]
    if details:
        sections.append(
            "<b>Key details</b>\n"
            + "\n".join(
                f"• {escape_telegram_html(detail, 300)}"
                for detail in details
            )
        )
    sections.extend(
        [
            f"<b>🇱🇰 Sinhala summary</b>\n{sinhala}",
            f'<a href="{escaped_url}">{link_label}</a>',
        ]
    )
    return paginate_html_sections(sections)


def format_security_alert(alert: dict) -> list[str]:
    severity = str(alert.get("severity") or "").upper()
    templates = {
        "RED": ("🚨 NEWSBOT SECURITY ALERT", "🔴 RED ALERT — CRITICAL"),
        "ORANGE": ("🟠 NEWSBOT SECURITY WARNING", "HIGH PRIORITY"),
        "BLUE": ("🔵 CYBERSECURITY UPDATE", "INFORMATION"),
        "GREEN": ("🟢 SECURITY UPDATE", "RESOLVED / MITIGATED"),
    }
    if severity not in templates:
        raise ValueError("Security alert severity must be RED, ORANGE, BLUE, or GREEN")
    heading, level = templates[severity]
    threat = escape_telegram_html(alert.get("threat") or "Threat details unavailable", 400)
    what_happened = escape_telegram_html(
        alert.get("what_happened") or "Details are not available in the verified evidence.",
        1300,
    )
    why = escape_telegram_html(
        alert.get("why_it_matters") or "Impact is not specified in the verified evidence.",
        700,
    )
    confidence = escape_telegram_html(alert.get("confidence") or "UNKNOWN", 100)
    if severity == "RED" and not alert.get("detection_time"):
        raise ValueError("RED alerts require a verified detection timestamp")
    if severity == "GREEN" and not alert.get("what_changed"):
        raise ValueError("GREEN alerts require evidence of a meaningful update")
    affected = _list(alert.get("affected_systems"), 8)
    actions = _list(alert.get("protective_actions"), 4)
    sources = alert.get("sources")
    if not isinstance(sources, list) or not sources:
        raise ValueError("Security alerts require at least one source")

    sections = [
        f"<b>{heading}</b>\n<b>{level}</b>\n\n<b>Threat:</b> {threat}"
    ]
    if affected:
        sections.append(
            "<b>Affected systems</b>\n"
            + "\n".join(
                f"• {escape_telegram_html(item, 180)}"
                for item in affected[:5]
            )
        )
    sections.extend(
        [
            f"<b>What happened</b>\n{what_happened}",
            f"<b>Why it matters</b>\n{why}",
            f"<b>Confidence:</b> {confidence}",
        ]
    )
    if actions:
        sections.append(
            "<b>Protective actions</b>\n"
            + "\n".join(
                f"{index}. {escape_telegram_html(action, 360)}"
                for index, action in enumerate(actions, 1)
            )
        )
    for field, title in (
        ("english_explanation", "English explanation"),
        ("sinhala_explanation", "සිංහල පැහැදිලි කිරීම"),
        ("english_actions", "Actions in English"),
        ("sinhala_actions", "සිංහල ආරක්ෂක පියවර"),
        ("what_changed", "What changed"),
        ("mitigation", "Verified mitigation"),
    ):
        value = alert.get(field)
        if value:
            sections.append(
                f"<b>{title}</b>\n{escape_telegram_html(value, 1200)}"
            )

    sections.append("<b>Sources and evidence</b>")
    for source in sources[:8]:
        if not isinstance(source, dict):
            raise ValueError("Security source entries must be objects")
        url = validated_telegram_url(source.get("url"), max_length=1600)
        name = escape_telegram_html(source.get("name") or "Source", 150)
        sections.append(f'• <a href="{url}">{name}</a>')
    detection_time = alert.get("detection_time")
    if detection_time:
        sections.append(
            f"<i>Detection time: {escape_telegram_html(detection_time, 120)}</i>"
        )
    return paginate_html_sections(sections)


def format_security_alerts(alerts: list[dict]) -> list[str]:
    """Format at most two independent incidents into one Telegram briefing."""
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= 2:
        raise ValueError("A consolidated security notification requires 1 or 2 events")

    severity_counts = {
        severity: sum(
            str(alert.get("severity") or "").upper() == severity
            for alert in alerts
        )
        for severity in ("RED", "ORANGE", "BLUE", "GREEN")
    }
    overall = next(
        (
            severity
            for severity in ("RED", "ORANGE", "BLUE", "GREEN")
            if severity_counts[severity]
        ),
        "BLUE",
    )
    heading = {
        "RED": "🚨 NEWSBOT — CRITICAL SECURITY BRIEFING",
        "ORANGE": "🟠 NEWSBOT — IMPORTANT SECURITY BRIEFING",
        "BLUE": "🔵 NEWSBOT — CYBERSECURITY BRIEFING",
        "GREEN": "🟢 NEWSBOT — SECURITY RESOLUTION BRIEFING",
    }[overall]
    severity_summary = " · ".join(
        f"{severity}: {count}"
        for severity, count in severity_counts.items()
        if count
    )
    sections = [
        (
            f"<b>{heading}</b>\n"
            f"<b>{len(alerts)} important incident{'s' if len(alerts) != 1 else ''}</b>\n"
            f"{escape_telegram_html(severity_summary, 200)}"
        )
    ]
    for index, alert in enumerate(alerts, 1):
        severity = str(alert.get("severity") or "BLUE").upper()
        threat = escape_telegram_html(
            alert.get("threat") or "Threat details unavailable",
            400,
        )
        affected = _list(alert.get("affected_systems"), 8)
        what_happened = escape_telegram_html(
            alert.get("what_happened")
            or "Details are not available in the verified evidence.",
            900,
        )
        why = escape_telegram_html(
            alert.get("why_it_matters")
            or "Impact is not specified in the verified evidence.",
            600,
        )
        actions = _list(alert.get("protective_actions"), 4)
        confidence = escape_telegram_html(
            alert.get("confidence") or "UNKNOWN",
            100,
        )
        section = (
            f"<b>{index}. {severity} — {threat}</b>\n"
            f"<b>Verified impact:</b> {what_happened}\n"
            f"<b>Why it matters:</b> {why}\n"
            f"<b>Confidence:</b> {confidence}"
        )
        if affected:
            section += "\n<b>Affected products/services:</b>\n" + "\n".join(
                f"• {escape_telegram_html(item, 180)}"
                for item in affected[:5]
            )
        if actions:
            section += "\n<b>Immediate protective actions:</b>\n" + "\n".join(
                f"{action_index}. {escape_telegram_html(action, 360)}"
                for action_index, action in enumerate(actions, 1)
            )
        english = alert.get("english_explanation")
        sinhala = alert.get("sinhala_explanation")
        if english:
            section += (
                "\n<b>English explanation:</b>\n"
                f"{escape_telegram_html(english, 900)}"
            )
        if sinhala:
            section += (
                "\n<b>සිංහල පැහැදිලි කිරීම:</b>\n"
                f"{escape_telegram_html(sinhala, 900)}"
            )
        detection_time = alert.get("detection_time")
        if detection_time:
            section += (
                "\n<i>Publication/detection time: "
                f"{escape_telegram_html(detection_time, 120)}</i>"
            )
        sources = alert.get("sources")
        if isinstance(sources, list) and sources:
            section += "\n<b>Official sources:</b>"
            for source in sources[:4]:
                if not isinstance(source, dict):
                    continue
                url = validated_telegram_url(source.get("url"), max_length=1600)
                name = escape_telegram_html(
                    source.get("name") or source.get("source_id") or "Official source",
                    150,
                )
                section += f'\n• <a href="{url}">{name}</a>'
        sections.append(section)
    return paginate_html_sections(sections)
