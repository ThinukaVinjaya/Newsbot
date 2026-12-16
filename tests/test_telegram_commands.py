from bot.commands import TelegramCommands


class FakeDB:
    def __init__(self):
        self.state = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def latest_digest(self, kind):
        return {"text": f"{kind} digest"} if kind == "daily" else None

    def get_source_health(self):
        return []


def test_webhook_command_responses_preserve_help_and_digest_commands():
    commands = TelegramCommands(FakeDB())

    assert "Commands:" in commands.response_for("/help")
    assert commands.response_for("/daily") == "daily digest"
    assert commands.response_for("/weekly") == "No weekly digest is available yet."


def test_status_command_uses_existing_monitor_state():
    db = FakeDB()
    db.state["last_execution_completed"] = "2026-12-16T00:00:00Z"

    response = TelegramCommands(db).response_for("/status")

    assert "Last completed run:" in response
    assert "Last Gemini success:" in response

