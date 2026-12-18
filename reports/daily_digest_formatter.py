from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from zoneinfo import ZoneInfo

from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length
from utils.date_utils import parse_date
from utils.text_utils import truncate
from utils.url_utils import is_usable_source_url, normalize_url

COLOMBO = ZoneInfo("Asia/Colombo")
CATEGORIES = (
    "Artificial Intelligence",
    "Technology",
    "Automation",
    "Astronomy and Space",
)
TOP_STORY_LIMIT = 3
MAX_ARTICLES = 20
CONTINUATION_RESERVE = 64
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
        escaped_character = escape(character, quote=True)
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
    if telegram_text_length(escape(url, quote=True)) > MAX_LINK_ATTRIBUTE_LENGTH:
        LOG.warning(
            "Omitting a daily digest article because its source URL exceeds "
            "the safe Telegram message budget"
        )
        return None
    return url, normalized


def _published_at(article: dict) -> datetime | None:
    value = article.get("published_at")
    if isinstance(value, str):
        value = parse_date(value)
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _select_articles(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
    filter_by_period: bool,
) -> list[dict]:
    candidates = []
    for index, article in enumerate(articles):
        if article.get("importance") not in {"MEDIUM", "LOW"}:
            continue
        url = _article_url(article)
        if url is None:
            continue
        if filter_by_period:
            published_at = _published_at(article)
            if published_at is None:
                continue
            if not (
                period_start.astimezone(timezone.utc)
                <= published_at
                < period_end.astimezone(timezone.utc)
            ):
                continue
        try:
            score = int(article.get("importance_score", 0))
        except (TypeError, ValueError):
            score = 0
        candidates.append(
            (
                -score,
                0 if article.get("importance") == "MEDIUM" else 1,
                index,
                article,
                url[1],
            )
        )

    candidates.sort(key=lambda candidate: candidate[:3])
    selected = []
    seen_urls = set()
    for _, _, _, article, normalized_url in candidates:
        if normalized_url in seen_urls:
            continue
        seen_urls.add(normalized_url)
        selected.append(article)
        if len(selected) == MAX_ARTICLES:
            break
    return selected


def _top_story_block(article: dict, number: int) -> tuple[str, str]:
    source_url = str(article.get("original_url") or article.get("url") or "").strip()
    title = _plain(article.get("title"), 150, "Headline unavailable in collected metadata.")
    category = _plain(article.get("category"), 80, "Category unavailable")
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
    escaped_url = escape(source_url, quote=True)
    escaped_title = _escaped(article.get("title"), 150, 180, "Headline unavailable in collected metadata.")
    escaped_category = _escaped(article.get("category"), 80, 100, "Category unavailable")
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
    html = (
        f"<b>{number}. {escaped_title}</b>\n"
        f"🏷 <b>Category:</b> {escaped_category}\n"
        f"📰 <b>Source:</b> {escaped_source}\n\n"
        f"📝 <b>Summary:</b>\n{escaped_summary}\n\n"
        f"💡 <b>Why it matters:</b>\n{escaped_impact}\n\n"
        f'🔗 <a href="{escaped_url}">Read original article</a>'
    )
    plain = (
        f"{number}. {title}\n"
        f"🏷 Category: {category}\n"
        f"📰 Source: {source}\n\n"
        f"📝 Summary:\n{summary}\n\n"
        f"💡 Why it matters:\n{impact}\n\n"
        f"🔗 Read original article: {source_url}"
    )
    return html, plain


