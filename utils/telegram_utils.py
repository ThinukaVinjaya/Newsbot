SAFE_MESSAGE_LIMIT = 3500


def telegram_text_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2
