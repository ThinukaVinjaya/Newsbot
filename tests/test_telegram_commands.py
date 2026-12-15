from bot.commands import TelegramCommands


class FakeDB:
    def __init__(self):
        self.state = {}

    def get_state(self, key, default=None):
        return self.state.get(key, default)

    def set_state(self, key, value):
        self.state[key] = value

    def get_recent_articles(self, limit):
        return []


class FakeTelegram:
    def __init__(self):
        self.sent = []

    def delete_webhook(self):
        pass

    def get_updates(self, offset):
        return [
            {"update_id": 10, "message": {"from": {"id": 123}, "text": "/help"}},
            {"update_id": 11, "message": {"from": {"id": 999}, "text": "/latest"}},
        ]

    def send_text(self, text):
        self.sent.append(text)


def test_commands_reply_only_to_authorized_user_and_advance_offset():
    db, telegram = FakeDB(), FakeTelegram()
    processed = TelegramCommands(db, telegram, 123).process_pending()
    assert processed == 2
    assert len(telegram.sent) == 1
    assert "Commands:" in telegram.sent[0]
    assert db.state["telegram_update_offset"] == 12


def test_plain_messages_are_ignored_and_commands_accept_bot_username():
    class Telegram(FakeTelegram):
        def get_updates(self, offset):
            return [
                {"update_id": 20, "message": {"from": {"id": 123}, "text": "hello"}},
                {"update_id": 21, "message": {"from": {"id": 123}, "text": "/help@newsbot"}},
            ]

    db, telegram = FakeDB(), Telegram()
    TelegramCommands(db, telegram, 123).process_pending()
    assert len(telegram.sent) == 1
    assert db.state["telegram_update_offset"] == 22


def test_failed_command_action_does_not_advance_update_offset():
    class Telegram(FakeTelegram):
        def send_text(self, text):
            raise RuntimeError("temporary network failure")

    db = FakeDB()
    try:
        TelegramCommands(db, Telegram(), 123).process_pending()
    except RuntimeError:
        pass
    else:
        raise AssertionError("Expected command action failure")
    assert "telegram_update_offset" not in db.state


def test_commands_resume_from_the_persisted_update_offset():
    class Telegram(FakeTelegram):
        requested_offset = None

        def get_updates(self, offset):
            self.requested_offset = offset
            return [{"update_id": 41, "message": {"from": {"id": 999}, "text": "/help"}}]

    db, telegram = FakeDB(), Telegram()
    db.state["telegram_update_offset"] = 41
    TelegramCommands(db, telegram, 123).process_pending()
    assert telegram.requested_offset == 41
    assert db.state["telegram_update_offset"] == 42

