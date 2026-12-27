import pytest

from config.settings import Settings


def set_required_environment(monkeypatch):
    values = {
        "MONGODB_URI": "mongodb://example.invalid",
        "TELEGRAM_BOT_TOKEN": "test-token",
        "TELEGRAM_CHAT_ID": "123",
        "TELEGRAM_ALLOWED_USER_ID": "456",
        "GEMINI_API_KEY": "test-key",
        "GEMINI_MODEL": "test-model",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_settings_load_maximum_article_age_and_reject_non_positive_value(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.setenv("MAX_ARTICLE_AGE_HOURS", "36")
    assert Settings.from_env().max_article_age_hours == 36

    monkeypatch.setenv("MAX_ARTICLE_AGE_HOURS", "0")
    with pytest.raises(RuntimeError, match="MAX_ARTICLE_AGE_HOURS"):
        Settings.from_env()


def test_settings_validate_gemini_model_and_retry_configuration(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.setenv("GEMINI_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("GEMINI_REQUEST_TIMEOUT_MS", "25000")
    monkeypatch.setenv("GEMINI_MAX_ATTEMPTS", "4")
    monkeypatch.setenv("GEMINI_RETRY_BASE_DELAY_SECONDS", "2")
    monkeypatch.setenv("GEMINI_RETRY_MAX_DELAY_SECONDS", "6")
    settings = Settings.from_env()
    assert settings.gemini_model == "test-model"
    assert settings.gemini_max_attempts == 4
    assert settings.gemini_max_concurrency == 2
    assert settings.gemini_request_timeout_ms == 25000
    assert settings.gemini_retry_max_delay_seconds == 6

    monkeypatch.setenv("GEMINI_MAX_ATTEMPTS", "0")
    with pytest.raises(RuntimeError, match="GEMINI_MAX_ATTEMPTS"):
        Settings.from_env()

    monkeypatch.setenv("GEMINI_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("GEMINI_MAX_CONCURRENCY", "0")
    with pytest.raises(RuntimeError, match="GEMINI_MAX_CONCURRENCY"):
        Settings.from_env()

    monkeypatch.setenv("GEMINI_MAX_CONCURRENCY", "2")
    monkeypatch.setenv("GEMINI_REQUEST_TIMEOUT_MS", "1000")
    with pytest.raises(RuntimeError, match="GEMINI_REQUEST_TIMEOUT_MS"):
        Settings.from_env()

    monkeypatch.setenv("GEMINI_REQUEST_TIMEOUT_MS", "20000")
    monkeypatch.setenv("GEMINI_RETRY_MAX_DELAY_SECONDS", "1")
    with pytest.raises(RuntimeError, match="retry delays"):
        Settings.from_env()


def test_settings_reject_missing_credentials_and_invalid_user_id(monkeypatch):
    for key in (
        "MONGODB_URI",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_USER_ID",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(RuntimeError, match="Missing required environment variables"):
        Settings.from_env()

    set_required_environment(monkeypatch)
    monkeypatch.delenv("GEMINI_MODEL")
    with pytest.raises(RuntimeError, match="GEMINI_MODEL"):
        Settings.from_env()
    set_required_environment(monkeypatch)
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "not-a-number")
    with pytest.raises(RuntimeError, match="must be valid numbers"):
        Settings.from_env()


def test_settings_default_monitoring_batch_is_bounded(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.delenv("MAX_ARTICLES_PER_RUN", raising=False)
    assert Settings.from_env().max_articles_per_run == 12


def test_queue_processing_limits_are_configurable(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.setenv("NEWS_QUEUE_MAX_RETRIES", "7")
    monkeypatch.setenv("NEWS_QUEUE_LEASE_SECONDS", "600")

    settings = Settings.from_env()

    assert settings.news_queue_max_retries == 7
    assert settings.news_queue_lease_seconds == 600


def test_monitor_lock_retry_settings_have_safe_defaults_and_validate(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.delenv("MONITOR_LOCK_MAX_WAIT_SECONDS", raising=False)
    monkeypatch.delenv("MONITOR_LOCK_RETRY_INITIAL_DELAY_SECONDS", raising=False)
    monkeypatch.delenv("MONITOR_LOCK_RETRY_MAX_DELAY_SECONDS", raising=False)
    settings = Settings.from_env()
    assert settings.monitor_lock_max_wait_seconds == 180
    assert settings.monitor_lock_retry_initial_delay_seconds == 5
    assert settings.monitor_lock_retry_max_delay_seconds == 20

    monkeypatch.setenv("MONITOR_LOCK_MAX_WAIT_SECONDS", "-1")
    with pytest.raises(RuntimeError, match="MONITOR_LOCK_MAX_WAIT_SECONDS"):
        Settings.from_env()

    monkeypatch.setenv("MONITOR_LOCK_MAX_WAIT_SECONDS", "30")
    monkeypatch.setenv("MONITOR_LOCK_RETRY_INITIAL_DELAY_SECONDS", "10")
    monkeypatch.setenv("MONITOR_LOCK_RETRY_MAX_DELAY_SECONDS", "5")
    with pytest.raises(RuntimeError, match="Monitor lock retry delays"):
        Settings.from_env()


def test_security_pipeline_deadline_is_configurable_and_bounded(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.delenv("SECURITY_PIPELINE_DEADLINE_SECONDS", raising=False)
    assert Settings.from_env().security_pipeline_deadline_seconds == 180

    monkeypatch.setenv("SECURITY_PIPELINE_DEADLINE_SECONDS", "90")
    assert Settings.from_env().security_pipeline_deadline_seconds == 90

    monkeypatch.setenv("SECURITY_PIPELINE_DEADLINE_SECONDS", "601")
    with pytest.raises(RuntimeError, match="SECURITY_PIPELINE_DEADLINE_SECONDS"):
        Settings.from_env()


def test_cleanup_settings_need_only_mongodb_credentials(monkeypatch):
    monkeypatch.setenv("MONGODB_URI", "mongodb://example.invalid")
    for key in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
        "TELEGRAM_ALLOWED_USER_ID",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
    ):
        monkeypatch.delenv(key, raising=False)

    settings = Settings.from_env(
        require_gemini=False,
        require_telegram=False,
    )

    assert settings.article_retention_days == 14
    assert settings.dedup_retention_days == 90
    assert settings.resolved_incident_retention_days == 0
    assert settings.security_alert_retention_days == 0
    assert settings.source_health_retention_days == 30
    assert settings.system_log_retention_days == 30
    assert settings.mongodb_storage_limit_mb == 500


def test_retention_settings_reject_non_positive_values(monkeypatch):
    set_required_environment(monkeypatch)
    monkeypatch.setenv("ARTICLE_RETENTION_DAYS", "0")

    with pytest.raises(RuntimeError, match="ARTICLE_RETENTION_DAYS"):
        Settings.from_env()
