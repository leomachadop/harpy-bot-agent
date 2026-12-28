"""Parser and validator for the incoming SQS payload contract (v=1).

Privacy: ``PayloadError`` only carries a short machine-readable reason code
(never the body or field values), so invalid payloads can be logged safely.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from worker.workspaces import WorkspaceError, validate_telegram_user_id

PAYLOAD_VERSION = 1
PROFILES: tuple[str, ...] = ("admin", "guest", "casa", "partner")
CHAT_TYPES: tuple[str, ...] = ("private", "group", "supergroup")
ATTACHMENT_KINDS: tuple[str, ...] = ("photo", "document")
ATTACHMENT_CATEGORIES: tuple[str, ...] = ("image", "text", "office")
MAX_ATTACHMENTS = 10
MAX_REPLY_TEXT_CHARS = 800
REPLY_TRUNCATION_SUFFIX = "…"
REPLY_SOURCES: tuple[str, ...] = ("quote", "text", "caption", "media")


class PayloadError(Exception):
    """The SQS message body does not match the v=1 contract."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Attachment:
    """Attachment metadata forwarded by the webhook producer."""

    kind: str
    file_id: str
    file_unique_id: str | None = None
    width: int | None = None
    height: int | None = None
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None
    category: str | None = None
    extension: str | None = None


@dataclass(frozen=True)
class CallbackQueryContext:
    """Validated inline-button callback query forwarded from Telegram."""

    callback_query_id: str
    data: str
    message_id: int | None = None


@dataclass(frozen=True)
class ReplyContext:
    """One-level context of the message the sender directly replied to."""

    message_id: int
    from_is_bot: bool
    source: str
    text: str
    media: str | None = None


def truncate_reply_text(text: str) -> str:
    """Cap quoted text at ``MAX_REPLY_TEXT_CHARS`` code points with an ellipsis."""
    if len(text) <= MAX_REPLY_TEXT_CHARS:
        return text
    return text[: MAX_REPLY_TEXT_CHARS - 1] + REPLY_TRUNCATION_SUFFIX


@dataclass(frozen=True)
class IncomingMessage:
    """Validated v=1 message from ``harpy-bot-queue``."""

    profile: str
    chat_id: int
    chat_type: str
    from_id: int
    message_id: int
    text: str
    raw_update: dict[str, Any]
    telegram_user_id: str = ""
    message_thread_id: int | None = None
    attachments: tuple[Attachment, ...] = ()
    reply_to: ReplyContext | None = None
    callback_query: CallbackQueryContext | None = None

    def __post_init__(self) -> None:
        if not self.telegram_user_id:
            object.__setattr__(self, "telegram_user_id", str(self.from_id))


def parse_payload(body: str | bytes | None) -> IncomingMessage:
    """Parse and validate an SQS message body against the v=1 schema."""
    if isinstance(body, (bytes, bytearray)):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            raise PayloadError("invalid_json") from None
    if not isinstance(body, str) or not body.strip():
        raise PayloadError("empty_body")
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        raise PayloadError("invalid_json") from None
    if not isinstance(data, dict):
        raise PayloadError("payload_not_object")

    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != PAYLOAD_VERSION:
        raise PayloadError("unsupported_version")

    profile = data.get("profile")
    if not isinstance(profile, str) or profile not in PROFILES:
        raise PayloadError("unknown_profile")

    chat_type = data.get("chat_type")
    if not isinstance(chat_type, str) or chat_type not in CHAT_TYPES:
        raise PayloadError("invalid_chat_type")

    chat_id = _require_int(data.get("chat_id"), "invalid_chat_id")
    from_id = _require_int(data.get("from_id"), "invalid_from_id")
    callback_query = _parse_callback_query(data.get("callback_query"), data.get("raw_update"))
    raw_msg_id = data.get("message_id")
    if callback_query is not None and raw_msg_id is None:
        message_id = callback_query.message_id or 0
    else:
        message_id = _require_int(raw_msg_id, "invalid_message_id")
    message_thread_id = _parse_optional_thread_id(data.get("message_thread_id"))

    raw_telegram_user_id = data.get("telegram_user_id")
    if raw_telegram_user_id is None:
        raw_telegram_user_id = from_id
    try:
        telegram_user_id = validate_telegram_user_id(raw_telegram_user_id)
    except WorkspaceError:
        raise PayloadError("invalid_telegram_user_id") from None

    raw_text = data.get("text")
    if raw_text is None:
        text = ""
    elif isinstance(raw_text, str):
        text = raw_text
    else:
        raise PayloadError("invalid_text")
    attachments = _parse_attachments(data.get("attachments"))
    if not text.strip() and not attachments and callback_query is None:
        raise PayloadError("invalid_text")

    raw_update = data.get("raw_update")
    if not isinstance(raw_update, dict):
        raise PayloadError("invalid_raw_update")

    reply_to = _parse_reply_to(data.get("reply_to"))

    return IncomingMessage(
        profile=profile,
        chat_id=chat_id,
        chat_type=chat_type,
        from_id=from_id,
        message_id=message_id,
        text=text,
        raw_update=raw_update,
        telegram_user_id=telegram_user_id,
        message_thread_id=message_thread_id,
        attachments=attachments,
        reply_to=reply_to,
        callback_query=callback_query,
    )


