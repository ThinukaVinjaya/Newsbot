from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler
from typing import Any

from services.telegram_webhook import handle_telegram_webhook

MAX_BODY_SIZE = 64 * 1024


class handler(BaseHTTPRequestHandler):
    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Allow", "POST")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(
                400,
                {
                    "ok": False,
                    "status": "rejected",
                    "error": "invalid_content_length",
                },
            )
            return
        if content_length < 0:
            self._send_json(
                400,
                {
                    "ok": False,
                    "status": "rejected",
                    "error": "invalid_content_length",
                },
            )
            return
        if content_length > MAX_BODY_SIZE:
            self._send_json(
                413,
                {
                    "ok": False,
                    "status": "rejected",
                    "error": "payload_too_large",
                },
            )
            return
        status, payload = handle_telegram_webhook(
            self.headers.get("X-Telegram-Bot-Api-Secret-Token"),
            self.rfile.read(content_length),
        )
        self._send_json(status, payload)

    def do_GET(self) -> None:
        self._send_json(
            405,
            {"ok": False, "status": "rejected", "error": "method_not_allowed"},
        )

    def do_PUT(self) -> None:
        self._send_json(
            405,
            {"ok": False, "status": "rejected", "error": "method_not_allowed"},
        )

    def do_DELETE(self) -> None:
        self._send_json(
            405,
            {"ok": False, "status": "rejected", "error": "method_not_allowed"},
        )

    def do_PATCH(self) -> None:
        self._send_json(
            405,
            {"ok": False, "status": "rejected", "error": "method_not_allowed"},
        )

    def do_OPTIONS(self) -> None:
        self._send_json(
            405,
            {"ok": False, "status": "rejected", "error": "method_not_allowed"},
        )

    def do_HEAD(self) -> None:
        self.send_response(405)
        self.send_header("Allow", "POST")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()