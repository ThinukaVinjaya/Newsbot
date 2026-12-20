from __future__ import annotations

import time
import threading
from collections.abc import Callable

import requests

from utils.telegram_utils import (
    SAFE_MESSAGE_LIMIT,
    split_plain_text,
    telegram_text_length,
)
from utils.url_utils import normalize_url
from services.telegram_formatters import format_breaking_news


class TelegramService:
    _send_lock = threading.Lock()
    _last_send_at = 0.0
    _minimum_send_interval = 0.35

    def __init__(self, token: str, chat_id: str, session=None):
        if not token or not chat_id:
            raise ValueError("Telegram bot token and chat ID are required")
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.chat_id = str(chat_id)
        self.session = session or requests.Session()

    def _call(self, method: str, payload: dict, max_attempts: int = 3) -> dict:
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least one")
        retryable_statuses = {429, 500, 502, 503, 504}
        last_error = "unknown error"
        for attempt in range(max_attempts):
            delay = 2**attempt
            try:
                response = self.session.post(
                    f"{self.base_url}/{method}",
                    json=payload,
                    timeout=(4, 12),
                )
            except requests.RequestException as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code is not None and status_code not in retryable_statuses:
                    raise RuntimeError(
                        f"Telegram {method} request failed with HTTP {status_code}"
                    ) from None
                last_error = f"network error ({type(exc).__name__})"
            else:
                status_code = getattr(response, "status_code", 200)
                if status_code >= 400 and status_code not in retryable_statuses:
                    raise RuntimeError(f"Telegram {method} request failed with HTTP {status_code}")
                try:
                    data = response.json()
                except ValueError:
                    last_error = "invalid JSON response"
                else:
                    if not isinstance(data, dict):
                        last_error = "invalid JSON response shape"
                    elif not data.get("ok"):
                        error_code = data.get("error_code", status_code)
                        if error_code not in retryable_statuses:
                            raise RuntimeError(
                                f"Telegram {method} was rejected with error code {error_code}"
                            )
                        last_error = f"Telegram API error code {error_code}"
                        if error_code == 429:
                            parameters = data.get("parameters", {})
                            retry_after = parameters.get("retry_after", 1) if isinstance(parameters, dict) else 1
                            try:
                                delay = min(max(int(retry_after), 1), 30)
                            except (TypeError, ValueError):
                                delay = 1
                    elif status_code >= 400:
                        last_error = f"HTTP {status_code}"
                    else:
                        return data["result"]
            if attempt + 1 < max_attempts:
                time.sleep(delay)
        raise RuntimeError(
            f"Telegram {method} failed after {max_attempts} attempt(s) ({last_error})"
        ) from None

    def format_article(self, article: dict) -> list[str]:
        return format_breaking_news(article)

    def send_article(self, article: dict) -> list[int]:
        url = article.get("original_url") or article.get("url")
        try:
            normalize_url(str(url or ""))
        except ValueError:
            raise ValueError("Cannot send a news message without a valid original URL")
        return self.send_html_messages(
            self.format_article(article),
            disable_web_page_preview=False,
        )

    def send_text(self, text: str, max_attempts: int = 3) -> int:
        return self._send_chunks(split_plain_text(text), max_attempts)[0]

    def send_html_messages(
        self,
        messages: list[str],
        max_attempts: int = 3,
        disable_web_page_preview: bool = True,
        cancellation_check: Callable[[], None] | None = None,
    ) -> list[int]:
        if not messages:
            raise ValueError("At least one HTML message is required")
        if any(not message or telegram_text_length(message) > SAFE_MESSAGE_LIMIT for message in messages):
            raise ValueError("HTML messages must fit within the Telegram message limit")
        return self._send_chunks(
            messages,
            max_attempts,
            parse_mode="HTML",
            disable_web_page_preview=disable_web_page_preview,
            cancellation_check=cancellation_check,
        )

    def _send_chunks(
        self,
        chunks: list[str],
        max_attempts: int,
        parse_mode: str | None = None,
        disable_web_page_preview: bool = True,
        cancellation_check: Callable[[], None] | None = None,
    ) -> list[int]:
        message_ids = []
        for chunk in chunks:
            if cancellation_check:
                cancellation_check()
            payload = {
                "chat_id": self.chat_id,
                "text": chunk,
                "disable_web_page_preview": disable_web_page_preview,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            acquired = False
            try:
                if cancellation_check:
                    while not acquired:
                        cancellation_check()
                        acquired = self._send_lock.acquire(timeout=0.1)
                else:
                    self._send_lock.acquire()
                    acquired = True
                elapsed = time.monotonic() - TelegramService._last_send_at
                if elapsed < self._minimum_send_interval:
                    time.sleep(self._minimum_send_interval - elapsed)
                if cancellation_check:
                    cancellation_check()
                result = self._call(
                    "sendMessage",
                    payload,
                    max_attempts=max_attempts,
                )
                TelegramService._last_send_at = time.monotonic()
            finally:
                if acquired:
                    self._send_lock.release()
            message_ids.append(result["message_id"])
        return message_ids

    def get_me(self) -> dict:
        return self._call("getMe", {})

