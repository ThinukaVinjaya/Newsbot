from __future__ import annotations

from services.category_service import category_display_name, normalize_category
from services.security_alert_renderer import (
    format_security_alert,
    format_security_alerts,
)
from utils.date_utils import classify_article_recency, to_colombo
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
    """Format an individual General News Telegram message.

    General News intentionally contains NO priority (P0/P1/P2/P3), importance
    score, or cybersecurity severity badge.
    """
    source_url = str(article.get("original_url") or article.get("url") or "")
    escaped_url = validated_telegram_url(source_url)
    title = escape_telegram_html(
        article.get("title") or "Headline unavailable",
        250,
    )
    canonical_category = normalize_category(article.get("category"))
    category_label = escape_telegram_html(
        category_display_name(canonical_category or article.get("category")),
        100,
    )
    category_emojis = {
        "AI": "🤖",
        "Technology": "💻",
        "Automation & Robotics": "🏭",
        "Astronomy & Space": "🔭",
        "Science & Research": "🔬",
    }
    emoji = category_emojis.get(canonical_category or "", "📰")
    source = escape_telegram_html(
        article.get("publisher") or "Unknown source",
        120,
    )
    published_raw = article.get("published_at")
    published_colombo = to_colombo(published_raw)
    if published_colombo is not None:
        published_str = published_colombo.strftime("%Y-%m-%d %H:%M Asia/Colombo")
    elif hasattr(published_raw, "isoformat"):
        published_str = published_raw.isoformat()
    else:
        published_str = str(published_raw or "Not specified")
    recency = classify_article_recency(article)
    recency_prefix = "🔄 <b>UPDATE</b> · " if recency == "IMPORTANT_UPDATE" else ""
    published = escape_telegram_html(published_str, 100)
    link_label = (
        "Open available Google News source link"
        if article.get("source_link_note")
        else f"Read original article ({source})"
    )
    summary = escape_telegram_html(
        article.get("english_summary") or "A summary is not available.",
        1200,
    )
    sinhala = escape_telegram_html(
        article.get("sinhala_summary")
        or "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
        1000,
    )
    impact = escape_telegram_html(
        article.get("why_it_matters_en") or "No impact explanation is available.",
        700,
    )
    impact_si = escape_telegram_html(
        article.get("why_it_matters_si") or "",
        700,
    )
    details = _list(article.get("key_details"))
    limitations = str(article.get("limitations_en") or "").strip()

    is_fallback = article.get("news_type") == "RECENT_IMPORTANT_FALLBACK"
    if is_fallback:
        banner = "📌 <b>NEXORA AI | IMPORTANT RECENT DEVELOPMENT</b>"
    elif canonical_category == "Astronomy & Space":
        banner = "🌌 <b>NEXORA AI | ASTRONOMY &amp; SPACE</b>"
    else:
        banner = "🌐 <b>NEXORA AI — GENERAL NEWS</b>"
    news_type_line = (
        "\n🏷️ <b>News Type:</b> RECENT IMPORTANT FALLBACK"
        if is_fallback
        else ""
    )
    published_label = "Originally Published" if is_fallback else "Published"
    research_status_line = ""
    if canonical_category == "Astronomy & Space":
        mission_or_source = (
            article.get("mission")
            or article.get("observatory")
            or article.get("telescope")
            or article.get("institution")
            or article.get("publisher")
        )
        if mission_or_source:
            research_status_line += (
                f"\n🔭 <b>Source / Mission:</b> "
                f"{escape_telegram_html(str(mission_or_source), 120)}"
            )
    if canonical_category in ("Science & Research", "Astronomy & Space") and "peer_reviewed" in article:
        peer_label = (
            "Peer-reviewed research"
            if article.get("peer_reviewed") is True
            else "Preprint / preliminary report (not yet peer-reviewed)"
        )
        research_status_line += f"\n🔬 <b>Research Status:</b> {peer_label}"

    sections = [
        (
            f"{banner}\n\n"
            f"📂 <b>Category:</b> {emoji} {category_label}{news_type_line}{research_status_line}\n\n"
            f"{recency_prefix}📰 <b>{title}</b>\n"
            f"<i>{published_label}: {published}</i>"
        ),
        f"<b>English Summary</b>\n{summary}",
        f"<b>සිංහල සාරාංශය</b>\n{sinhala}",
        (
            f"💡 <b>Why It Matters</b>\n{impact}"
            + (f"\n\n{impact_si}" if impact_si else "")
        ),
    ]
    if details:
        sections.append(
            "<b>Key Details</b>\n"
            + "\n".join(
                f"• {escape_telegram_html(detail, 300)}"
                for detail in details
            )
        )
    if article.get("content_status") == "metadata_only" or limitations:
        note = limitations or "Based on available RSS metadata; full article text was not accessible."
        sections.append(
            f"<i>Note: {escape_telegram_html(note, 300)}</i>"
        )
    sections.append(
        f'🔗 <b>Source:</b> <a href="{escaped_url}">{link_label}</a>'
    )
    return paginate_html_sections(sections)


__all__ = [
    "format_breaking_news",
    "format_security_alert",
    "format_security_alerts",
]
