import json
from pathlib import Path
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import api_runtime
import main
import pytest
from api import daily, index, monitor, weekly
from config.settings import Settings
from utils.url_utils import article_id, normalize_url


class FakeDatabase:
    def __init__(self):
        self.state = {}
        self.digest_updates = []
        self.articles = []
        self.queued_articles = []
        self.execution_lock_releases = []
        self.execution_lock_acquisitions = []

    def initialize(self):
        pass

    def close(self):
        pass

    def record_source_health(self, record):
        pass

    def set_state(self, key, value):
        self.state[key] = value

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def claim_queued_articles(self, _limit, **_kwargs):
        queued, self.queued_articles = self.queued_articles, []
        return queued

    def enqueue_articles(self, articles):
        for article in articles:
            url = article.get("original_url") or article.get("url")
            normalized = normalize_url(url)
            self.queued_articles.append(
                {
                    **article,
                    "article_id": article_id(normalized),
                    "normalized_url": normalized,
                    "processing_attempts": 1,
                }
            )
        return {"enqueued": len(articles), "duplicates": 0, "rejected": 0}

    def finish_queued_article(self, *_args, **_kwargs):
        return "PROCESSED"

    def get_article_queue_metrics(self):
        return {
            "pending": 0,
            "processing": 0,
            "processed": 0,
            "failed": 0,
            "retry": 0,
        }

    def acquire_execution_lock(self, _key, owner_id=None):
        self.execution_lock_acquisitions.append((_key, owner_id))
        return "test-lock"

    def release_execution_lock(self, _key, _token, owner_id=None):
        self.execution_lock_releases.append((_key, _token, owner_id))

    def reserve_digest(self, _digest_type, _period_key):
        return True

    def get_articles_for_period(self, _start, _end, limit):
        assert limit == 100
        return self.articles

    def update_digest(self, *args, **kwargs):
        self.digest_updates.append((args, kwargs))

    def mark_digest_articles(self, _article_ids, digest_type="daily"):
        pass


class FakeTelegram:
    def __init__(self, *_args):
        self.messages = []

    def send_text(self, text):
        self.messages.append(text)

    def send_html_messages(self, messages):
        self.messages.append("\n\n".join(messages))


class FakeSecurityMonitor:
    def __init__(self, *_args, **_kwargs):
        pass

    def run(self):
        return {
            "security_sources_attempted": 5,
            "security_sources_failed": 0,
            "security_alerts_detected": 0,
            "security_alerts_delivered": 0,
            "security_alert_delivery_failures": 0,
            "red_alerts_detected": 0,
            "orange_alerts_detected": 0,
            "red_alerts_delivered": 0,
            "orange_alerts_delivered": 0,
        }


