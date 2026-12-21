from services.telegram_service import TelegramService


def test_format_article_escapes_html_and_keeps_source_url():
    telegram = TelegramService("token", "chat")
    messages = telegram.format_article({
        "title": "A <safe> title",
        "category": "Technology",
        "importance": "HIGH",
        "english_summary": "English",
        "sinhala_summary": "සිංහල",
        "why_it_matters_en": "Why",
        "why_it_matters_si": "ඇයි",
        "limitations_en": "Limits",
        "verification_status": "SINGLE_SOURCE",
        "publisher": "Publisher",
        "original_url": "https://example.com/article?a=1&b=2",
    })
    joined = "\n".join(messages)
    assert "&lt;safe&gt;" in joined
    assert 'href="https://example.com/article?a=1&amp;b=2"' in joined
    assert len(messages) == 1


def test_send_text_splits_long_plain_text_safely():
    class Response:
        def __init__(self, message_id):
            self.message_id = message_id

        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True, "result": {"message_id": self.message_id}}

    class Session:
        def __init__(self):
            self.messages = []

        def post(self, url, json, timeout):
            self.messages.append(json["text"])
            return Response(len(self.messages))

    session = Session()
    service = TelegramService("token", "chat", session=session)
    service.send_text("word " * 2000)
    assert len(session.messages) > 1
    assert all(len(message) <= 3500 for message in session.messages)


def test_send_text_splits_emoji_by_telegram_utf16_character_length():
    from utils.telegram_utils import telegram_text_length

    class Response:
        status_code = 200

        def __init__(self, message_id):
            self.message_id = message_id

        def json(self):
            return {"ok": True, "result": {"message_id": self.message_id}}

    class Session:
        def __init__(self):
            self.messages = []

        def post(self, url, json, timeout):
            self.messages.append(json["text"])
            return Response(len(self.messages))

    session = Session()
    TelegramService("token", "chat", session=session).send_text("🛰️" * 2000)
    assert len(session.messages) > 1
    assert all(telegram_text_length(message) <= 3500 for message in session.messages)


def test_send_html_messages_preserves_chunks_and_uses_html_parse_mode():
    class Response:
        status_code = 200

        def __init__(self, message_id):
            self.message_id = message_id

        def json(self):
            return {"ok": True, "result": {"message_id": self.message_id}}

    class Session:
        def __init__(self):
            self.payloads = []

        def post(self, url, json, timeout):
            self.payloads.append(json)
            return Response(len(self.payloads))

    session = Session()
    service = TelegramService("token", "chat", session=session)
    ids = service.send_html_messages(["<b>First</b>", "<b>Second</b>"])
    assert ids == [1, 2]
    assert [payload["parse_mode"] for payload in session.payloads] == ["HTML", "HTML"]
    assert [payload["text"] for payload in session.payloads] == ["<b>First</b>", "<b>Second</b>"]


def test_send_html_messages_rejects_oversized_chunks_without_splitting_tags():
    service = TelegramService("token", "chat")
    try:
        service.send_html_messages(["<b>" + ("x" * 3500) + "</b>"])
    except ValueError as error:
        assert "message limit" in str(error)
    else:
        raise AssertionError("Expected oversized HTML message to be rejected")


def test_send_text_can_disable_retries_to_prevent_duplicate_delivery():
    class Response:
        status_code = 503

        def json(self):
            return {"ok": False, "error_code": 503}

    class Session:
        calls = 0

        def post(self, url, json, timeout):
            self.calls += 1
            return Response()

    session = Session()
    service = TelegramService("token", "chat", session=session)
    try:
        service.send_text("one integration test message", max_attempts=1)
    except RuntimeError as error:
        assert "after 1 attempt" in str(error)
    else:
        raise AssertionError("Expected the one-shot Telegram send to fail")
    assert session.calls == 1


def test_telegram_does_not_retry_permanent_api_errors(monkeypatch):
    class Response:
        status_code = 401

        def json(self):
            return {"ok": False, "error_code": 401, "description": "Unauthorized"}

    class Session:
        calls = 0

        def post(self, *args, **kwargs):
            self.calls += 1
            return Response()

    session = Session()
    service = TelegramService("token", "chat", session=session)
    try:
        service.get_me()
    except RuntimeError as error:
        assert "401" in str(error)
    else:
        raise AssertionError("Expected permanent Telegram error")
    assert session.calls == 1


def test_get_me_authenticates_the_configured_bot_without_logging_its_token():
    class Response:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"id": 123, "is_bot": True}}

    class Session:
        url = None

        def post(self, url, json, timeout):
            self.url = url
            return Response()

    session = Session()
    token = "unit-test-secret"
    bot = TelegramService(token, "unused", session=session).get_me()
    assert bot == {"id": 123, "is_bot": True}
    assert session.url.endswith("/getMe")
    assert token in session.url


def test_telegram_service_does_not_poll_updates_when_webhook_is_used():
    assert not hasattr(TelegramService, "get_updates")
    assert not hasattr(TelegramService, "delete_webhook")


def test_send_article_rejects_malformed_or_linkless_sources():
    service = TelegramService("token", "chat")
    try:
        service.send_article({"title": "No usable link", "url": "javascript:alert(1)"})
    except ValueError as error:
        assert "valid original URL" in str(error)
    else:
        raise AssertionError("Expected malformed source URL to be rejected")


def test_telegram_link_label_distinguishes_resolved_and_unresolved_google_urls():
    service = TelegramService("token", "chat")
    base = {
        "title": "Article",
        "url": "https://news.google.com/rss/articles/id",
        "publisher": "Publisher",
    }
    unresolved = "\n".join(service.format_article({
        **base,
        "source_link_note": "Google News discovery link; original publisher URL could not be resolved",
    }))
    resolved = "\n".join(service.format_article({
        **base,
        "url": "https://publisher.example/story",
    }))
    assert 'href="https://news.google.com/rss/articles/id"' in unresolved
    assert "Open available Google News source link" in unresolved
    assert "Read original article (Publisher)" in resolved

