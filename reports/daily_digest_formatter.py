from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from services.category_service import CANONICAL_GENERAL_CATEGORIES, normalize_category
from services.general_news_classifier import normalize_general_decision
from utils.date_utils import freshness_reference
from utils.text_utils import truncate
from utils.telegram_utils import (
    escape_telegram_html,
    paginate_html_sections,
    telegram_text_length,
)
from utils.url_utils import is_usable_source_url, normalize_url

COLOMBO = ZoneInfo("Asia/Colombo")
CATEGORIES = CANONICAL_GENERAL_CATEGORIES
TOP_STORY_LIMIT = 3
MAX_ARTICLES = 20
MAX_LINK_ATTRIBUTE_LENGTH = 1500
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyDigest:
    text: str
    messages: list[str]
    articles: list[dict]


def _plain(value: object, limit: int, fallback: str) -> str:
    text = " ".join(str(value or "").split())
    return truncate(text, limit) if text else fallback


def _escaped(
    value: object,
    raw_limit: int,
    escaped_limit: int,
    fallback: str,
) -> str:
    text = _plain(value, raw_limit, fallback)
    output = []
    length = 0
    truncated = False
    for character in text:
        escaped_character = escape_telegram_html(character)
        character_length = telegram_text_length(escaped_character)
        if length + character_length > escaped_limit:
            truncated = True
            break
        output.append(escaped_character)
        length += character_length
    if truncated and length < escaped_limit:
        output.append("…")
    return "".join(output)


def _article_url(article: dict) -> tuple[str, str] | None:
    url = str(article.get("original_url") or article.get("url") or "").strip()
    if not is_usable_source_url(url):
        return None
    normalized = normalize_url(url)
    if telegram_text_length(escape_telegram_html(url)) > MAX_LINK_ATTRIBUTE_LENGTH:
        LOG.warning(
            "Omitting a daily digest article because its source URL exceeds "
            "the safe Telegram message budget"
        )
        return None
    return url, normalized


def _published_at(article: dict) -> datetime | None:
    value, _reference_type = freshness_reference(article)
    if not isinstance(value, datetime):
        return None
    return value.astimezone(timezone.utc)


def _category(article: dict) -> str:
    return normalize_category(article.get("category")) or str(
        article.get("category") or "Category unavailable"
    )


def _select_articles(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
    filter_by_period: bool,
) -> list[dict]:
    """Select unique DIGEST articles balanced across categories by freshness (no priority score)."""
    candidates = []
    for index, article in enumerate(articles):
        decision = article.get("notification_decision")
        normalized_decision = normalize_general_decision(decision) if decision else None
        if normalized_decision and normalized_decision != "DIGEST":
            continue
        url = _article_url(article)
        if url is None:
            continue
        published_at = _published_at(article)
        if filter_by_period:
            if published_at is None:
                continue
            if not (
                period_start.astimezone(timezone.utc)
                <= published_at
                < period_end.astimezone(timezone.utc)
            ):
                continue
        timestamp = published_at.timestamp() if published_at is not None else 0.0
        candidates.append((timestamp, index, article, url[1], _category(article)))

    # Order newest first, deduplicating normalized URLs.
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    deduped = []
    seen_urls = set()
    for timestamp, index, article, normalized_url, category in candidates:
        if normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        deduped.append((timestamp, index, article, category))

    # Balance across the 4 General News categories via round-robin.
    by_category: dict[str, list[tuple[float, int, dict, str]]] = {}
    for item in deduped:
        by_category.setdefault(item[3], []).append(item)

    ordered_categories = [
        category for category in CATEGORIES if category in by_category
    ] + [
        category for category in by_category if category not in CATEGORIES
    ]
    selected: list[dict] = []
    while len(selected) < MAX_ARTICLES:
        added = False
        for category in ordered_categories:
            items = by_category.get(category)
            if not items:
                continue
            selected.append(items.pop(0)[2])
            added = True
            if len(selected) >= MAX_ARTICLES:
                break
        if not added:
            break
    return selected


