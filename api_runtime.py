from __future__ import annotations

import hmac
import json
import logging
import os
from http.server import BaseHTTPRequestHandler
from typing import Any

from utils.logging_utils import configure_logging

LOG = logging.getLogger(__name__)


def execute_task(task: str) -> dict[str, Any] | None:
    from config.settings import Settings
    from main import run_digest, run_monitor

    configure_logging()
    settings = Settings.from_env(require_gemini=task == "monitor")

    if task == "monitor":
        return run_monitor(settings)
    if task in {"daily", "weekly"}:
        return run_digest(settings, task)
    raise ValueError("Unsupported Newsbot task")


def dispatch_request(
    task: str,
    method: str,
    authorization: str | None,
    *,
    allow_cron_get: bool = False,
) -> tuple[int, dict[str, Any], str]:
    if task == "health":
        if method == "GET":
            return 200, {"status": "ok", "service": "newsbot"}, "GET"
        return 405, {
            "ok": False,
            "status": "rejected",
            "error": "method_not_allowed",
        }, "GET"

    allowed_methods = "GET, POST" if allow_cron_get else "POST"
    if method != "POST" and not (method == "GET" and allow_cron_get):
        return 405, {
            "ok": False,
            "status": "rejected",
            "error": "method_not_allowed",
        }, allowed_methods

    secret = os.getenv("NEWSBOT_CRON_SECRET") or os.getenv("CRON_SECRET")
    if not secret:
        LOG.error("Scheduled API authorization secret is not configured")
        return 503, {
            "ok": False,
            "status": "failed",
            "error": "service_unavailable",
        }, allowed_methods

    expected = f"Bearer {secret}"
    if not authorization or not hmac.compare_digest(
        authorization.encode("utf-8"),
        expected.encode("utf-8"),
    ):
        return 401, {
            "ok": False,
            "status": "rejected",
            "error": "unauthorized",
        }, allowed_methods

    configure_logging()
    LOG.info("newsbot_api task=%s status=started", task)

    try:
        result = execute_task(task)
    except Exception as exc:
        LOG.error(
            "newsbot_api task=%s status=failed error_type=%s",
            task,
            type(exc).__name__,
        )
        return 500, {
            "ok": False,
            "status": "failed",
            "error": "task_failed",
        }, allowed_methods

    if task == "monitor" and (
        result is None
        or (
            isinstance(result, dict)
            and result.get("status") == "skipped"
        )
    ):
        LOG.info(
            "newsbot_api task=%s status=skipped reason=lock_unavailable",
            task,
        )
        return 409, {
            "ok": False,
            "status": "skipped",
            "error": "task_already_running",
        }, allowed_methods

    if not isinstance(result, dict):
        LOG.error("newsbot_api task=%s returned an invalid result", task)
        return 500, {
            "ok": False,
            "status": "failed",
            "error": "task_failed",
        }, allowed_methods

    LOG.info("newsbot_api task=%s status=completed", task)
    return 200, {**result, "ok": True, "task": task}, allowed_methods


class NewsbotRequestHandler(BaseHTTPRequestHandler):
    task = ""
    allow_cron_get = False

    def _send_json(self, method: str) -> None:
        status, payload, allowed_methods = dispatch_request(
            self.task,
            method,
            self.headers.get("Authorization"),
            allow_cron_get=self.allow_cron_get,
        )
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Allow", allowed_methods)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._send_json("GET")

    def do_POST(self) -> None:
        self._send_json("POST")
