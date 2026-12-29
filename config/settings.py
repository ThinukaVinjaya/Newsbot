from __future__ import annotations

import math
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized not in {"true", "false", "1", "0", "yes", "no", "on", "off"}:
        raise RuntimeError(f"{name} must be true or false")
    return normalized in {"true", "1", "yes", "on"}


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
    article_retention_days: int
    dedup_retention_days: int
    resolved_incident_retention_days: int
    security_alert_retention_days: int
    notification_history_retention_days: int
    digest_history_retention_days: int
    source_health_retention_days: int
    system_log_retention_days: int
    mongodb_storage_limit_mb: int
    gemini_max_concurrency: int = 2
    gemini_request_timeout_ms: int = 20_000
    monitor_lock_max_wait_seconds: int = 180
    monitor_lock_retry_initial_delay_seconds: float = 5
    monitor_lock_retry_max_delay_seconds: float = 20
    security_alert_filter_enabled: bool = True
    security_incident_dedup_enabled: bool = True
    security_notification_cooldown_hours: int = 24
    general_news_immediate_alerts_enabled: bool = True
    general_news_parallel_enabled: bool = True
    general_news_relevance_first_delivery: bool = True
    security_pipeline_enabled: bool = True
    security_pipeline_deadline_seconds: int = 180
    general_news_pipeline_enabled: bool = True
    parallel_monitor_enabled: bool = True
    news_digest_candidate_max_count: int = 100
    news_queue_max_size: int = 200
    news_queue_max_retries: int = 5
    news_queue_lease_seconds: int = 900
    general_news_fallback_enabled: bool = True
    general_news_fallback_max_age_hours: int = 168
    general_news_fallback_max_articles_per_run: int = 2
    general_news_fallback_max_articles_per_category: int = 1
    general_news_fallback_cooldown_hours: int = 24
    fresh_news_priority_hours: int = 24
    normal_news_priority_hours: int = 48
    important_news_max_age_hours: int = 168
    enable_freshness_priority: bool = True
    enable_important_news_fallback: bool = True
    database_reset_enabled: bool = False

    @classmethod
    def from_env(
        cls,
        require_secrets: bool = True,
        require_gemini: bool = True,
        require_telegram: bool = True,
    ) -> "Settings":
        required = ["MONGODB_URI"]
        if require_telegram:
            required.extend(
                (
                    "TELEGRAM_BOT_TOKEN",
                    "TELEGRAM_CHAT_ID",
                    "TELEGRAM_ALLOWED_USER_ID",
                )
            )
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
            max_articles = int(os.getenv("MAX_ARTICLES_PER_RUN", "12"))
            max_article_age_hours = int(os.getenv("MAX_ARTICLE_AGE_HOURS", "168"))
            fresh_news_priority_hours = int(
                os.getenv("FRESH_NEWS_PRIORITY_HOURS", "24")
            )
            normal_news_priority_hours = int(
                os.getenv("NORMAL_NEWS_PRIORITY_HOURS", "48")
            )
            important_news_max_age_hours = int(
                os.getenv("IMPORTANT_NEWS_MAX_AGE_HOURS", "168")
            )
            enable_freshness_priority = _env_bool(
                "ENABLE_FRESHNESS_PRIORITY",
                True,
            )
            gemini_max_attempts = int(os.getenv("GEMINI_MAX_ATTEMPTS", "3"))
            gemini_retry_base_delay = float(os.getenv("GEMINI_RETRY_BASE_DELAY_SECONDS", "1"))
            gemini_retry_max_delay = float(os.getenv("GEMINI_RETRY_MAX_DELAY_SECONDS", "8"))
            gemini_max_concurrency = int(os.getenv("GEMINI_MAX_CONCURRENCY", "2"))
            gemini_request_timeout_ms = int(
                os.getenv("GEMINI_REQUEST_TIMEOUT_MS", "20000")
            )
            article_retention_days = int(os.getenv("ARTICLE_RETENTION_DAYS", "14"))
            dedup_retention_days = int(os.getenv("DEDUP_RETENTION_DAYS", "90"))
            resolved_incident_retention_days = int(
                os.getenv("RESOLVED_INCIDENT_RETENTION_DAYS", "0")
            )
            security_alert_retention_days = int(
                os.getenv("SECURITY_ALERT_RETENTION_DAYS", "0")
            )
            notification_history_retention_days = int(
                os.getenv("NOTIFICATION_HISTORY_RETENTION_DAYS", "0")
            )
            digest_history_retention_days = int(
                os.getenv("DIGEST_HISTORY_RETENTION_DAYS", "0")
            )
            source_health_retention_days = int(
                os.getenv("SOURCE_HEALTH_RETENTION_DAYS", "30")
            )
            system_log_retention_days = int(
                os.getenv("SYSTEM_LOG_RETENTION_DAYS", "30")
            )
            mongodb_storage_limit_mb = int(
                os.getenv("MONGODB_STORAGE_LIMIT_MB", "500")
            )
            monitor_lock_max_wait_seconds = int(
                os.getenv("MONITOR_LOCK_MAX_WAIT_SECONDS", "180")
            )
            monitor_lock_retry_initial_delay = float(
                os.getenv("MONITOR_LOCK_RETRY_INITIAL_DELAY_SECONDS", "5")
            )
            monitor_lock_retry_max_delay = float(
                os.getenv("MONITOR_LOCK_RETRY_MAX_DELAY_SECONDS", "20")
            )
            security_notification_cooldown_hours = int(
                os.getenv("SECURITY_NOTIFICATION_COOLDOWN_HOURS", "24")
            )
            security_alert_filter_enabled = _env_bool(
                "SECURITY_ALERT_FILTER_ENABLED",
                True,
            )
            security_incident_dedup_enabled = _env_bool(
                "SECURITY_INCIDENT_DEDUP_ENABLED",
                True,
            )
            general_news_immediate_alerts_enabled = _env_bool(
                "GENERAL_NEWS_IMMEDIATE_ALERTS_ENABLED",
                True,
            )
            general_news_parallel_enabled = _env_bool(
                "GENERAL_NEWS_PARALLEL_ENABLED",
                True,
            )
            general_news_relevance_first_delivery = _env_bool(
                "GENERAL_NEWS_RELEVANCE_FIRST_DELIVERY",
                True,
            )
            security_pipeline_enabled = _env_bool(
                "SECURITY_PIPELINE_ENABLED",
                True,
            )
            security_pipeline_deadline_seconds = int(
                os.getenv("SECURITY_PIPELINE_DEADLINE_SECONDS", "180")
            )
            general_news_pipeline_enabled = _env_bool(
                "GENERAL_NEWS_PIPELINE_ENABLED",
                True,
            )
            parallel_monitor_enabled = _env_bool(
                "PARALLEL_MONITOR_ENABLED",
                True,
            )
            news_digest_candidate_max_count = int(
                os.getenv("NEWS_DIGEST_CANDIDATE_MAX_COUNT", "100")
            )
            news_queue_max_size = int(
                os.getenv("NEWS_QUEUE_MAX_SIZE", "200")
            )
            news_queue_max_retries = int(
                os.getenv("NEWS_QUEUE_MAX_RETRIES", "5")
            )
            news_queue_lease_seconds = int(
                os.getenv("NEWS_QUEUE_LEASE_SECONDS", "900")
            )
            general_news_fallback_enabled = _env_bool(
                "ENABLE_IMPORTANT_NEWS_FALLBACK",
                _env_bool("GENERAL_NEWS_FALLBACK_ENABLED", True),
            )
            general_news_fallback_max_age_hours = int(
                os.getenv(
                    "GENERAL_NEWS_FALLBACK_MAX_AGE_HOURS",
                    str(important_news_max_age_hours),
                )
            )
            general_news_fallback_max_articles_per_run = int(
                os.getenv("GENERAL_NEWS_FALLBACK_MAX_ARTICLES_PER_RUN", "2")
            )
            general_news_fallback_max_articles_per_category = int(
                os.getenv("GENERAL_NEWS_FALLBACK_MAX_ARTICLES_PER_CATEGORY", "1")
            )
            general_news_fallback_cooldown_hours = int(
                os.getenv("GENERAL_NEWS_FALLBACK_COOLDOWN_HOURS", "24")
            )
            database_reset_enabled = _env_bool(
                "DATABASE_RESET_ENABLED",
                False,
            )
        except ValueError as exc:
            raise RuntimeError(
                "TELEGRAM_ALLOWED_USER_ID, article limits, Gemini retry "
                "settings, lock retry settings, retention periods, and storage limit must be "
                "valid numbers"
            ) from exc
        if max_articles < 1:
            raise RuntimeError("MAX_ARTICLES_PER_RUN must be greater than zero")
        if max_article_age_hours < 1:
            raise RuntimeError("MAX_ARTICLE_AGE_HOURS must be greater than zero")
        if not 1 <= gemini_max_attempts <= 10:
            raise RuntimeError("GEMINI_MAX_ATTEMPTS must be between one and ten")
        if not 1 <= gemini_max_concurrency <= 10:
            raise RuntimeError("GEMINI_MAX_CONCURRENCY must be between one and ten")
        if not 5_000 <= gemini_request_timeout_ms <= 120_000:
            raise RuntimeError(
                "GEMINI_REQUEST_TIMEOUT_MS must be between 5000 and 120000"
            )
        if (
            not math.isfinite(gemini_retry_base_delay)
            or not math.isfinite(gemini_retry_max_delay)
            or gemini_retry_base_delay <= 0
            or gemini_retry_max_delay < gemini_retry_base_delay
        ):
            raise RuntimeError(
                "Gemini retry delays must be positive and the maximum must be at least the base delay"
            )
        if monitor_lock_max_wait_seconds < 0:
            raise RuntimeError("MONITOR_LOCK_MAX_WAIT_SECONDS cannot be negative")
        if not 30 <= security_pipeline_deadline_seconds <= 600:
            raise RuntimeError(
                "SECURITY_PIPELINE_DEADLINE_SECONDS must be between 30 and 600"
            )
        if security_notification_cooldown_hours < 0:
            raise RuntimeError("SECURITY_NOTIFICATION_COOLDOWN_HOURS cannot be negative")
        for name, value in (
            ("NEWS_DIGEST_CANDIDATE_MAX_COUNT", news_digest_candidate_max_count),
            ("NEWS_QUEUE_MAX_SIZE", news_queue_max_size),
            ("NEWS_QUEUE_MAX_RETRIES", news_queue_max_retries),
            ("NEWS_QUEUE_LEASE_SECONDS", news_queue_lease_seconds),
        ):
            if value < 1:
                raise RuntimeError(f"{name} must be greater than zero")
        if (
            not math.isfinite(monitor_lock_retry_initial_delay)
            or not math.isfinite(monitor_lock_retry_max_delay)
            or monitor_lock_retry_initial_delay <= 0
            or monitor_lock_retry_max_delay < monitor_lock_retry_initial_delay
        ):
            raise RuntimeError(
                "Monitor lock retry delays must be positive and the maximum "
                "must be at least the initial delay"
            )
        if require_secrets and require_telegram and allowed_user_id < 1:
            raise RuntimeError("TELEGRAM_ALLOWED_USER_ID must be a positive numeric ID")
        retention_settings = {
            "ARTICLE_RETENTION_DAYS": article_retention_days,
            "DEDUP_RETENTION_DAYS": dedup_retention_days,
            "SOURCE_HEALTH_RETENTION_DAYS": source_health_retention_days,
            "SYSTEM_LOG_RETENTION_DAYS": system_log_retention_days,
            "MONGODB_STORAGE_LIMIT_MB": mongodb_storage_limit_mb,
        }
        for name, value in retention_settings.items():
            if value < 1:
                raise RuntimeError(f"{name} must be greater than zero")
        for name, value in (
            ("RESOLVED_INCIDENT_RETENTION_DAYS", resolved_incident_retention_days),
            ("SECURITY_ALERT_RETENTION_DAYS", security_alert_retention_days),
            ("NOTIFICATION_HISTORY_RETENTION_DAYS", notification_history_retention_days),
            ("DIGEST_HISTORY_RETENTION_DAYS", digest_history_retention_days),
        ):
            if value < 0:
                raise RuntimeError(f"{name} cannot be negative")
        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", ""),
            gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
            gemini_max_attempts=gemini_max_attempts,
            gemini_retry_base_delay_seconds=gemini_retry_base_delay,
            gemini_retry_max_delay_seconds=gemini_retry_max_delay,
            gemini_max_concurrency=gemini_max_concurrency,
            gemini_request_timeout_ms=gemini_request_timeout_ms,
            mongodb_uri=os.getenv("MONGODB_URI", ""),
            mongodb_database=os.getenv("MONGODB_DATABASE") or "personal_ai_news",
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
            telegram_allowed_user_id=allowed_user_id,
            github_token=os.getenv("GITHUB_TOKEN", ""),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            max_articles_per_run=max_articles,
            max_article_age_hours=max_article_age_hours,
            article_retention_days=article_retention_days,
            dedup_retention_days=dedup_retention_days,
            resolved_incident_retention_days=resolved_incident_retention_days,
            security_alert_retention_days=security_alert_retention_days,
            notification_history_retention_days=notification_history_retention_days,
            digest_history_retention_days=digest_history_retention_days,
            source_health_retention_days=source_health_retention_days,
            system_log_retention_days=system_log_retention_days,
            mongodb_storage_limit_mb=mongodb_storage_limit_mb,
            monitor_lock_max_wait_seconds=monitor_lock_max_wait_seconds,
            monitor_lock_retry_initial_delay_seconds=monitor_lock_retry_initial_delay,
            monitor_lock_retry_max_delay_seconds=monitor_lock_retry_max_delay,
            security_alert_filter_enabled=security_alert_filter_enabled,
            security_incident_dedup_enabled=security_incident_dedup_enabled,
            security_notification_cooldown_hours=security_notification_cooldown_hours,
            general_news_immediate_alerts_enabled=general_news_immediate_alerts_enabled,
            general_news_parallel_enabled=general_news_parallel_enabled,
            general_news_relevance_first_delivery=general_news_relevance_first_delivery,
            security_pipeline_enabled=security_pipeline_enabled,
            security_pipeline_deadline_seconds=security_pipeline_deadline_seconds,
            general_news_pipeline_enabled=general_news_pipeline_enabled,
            parallel_monitor_enabled=parallel_monitor_enabled,
            news_digest_candidate_max_count=news_digest_candidate_max_count,
            news_queue_max_size=news_queue_max_size,
            news_queue_max_retries=news_queue_max_retries,
            news_queue_lease_seconds=news_queue_lease_seconds,
            general_news_fallback_enabled=general_news_fallback_enabled,
            general_news_fallback_max_age_hours=general_news_fallback_max_age_hours,
            general_news_fallback_max_articles_per_run=general_news_fallback_max_articles_per_run,
            general_news_fallback_max_articles_per_category=general_news_fallback_max_articles_per_category,
            general_news_fallback_cooldown_hours=general_news_fallback_cooldown_hours,
            fresh_news_priority_hours=fresh_news_priority_hours,
            normal_news_priority_hours=normal_news_priority_hours,
            important_news_max_age_hours=important_news_max_age_hours,
            enable_freshness_priority=enable_freshness_priority,
            enable_important_news_fallback=general_news_fallback_enabled,
            database_reset_enabled=database_reset_enabled,
        )

