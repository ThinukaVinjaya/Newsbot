from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from services.source_health_service import source_coverage_report, source_health_status
from utils.date_utils import parse_date

COLOMBO = ZoneInfo("Asia/Colombo")


class TelegramCommands:
    def __init__(self, db):
        self.db = db

    def response_for(self, command: str) -> str:
        if command in {"/daily", "/weekly"}:
            return self.delivery_for(command)[0]
        if command in {"/start", "/help"}:
            return (
                "NEWSBOT — PERSONAL NEWS ASSISTANT\n\n"
                "/latest — Check for the latest available news.\n"
                "/daily — View the latest daily briefing.\n"
                "/weekly — View the latest weekly report.\n"
                "/sources — Review source coverage and health.\n"
                "/status — Check monitoring and delivery status.\n"
                "/help — Show this command guide."
            )
        if command == "/status":
            last_run = self.db.get_state("last_execution_completed")
            last_check = self.db.get_state("last_successful_news_check")
            gemini = self.db.get_state("last_gemini_success")
            telegram = self.db.get_state("last_telegram_success")
            health_reader = getattr(self.db, "get_source_health", None)
            health = health_reader() if health_reader else []
            run_time = self._datetime(last_run)
            if run_time is None:
                state = "unknown"
            else:
                run_age = (
                    datetime.now(timezone.utc) - run_time
                ).total_seconds()
                state = "degraded" if run_age > 2 * 3600 else "operational"
            if health and any(
                item.get("enabled", True) is not False and item.get("consecutive_failures", 0)
                for item in health
            ):
                state = "degraded"
            health_lines = [
                f"{item.get('source_name') or item.get('source_id')}: "
                f"{'DISABLED' if item.get('enabled') is False else 'NOT CHECKED' if not item.get('last_check') else 'OK' if not item.get('consecutive_failures', 0) else 'ERROR'} "
                f"(last check: {item.get('last_check') or 'unknown'}, "
                f"items: {item.get('article_count', 0)}, HTTP: {item.get('http_status') or 'n/a'}"
                f"{'; last error: ' + str(item.get('last_error'))[:120] if item.get('last_error') else ''})"
                for item in health
            ]
            pending_count = getattr(
                self.db,
                "get_pending_notification_count",
                None,
            )
            pending = pending_count() if pending_count else None
            latest_digest = getattr(
                self.db,
                "latest_successful_digest",
                None,
            )
            daily = latest_digest("daily") if latest_digest else None
            weekly = latest_digest("weekly") if latest_digest else None
            source_errors = [
                f"{item.get('source_name') or item.get('source_id')}: "
                "collection failed"
                for item in health
                if item.get("enabled", True) is not False
                and item.get("consecutive_failures", 0)
            ]
            return (
                f"NEWSBOT STATUS: {state.upper()}\n"
                f"Last completed run: {self._display_time(last_run)}\n"
                f"Last successful news check: {self._display_time(last_check)}\n"
                "Last successful security monitoring run: "
                f"{self._display_time(self.db.get_state('last_security_monitor_success'))}\n"
                f"Last successful daily digest: {self._digest_status(daily)}\n"
                f"Last successful weekly digest: {self._digest_status(weekly)}\n"
                f"Last successful Gemini request: {self._display_time(gemini)}\n"
                f"Last successful Telegram delivery: {self._display_time(telegram)}\n"
                f"Pending notifications: {pending if pending is not None else 'Not available'}\n"
                f"Recent source errors: "
                + ("; ".join(source_errors[:5]) if source_errors else "None reported")
            )
        if command == "/sources":
            source_reader = getattr(self.db, "get_registered_sources", None)
            sources = source_reader() if source_reader else []
            report = source_coverage_report(
                sources,
                last_global_collection=self.db.get_state(
                    "last_global_collection_completed"
                ),
                new_articles=self.db.get_state(
                    "last_global_collection_new_articles",
                    0,
                ),
                duplicates_rejected=self.db.get_state(
                    "last_global_collection_duplicates_rejected",
                    0,
                ),
            )
            health = report["statuses"]
            lines = [
                f"Registered: {report['total_registered']} | "
                f"Enabled: {report['enabled']} | "
                f"Verified: {report['verified']} "
                f"({report['verified_active']} active)",
                (
                    "Health: "
                    f"{health['HEALTHY']} healthy, "
                    f"{health['DEGRADED']} degraded, "
                    f"{health['UNAVAILABLE']} unavailable, "
                    f"{health['STALE']} stale, "
                    f"{health['PENDING_VERIFICATION']} pending, "
                    f"{health['DISABLED']} disabled"
                ),
                "By category: "
                + ", ".join(
                    f"{category} {count}"
                    for category, count in report["by_category"].items()
                ),
                "By region: "
                + ", ".join(
                    f"{region} {count}"
                    for region, count in report["by_region"].items()
                ),
                "By country: "
                + ", ".join(
                    f"{country} {count}"
                    for country, count in sorted(
                        report["by_country"].items(),
                        key=lambda item: (-item[1], item[0]),
                    )[:8]
                ),
                "By language: "
                + ", ".join(
                    f"{language} {count}"
                    for language, count in sorted(
                        report["by_language"].items(),
                        key=lambda item: (-item[1], item[0]),
                    )[:8]
                ),
                (
                    "Last global collection: "
                    f"{self._display_time(report['last_global_collection'])}"
                ),
                (
                    "Latest collection: "
                    f"{report['new_articles_collected']} new articles; "
                    f"{report['duplicate_articles_rejected']} duplicates rejected"
                ),
            ]
            if sources:
                lines.append("")
                lines.append("Source health:")
                for source in sources[:20]:
                    status = source_health_status(
                        source,
                        now=(
                            self._datetime(report["last_global_collection"])
                            if report["last_global_collection"] is not None
                            else None
                        ),
                    )
                    label = source.get("source_name") or source.get("source_id")
                    line = (
                        f"• {label} — {status}; "
                        f"{source.get('country') or 'Unknown'} / "
                        f"{source.get('region') or 'Unknown'}; "
                        f"{source.get('language') or 'Unknown'}"
                    )
                    published = source.get("last_published_article_at")
                    if published:
                        line += f"; latest article {self._display_time(published)}"
                    lines.append(line)
                if len(sources) > 20:
                    lines.append(f"Showing 20 of {len(sources)} sources.")
            if report["coverage_gaps"]:
                lines.append("")
                lines.append("Coverage gaps:")
                lines.extend(
                    f"• {gap}" for gap in report["coverage_gaps"][:5]
                )
                if len(report["coverage_gaps"]) > 5:
                    lines.append(
                        f"Showing 5 of {len(report['coverage_gaps'])} gaps."
                    )
            return "NEWSBOT — SOURCE COVERAGE\n" + "\n".join(lines)
        return "Unknown command. Use /help to see available commands."

    def delivery_for(self, command: str) -> tuple[str, list[str] | None]:
        if command not in {"/daily", "/weekly"}:
            return self.response_for(command), None
        digest_type = command[1:]
        digest = self.db.latest_digest(digest_type)
        if not digest:
            return f"No {digest_type} digest is available yet.", None
        response = digest.get("text") or "The latest digest record has no message text."
        messages = digest.get("messages")
        if (
            digest_type in {"daily", "weekly"}
            and isinstance(messages, list)
            and messages
            and all(isinstance(message, str) and message for message in messages)
        ):
            return response, messages
        return response, None

    @staticmethod
    def _datetime(value) -> datetime | None:
        if isinstance(value, str):
            value = parse_date(value)
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    @classmethod
    def _display_time(cls, value) -> str:
        parsed = cls._datetime(value)
        return (
            parsed.astimezone(COLOMBO).strftime("%d %b %Y %H:%M (Asia/Colombo)")
            if parsed
            else "Not available"
        )

    @classmethod
    def _digest_status(cls, digest) -> str:
        if not digest:
            return "Not available"
        status = str(digest.get("delivery_status") or "Unknown").upper()
        return f"{status} at {cls._display_time(digest.get('period_end'))}"

