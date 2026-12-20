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
MAX_ATTACHMENTS = 10


class PayloadError(Exception):
    """The SQS message body does not match the v=1 contract."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Attachment:
    """Image attachment metadata forwarded by the webhook producer."""

    kind: str
    file_id: str
    file_unique_id: str | None = None
    width: int | None = None
    height: int | None = None
    file_name: str | None = None
    mime_type: str | None = None
    file_size: int | None = None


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
    message_id = _require_int(data.get("message_id"), "invalid_message_id")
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
    if not text.strip() and not attachments:
        raise PayloadError("invalid_text")

    raw_update = data.get("raw_update")
    if not isinstance(raw_update, dict):
        raise PayloadError("invalid_raw_update")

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
    """Validate the optional ``attachments`` list (images from Telegram)."""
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
            )
        )
    return tuple(parsed)


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise PayloadError("invalid_attachments")
    return value


def _optional_positive_int(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PayloadError("invalid_attachments")
    return value
