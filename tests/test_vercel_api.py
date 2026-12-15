import api_runtime
import pytest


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
    assert body == {"error": "service_unavailable"}


@pytest.mark.parametrize("task", ["monitor", "daily", "weekly"])
def test_authenticated_api_routes_call_existing_task_logic(monkeypatch, task):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    task_calls = []
    monkeypatch.setattr(api_runtime, "execute_task", task_calls.append)

    status, body, _ = api_runtime.dispatch_request(
        task,
        "POST",
        "Bearer test-secret",
    )

    assert status == 200
    assert body == {"ok": True, "task": task}
    assert task_calls == [task]


def test_locked_monitor_returns_conflict(monkeypatch):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    monkeypatch.setattr(api_runtime, "execute_task", lambda _task: False)

    status, body, _ = api_runtime.dispatch_request(
        "monitor",
        "POST",
        "Bearer test-secret",
    )

    assert status == 409
    assert body == {"error": "task_already_running"}


@pytest.mark.parametrize("task", ["daily", "weekly"])
def test_cron_get_is_enabled_for_digest_routes(monkeypatch, task):
    monkeypatch.setenv("NEWSBOT_CRON_SECRET", "test-secret")
    task_calls = []
    monkeypatch.setattr(api_runtime, "execute_task", task_calls.append)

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
    assert body == {"error": "task_failed"}
    assert "sensitive connection detail" not in str(body)
