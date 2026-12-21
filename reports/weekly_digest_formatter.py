from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from services.category_service import CANONICAL_GENERAL_CATEGORIES, normalize_category
from services.general_news_classifier import normalize_general_decision
from utils.date_utils import freshness_reference
from utils.telegram_utils import (
    escape_telegram_html,
    paginate_html_sections,
    validated_telegram_url,
)
from utils.text_utils import truncate
from utils.url_utils import is_usable_source_url, normalize_url

CATEGORIES = CANONICAL_GENERAL_CATEGORIES
COLOMBO = ZoneInfo("Asia/Colombo")


@dataclass(frozen=True)
class WeeklyDigest:
    text: str
    messages: list[str]
    articles: list[dict]


def _value(article: dict, key: str, limit: int, fallback: str) -> str:
    raw = " ".join(str(article.get(key) or "").split())
    return truncate(raw, limit) if raw else fallback


def _category(article: dict) -> str:
    return normalize_category(article.get("category")) or str(
        article.get("category") or "Category unavailable"
    )


def _select(articles: list[dict]) -> list[dict]:
    """Select unique DIGEST articles balanced across categories by freshness (no priority score)."""
    candidates = []
    for index, article in enumerate(articles):
        decision = article.get("notification_decision")
        normalized_decision = normalize_general_decision(decision) if decision else None
        if normalized_decision and normalized_decision != "DIGEST":
            continue
        url = str(article.get("original_url") or article.get("url") or "").strip()
        if not is_usable_source_url(url):
            continue
        normalized = normalize_url(url)
        published_at, _ref = freshness_reference(article)
        timestamp = published_at.timestamp() if isinstance(published_at, datetime) else 0.0
        candidates.append((timestamp, index, article, normalized, _category(article)))
    candidates.sort(key=lambda candidate: (-candidate[0], candidate[1]))
    deduped = []
    seen = set()
    for timestamp, index, article, normalized, category in candidates:
        if normalized in seen:
            continue
        seen.add(normalized)
        deduped.append((timestamp, index, article, category))

    by_category: dict[str, list[tuple[float, int, dict, str]]] = {}
    for item in deduped:
        by_category.setdefault(item[3], []).append(item)
    ordered_categories = [
        category for category in CATEGORIES if category in by_category
    ] + [
        category for category in by_category if category not in CATEGORIES
    ]
    selected: list[dict] = []
    while len(selected) < 20:
        added = False
        for category in ordered_categories:
            items = by_category.get(category)
            if not items:
                continue
            selected.append(items.pop(0)[2])
            added = True
            if len(selected) >= 20:
                break
        if not added:
            break
    return selected