def _require_int(value: Any, reason: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PayloadError(reason)
    return value


def _parse_optional_thread_id(value: Any) -> int | None:
    """Validate the optional Telegram ``message_thread_id`` (forum topic id)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PayloadError("invalid_message_thread_id")
    return value


def _parse_attachments(raw: Any) -> tuple[Attachment, ...]:
    """Validate the optional ``attachments`` list (images and documents from Telegram)."""
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_ATTACHMENTS:
        raise PayloadError("invalid_attachments")
    parsed: list[Attachment] = []
    for item in raw:
        if not isinstance(item, dict):
            raise PayloadError("invalid_attachments")
        kind = item.get("kind")
        file_id = item.get("file_id")
        if (
            not isinstance(kind, str)
            or kind not in ATTACHMENT_KINDS
            or not isinstance(file_id, str)
            or not file_id
        ):
            raise PayloadError("invalid_attachments")
        parsed.append(
            Attachment(
                kind=kind,
                file_id=file_id,
                file_unique_id=_optional_text(item.get("file_unique_id")),
                width=_optional_positive_int(item.get("width")),
                height=_optional_positive_int(item.get("height")),
                file_name=_optional_text(item.get("file_name")),
                mime_type=_optional_text(item.get("mime_type")),
                file_size=_optional_positive_int(item.get("file_size")),
                category=_optional_category(item.get("category")),
                extension=_optional_extension(item.get("extension")),
            )
        )
    return tuple(parsed)


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise PayloadError("invalid_attachments")
    return value


def _optional_category(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in ATTACHMENT_CATEGORIES:
        raise PayloadError("invalid_attachments")
    return value


def _optional_extension(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PayloadError("invalid_attachments")
    normalized = value.strip().lower()
    if not normalized:
        raise PayloadError("invalid_attachments")
    if not normalized.startswith("."):
        normalized = "." + normalized
    if len(normalized) > 11 or not normalized[1:].isalnum():
        raise PayloadError("invalid_attachments")
    return normalized


def _optional_positive_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PayloadError("invalid_attachments")
    return value


def _parse_reply_to(raw: Any) -> ReplyContext | None:
    """Validate the optional ``reply_to`` context; absent or malformed means none.

    Reply context is non-essential reference metadata, so a malformed object
    never discards the user's message. Nested replies are never followed.
    """
    if not isinstance(raw, dict):
        return None
    message_id = raw.get("message_id")
    if isinstance(message_id, bool) or not isinstance(message_id, int) or message_id <= 0:
        return None
    from_is_bot = raw.get("from_is_bot", False)
    if not isinstance(from_is_bot, bool):
        return None
    source = raw.get("source")
    if not isinstance(source, str) or source not in REPLY_SOURCES:
        return None
    text = raw.get("text")
    if not isinstance(text, str):
        return None
    media = raw.get("media")
    if media is not None:
        if not isinstance(media, str) or not media.strip():
            return None
        media = media.strip()
    text = truncate_reply_text(text.strip())
    if not text and not media:
        return None
    return ReplyContext(
        message_id=message_id,
        from_is_bot=from_is_bot,
        source=source,
        text=text,
        media=media,
    )


def _parse_callback_query(raw: Any, raw_update: Any) -> CallbackQueryContext | None:
    """Parse an optional inline-button callback_query object from the v=1 payload."""
    source = raw if isinstance(raw, dict) else None
    if source is None and isinstance(raw_update, dict):
        maybe = raw_update.get("callback_query")
        if isinstance(maybe, dict):
            source = maybe
    if source is None:
        return None
    cb_id = source.get("callback_query_id") or source.get("id")
    cb_data = source.get("data")
    if not isinstance(cb_id, str) or not cb_id.strip():
        raise PayloadError("invalid_callback_query")
    if not isinstance(cb_data, str) or not cb_data.strip():
        raise PayloadError("invalid_callback_query")
    msg_id = source.get("message_id")
    if msg_id is None and isinstance(source.get("message"), dict):
        msg_id = source["message"].get("message_id")
    if msg_id is not None and (isinstance(msg_id, bool) or not isinstance(msg_id, int) or msg_id <= 0):
        msg_id = None
    return CallbackQueryContext(
        callback_query_id=cb_id.strip(),
        data=cb_data.strip(),
        message_id=msg_id,
    )
