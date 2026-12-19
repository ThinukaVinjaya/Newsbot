import json

import pytest
import requests

import services.telegram_webhook as webhook
from scripts.notify_latest_result import result_message


class FakeDatabase:
    def __init__(self, *, lock_token="lock"):
        self.updates = set()
        self.lock_token = lock_token
        self.lock_active = lock_token is None
        self.closed = False
        self.digest = None

    def initialize(self):
        pass

    def close(self):
        self.closed = True

    def reserve_telegram_update(self, update_id):
        if update_id in self.updates:
            return False
        self.updates.add(update_id)
        return True

    def remove_telegram_update(self, update_id):
        self.updates.discard(update_id)

    def acquire_execution_lock(self, _key, lease_seconds):
        assert lease_seconds == webhook.LATEST_COOLDOWN_SECONDS
        if self.lock_active:
            return None
        self.lock_active = True
        return self.lock_token

    def release_execution_lock(self, _key, _token):
        self.lock_active = False

    def latest_digest(self, kind):
        return self.digest if kind == "daily" else None

    def get_state(self, _key, default=None):
        return default

    def get_source_health(self):
        return []


class FakeTelegram:
    def __init__(self, *_args):
        self.messages = []
        self.html_messages = []

    def send_text(self, text, max_attempts=3):
        assert max_attempts == 1
        self.messages.append(text)

    def send_html_messages(self, messages, max_attempts=3):
        assert max_attempts == 1
        self.html_messages.extend(messages)
        self.messages.extend(messages)


class FakeResponse:
    def __init__(self, status_code, headers=None):
        self.status_code = status_code
        self.headers = headers or {}


class FakeGitHubSession:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse(204)
        self.error = error
        self.call = None

    def post(self, url, **kwargs):
        self.call = (url, kwargs)
        if self.error:
            raise self.error
        return self.response


def configure(monkeypatch, database=None):
    database = database or FakeDatabase()
    telegram = FakeTelegram()
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "webhook-secret")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "123")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "telegram-token")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test-chat")
    monkeypatch.setenv("MONGODB_URI", "mongodb://unused")
    monkeypatch.setenv("MONGODB_DATABASE", "test")
    monkeypatch.setenv("NEWSBOT_GITHUB_TOKEN", "github-token")
    monkeypatch.setattr(webhook, "MongoDBService", lambda *_args: database)
    monkeypatch.setattr(webhook, "TelegramService", lambda *_args: telegram)
    return database, telegram


def request(update_id=10, *, user_id=123, text="/latest"):
    return json.dumps({
        "update_id": update_id,
        "message": {
            "from": {"id": user_id},
            "chat": {"id": user_id},
            "text": text,
        },
    }).encode()


def test_authorized_latest_dispatches_news_monitor_and_sends_acknowledgement(
    monkeypatch,
):
    database, telegram = configure(monkeypatch)
    github = FakeGitHubSession()

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
        github_session=github,
    )

    assert status == 202
    assert payload == {"ok": True, "status": "accepted"}
    assert github.call[0] == (
        "https://api.github.com/repos/ThinukaVinjaya/Newsbot/actions/"
        "workflows/news-monitor.yml/dispatches"
    )
    assert github.call[1]["json"] == {
        "ref": "main",
        "inputs": {
            "request_source": "telegram_latest",
            "request_id": "10",
        },
    }
    assert github.call[1]["headers"]["Authorization"] == "Bearer github-token"
    assert "CHECKING LATEST INTELLIGENCE" in telegram.messages[0]
    assert "I am checking the latest available updates" in telegram.messages[0]
    assert database.closed


def test_invalid_webhook_secret_is_rejected_before_processing(monkeypatch):
    configure(monkeypatch)

    status, payload = webhook.handle_telegram_webhook(
        "wrong-secret",
        request(),
    )

    assert status == 401
    assert payload["error"] == "invalid_webhook_secret"


def test_missing_webhook_secret_fails_closed(monkeypatch):
    configure(monkeypatch)
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET")

    status, payload = webhook.handle_telegram_webhook(None, request())

    assert status == 503
    assert payload["error"] == "service_unavailable"


