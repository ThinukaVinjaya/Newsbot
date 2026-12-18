from html import escape

SAFE_MESSAGE_LIMIT = 3500
CONTINUATION_RESERVE = 64


def telegram_text_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def escape_telegram_html(value: object, max_length: int | None = None) -> str:
    text = str("" if value is None else value)
    if max_length is None:
        return escape(text, quote=True)
    escaped = []
    length = 0
    truncated = False
    for character in text:
        escaped_character = escape(character, quote=True)
        character_length = telegram_text_length(escaped_character)
        if length + character_length > max_length:
            truncated = True
            break
        escaped.append(escaped_character)
        length += character_length
    if truncated and length < max_length:
        escaped.append("…")
    return "".join(escaped)


def validated_telegram_url(value: object, max_length: int = 1800) -> str:
    from utils.url_utils import normalize_url

    url = str(value or "").strip()
    normalize_url(url)
    escaped = escape_telegram_html(url)
    if telegram_text_length(escaped) > max_length:
        raise ValueError("URL exceeds the safe Telegram message limit")
    return escaped


def format_command_message(title: str, body: str) -> str:
    return f"<b>{escape_telegram_html(title)}</b>\n\n{escape_telegram_html(body)}"


def split_plain_text(text: str, message_limit: int = SAFE_MESSAGE_LIMIT) -> list[str]:
    chunks = []
    current = ""
    for line in text.splitlines():
        remaining = line
        if not remaining:
            candidate = f"{current}\n" if current else ""
            if telegram_text_length(candidate) <= message_limit:
                current = candidate
            continue
        while remaining:
            available = message_limit - telegram_text_length(current)
            if current:
                available -= 1
            if available <= 0:
                chunks.append(current)
                current = ""
                continue
            prefix = []
            used = 0
            for character in remaining:
                width = telegram_text_length(character)
                if used + width > available:
                    break
                prefix.append(character)
                used += width
            if not prefix:
                raise ValueError("A character exceeds the Telegram message limit")
            piece = "".join(prefix)
            rest = remaining[len(piece):]
            if rest:
                split_at = piece.rfind(" ")
                if split_at > 0:
                    rest = piece[split_at + 1:] + rest
                    piece = piece[:split_at]
            current = f"{current}\n{piece}" if current else piece
            remaining = rest.lstrip()
            if telegram_text_length(current) >= message_limit and remaining:
                chunks.append(current)
                current = ""
    if current:
        chunks.append(current)
    if not chunks:
        chunks = [""]
    return chunks


def paginate_html_sections(
    sections: list[str],
    message_limit: int = SAFE_MESSAGE_LIMIT,
) -> list[str]:
    def pack(limit: int) -> list[str]:
        chunks = []
        current = ""
        for section in sections:
            candidate = f"{current}\n\n{section}" if current else section
            if telegram_text_length(section) > limit:
                raise ValueError("A Telegram section exceeds the message limit")
            if current and telegram_text_length(candidate) > limit:
                chunks.append(current)
                current = section
            else:
                current = candidate
        if current:
            chunks.append(current)
        return chunks

    chunks = pack(message_limit)
    if len(chunks) == 1:
        return chunks
    chunks = pack(message_limit - CONTINUATION_RESERVE)
    total = len(chunks)
    messages = [
        f"<i>{'📄 PART' if index == 1 else '⏭ CONTINUED — PART'} "
        f"{index} OF {total}</i>\n\n{chunk}"
        for index, chunk in enumerate(chunks, 1)
    ]
    if any(telegram_text_length(message) > message_limit for message in messages):
        raise ValueError("Paginated Telegram message exceeds the message limit")
    return messages