def _top_story_block(article: dict, number: int) -> tuple[str, str]:
    source_url = str(article.get("original_url") or article.get("url") or "").strip()
    title = _plain(article.get("title"), 150, "Headline unavailable in collected metadata.")
    category = _plain(_category(article), 80, "Category unavailable")
    source = _plain(article.get("publisher"), 100, "Source name unavailable")
    summary = _plain(
        article.get("english_summary"),
        360,
        "A summary is not available in the collected analysis.",
    )
    impact = _plain(
        article.get("why_it_matters_en"),
        240,
        "The collected analysis does not state why this story matters.",
    )
    detailed = _plain(
        article.get("detailed_explanation_en"),
        260,
        "",
    )
    term_lines = []
    term_html_lines = []
    technical_terms = article.get("technical_terms")
    if isinstance(technical_terms, list):
        for item in technical_terms[:2]:
            if not isinstance(item, dict):
                continue
            term = _plain(item.get("term"), 60, "")
            definition_en = _plain(item.get("definition_en"), 100, "")
            definition_si = _plain(item.get("definition_si"), 100, "")
            if not term or not definition_en or not definition_si:
                continue
            term_lines.append(
                f"• {term}: {definition_en} / {definition_si}"
            )
            term_html_lines.append(
                "• "
                f"{_escaped(item.get('term'), 60, 80, '')}: "
                f"{_escaped(item.get('definition_en'), 100, 160, '')} / "
                f"{_escaped(item.get('definition_si'), 100, 160, '')}"
            )
    escaped_url = escape_telegram_html(source_url)
    escaped_title = _escaped(article.get("title"), 150, 180, "Headline unavailable in collected metadata.")
    escaped_category = _escaped(_category(article), 80, 100, "Category unavailable")
    escaped_source = _escaped(article.get("publisher"), 100, 120, "Source name unavailable")
    escaped_summary = _escaped(
        article.get("english_summary"),
        360,
        650,
        "A summary is not available in the collected analysis.",
    )
    escaped_impact = _escaped(
        article.get("why_it_matters_en"),
        240,
        450,
        "The collected analysis does not state why this story matters.",
    )
    escaped_detailed = _escaped(
        article.get("detailed_explanation_en"),
        260,
        440,
        "",
    )
    detailed_html = (
        f"\n\n📖 <b>Details:</b>\n{escaped_detailed}"
        if detailed
        else ""
    )
    detailed_plain = (
        f"\n\n📖 Details:\n{detailed}"
        if detailed
        else ""
    )
    terms_html = (
        "\n\n🔎 <b>Technical terms:</b>\n" + "\n".join(term_html_lines)
        if term_html_lines
        else ""
    )
    terms_plain = (
        "\n\n🔎 Technical terms:\n" + "\n".join(term_lines)
        if term_lines
        else ""
    )
    previously_alerted = (
        article.get("immediate_notification_status") == "sent"
        or article.get("notification_status") == "sent"
    )
    alert_label = "  ·  Previously alerted" if previously_alerted else ""
    alert_label_plain = "  ·  Previously alerted" if previously_alerted else ""
    html = (
        f"<b>{number}. {escaped_title}</b>\n"
        f"🏷 <b>Category:</b> {escaped_category}\n"
        f"📰 <b>Source:</b> {escaped_source}{escape_telegram_html(alert_label)}\n\n"
        f"📝 <b>Summary:</b>\n{escaped_summary}\n\n"
        f"💡 <b>Why it matters:</b>\n{escaped_impact}\n\n"
        f"{detailed_html}"
        f"{terms_html}\n\n"
        f'🔗 <a href="{escaped_url}">Read original article</a>'
    )
    plain = (
        f"{number}. {title}\n"
        f"🏷 Category: {category}\n"
        f"📰 Source: {source}{alert_label_plain}\n\n"
        f"📝 Summary:\n{summary}\n\n"
        f"💡 Why it matters:\n{impact}\n\n"
        f"{detailed_plain}"
        f"{terms_plain}\n\n"
        f"🔗 Read original article: {source_url}"
    )
    return html, plain


