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

    def get_registered_sources(self):
        return [
            {
                "source_id": "nasa",
                "source_name": "NASA",
                "source_type": "rss",
                "supported_categories": ["Astronomy and Space"],
                "verification_status": "VERIFIED",
                "verification_method": "operator_config",
                "enabled": True,
                "country": "United States",
                "region": "North America",
                "language": "en",
                "last_successful_fetch_at": "2026-12-18T00:00:00Z",
            }
        ]


def test_help_does_not_advertise_inactive_telegram_commands():
    commands = TelegramCommands(FakeDB())

    response = commands.response_for("/help")
    assert "Inbound Telegram commands are not enabled" in response
    assert "/latest" not in response
    assert "/daily" not in response
    assert "/weekly" not in response
    assert commands.response_for("/daily") == "daily digest"
    assert commands.response_for("/weekly") == "No weekly digest is available yet."


def test_status_command_uses_existing_monitor_state():
    db = FakeDB()
    db.state["last_execution_completed"] = "2026-12-16T00:00:00Z"

    response = TelegramCommands(db).response_for("/status")

    assert "Last completed run:" in response
    assert "Last successful Gemini request:" in response
    assert "Last successful daily digest: Not available" in response
    assert "Pending notifications: Not available" in response


def test_sources_command_reports_registry_counts_and_health():
    db = FakeDB()
    db.state["last_global_collection_completed"] = "2026-12-18T00:00:00Z"
    db.state["last_global_collection_new_articles"] = 4
    db.state["last_global_collection_duplicates_rejected"] = 2

    response = TelegramCommands(db).response_for("/sources")

    assert "NEWSBOT — SOURCE COVERAGE" in response
    assert "Registered: 1 | Enabled: 1 | Verified: 1 (1 active)" in response
    assert "Astronomy & Space 1" in response
    assert "NASA — HEALTHY" in response
    assert "4 new articles; 2 duplicates rejected" in response

