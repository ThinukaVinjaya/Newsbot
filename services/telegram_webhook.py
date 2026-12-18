from __future__ import annotations

import hmac
import json
import logging
import os
import re
from typing import Any

import requests

from bot.commands import TelegramCommands
from config.settings import Settings
from services.mongodb_service import MongoDBService
from services.telegram_service import TelegramService
from utils.telegram_utils import format_command_message

LOG = logging.getLogger(__name__)

GITHUB_REPOSITORY = "ThinukaVinjaya/Newsbot"
GITHUB_WORKFLOW = "news-monitor.yml"
GITHUB_REF = "main"
LATEST_ACKNOWLEDGEMENT = (
    "I am checking the latest available updates from the configured news sources. "
    "You will receive a message when processing finishes."
)
LATEST_COOLDOWN_SECONDS = 15 * 60
SUPPORTED_COMMANDS = {
    "/latest",
    "/daily",
    "/weekly",
    "/sources",
    "/status",
    "/start",
    "/help",
}
COMMAND_PATTERN = re.compile(r"/[A-Za-z0-9_]+(?:@[A-Za-z0-9_]+)?")


class GitHubDispatchError(Exception):
    def __init__(self, *, rate_limited: bool = False):
        super().__init__("GitHub workflow dispatch failed")
        self.rate_limited = rate_limited


def dispatch_latest_workflow(
    token: str,
    update_id: int,
    *,
    session=None,
) -> None:
    client = session or requests.Session()
    url = (
        f"https://api.github.com/repos/{GITHUB_REPOSITORY}/actions/"
        f"workflows/{GITHUB_WORKFLOW}/dispatches"
    )
    try:
        response = client.post(
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json={
                "ref": GITHUB_REF,
                "inputs": {
                    "request_source": "telegram_latest",
                    "request_id": str(update_id),
                },
            },
            timeout=(4, 8),
        )
    except requests.RequestException:
        raise GitHubDispatchError() from None

    if 200 <= response.status_code < 300:
        return

    headers = getattr(response, "headers", {})
    rate_limited = (
        response.status_code == 429
        or (
            response.status_code == 403
            and (
                headers.get("Retry-After")
                or headers.get("X-RateLimit-Remaining") == "0"
            )
        )
    )
    raise GitHubDispatchError(rate_limited=rate_limited)


def _json_response(
    status: int,
    state: str,
    error: str | None = None,
) -> tuple[int, dict[str, Any]]:
    payload: dict[str, Any] = {"ok": 200 <= status < 300, "status": state}
    if error:
        payload["error"] = error
    return status, payload


def _command_from_update(update: dict[str, Any]) -> tuple[int | None, int | None, str | None]:
    update_id = update.get("update_id")
    if type(update_id) is not int or update_id < 0:
        return None, None, None

    message = update.get("message")
    if not isinstance(message, dict):
        return update_id, None, None

    sender = message.get("from")
    sender_id = sender.get("id") if isinstance(sender, dict) else None
    try:
        sender_id = int(sender_id)
    except (TypeError, ValueError):
        sender_id = None

    text = message.get("text")
    if not isinstance(text, str):
        return update_id, sender_id, None
    parts = text.strip().split()
    if not parts or not COMMAND_PATTERN.fullmatch(parts[0]):
        return update_id, sender_id, None
    command = parts[0].split("@", 1)[0].lower()
    return update_id, sender_id, command


