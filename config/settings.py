from __future__ import annotations

import math
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    gemini_api_key: str
    gemini_model: str
    gemini_max_attempts: int
    gemini_retry_base_delay_seconds: float
    gemini_retry_max_delay_seconds: float
    mongodb_uri: str
    mongodb_database: str
    telegram_bot_token: str
    telegram_chat_id: str
    telegram_allowed_user_id: int
    github_token: str
    log_level: str
    max_articles_per_run: int
    max_article_age_hours: int

    @classmethod
    def from_env(cls, require_secrets: bool = True, require_gemini: bool = True) -> "Settings":
        required = [
            "MONGODB_URI",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "TELEGRAM_ALLOWED_USER_ID",
        ]
        if require_gemini:
            required.append("GEMINI_API_KEY")
            required.append("GEMINI_MODEL")
        missing = [key for key in required if not os.getenv(key)]
        if require_secrets and missing:
            raise RuntimeError(
                "Missing required environment variables: " + ", ".join(missing)
            )
        try:
            allowed_user_id = int(os.getenv("TELEGRAM_ALLOWED_USER_ID", "0"))
            max_articles = int(os.getenv("MAX_ARTICLES_PER_RUN", "8"))
            max_article_age_hours = int(os.getenv("MAX_ARTICLE_AGE_HOURS", "48"))
            gemini_max_attempts = int(os.getenv("GEMINI_MAX_ATTEMPTS", "3"))
            gemini_retry_base_delay = float(os.getenv("GEMINI_RETRY_BASE_DELAY_SECONDS", "1"))
            gemini_retry_max_delay = float(os.getenv("GEMINI_RETRY_MAX_DELAY_SECONDS", "8"))
        except ValueError as exc:
            raise RuntimeError(
                "TELEGRAM_ALLOWED_USER_ID, article limits, and Gemini retry settings must be valid numbers"
            ) from exc
        if max_articles < 1:
            raise RuntimeError("MAX_ARTICLES_PER_RUN must be greater than zero")
        if max_article_age_hours < 1:
            raise RuntimeError("MAX_ARTICLE_AGE_HOURS must be greater than zero")
        if not 1 <= gemini_max_attempts <= 10:
            raise RuntimeError("GEMINI_MAX_ATTEMPTS must be between one and ten")
        if (
            not math.isfinite(gemini_retry_base_delay)
            or not math.isfinite(gemini_retry_max_delay)
            or gemini_retry_base_delay <= 0
            or gemini_retry_max_delay < gemini_retry_base_delay
        ):
            raise RuntimeError(
                "Gemini retry delays must be positive and the maximum must be at least the base delay"
            )
        if require_secrets and allowed_user_id < 1:
            raise RuntimeError("TELEGRAM_ALLOWED_USER_ID must be a positive numeric ID")
        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
            gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
            gemini_max_attempts=gemini_max_attempts,
            gemini_retry_base_delay_seconds=gemini_retry_base_delay,
            gemini_retry_max_delay_seconds=gemini_retry_max_delay,
            mongodb_uri=os.getenv("MONGODB_URI", ""),
            mongodb_database=os.getenv("MONGODB_DATABASE") or "personal_ai_news",
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            telegram_allowed_user_id=allowed_user_id,
            github_token=os.getenv("GITHUB_TOKEN", ""),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            max_articles_per_run=max_articles,
            max_article_age_hours=max_article_age_hours,
        )

