import html
import re
from html.parser import HTMLParser
from typing import Any


NOTIFICATION_TEXT_LIMIT = 1700
RICH_ENTITIES = frozenset({
    "text_link", "text_mention", "spoiler", "bold", "italic", "underline",
    "strikethrough", "code", "pre", "blockquote", "expandable_blockquote", "custom_emoji",
})


def admin_command(message: dict[str, Any]) -> str:
    """Recognize a command token, never a media caption or a filesystem path."""
    if "caption" in message:
        return ""
    text = message.get("text") or ""
    match = re.match(r"^(/[A-Za-z0-9_]+)(?:@[A-Za-z0-9_]+)?(?=\s|$)", text)
    return match[1].lower() if match else ""


def needs_full_text(message: dict[str, Any]) -> bool:
    text = message.get("text")
    return bool(text) and (
        utf16_length(text) > NOTIFICATION_TEXT_LIMIT
        or any(entity.get("type") in RICH_ENTITIES for entity in message.get("entities") or ())
    )


def notification_preview(value: str) -> str:
    # Telegram counts the visible text, not the length of HTML escape sequences.
    if utf16_length(value) > NOTIFICATION_TEXT_LIMIT:
        value = value.encode("utf-16-le")[:2 * (NOTIFICATION_TEXT_LIMIT - 1)].decode("utf-16-le", "ignore") + "…"
    return html.escape(value)


class PlainTextHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_plain_text(value: str) -> str:
    parser = PlainTextHTMLParser()
    parser.feed(value)
    parser.close()
    return "".join(parser.parts)


def truncate_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    if limit <= 1:
        return value[:limit]
    return value[: limit - 1] + "…"


def utf16_length(value: str) -> int:
    return len(value.encode("utf-16-le", errors="surrogatepass")) // 2


def escape_html_limited(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    escaped = html.escape(value)
    if utf16_length(escaped) <= limit:
        return escaped

    low = 0
    high = len(value)
    while low < high:
        middle = (low + high + 1) // 2
        candidate = html.escape(value[:middle]) + "…"
        if utf16_length(candidate) <= limit:
            low = middle
        else:
            high = middle - 1
    return html.escape(value[:low]) + "…"
