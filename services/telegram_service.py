from __future__ import annotations

import time
from html import escape

import requests

from utils.text_utils import truncate
from utils.telegram_utils import SAFE_MESSAGE_LIMIT, telegram_text_length
from utils.url_utils import normalize_url

CONTENT_STATUS_LABELS = {
    "full": "Full article text",
    "partial": "Partial article text",
    "metadata_only": "RSS metadata only",
    "research_abstract": "Research abstract only",
    "insufficient_content": "Insufficient content",
}


class TelegramService:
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

    @staticmethod
    def _split_html_lines(lines: list[str]) -> list[str]:
        chunks, current = [], ""
        for line in lines:
            candidate = f"{current}\n{line}" if current else line
            if len(candidate) > SAFE_MESSAGE_LIMIT and current:
                chunks.append(current)
                current = line
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks

    def format_article(self, article: dict) -> list[str]:
        def val(key: str, default: str = "Not available") -> str:
            limits = {
                "title": 300,
                "english_summary": 1300,
                "sinhala_summary": 1300,
                "why_it_matters_en": 600,
                "why_it_matters_si": 600,
                "limitations_en": 300,
                "published_at": 100,
                "publisher": 150,
            }
            raw = truncate(str(article.get(key) or default), limits.get(key, 1200))
            return escape(raw, quote=True)

        details = article.get("key_details", [])
        source_url = str(article.get("original_url") or article.get("url") or "")
        try:
            normalize_url(source_url)
        except ValueError:
            raise ValueError("Cannot format a news message without a valid original URL")
        if len(source_url) > 2048:
            raise ValueError("Original publisher URL exceeds the safe Telegram message limit")
        content_status = CONTENT_STATUS_LABELS.get(
            str(article.get("content_status", "")),
            str(article.get("content_status") or "Not available"),
        )
        link_label = (
            "Open available Google News source link"
            if article.get("source_link_note")
            else "Read original publisher article"
        )
        lines = [
            "<b>🚀 PERSONAL AI NEWS ASSISTANT</b>",
            f"<b>Category:</b> {val('category')}",
            f"<b>Importance:</b> {val('importance')}",
            "",
            f"<b>Title:</b> {val('title')}",
            f"<b>Publisher:</b> {val('publisher')}",
            f"<b>Content availability:</b> {escape(content_status, quote=True)}",
            "",
            "<b>🇬🇧 ENGLISH SUMMARY</b>",
            val("english_summary"),
            "",
            "<b>🇱🇰 සිංහල සාරාංශය</b>",
            val("sinhala_summary"),
            "",
            "<b>WHY IT MATTERS</b>",
            val("why_it_matters_en"),
            val("why_it_matters_si"),
            "",
            "<b>KEY DETAILS</b>",
        ]
        lines.extend(f"• {escape(truncate(str(detail), 250), quote=True)}" for detail in details[:8])
        lines.extend(
            [
                "",
                f"<b>Limitations:</b> {val('limitations_en')}",
                f"<b>සීමාවන්:</b> {val('limitations_si')}",
                f"<b>Verification:</b> {val('verification_status')}",
                f"<b>Source:</b> {val('source_link_note', 'Original publisher link')}",
                f"<b>Published:</b> {val('published_at')}",
                f'<a href="{escape(source_url, quote=True)}">{link_label}</a>',
            ]
        )
        return self._split_html_lines(lines)

    def send_article(self, article: dict) -> list[int]:
        url = article.get("original_url") or article.get("url")
        try:
            normalize_url(str(url or ""))
        except ValueError:
            raise ValueError("Cannot send a news message without a valid original URL")
        message_ids = []
        for text in self.format_article(article):
            result = self._call(
                "sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": False,
                },
            )
            message_ids.append(result["message_id"])
        return message_ids

    def send_text(self, text: str, max_attempts: int = 3) -> int:
        chunks = []
        current = ""
        for line in text.splitlines():
            remaining = line
            while remaining:
                available = SAFE_MESSAGE_LIMIT - len(current) - (1 if current else 0)
                if available <= 0:
                    chunks.append(current)
                    current = ""
                    continue
                if len(remaining) > available:
                    split_at = remaining.rfind(" ", 0, available + 1)
                    if split_at <= 0:
                        split_at = available
                    piece, remaining = remaining[:split_at], remaining[split_at:].lstrip()
                else:
                    piece, remaining = remaining, ""
                current = f"{current}\n{piece}" if current else piece
                if len(current) >= SAFE_MESSAGE_LIMIT:
                    chunks.append(current)
                    current = ""
        if current:
            chunks.append(current)
        if not chunks:
            chunks = [""]
        return self._send_chunks(chunks, max_attempts)[0]

    def send_html_messages(
        self,
        messages: list[str],
        max_attempts: int = 3,
    ) -> list[int]:
        if not messages:
            raise ValueError("At least one HTML message is required")
        if any(not message or telegram_text_length(message) > SAFE_MESSAGE_LIMIT for message in messages):
            raise ValueError("HTML messages must fit within the Telegram message limit")
        return self._send_chunks(messages, max_attempts, parse_mode="HTML")

    def _send_chunks(
        self,
        chunks: list[str],
        max_attempts: int,
        parse_mode: str | None = None,
    ) -> list[int]:
        message_ids = []
        for chunk in chunks:
            payload = {
                "chat_id": self.chat_id,
                "text": chunk,
                "disable_web_page_preview": True,
            }
            if parse_mode:
                payload["parse_mode"] = parse_mode
            result = self._call(
                "sendMessage",
                payload,
                max_attempts=max_attempts,
            )
            message_ids.append(result["message_id"])
        return message_ids

    def get_me(self) -> dict:
        return self._call("getMe", {})

