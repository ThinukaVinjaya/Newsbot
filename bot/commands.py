from __future__ import annotations

from datetime import datetime, timezone


class TelegramCommands:
    def __init__(self, db):
        self.db = db

    def response_for(self, command: str) -> str:
        if command in {"/daily", "/weekly"}:
            return self.delivery_for(command)[0]
        if command in {"/start", "/help"}:
            return (
                "Personal AI News Assistant\n"
                "Commands: /latest, /daily, /weekly, /status, /help\n"
                "Bilingual technology, AI, automation and space news."
            )
        if command == "/status":
            last_run = self.db.get_state("last_execution_completed", "not yet")
            last_check = self.db.get_state("last_successful_news_check", "not yet")
            gemini = self.db.get_state("last_gemini_success", "not yet")
            telegram = self.db.get_state("last_telegram_success", "not yet")
            duration = self.db.get_state("last_execution_duration_seconds", "unknown")
            health_reader = getattr(self.db, "get_source_health", None)
            health = health_reader() if health_reader else []
            if isinstance(last_run, datetime):
                if last_run.tzinfo is None:
                    last_run = last_run.replace(tzinfo=timezone.utc)
                run_age = (datetime.now(timezone.utc) - last_run).total_seconds()
                state = "degraded" if run_age > 2 * 3600 else "operational"
            else:
                state = "unknown"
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
            return (
                f"Service state: {state}\n"
                f"Last completed run: {last_run}\n"
                f"Last successful news check: {last_check}\n"
                f"Last monitor duration: {duration}s\n"
                f"Last Gemini success: {gemini}\n"
                f"Last Telegram success: {telegram}\n"
                + ("Source health:\n" + "\n".join(health_lines) if health_lines else "Source health: not recorded")
            )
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
            digest_type == "daily"
            and isinstance(messages, list)
            and messages
            and all(isinstance(message, str) and message for message in messages)
        ):
            return response, messages
        return response, None