def format_weekly_digest(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
    *,
    security_events: list[dict] | None = None,
) -> WeeklyDigest:
    selected = _select(articles)
    security_events = security_events or []
    ranked_security = sorted(
        security_events,
        key=lambda event: (
            {"GREEN": 1, "BLUE": 2, "ORANGE": 3, "RED": 4}.get(
                str(event.get("severity") or "").upper(),
                0,
            ),
            str(event.get("created_at") or ""),
        ),
        reverse=True,
    )[:8]
    if not selected and not ranked_security:
        text = "📰 WEEKLY NEWS DIGEST\n\nNo qualifying new stories in this period."
        return WeeklyDigest(text=text, messages=[escape_telegram_html(text)], articles=[])

    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=timezone.utc)
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)
    start = period_start.astimezone(COLOMBO)
    end = period_end.astimezone(COLOMBO)
    category_counts = {
        category: sum(_category(article) == category for article in selected)
        for category in CATEGORIES
    }
    plain_blocks = [
        "📰 NEWSBOT — WEEKLY INTELLIGENCE REPORT\n\n"
        f"Reporting period: {start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}\n"
        f"Relevant articles: {len(selected)}\n"
        + "\n".join(
            f"{category}: {category_counts[category]}"
            for category in CATEGORIES
        )
        + f"\nCybersecurity developments: {len(ranked_security)}\n\n"
        "Overall highlights"
    ]
    html_blocks = [
        "<b>📰 NEWSBOT — WEEKLY INTELLIGENCE REPORT</b>\n\n"
        f"<i>Reporting period: {start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}</i>\n"
        f"Relevant articles: {len(selected)}\n"
        + "\n".join(
            f"{escape_telegram_html(category)}: {category_counts[category]}"
            for category in CATEGORIES
        )
        + f"\nCybersecurity developments: {len(ranked_security)}\n\n"
        "<b>Overall highlights</b>"
    ]
    top_stories = selected[:3]
    if not top_stories:
        plain_blocks.append("No qualifying news articles were found.")
        html_blocks.append("No qualifying news articles were found.")
    for number, article in enumerate(top_stories, 1):
        title = _value(article, "title", 150, "Headline unavailable")
        category = _value(article, "category", 80, "Category unavailable")
        category = normalize_category(category) or category
        publisher = _value(article, "publisher", 100, "Source unavailable")
        summary = _value(
            article,
            "english_summary",
            300,
            "A summary is not available in the collected analysis.",
        )
        why = _value(
            article,
            "why_it_matters_en",
            200,
            "No impact explanation is available in the collected analysis.",
        )
        sinhala = _value(
            article,
            "sinhala_summary",
            300,
            "සිංහල සාරාංශයක් ලබාගත නොහැක.",
        )
        detailed = _value(
            article,
            "detailed_explanation_en",
            260,
            "",
        )
        detailed_si = _value(
            article,
            "detailed_explanation_si",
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
                term = _value(item, "term", 60, "")
                definition_en = _value(item, "definition_en", 100, "")
                definition_si = _value(item, "definition_si", 100, "")
                if not term or not definition_en or not definition_si:
                    continue
                term_lines.append(
                    f"• {term}: {definition_en} / {definition_si}"
                )
                term_html_lines.append(
                    f"• {escape_telegram_html(term)}: "
                    f"{escape_telegram_html(definition_en)} / "
                    f"{escape_telegram_html(definition_si)}"
                )
        url = str(article.get("original_url") or article.get("url") or "").strip()
        detailed_text = f"\nDetailed explanation: {detailed}" if detailed else ""
        detailed_si_text = (
            f"\nවිස්තරය: {detailed_si}" if detailed_si else ""
        )
        terms_text = (
            "\nTechnical terms:\n" + "\n".join(term_lines)
            if term_lines
            else ""
        )
        detailed_html = (
            f"\n<b>Detailed explanation:</b> "
            f"{escape_telegram_html(detailed)}"
            if detailed
            else ""
        )
        detailed_si_html = (
            f"\n<b>විස්තරය:</b> {escape_telegram_html(detailed_si)}"
            if detailed_si
            else ""
        )
        terms_html = (
            "\n<b>Technical terms:</b>\n" + "\n".join(term_html_lines)
            if term_html_lines
            else ""
        )
        plain_blocks.append(
            f"{number}. {title}\nCategory: {category} | Source: {publisher}\n"
            f"{summary}\nWhy it matters: {why}{detailed_text}"
            f"{terms_text}\nOriginal article: {url}"
            f"\nSinhala explanation: {sinhala}{detailed_si_text}"
        )
        html_blocks.append(
            f"<b>{number}. {escape_telegram_html(title)}</b>\n"
            f"<i>{escape_telegram_html(category)} · {escape_telegram_html(publisher)}</i>\n"
            f"{escape_telegram_html(summary)}\n"
            f"<b>Why it matters:</b> {escape_telegram_html(why)}\n"
            f"{detailed_html}{terms_html}\n"
            f"<b>සිංහල සාරාංශය:</b> {escape_telegram_html(sinhala)}"
            f"{detailed_si_html}\n"
            f'<a href="{validated_telegram_url(url)}">Read original article</a>'
        )

    for category in CATEGORIES:
        category_articles = [
            article
            for article in selected[3:]
            if _category(article) == category
        ]
        if not category_articles:
            continue
        plain_blocks.append(f"{category}\n")
        html_blocks.append(f"<b>{escape_telegram_html(category)}</b>")
        for article in category_articles:
            title = _value(article, "title", 150, "Headline unavailable")
            summary = _value(
                article,
                "english_summary",
                200,
                "A summary is not available in the collected analysis.",
            )
            sinhala = _value(
                article,
                "sinhala_summary",
                200,
                "සිංහල සාරාංශයක් ලබාගත නොහැක.",
            )
            url = str(article.get("original_url") or article.get("url") or "").strip()
            plain_blocks[-1] += (
                f"\n• {title} — {summary}\n"
                f"සිංහල: {sinhala} ({url})"
            )
            html_blocks.append(
                f"• <b>{escape_telegram_html(title)}</b>\n"
                f"{escape_telegram_html(summary)}\n"
                f"<i>සිංහල: {escape_telegram_html(sinhala)}</i>\n"
                f'<a href="{validated_telegram_url(url)}">Read article</a>'
            )

    if ranked_security:
        plain_blocks.append("CYBERSECURITY DEVELOPMENTS")
        html_blocks.append("<b>CYBERSECURITY DEVELOPMENTS</b>")
        for event in ranked_security:
            severity = str(event.get("severity") or "BLUE").upper()
            threat = _value(event, "threat", 180, "Security development")
            explanation_en = _value(
                event,
                "english_explanation",
                240,
                _value(event, "why_it_matters", 240, ""),
            )
            explanation_si = _value(
                event,
                "sinhala_explanation",
                240,
                "සිංහල ආරක්ෂක පැහැදිලි කිරීමක් ලබාගත නොහැක.",
            )
            actions_en = _value(
                event,
                "english_actions",
                200,
                "Check the linked official advisory for defensive guidance.",
            )
            actions_si = _value(
                event,
                "sinhala_actions",
                200,
                "නිල ආරක්ෂක උපදේශනය පරීක්ෂා කරන්න.",
            )
            previously_alerted = event.get("delivery_status") == "SENT"
            alerted_label = " · Previously alerted" if previously_alerted else ""
            sources = event.get("sources")
            source_url = ""
            if isinstance(sources, list):
                source_url = next(
                    (
                        str(source.get("url") or "")
                        for source in sources
                        if isinstance(source, dict)
                        and is_usable_source_url(source.get("url"))
                    ),
                    "",
                )
            source_line = f"\nOfficial source: {source_url}" if source_url else ""
            source_link = (
                f'\n<a href="{validated_telegram_url(source_url)}">'
                "Open official advisory</a>"
                if source_url
                else ""
            )
            plain_blocks.append(
                f"{severity} — {threat}{alerted_label}\n"
                f"{explanation_en}\nDefensive action: {actions_en}\n"
                f"සිංහල: {explanation_si}\n"
                f"ආරක්ෂක ක්‍රියාමාර්ග: {actions_si}{source_line}"
            )
            html_blocks.append(
                f"<b>{escape_telegram_html(severity)} — "
                f"{escape_telegram_html(threat)}"
                f"{escape_telegram_html(alerted_label)}</b>\n"
                f"{escape_telegram_html(explanation_en)}\n"
                f"<b>Defensive action:</b> {escape_telegram_html(actions_en)}\n"
                f"<i>සිංහල: {escape_telegram_html(explanation_si)}\n"
                f"ආරක්ෂක ක්‍රියාමාර්ග: "
                f"{escape_telegram_html(actions_si)}</i>"
                f"{source_link}"
            )

    takeaways = []
    for article in top_stories:
        value = article.get("why_it_matters_en") or article.get("english_summary")
        takeaway = _value({"value": value}, "value", 180, "")
        if takeaway and takeaway not in takeaways:
            takeaways.append(takeaway)
    if takeaways:
        plain_blocks.append(
            "KEY TAKEAWAYS\n" + "\n".join(f"• {item}" for item in takeaways[:5])
        )
        html_blocks.append(
            "<b>KEY TAKEAWAYS</b>\n"
            + "\n".join(f"• {escape_telegram_html(item)}" for item in takeaways[:5])
        )

    footer = "Newsbot — Personal AI News & Cybersecurity Intelligence"
    plain_blocks.append(footer)
    html_blocks.append(f"<i>{escape_telegram_html(footer)}</i>")
    return WeeklyDigest(
        text="\n\n".join(plain_blocks),
        messages=paginate_html_sections(html_blocks),
        articles=selected,
    )
