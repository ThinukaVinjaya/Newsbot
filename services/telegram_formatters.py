from __future__ import annotations

from services.security_alert_renderer import (
    format_security_alert,
    format_security_alerts,
)
from services.importance_service import priority_for_importance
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
    priority = escape_telegram_html(
        article.get("priority")
        or priority_for_importance(article.get("importance")),
        4,
    )
    category_emojis = {
        "Artificial Intelligence": "🤖",
        "Technology": "💻",
        "Automation": "🏭",
        "Automation & Robotics": "🏭",
        "Astronomy and Space": "🔭",
        "Astronomy & Space": "🔭",
        "Cybersecurity": "🛡",
    }
    emoji = category_emojis.get(str(article.get("category") or ""), "📰")
    confidence = escape_telegram_html(
        article.get("verification_status") or "UNVERIFIED",
        30,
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
            f"<b>{emoji} NEWSBOT — IMPORTANT NEWS ALERT</b>\n\n"
            f"<b>{title}</b>\n"
            f"<i>Priority: {priority} · Category: {category} · "
            f"Confidence: {confidence} · Importance: {importance} · "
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