def configure_task_fakes(monkeypatch):
    database = FakeDatabase()
    telegram = FakeTelegram()
    settings = SimpleNamespace(
        mongodb_uri="mongodb://unused",
        mongodb_database="test",
        gemini_api_key="unused",
        gemini_model="test-model",
        gemini_max_attempts=3,
        gemini_retry_base_delay_seconds=1,
        gemini_retry_max_delay_seconds=8,
        telegram_bot_token="unused",
        telegram_chat_id="test-chat",
        telegram_allowed_user_id=1,
        max_articles_per_run=8,
        max_article_age_hours=48,
        article_retention_days=7,
        dedup_retention_days=90,
        resolved_incident_retention_days=90,
        security_alert_retention_days=90,
        source_health_retention_days=30,
        system_log_retention_days=30,
        mongodb_storage_limit_mb=500,
        github_token="",
        monitor_lock_max_wait_seconds=0,
        monitor_lock_retry_initial_delay_seconds=5,
        monitor_lock_retry_max_delay_seconds=20,
    )
    monkeypatch.setattr(Settings, "from_env", lambda **_kwargs: settings)
    monkeypatch.setattr(
        main,
        "MongoDBService",
        lambda *_args, **_kwargs: database,
    )
    monkeypatch.setattr(main, "TelegramService", lambda *_args: telegram)
    monkeypatch.setattr(main, "GeminiService", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(main, "SecurityMonitorService", FakeSecurityMonitor)
    return database, telegram


def test_health_check_is_public_and_does_not_run_a_task(monkeypatch):
    def unexpected_task(_task):
        raise AssertionError("Health checks must not execute a task")

    monkeypatch.setattr(api_runtime, "execute_task", unexpected_task)
    status, body, allow = api_runtime.dispatch_request(
        "health",
        "GET",
        None,
    )

    assert status == 200
    assert body == {"status": "ok", "service": "newsbot"}
    assert allow == "GET"


@pytest.mark.parametrize(
    ("route", "task", "allow_cron_get"),
    [
        (index.handler, "health", False),
        (monitor.handler, "monitor", False),
        (daily.handler, "daily", True),
        (weekly.handler, "weekly", True),
    ],
)
def test_each_vercel_file_selects_its_own_task(route, task, allow_cron_get):
    assert route.task == task
    assert route.allow_cron_get is allow_cron_get


def test_vercel_config_uses_file_routes_and_only_daily_weekly_crons():
    config_path = Path(__file__).parents[1] / "vercel.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))

    assert config["framework"] is None
    assert "api/**/*.py" in config["functions"]
    assert config["functions"]["api/telegram/webhook.py"]["maxDuration"] == 60
    assert {job["path"] for job in config["crons"]} == {
        "/api/daily",
        "/api/weekly",
    }


def test_scheduled_tasks_require_a_bearer_secret(monkeypatch):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    task_calls = []
    monkeypatch.setattr(api_runtime, "execute_task", task_calls.append)

    missing = api_runtime.dispatch_request("monitor", "POST", None)
    wrong = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer wrong-secret",
    )

    assert missing[0] == 401
    assert wrong[0] == 401
    assert task_calls == []


def test_scheduled_tasks_fail_closed_without_configured_secret(monkeypatch):
    monkeypatch.delenv("NEWSBOT_CRON_SECRET", raising=False)
    monkeypatch.delenv("CRON_SECRET", raising=False)

    status, body, _ = api_runtime.dispatch_request(
        "daily",
        "POST",
        "Bearer anything",
    )

    assert status == 503
    assert body == {
        "ok": False,
        "status": "failed",
        "error": "service_unavailable",
    }