def _more_news_block(article: dict) -> tuple[str, str]:
    source_url = str(article.get("original_url") or article.get("url") or "").strip()
    title = _plain(article.get("title"), 150, "Headline unavailable in collected metadata.")
    category = _plain(_category(article), 80, "Category unavailable")
    summary = _plain(
        article.get("english_summary"),
        220,
        "A summary is not available in the collected analysis.",
    )
    sinhala = _plain(
        article.get("sinhala_summary"),
        220,
        "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
    )
    escaped_url = escape_telegram_html(source_url)
    escaped_title = _escaped(article.get("title"), 150, 180, "Headline unavailable in collected metadata.")
    escaped_category = _escaped(_category(article), 80, 100, "Category unavailable")
    escaped_summary = _escaped(
        article.get("english_summary"),
        220,
        450,
        "A summary is not available in the collected analysis.",
    )
    escaped_sinhala = _escaped(
        article.get("sinhala_summary"),
        220,
        450,
        "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
    )
    html = (
        f"• <b>{escaped_title}</b>\n"
        f"<i>Category: {escaped_category}</i>\n"
        f"{escaped_summary}\n"
        f"<i>සිංහල:</i> {escaped_sinhala}\n"
        f'<a href="{escaped_url}">🔗 Read article</a>'
    )
    plain = (
        f"• {title}\n"
        f"Category: {category}\n"
        f"{summary}\n"
        f"සිංහල: {sinhala}\n"
        f"🔗 {source_url}"
    )
    return html, plain


def _takeaways(articles: list[dict]) -> list[str]:
    result = []
    seen = set()
    for article in articles:
        details = article.get("key_details")
        candidates = details if isinstance(details, list) else []
        if not candidates:
            candidates = [
                article.get("why_it_matters_en")
                or article.get("english_summary")
            ]
        for value in candidates:
            text = _plain(value, 180, "")
            normalized = text.casefold()
            if text and normalized not in seen:
                result.append(text)
                seen.add(normalized)
                if len(result) == 5:
                    return result
    return result


def _dedupe_security_events(security_events: list[dict]) -> list[dict]:
    """Group duplicate reports for the same CVE or incident into one entry."""
    deduped: list[dict] = []
    seen_keys: set[str] = set()
    for event in security_events:
        if not isinstance(event, dict):
            continue
        key = str(
            event.get("identifier")
            or event.get("incident_fingerprint")
            or event.get("alert_id")
            or _plain(event.get("threat"), 120, "")
        ).strip().casefold()
        if key and key in seen_keys:
            continue
        if key:
            seen_keys.add(key)
        deduped.append(event)
    return deduped


def _format_security_summary_lines(
    security_events: list[dict],
) -> tuple[list[str], list[str]]:
    """Build bilingual intelligence lines for daily cybersecurity summaries."""
    ranked = sorted(
        [
            event
            for event in _dedupe_security_events(security_events)
            if str(event.get("severity") or "").upper()
            in {"RED", "ORANGE", "BLUE", "GREEN"}
        ],
        key=lambda event: (
            {"GREEN": 0, "BLUE": 1, "ORANGE": 2, "RED": 3}.get(
                str(event.get("severity") or "").upper(),
                0,
            ),
            str(event.get("created_at") or ""),
        ),
        reverse=True,
    )[:8]
    if not ranked:
        return [], []
    confirmed_exploitation = any(
        event.get("active_exploitation_verified") is True
        or event.get("cisa_known_exploited") is True
        for event in ranked
    )
    html_lines = ["<b>🛡️ IMPORTANT CYBERSECURITY DEVELOPMENTS</b>"]
    text_lines = ["🛡️ IMPORTANT CYBERSECURITY DEVELOPMENTS"]
    if not confirmed_exploitation:
        note = "Confirmed exploitation: No confirmed active exploitation was identified in the reviewed sources."
        html_lines.append(f"<i>{escape_telegram_html(note)}</i>")
        text_lines.append(note)
    for event in ranked:
        severity = str(event.get("severity") or "BLUE").upper()
        threat = _plain(event.get("threat"), 220, "Security development")
        what = _plain(
            event.get("what_happened") or event.get("why_it_matters"),
            260,
            "Verified defensive context is available in the official source.",
        )
        affected = event.get("affected_systems")
        affected_text = (
            ", ".join(str(item) for item in affected[:4])
            if isinstance(affected, list) and affected
            else ""
        )
        sinhala = _plain(event.get("sinhala_explanation"), 220, "")
        mitigation = _plain(
            event.get("mitigation") or event.get("required_action"),
            180,
            "",
        )
        exploit_label = (
            "Confirmed active exploitation"
            if event.get("active_exploitation_verified") is True
            else (
                "CISA KEV listed (known exploitation)"
                if event.get("cisa_known_exploited") is True
                else "Unconfirmed exploitation"
            )
        )
        html_item = (
            f"<b>{escape_telegram_html(severity)} — "
            f"{_escaped(event.get('threat'), 220, 300, 'Security development')}</b>\n"
            f"{_escaped(what, 260, 420, what)}\n"
            f"<i>Status:</i> {escape_telegram_html(exploit_label)}"
        )
        text_item = f"{severity} — {threat}\n{what}\nStatus: {exploit_label}"
        if affected_text:
            html_item += f"\n<i>Affected:</i> {_escaped(affected_text, 220, 320, '')}"
            text_item += f"\nAffected: {affected_text}"
        if mitigation:
            html_item += f"\n<i>Action:</i> {_escaped(mitigation, 180, 260, '')}"
            text_item += f"\nAction: {mitigation}"
        if sinhala:
            html_item += f"\n<i>🇱🇰 සිංහල:</i> {_escaped(sinhala, 220, 360, '')}"
            text_item += f"\nසිංහල: {sinhala}"
        html_lines.append(html_item)
        text_lines.append(text_item)
    return html_lines, text_lines


