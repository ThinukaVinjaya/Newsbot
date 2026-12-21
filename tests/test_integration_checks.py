import pytest

from scripts.integration_checks import (
    CheckSkipped,
    IntegrationCheck,
    IntegrationCheckError,
    check_mongodb,
    check_telegram_delivery,
    run_checks,
)


def test_integration_checks_continue_after_failure_and_report_every_status():
    executed = []
    output = []

    def fail_mongodb():
        executed.append("mongodb")
        raise IntegrationCheckError("safe MongoDB failure")

    def pass_gemini():
        executed.append("gemini")

    def skip_telegram():
        executed.append("telegram")
        raise CheckSkipped("delivery disabled")

    passed = run_checks(
        [
            IntegrationCheck("MongoDB", fail_mongodb),
            IntegrationCheck("Gemini", pass_gemini),
            IntegrationCheck("Telegram Delivery", skip_telegram, required=False),
        ],
        output=output.append,
    )
    assert passed is False
    assert executed == ["mongodb", "gemini", "telegram"]
    assert "MongoDB: FAIL (safe MongoDB failure)" in output
    assert "Gemini: PASS" in output
    assert "Telegram Delivery: SKIPPED (delivery disabled)" in output
    assert output[-1] == "FINAL RESULT: INTEGRATION TESTS FAILED"


def test_optional_telegram_skip_does_not_fail_required_checks():
    output = []

    def skip_delivery():
        raise CheckSkipped("delivery disabled")

    assert run_checks(
        [
            IntegrationCheck("MongoDB", lambda: None),
            IntegrationCheck("Telegram Delivery", skip_delivery, required=False),
        ],
        output=output.append,
    )
    assert output[-1] == (
        "FINAL RESULT: REQUIRED INTEGRATION TESTS PASSED (OPTIONAL TESTS SKIPPED)"
    )


def test_mongodb_check_cleans_up_temporary_record_after_read_failure():
    class Collection:
        record_id = None
        deletes = 0

        def insert_one(self, record):
            self.record_id = record["_id"]

        def find_one(self, query):
            return None

        def delete_one(self, query):
            assert query["_id"] == self.record_id
            self.deletes += 1
            return type("DeleteResult", (), {"deleted_count": 1})()

    collection = Collection()

    class Database:
        def __getitem__(self, name):
            assert name == "integration_checks"
            return collection

    class Admin:
        def command(self, name):
            assert name == "ping"

    class Client:
        admin = Admin()
        closed = False

        def __init__(self):
            self.database = Database()

        def __getitem__(self, name):
            assert name == "newsbot_integration_tests"
            return self.database

        def close(self):
            self.closed = True

    client = Client()
    with pytest.raises(IntegrationCheckError, match="could not be read"):
        check_mongodb(
            {
                "MONGODB_TEST_URI": "mongodb://test.invalid",
                "MONGODB_TEST_DATABASE": "newsbot_integration_tests",
            },
            client_factory=lambda *args, **kwargs: client,
        )
    assert collection.deletes == 1
    assert client.closed is True


def test_mongodb_check_reports_missing_existing_uri_mapping():
    with pytest.raises(IntegrationCheckError, match="MONGODB_TEST_URI"):
        check_mongodb({})


def test_mongodb_check_rejects_non_test_database_before_connecting():
    with pytest.raises(IntegrationCheckError, match="newsbot_integration_tests"):
        check_mongodb({
            "MONGODB_TEST_URI": "mongodb://test.invalid",
            "MONGODB_TEST_DATABASE": "production",
        })


def test_telegram_delivery_reports_missing_chat_mapping_without_sending(monkeypatch):
    class Telegram:
        def __init__(self, *args, **kwargs):
            pytest.fail("Telegram must not be constructed without the configured chat")

    monkeypatch.setattr("scripts.integration_checks.TelegramService", Telegram)
    with pytest.raises(IntegrationCheckError, match="TELEGRAM_TEST_CHAT_ID"):
        check_telegram_delivery({
            "TELEGRAM_TEST_DELIVERY": "send",
            "TELEGRAM_BOT_TOKEN": "unit-test-token",
        })


def test_telegram_delivery_sends_exactly_one_configured_test_message(monkeypatch):
    sent = []

    class Telegram:
        def __init__(self, token, chat_id):
            assert token == "unit-test-token"
            assert chat_id == "test-chat"

        def send_text(self, text, max_attempts=3):
            assert max_attempts == 1
            sent.append(text)

    monkeypatch.setattr("scripts.integration_checks.TelegramService", Telegram)
    check_telegram_delivery(
        {
            "TELEGRAM_TEST_DELIVERY": "send",
            "TELEGRAM_BOT_TOKEN": "unit-test-token",
            "TELEGRAM_TEST_CHAT_ID": "test-chat",
            "TELEGRAM_CHAT_ID": "production-chat",
        }
    )
    assert sent == ["Newsbot integration test: Telegram message delivery is working."]


def test_telegram_delivery_rejects_the_configured_production_chat(monkeypatch):
    class Telegram:
        def __init__(self, *_args, **_kwargs):
            pytest.fail("No test message may be sent to the production chat")

    monkeypatch.setattr("scripts.integration_checks.TelegramService", Telegram)
    with pytest.raises(IntegrationCheckError, match="different"):
        check_telegram_delivery({
            "TELEGRAM_TEST_DELIVERY": "send",
            "TELEGRAM_BOT_TOKEN": "unit-test-token",
            "TELEGRAM_TEST_CHAT_ID": "same-chat",
            "TELEGRAM_CHAT_ID": "same-chat",
        })
