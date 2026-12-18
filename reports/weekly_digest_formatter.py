from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from utils.telegram_utils import (
    escape_telegram_html,
    paginate_html_sections,
    validated_telegram_url,
)
from utils.text_utils import truncate
from utils.url_utils import is_usable_source_url, normalize_url

CATEGORIES = (
    "Artificial Intelligence",
    "Technology",
    "Automation",
    "Astronomy and Space",
)
COLOMBO = ZoneInfo("Asia/Colombo")


@dataclass(frozen=True)
class WeeklyDigest:
    text: str
    messages: list[str]
    articles: list[dict]


def _value(article: dict, key: str, limit: int, fallback: str) -> str:
    raw = " ".join(str(article.get(key) or "").split())
    return truncate(raw, limit) if raw else fallback


def _select(articles: list[dict]) -> list[dict]:
    candidates = []
    for index, article in enumerate(articles):
        if article.get("importance") not in {"LOW", "MEDIUM"}:
            continue
        url = str(article.get("original_url") or article.get("url") or "").strip()
        if not is_usable_source_url(url):
            continue
        normalized = normalize_url(url)
        try:
            score = int(article.get("importance_score", 0))
        except (TypeError, ValueError):
            score = 0
        candidates.append((-score, index, article, normalized))
    candidates.sort(key=lambda candidate: candidate[:2])
    selected = []
    seen = set()
    for _, _, article, normalized in candidates:
        if normalized in seen:
            continue
        seen.add(normalized)
        selected.append(article)
        if len(selected) == 20:
            break
    return selected


def format_weekly_digest(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
) -> WeeklyDigest:
    selected = _select(articles)
    if not selected:
        text = "📰 WEEKLY NEWS DIGEST\n\nNo qualifying new stories in this period."
        return WeeklyDigest(text=text, messages=[escape_telegram_html(text)], articles=[])

    start = period_start.astimezone(COLOMBO)
    end = period_end.astimezone(COLOMBO)
    plain_blocks = [
        "📰 NEWSBOT — WEEKLY INTELLIGENCE REPORT\n\n"
        f"Reporting period: {start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}\n"
        f"Relevant articles: {len(selected)}\n\n"
        "Overall highlights"
    ]
    html_blocks = [
        "<b>📰 NEWSBOT — WEEKLY INTELLIGENCE REPORT</b>\n\n"
        f"<i>Reporting period: {start.strftime('%d %b %Y')} – {end.strftime('%d %b %Y')}</i>\n"
        f"Relevant articles: {len(selected)}\n\n"
        "<b>Overall highlights</b>"
    ]
    top_stories = selected[:3]
    for number, article in enumerate(top_stories, 1):
        title = _value(article, "title", 150, "Headline unavailable")
        category = _value(article, "category", 80, "Category unavailable")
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
        url = str(article.get("original_url") or article.get("url") or "").strip()
        plain_blocks.append(
            f"{number}. {title}\nCategory: {category} | Source: {publisher}\n"
            f"{summary}\nWhy it matters: {why}\nOriginal article: {url}"
            f"\nSinhala explanation: {sinhala}"
        )
        html_blocks.append(
            f"<b>{number}. {escape_telegram_html(title)}</b>\n"
            f"<i>{escape_telegram_html(category)} · {escape_telegram_html(publisher)}</i>\n"
            f"{escape_telegram_html(summary)}\n"
            f"<b>Why it matters:</b> {escape_telegram_html(why)}\n"
            f"<b>සිංහල සාරාංශය:</b> {escape_telegram_html(sinhala)}\n"
            f'<a href="{validated_telegram_url(url)}">Read original article</a>'
        )

    for category in CATEGORIES:
        category_articles = [
            article
            for article in selected[3:]
            if article.get("category") == category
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
            url = str(article.get("original_url") or article.get("url") or "").strip()
            plain_blocks[-1] += f"\n• {title} — {summary} ({url})"
            html_blocks.append(
                f"• <b>{escape_telegram_html(title)}</b>\n"
                f"{escape_telegram_html(summary)}\n"
                f'<a href="{validated_telegram_url(url)}">Read article</a>'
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
