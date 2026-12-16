from __future__ import annotations

from datetime import datetime, timezone


class TelegramCommands:
    def __init__(self, db):
        self.db = db

    def response_for(self, command: str) -> str:
        if command in {"/start", "/help"}:
            return (
                "Personal AI News Assistant\n"
                "Commands: /latest, /daily, /weekly, /status, /help\n"
                "Bilingual technology, AI, automation and space news."
            )
        if command in {"/daily", "/weekly"}:
            digest = self.db.latest_digest(command[1:])
            if not digest:
                return f"No {command[1:]} digest is available yet."
            return digest.get("text") or "The latest digest record has no message text."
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