@pytest.mark.parametrize("task", ["monitor", "daily", "weekly"])
def test_authenticated_api_routes_call_existing_task_logic(monkeypatch, task):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    task_calls = []

    def execute(task_name):
        task_calls.append(task_name)
        return {"status": "succeeded", "article_count": 2}

    monkeypatch.setattr(api_runtime, "execute_task", execute)

    status, body, _ = api_runtime.dispatch_request(
        task,
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body == {
        "status": "succeeded",
        "article_count": 2,
        "ok": True,
        "task": task,
    }
    assert task_calls == [task]


def test_monitor_route_runs_existing_monitor_and_reports_no_new_articles(
    monkeypatch,
):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    database, _telegram = configure_task_fakes(monkeypatch)
    database.acquire_execution_lock = (
        lambda _key, owner_id=None: "recovered-lock-token"
    )
    deliveries = []
    monkeypatch.setattr(
        main,
        "collect_news",
        lambda *_args, **_kwargs: ([], []),
    )
    monkeypatch.setattr(
        main,
        "deliver_pending_notifications",
        lambda *_args, **_kwargs: deliveries.append("called") or 0,
    )

    status, body, _ = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body["status"] == "no_new_articles"
    assert body["candidate_count"] == 0
    assert body["processed_count"] == 0
    assert body["alert_count"] == 0
    assert body["execution_id"]
    assert body["duration_seconds"] >= 0
    assert body["lock_wait_seconds"] >= 0
    assert body["ok"] is True
    assert body["task"] == "monitor"
    assert database.state["last_execution_completed"]
    assert database.execution_lock_releases == [
        ("monitor", "recovered-lock-token", body["execution_id"])
    ]
    assert deliveries == ["called"]


def test_monitor_route_reports_candidates_processed_by_existing_monitor(
    monkeypatch,
):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    database, _telegram = configure_task_fakes(monkeypatch)
    article = {
        "title": "Test news article",
        "url": "https://example.com/story",
        "category": "Technology",
        "publisher": "Example",
        "source_type": "rss",
    }
    monkeypatch.setattr(
        main,
        "collect_news",
        lambda *_args, **_kwargs: (
            database.enqueue_articles([article]) and [article],
            [],
        ),
    )
    monkeypatch.setattr(main, "_extract_if_needed", lambda item: item)
    monkeypatch.setattr(
        main,
        "process_article",
        lambda *_args, **_kwargs: True,
    )
    monkeypatch.setattr(
        main,
        "deliver_pending_notifications",
        lambda *_args, **_kwargs: 0,
    )

    status, body, _ = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body["status"] == "succeeded"
    assert body["candidate_count"] == 1
    assert body["processed_count"] == 1
    assert body["alert_count"] == 0


def test_monitor_drains_general_notifications_after_both_pipelines_finish(
    monkeypatch,
):
    database, _telegram = configure_task_fakes(monkeypatch)
    events = []

    def general_pipeline(*_args):
        events.append("general-persisted")
        return {
            "status": "success",
            "new_candidates": [],
            "health": [],
            "collected": [],
            "successful": 0,
            "stale_rejected": 0,
            "classification_counts": {
                "IMMEDIATE": 1,
                "DIGEST": 0,
                "SKIP": 0,
            },
            "classification_by_category": {},
            "notification_documents_created": 1,
            "notification_documents_persisted": 1,
            "notification_persistence_operations": 1,
            "unique_notifications_created": 1,
            "unique_notifications_persisted": 1,
            "notification_persistence_failed": 0,
        }

    def security_pipeline(*_args):
        events.append("security-finished")
        return {
            "status": "success",
            "metrics": FakeSecurityMonitor(None, None).run(),
        }

    def drain(*_args, **_kwargs):
        assert "general-persisted" in events
        assert "security-finished" in events
        events.append("general-drained")
        return 1

    monkeypatch.setattr(main, "run_general_news_pipeline", general_pipeline)
    monkeypatch.setattr(main, "run_cybersecurity_pipeline", security_pipeline)
    monkeypatch.setattr(main, "deliver_pending_notifications", drain)

    result = main.run_monitor(Settings.from_env())

    assert result["alert_count"] == 1
    metrics = database.state["last_run_metrics"]
    assert metrics["general_notifications_classified_immediate"] == 1
    assert metrics["notification_documents_created"] == 1
    assert metrics["notification_documents_persisted"] == 1
    assert metrics["notifications_sent"] == 1
    assert "article_notifications_queued" not in metrics
    assert events[-1] == "general-drained"


def test_monitor_releases_execution_lock_after_monitor_exception(monkeypatch):
    database, _telegram = configure_task_fakes(monkeypatch)
    dispatches = []

    class FailedSecurityMonitor:
        def __init__(self, *_args, **_kwargs):
            pass

        def run(self):
            raise RuntimeError("security source stage failed")

    monkeypatch.setattr(main, "SecurityMonitorService", FailedSecurityMonitor)
    monkeypatch.setattr(
        main,
        "deliver_pending_notifications",
        lambda *_args, **_kwargs: dispatches.append("drained") or 0,
    )

    with pytest.raises(RuntimeError, match="security source stage failed"):
        main.run_monitor(Settings.from_env())

    assert database.execution_lock_releases == [
        (
            "monitor",
            "test-lock",
            database.execution_lock_acquisitions[-1][1],
        )
    ]
    assert dispatches == ["drained"]


def test_monitor_route_returns_conflict_when_database_lock_is_held(monkeypatch):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    database, _telegram = configure_task_fakes(monkeypatch)
    database.acquire_execution_lock = (
        lambda _key, owner_id=None: None
    )

    status, body, _ = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer test-secret",
    )

    assert status == 409
    assert body["status"] == "skipped"
    assert body["error"] == "task_already_running"


