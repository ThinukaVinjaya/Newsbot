from main import deliver_pending_notifications


class FakeDB:
    def __init__(self):
        self.articles = [
            {"article_id": "one", "title": "Delivered", "importance": "HIGH"},
            {"article_id": "two", "title": "Retry later", "importance": "CRITICAL"},
        ]
        self.statuses = {}
        self.states = {}

    def get_pending_notifications(self, limit):
        return self.articles[:limit]

    def reserve_notification(self, article_id, notification_type):
        return True

    def update_notification(self, article_id, notification_type, status, message_ids=None):
        self.statuses[article_id] = status

    def set_state(self, key, value):
        self.states[key] = value


class FakeTelegram:
    def send_article(self, article):
        if article["article_id"] == "two":
            raise RuntimeError("delivery error")
        return [101]


def test_notification_failures_are_recorded_and_retried_without_stopping_batch():
    db = FakeDB()
    delivered = deliver_pending_notifications(db, FakeTelegram())
    assert delivered == 1
    assert db.statuses == {"one": "sent", "two": "failed"}
    assert "last_telegram_success" in db.states