def test_latest_without_dispatch_token_sends_failure_without_claiming_started(monkeypatch):
    _database, telegram = configure(monkeypatch)
    monkeypatch.delenv("NEWSBOT_GITHUB_TOKEN")

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
    )

    assert status == 503
    assert payload["status"] == "failed"
    assert "CHECK NOT STARTED" in telegram.messages[0]
    assert "CHECKING LATEST INTELLIGENCE" not in telegram.messages[0]


def test_unauthorized_sender_cannot_dispatch_or_connect_to_database(monkeypatch):
    configure(monkeypatch)
    monkeypatch.setattr(
        webhook,
        "MongoDBService",
        lambda *_args: pytest.fail("Unauthorized users must not reach MongoDB"),
    )

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(user_id=999),
    )

    assert status == 403
    assert payload["error"] == "unauthorized_user"


def test_duplicate_telegram_update_does_not_dispatch_twice(monkeypatch):
    database, telegram = configure(monkeypatch)
    github = FakeGitHubSession()

    first = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
        github_session=github,
    )
    second = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
        github_session=github,
    )

    assert first[0] == 202
    assert second == (200, {"ok": True, "status": "duplicate"})
    assert github.call is not None
    assert len(telegram.messages) == 1
    assert "CHECKING LATEST INTELLIGENCE" in telegram.messages[0]
    assert database.updates == {10}


def test_github_rate_limit_is_reported_without_exposing_credentials(monkeypatch):
    _database, telegram = configure(monkeypatch)
    github = FakeGitHubSession(
        FakeResponse(403, {"X-RateLimit-Remaining": "0"})
    )

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
        github_session=github,
    )

    assert status == 429
    assert payload == {
        "ok": False,
        "status": "failed",
        "error": "github_rate_limited",
    }
    assert "CHECK COULD NOT START" in telegram.messages[0]
    assert "github-token" not in json.dumps(payload)


def test_github_network_failure_returns_a_sanitized_error(monkeypatch):
    _database, telegram = configure(monkeypatch)
    github = FakeGitHubSession(error=requests.ConnectionError("secret details"))

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(),
        github_session=github,
    )

    assert status == 502
    assert payload["error"] == "workflow_dispatch_failed"
    assert "secret details" not in json.dumps(payload)
    assert "CHECK COULD NOT START" in telegram.messages[0]


def test_repeated_latest_command_is_throttled(monkeypatch):
    database, telegram = configure(monkeypatch)
    github = FakeGitHubSession()

    accepted = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(update_id=10),
        github_session=github,
    )
    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(update_id=11),
        github_session=github,
    )

    assert accepted[0] == 202
    assert status == 200
    assert payload["status"] == "already_running"
    assert github.call is not None
    assert "CHECK ALREADY REQUESTED" in telegram.messages[1]
    assert database.updates == {10, 11}


def test_existing_help_command_is_replied_to_without_dispatch(monkeypatch):
    _database, telegram = configure(monkeypatch)
    github = FakeGitHubSession()

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(text="/help@newsbot"),
        github_session=github,
    )

    assert status == 200
    assert payload["status"] == "replied"
    assert "/latest — Check for the latest available news." in telegram.messages[0]
    assert github.call is None


def test_sources_command_returns_coverage_without_dispatch(monkeypatch):
    _database, telegram = configure(monkeypatch)

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(text="/sources"),
    )

    assert status == 200
    assert payload["status"] == "replied"
    assert "NEWSBOT — SOURCE COVERAGE" in telegram.messages[0]
    assert telegram.html_messages


def test_daily_command_replays_formatted_digest_chunks(monkeypatch):
    database, telegram = configure(monkeypatch)
    database.digest = {
        "text": "Readable plain-text copy",
        "messages": ["<b>Daily briefing</b>", "<i>Continued</i>"],
    }

    status, payload = webhook.handle_telegram_webhook(
        "webhook-secret",
        request(text="/daily"),
    )

    assert status == 200
    assert payload["status"] == "replied"
    assert telegram.messages == ["<b>Daily briefing</b>", "<i>Continued</i>"]
    assert telegram.html_messages == [
        "<b>Daily briefing</b>",
        "<i>Continued</i>",
    ]


def test_workflow_completion_messages_cover_success_empty_and_failure():
    assert result_message("succeeded", "success") == (
        "News articles successfully collected and delivered."
    )
    assert result_message("no_new_articles", "success") == "No new articles found."
    assert "was skipped" in result_message("skipped", "success")
    assert result_message("failed", "failure") == (
        "Monitoring failed. Please try again later."
    )