def handle_telegram_webhook(
    secret_header: str | None,
    body: bytes,
    *,
    database_factory=None,
    telegram_factory=None,
    github_session=None,
) -> tuple[int, dict[str, Any]]:
    expected_secret = os.getenv("TELEGRAM_WEBHOOK_SECRET")
    if not expected_secret:
        LOG.error("Telegram webhook secret is not configured")
        return _json_response(503, "failed", "service_unavailable")
    if not secret_header or not hmac.compare_digest(
        secret_header.encode("utf-8"),
        expected_secret.encode("utf-8"),
    ):
        return _json_response(401, "rejected", "invalid_webhook_secret")

    try:
        update = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _json_response(400, "rejected", "invalid_json")
    if not isinstance(update, dict):
        return _json_response(400, "rejected", "invalid_update")

    update_id, sender_id, command = _command_from_update(update)
    if update_id is None:
        return _json_response(400, "rejected", "invalid_update")
    if sender_id is None:
        return _json_response(200, "ignored")

    try:
        allowed_user_id = int(os.getenv("TELEGRAM_ALLOWED_USER_ID", ""))
    except ValueError:
        LOG.error("Telegram allowed user ID is not configured correctly")
        return _json_response(503, "failed", "service_unavailable")
    if allowed_user_id < 1:
        LOG.error("Telegram allowed user ID is not configured correctly")
        return _json_response(503, "failed", "service_unavailable")
    if sender_id != allowed_user_id:
        return _json_response(403, "rejected", "unauthorized_user")
    if command not in SUPPORTED_COMMANDS:
        return _json_response(200, "ignored")

    try:
        settings = Settings.from_env(require_gemini=False)
    except RuntimeError:
        LOG.error("Telegram webhook application settings are incomplete")
        return _json_response(503, "failed", "service_unavailable")

    db_factory = database_factory or MongoDBService
    telegram_factory = telegram_factory or TelegramService
    db = None
    try:
        db = db_factory(settings.mongodb_uri, settings.mongodb_database)
        db.initialize()
        telegram = telegram_factory(
            settings.telegram_bot_token,
            settings.telegram_chat_id,
        )

        if not db.reserve_telegram_update(update_id):
            return _json_response(200, "duplicate")

        if command == "/latest":
            github_token = os.getenv("NEWSBOT_GITHUB_TOKEN")
            if not github_token:
                db.remove_telegram_update(update_id)
                LOG.error("GitHub workflow dispatch token is not configured")
                telegram.send_html_messages(
                    [format_command_message(
                        "⚠️ NEWSBOT — CHECK NOT STARTED",
                        "The latest-news request could not be started. Please contact the bot administrator.",
                    )],
                    max_attempts=1,
                )
                return _json_response(503, "failed", "service_unavailable")

            lock_token = db.acquire_execution_lock(
                "telegram_latest_dispatch",
                lease_seconds=LATEST_COOLDOWN_SECONDS,
            )
            if lock_token is None:
                telegram.send_html_messages(
                    [format_command_message(
                        "🔎 NEWSBOT — CHECK ALREADY REQUESTED",
                        "Please wait up to 15 minutes before requesting another check.",
                    )],
                    max_attempts=1,
                )
                return _json_response(200, "already_running")

            try:
                dispatch_latest_workflow(
                    github_token,
                    update_id,
                    session=github_session,
                )
            except GitHubDispatchError as exc:
                db.release_execution_lock(
                    "telegram_latest_dispatch",
                    lock_token,
                )
                telegram.send_html_messages(
                    [format_command_message(
                        "⚠️ NEWSBOT — CHECK COULD NOT START",
                        "The monitoring request failed. Please try again later.",
                    )],
                    max_attempts=1,
                )
                if exc.rate_limited:
                    return _json_response(429, "failed", "github_rate_limited")
                return _json_response(502, "failed", "workflow_dispatch_failed")

            telegram.send_html_messages(
                [
                    format_command_message(
                        "🔎 NEWSBOT — CHECKING LATEST INTELLIGENCE",
                        LATEST_ACKNOWLEDGEMENT
                        + "\n\nTopics: AI · Technology · Automation · Astronomy and Space",
                    )
                ],
                max_attempts=1,
            )
            return _json_response(202, "accepted")

        response, html_messages = TelegramCommands(db).delivery_for(command)
        if html_messages:
            telegram.send_html_messages(html_messages, max_attempts=1)
        elif command in {"/help", "/start", "/sources", "/status"}:
            title, _, body = response.partition("\n")
            telegram.send_html_messages(
                [format_command_message(title, body)],
                max_attempts=1,
            )
        else:
            telegram.send_text(response, max_attempts=1)
        return _json_response(200, "replied")

    except Exception as exc:
        LOG.error(
            "Telegram webhook processing failed error_type=%s",
            type(exc).__name__,
        )
        return _json_response(503, "failed", "service_unavailable")
    finally:
        if db is not None:
            db.close()