def format_daily_digest(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
    *,
    filter_by_period: bool = True,
    security_events: list[dict] | None = None,
) -> DailyDigest:
    if period_start >= period_end:
        raise ValueError("period_start must be earlier than period_end")
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=timezone.utc)
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)
    security_events = security_events or []

    selected = _select_articles(
        articles,
        period_start,
        period_end,
        filter_by_period,
    )
    if not selected:
        local_start = period_start.astimezone(COLOMBO)
        local_end = period_end.astimezone(COLOMBO)
        security_lines = [
            "🛡️ Important cybersecurity developments:",
        ]
        for event in security_events[:8]:
            threat = _plain(event.get("threat"), 220, "Security development")
            severity = str(event.get("severity") or "BLUE").upper()
            security_lines.append(f"- {severity}: {threat}")
        if not security_events:
            security_lines.append("- No important security developments in this period.")
        empty_text = (
            "📰 NEWSBOT — DAILY BRIEFING\n\n"
            f"Reporting period: {local_start.strftime('%d %b %Y, %H:%M')} – "
            f"{local_end.strftime('%d %b %Y, %H:%M')} (Asia/Colombo)\n"
            "Total analysed news: 0\n"
            "AI: 0\n"
            "Technology: 0\n"
            "Automation: 0\n"
            "Astronomy and Space: 0\n"
            f"Cybersecurity developments: {len(security_events)}\n\n"
            "No new relevant articles were found during this reporting period.\n\n"
            + "\n".join(security_lines)
            + "\n\n"
            "Your news monitor is still active."
        )
        empty_html = (
            "<b>📰 NEWSBOT — DAILY BRIEFING</b>\n\n"
            f"🕘 Reporting period: {local_start.strftime('%d %b %Y, %H:%M')} – "
            f"{local_end.strftime('%d %b %Y, %H:%M')} (Asia/Colombo)\n"
            "<b>📊 OVERVIEW</b>\n"
            "Total analysed news: 0\n"
            "AI: 0\nTechnology: 0\n"
            "Automation: 0\nAstronomy and Space: 0\n"
            f"Cybersecurity developments: {len(security_events)}\n\n"
            "No new relevant articles were found during this reporting period.\n\n"
            "<b>🛡️ CYBERSECURITY</b>\n"
            + (
                "\n".join(
                    f"• {_escaped(event.get('threat'), 220, 300, 'Security development')}"
                    for event in security_events[:8]
                )
                if security_events
                else "• No important security developments in this period."
            )
            + "\n\nYour news monitor is still active."
        )
        return DailyDigest(
            text=empty_text,
            messages=[empty_html],
            articles=[],
        )

    local_start = period_start.astimezone(COLOMBO)
    local_end = period_end.astimezone(COLOMBO)
    categories = {
        category: sum(_category(article) == category for article in selected)
        for category in CATEGORIES
    }
    header_html = (
        "<b>📰 NEWSBOT — DAILY NEWS BRIEFING</b>\n\n"
        f"📅 Date: {local_end.strftime('%A, %d %B %Y')}\n"
        f"🕘 Reporting period: {local_start.strftime('%d %b %Y, %H:%M')} – "
        f"{local_end.strftime('%d %b %Y, %H:%M')} (Asia/Colombo)\n\n"
        "<i>Your daily briefing on AI, Technology, Automation and Space.</i>\n\n"
        "<b>📊 TODAY'S OVERVIEW</b>\n"
        f"Total new articles: {len(selected)}\n"
        f"AI: {categories['AI']}\n"
        f"Technology: {categories['Technology']}\n"
        f"Automation & Robotics: {categories['Automation & Robotics']}\n"
        f"Astronomy & Space: {categories['Astronomy & Space']}\n"
        f"Cybersecurity developments: {len(security_events)}\n\n"
        "<b>🔥 TOP STORIES</b>"
    )
    header_text = (
        "📰 NEWSBOT — DAILY NEWS BRIEFING\n\n"
        f"📅 Date: {local_end.strftime('%A, %d %B %Y')}\n"
        f"🕘 Reporting period: {local_start.strftime('%d %b %Y, %H:%M')} – "
        f"{local_end.strftime('%d %b %Y, %H:%M')} (Asia/Colombo)\n\n"
        "Your daily briefing on AI, Technology, Automation and Space.\n\n"
        "📊 TODAY'S OVERVIEW\n"
        f"Total new articles: {len(selected)}\n"
        f"AI: {categories['AI']}\n"
        f"Technology: {categories['Technology']}\n"
        f"Automation & Robotics: {categories['Automation & Robotics']}\n"
        f"Astronomy & Space: {categories['Astronomy & Space']}\n"
        f"Cybersecurity developments: {len(security_events)}\n\n"
        "🔥 TOP STORIES"
    )
    top_articles = selected[:TOP_STORY_LIMIT]
    other_articles = selected[TOP_STORY_LIMIT:]
    html_blocks = [header_html]
    text_blocks = [header_text]

    for number, article in enumerate(top_articles, 1):
        html, plain = _top_story_block(article, number)
        html_blocks.append(html)
        text_blocks.append(plain)

    if other_articles:
        first_html, first_plain = _more_news_block(other_articles[0])
        html_blocks.append(f"<b>📌 MORE NEWS</b>\n\n{first_html}")
        text_blocks.append(f"📌 MORE NEWS\n\n{first_plain}")
        for article in other_articles[1:]:
            html, plain = _more_news_block(article)
            html_blocks.append(html)
            text_blocks.append(plain)

    sinhala_lines = [
        _plain(
            article.get("sinhala_summary"),
            360,
            "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
        )
        for article in top_articles
    ]
    html_blocks.append(
        "<b>🇱🇰 සිංහල සාරාංශය</b>\n\n"
        + "\n\n".join(
            (
                _escaped(
                    article.get("sinhala_summary"),
                    360,
                    700,
                    "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.",
                )
                + (
                    "\n\nවිස්තරය: "
                    + _escaped(
                        article.get("detailed_explanation_si"),
                        360,
                        700,
                        "",
                    )
                    if article.get("detailed_explanation_si")
                    else ""
                )
            )
            for article in top_articles
        )
    )
    text_blocks.append("🇱🇰 සිංහල සාරාංශය\n\n" + "\n\n".join(sinhala_lines))

    security_html, security_text = _format_security_summary_lines(security_events)
    if security_html:
        html_blocks.append("\n\n".join(security_html))
        text_blocks.append("\n\n".join(security_text))

    takeaways = _takeaways(top_articles)
    if takeaways:
        html_blocks.append(
            "<b>💡 KEY TAKEAWAYS</b>\n"
            + "\n".join(
                f"• {_escaped(item, 180, 300, '')}"
                for item in takeaways
            )
        )
        text_blocks.append("💡 KEY TAKEAWAYS\n" + "\n".join(f"• {item}" for item in takeaways))

    footer_html = (
        "━━━━━━━━━━━━━━━━━━\n"
        "🤖 Newsbot — Your Personal AI News Assistant\n\n"
        "Topics: AI | Technology | Automation | Astronomy\n\n"
        "Generated automatically by Newsbot."
    )
    footer_text = (
        "━━━━━━━━━━━━━━━━━━\n"
        "🤖 Newsbot — Your Personal AI News Assistant\n\n"
        "Topics: AI | Technology | Automation | Astronomy\n\n"
        "Generated automatically by Newsbot."
    )
    html_blocks.append(footer_html)
    text_blocks.append(footer_text)

    return DailyDigest(
        text="\n\n".join(text_blocks),
        messages=paginate_html_sections(html_blocks),
        articles=selected,
    )
