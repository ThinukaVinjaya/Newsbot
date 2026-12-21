from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from utils.date_utils import parse_date
from utils.text_utils import truncate
from utils.url_utils import is_usable_source_url
from reports.daily_digest_formatter import format_daily_digest
from reports.weekly_digest_formatter import format_weekly_digest


def digest_period(
    digest_type: str,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    if digest_type not in {"daily", "weekly"}:
        raise ValueError("digest_type must be 'daily' or 'weekly'")
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    local_now = now.astimezone(ZoneInfo("Asia/Colombo"))

    if digest_type == "daily":
        period_end = local_now.replace(hour=21, minute=0, second=0, microsecond=0)
        if period_end > local_now:
            period_end -= timedelta(days=1)
        period_start = period_end - timedelta(days=1)
    else:
        days_since_sunday = (local_now.weekday() + 1) % 7
        sunday = local_now.date() - timedelta(days=days_since_sunday)
        period_end = datetime.combine(
            sunday,
            datetime.min.time().replace(hour=22),
            tzinfo=local_now.tzinfo,
        )
        if period_end > local_now:
            period_end -= timedelta(days=7)
        period_start = period_end - timedelta(days=7)

    return period_start.astimezone(timezone.utc), period_end.astimezone(timezone.utc)


def build_digest(
    articles: list[dict],
    digest_type: str,
    now: datetime | None = None,
    period_start: datetime | None = None,
    period_end: datetime | None = None,
) -> tuple[str, datetime, datetime]:
    if digest_type not in {"daily", "weekly"}:
        raise ValueError("digest_type must be 'daily' or 'weekly'")
    now = now or datetime.now(timezone.utc)
    hours = 24 if digest_type == "daily" else 7 * 24
    if (period_start is None) != (period_end is None):
        raise ValueError("period_start and period_end must be supplied together")
    start = period_start or now - timedelta(hours=hours)
    end = period_end or now
    if start >= end:
        raise ValueError("period_start must be earlier than period_end")
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    filter_by_period = period_start is not None
    if digest_type == "daily":
        daily = format_daily_digest(
            articles,
            start,
            end,
            filter_by_period=filter_by_period,
        )
        return daily.text, start, end
    selected = []
    for item in articles:
        if filter_by_period:
            published_at = (
                item.get("published_at")
                or item.get("freshness_reference_at")
                or item.get("updated_at")
                or item.get("collected_at")
                or item.get("created_at")
            )
            if isinstance(published_at, str):
                published_at = parse_date(published_at)
            if not isinstance(published_at, datetime):
                continue
            if published_at.tzinfo is None:
                published_at = published_at.replace(tzinfo=timezone.utc)
            published_at = published_at.astimezone(timezone.utc)
            if not start.astimezone(timezone.utc) <= published_at < end.astimezone(timezone.utc):
                continue
        url = item.get("original_url") or item.get("url")
        if not is_usable_source_url(url):
            continue
        selected.append(item)
        if len(selected) == 20:
            break
    if digest_type == "weekly":
        weekly = format_weekly_digest(selected, start, end)
        return weekly.text, start, end
    heading = "DAILY" if digest_type == "daily" else "WEEKLY"
    if not selected:
        return f"📰 {heading} NEWS DIGEST\n\nNo qualifying new stories in this period.", start, end
    lines = [f"📰 {heading} NEWS DIGEST ({len(selected)} stories)", ""]
    for article in selected[:20]:
        title = truncate(str(article.get("title", "Untitled")), 180)
        summary = truncate(str(article.get("english_summary", "")), 450)
        sinhala = truncate(str(article.get("sinhala_summary", "")), 450)
        url = article.get("original_url") or article.get("url") or ""
        lines.extend(
            [
                f"[{article.get('importance', 'MEDIUM')}] {title}",
                summary,
                sinhala,
                f"Source: {article.get('publisher', 'Unknown')} | {url}",
                "",
            ]
        )
    return "\n".join(lines), start, end

