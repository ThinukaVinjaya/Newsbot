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


import re


_HTML_TOKEN_RE = re.compile(r"(<[^>]+>|&[^;\s]+;)")
_VOID_TAGS = {"br", "hr", "img"}


def _update_tag_stack(stack: list[tuple[str, str]], token: str) -> None:
    if not token.startswith("<") or not token.endswith(">"):
        return
    inner = token[1:-1].strip()
    if not inner or inner.startswith("!") or inner.endswith("/"):
        return
    if inner.startswith("/"):
        tag_name = inner[1:].strip().split()[0].lower()
        for idx in range(len(stack) - 1, -1, -1):
            if stack[idx][0] == tag_name:
                del stack[idx]
                break
        return
    tag_name = inner.split()[0].lower()
    if tag_name not in _VOID_TAGS:
        stack.append((tag_name, token))


def _closing_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(f"</{tag}>" for tag, _raw in reversed(stack))


def _opening_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(raw for _tag, raw in stack)


def _split_oversized_html_section(section: str, limit: int) -> list[str]:
    """Split an oversized HTML section at paragraph/line/sentence/word boundaries without breaking tags."""
    if telegram_text_length(section) <= limit:
        return [section]

    # Tokenize into HTML tags/entities and plain text runs so we never split inside a tag or entity.
    tokens: list[str] = []
    pos = 0
    for match in _HTML_TOKEN_RE.finditer(section):
        if match.start() > pos:
            tokens.append(section[pos:match.start()])
        tokens.append(match.group(0))
        pos = match.end()
    if pos < len(section):
        tokens.append(section[pos:])

    # Break plain text runs into atomic pieces preserving paragraph/line/word boundaries.
    pieces: list[str] = []
    for tok in tokens:
        if _HTML_TOKEN_RE.fullmatch(tok):
            pieces.append(tok)
        else:
            for part in re.split(r"(\n\n|\n|[.!?।]\s+|\s+)", tok):
                if part:
                    pieces.append(part)

    chunks: list[str] = []
    stack: list[tuple[str, str]] = []
    current = ""

    def flush() -> None:
        nonlocal current
        if not current.strip():
            current = ""
            return
        chunks.append(current.rstrip() + _closing_tags(stack))
        current = _opening_tags(stack)

    for piece in pieces:
        is_tag = piece.startswith("<") and piece.endswith(">")
        candidate = current + piece
        closing_reserve = telegram_text_length(_closing_tags(stack))
        if telegram_text_length(candidate) + closing_reserve <= limit:
            current = candidate
            if is_tag:
                _update_tag_stack(stack, piece)
            continue

        if current.strip() and current != _opening_tags(stack):
            flush()

        # Re-check piece alone against limit (with currently open tags)
        closing_reserve = telegram_text_length(_closing_tags(stack))
        if telegram_text_length(current + piece) + closing_reserve <= limit:
            current += piece
            if is_tag:
                _update_tag_stack(stack, piece)
            continue

        if is_tag:
            # Tag itself must stay intact; attach and update stack.
            current += piece
            _update_tag_stack(stack, piece)
            continue

        # Character-level fallback for an extra-long unbroken plain token (e.g. a very long word/URL text)
        remaining = piece
        while remaining:
            avail = limit - telegram_text_length(current) - telegram_text_length(_closing_tags(stack))
            if avail <= 0:
                flush()
                avail = limit - telegram_text_length(current) - telegram_text_length(_closing_tags(stack))
            if avail <= 0:
                raise ValueError("A Telegram HTML tag exceeds the message limit")
            step = min(len(remaining), max(1, avail))
            while step > 1 and telegram_text_length(current + remaining[:step]) + telegram_text_length(_closing_tags(stack)) > limit:
                step -= 1
            current += remaining[:step]
            remaining = remaining[step:]
            if remaining:
                flush()

    if current.strip() and current != _opening_tags(stack):
        chunks.append(current.rstrip() + _closing_tags(stack))
    return chunks or [section]


def paginate_html_sections(
    sections: list[str],
    message_limit: int = SAFE_MESSAGE_LIMIT,
) -> list[str]:
    def pack(limit: int) -> list[str]:
        expanded: list[str] = []
        for section in sections:
            if telegram_text_length(section) > limit:
                expanded.extend(_split_oversized_html_section(section, limit))
            else:
                expanded.append(section)
        chunks = []
        current = ""
        for section in expanded:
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