def test_monitor_skips_explicitly_when_lock_remains_held(monkeypatch):
    database, _telegram = configure_task_fakes(monkeypatch)
    database.acquire_execution_lock = lambda _key, owner_id=None: None
    result = main.run_monitor(Settings.from_env())

    assert result["status"] == "skipped"
    assert result["reason"] == "lock_unavailable"
    assert result["lock_attempts"] == 1
    assert "execution_id" in result
    assert database.execution_lock_releases == []


def test_monitor_cli_reports_lock_skip_without_failure(monkeypatch, tmp_path):
    output = tmp_path / "github-output.txt"
    monkeypatch.setattr(
        main.Settings,
        "from_env",
        lambda **_kwargs: SimpleNamespace(),
    )
    monkeypatch.setattr(main, "run_monitor", lambda _settings: None)
    monkeypatch.setattr(sys, "argv", ["main.py", "monitor"])
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))

    main.main()
    assert output.read_text(encoding="utf-8") == "status=skipped\n"


@pytest.mark.parametrize("task", ["daily", "weekly"])
def test_digest_routes_run_existing_digest_and_report_empty_period(
    monkeypatch,
    task,
):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    database, telegram = configure_task_fakes(monkeypatch)

    status, body, _ = api_runtime.dispatch_request(
        task,
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body["status"] == "no_new_articles"
    assert body["article_count"] == 0
    assert body["task"] == task
    assert database.digest_updates[0][0][0] == task
    if task == "daily":
        assert "No new relevant articles were found" in telegram.messages[0]
    else:
        assert "No qualifying new stories" in telegram.messages[0]


def test_digest_routes_return_article_count_after_existing_digest_logic(
    monkeypatch,
):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    database, telegram = configure_task_fakes(monkeypatch)
    now = datetime(2026, 12, 15, 12, tzinfo=timezone.utc)
    monkeypatch.setattr(main, "utc_now", lambda: now)
    monkeypatch.setattr(
        main,
        "digest_period",
        lambda _task, current: (current - timedelta(days=1), current),
    )
    database.articles = [
        {
            "article_id": "story-1",
            "importance": "LOW",
            "category": "Technology",
            "title": "Test digest story",
            "english_summary": "English summary",
            "sinhala_summary": "සිංහල සාරාංශය",
            "content_status": "full",
            "notification_status": "digest_eligible",
            "notification_decision": "DIGEST",
            "freshness_status": "fresh",
            "url": "https://example.com/story",
            "published_at": now - timedelta(hours=1),
        }
    ]

    status, body, _ = api_runtime.dispatch_request(
        "daily",
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body["status"] == "succeeded"
    assert body["article_count"] == 1
    assert "Test digest story" in telegram.messages[0]
    assert database.digest_updates[0][1]["messages"][0].startswith("<b>")


def test_locked_monitor_returns_conflict(monkeypatch):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    monkeypatch.setattr(api_runtime, "execute_task", lambda _task: None)

    status, body, _ = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer test-secret",
    )

    assert status == 409
    assert body == {
        "ok": False,
        "status": "skipped",
        "error": "task_already_running",
    }


@pytest.mark.parametrize("task", ["daily", "weekly"])
def test_cron_get_is_enabled_for_digest_routes(monkeypatch, task):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    task_calls = []

    def execute(task_name):
        task_calls.append(task_name)
        return {"status": "no_new_articles", "article_count": 0}

    monkeypatch.setattr(api_runtime, "execute_task", execute)

    result = api_runtime.dispatch_request(
        task,
        "GET",
        "Bearer test-secret",
        allow_cron_get=True,
    )
    monitor = api_runtime.dispatch_request(
        "monitor",
        "GET",
        "Bearer test-secret",
    )

    assert result[0] == 200
    assert monitor[0] == 405
    assert task_calls == [task]


def test_task_errors_return_a_sanitized_json_response(monkeypatch):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")

    def fail(_task):
        raise RuntimeError("sensitive connection detail")

    monkeypatch.setattr(api_runtime, "execute_task", fail)
    status, body, _ = api_runtime.dispatch_request(
        "weekly",
        "POST",
        "Bearer test-secret",
    )

    assert status == 500
    assert body == {
        "ok": False,
        "status": "failed",
        "error": "task_failed",
    }
    assert "sensitive connection detail" not in str(body)