def _more_news_block(article: dict) -> tuple[str, str]:
    source_url = str(article.get("original_url") or article.get("url") or "").strip()
    title = _plain(article.get("title"), 150, "Headline unavailable in collected metadata.")
    category = _plain(article.get("category"), 80, "Category unavailable")
    summary = _plain(
        article.get("english_summary"),
        220,
        "A summary is not available in the collected analysis.",
    )
    escaped_url = escape(source_url, quote=True)
    escaped_title = _escaped(article.get("title"), 150, 180, "Headline unavailable in collected metadata.")
    escaped_category = _escaped(article.get("category"), 80, 100, "Category unavailable")
    escaped_summary = _escaped(
        article.get("english_summary"),
        220,
        450,
        "A summary is not available in the collected analysis.",
    )
    html = (
        f"• <b>{escaped_title}</b>\n"
        f"<i>Category: {escaped_category}</i>\n"
        f"{escaped_summary}\n"
        f'<a href="{escaped_url}">🔗 Read article</a>'
    )
    plain = (
        f"• {title}\n"
        f"Category: {category}\n"
        f"{summary}\n"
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


def _pack_blocks(blocks: list[str], limit: int) -> list[str]:
    chunks = []
    current = ""
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if telegram_text_length(block) > limit:
            raise ValueError("A daily digest section exceeds the Telegram message limit")
        if current and telegram_text_length(candidate) > limit:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def _paginate(blocks: list[str]) -> list[str]:
    chunks = _pack_blocks(blocks, SAFE_MESSAGE_LIMIT)
    if len(chunks) == 1:
        return chunks
    chunks = _pack_blocks(blocks, SAFE_MESSAGE_LIMIT - CONTINUATION_RESERVE)
    total = len(chunks)
    labeled = []
    for index, chunk in enumerate(chunks, 1):
        label = (
            f"📄 PART {index} OF {total}"
            if index == 1
            else f"⏭ CONTINUED — PART {index} OF {total}"
        )
        labeled.append(f"<i>{label}</i>\n\n{chunk}")
    if any(telegram_text_length(chunk) > SAFE_MESSAGE_LIMIT for chunk in labeled):
        raise ValueError("A paginated daily digest exceeds the Telegram message limit")
    return labeled


def format_daily_digest(
    articles: list[dict],
    period_start: datetime,
    period_end: datetime,
    *,
    filter_by_period: bool = True,
) -> DailyDigest:
    if period_start >= period_end:
        raise ValueError("period_start must be earlier than period_end")
    if period_start.tzinfo is None:
        period_start = period_start.replace(tzinfo=timezone.utc)
    if period_end.tzinfo is None:
        period_end = period_end.replace(tzinfo=timezone.utc)

    selected = _select_articles(
        articles,
        period_start,
        period_end,
        filter_by_period,
    )
    if not selected:
        empty_text = (
            "📰 NEWSBOT — DAILY BRIEFING\n\n"
            "No new relevant articles were found during this reporting period.\n\n"
            "Your news monitor is still active."
        )
        return DailyDigest(
            text=empty_text,
            messages=[
                "<b>📰 NEWSBOT — DAILY BRIEFING</b>\n\n"
                "No new relevant articles were found during this reporting period.\n\n"
                "Your news monitor is still active."
            ],
            articles=[],
        )

    local_start = period_start.astimezone(COLOMBO)
    local_end = period_end.astimezone(COLOMBO)
    categories = {
        category: sum(article.get("category") == category for article in selected)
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
        f"Artificial Intelligence: {categories['Artificial Intelligence']}\n"
        f"Technology: {categories['Technology']}\n"
        f"Automation: {categories['Automation']}\n"
        f"Astronomy and Space: {categories['Astronomy and Space']}\n\n"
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
        f"Artificial Intelligence: {categories['Artificial Intelligence']}\n"
        f"Technology: {categories['Technology']}\n"
        f"Automation: {categories['Automation']}\n"
        f"Astronomy and Space: {categories['Astronomy and Space']}\n\n"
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
            _escaped(article.get("sinhala_summary"), 360, 700, "විශ්වාසදායක සිංහල සාරාංශයක් ලබාගත නොහැක.")
            for article in top_articles
        )
    )
    text_blocks.append("🇱🇰 සිංහල සාරාංශය\n\n" + "\n\n".join(sinhala_lines))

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
        messages=_paginate(html_blocks),
        articles=selected,
    )
