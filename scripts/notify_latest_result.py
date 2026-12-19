from __future__ import annotations

import os

from services.telegram_service import TelegramService
from utils.telegram_utils import format_command_message


def result_message(monitor_status: str, monitor_outcome: str) -> str:
    if monitor_outcome != "success":
        return "Monitoring failed. Please try again later."
    if monitor_status == "skipped":
        return (
            "This monitoring request was skipped because another run held "
            "the execution lock. No monitoring cycle was completed."
        )
    if monitor_status == "no_new_articles":
        return "No new articles found."
    if monitor_status == "succeeded":
        return "News articles successfully collected and delivered."
    return "Monitoring failed. Please try again later."


def main() -> None:
    telegram = TelegramService(
        os.getenv("TELEGRAM_BOT_TOKEN", ""),
        os.getenv("TELEGRAM_CHAT_ID", ""),
    )
    message = result_message(
        os.getenv("MONITOR_STATUS", "failed"),
        os.getenv("MONITOR_OUTCOME", "failure"),
    )
    telegram.send_html_messages(
        [format_command_message("🔎 NEWSBOT — MONITORING UPDATE", message)]
    )


if __name__ == "__main__":
    main()
