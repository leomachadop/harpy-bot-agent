"""Minimal Telegram Bot API client (chat actions, text, photos and documents).

Hermes replies may contain ``MEDIA:<path_or_url>`` directive lines. Those lines
are removed from the reply text and each media item is delivered with
``sendPhoto`` / ``sendDocument`` (multipart/form-data for local files, JSON URL
fields for remote media). Local files that do not exist or are unreadable fall
back to plain text so the reply is never lost.

Privacy: the bot token is part of every request URL, so it is never included
in exception messages, logs or return values. HTTP client logs are silenced
by ``worker.logging_setup``.
"""

from __future__ import annotations

import mimetypes
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_MAX_CAPTION_LENGTH = 1024
TELEGRAM_MAX_PHOTO_BYTES = 10 * 1024 * 1024
TELEGRAM_MAX_TOPIC_NAME_LENGTH = 128
DEFAULT_API_BASE = "https://api.telegram.org"

_MEDIA_LINE_PREFIX = "MEDIA:"
_PHOTO_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_PHOTO_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


class TelegramError(Exception):
    """Telegram API failure carrying only a safe message and optional HTTP status."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def utf16_length(text: str) -> int:
    """Length in UTF-16 code units, which is how Telegram counts message size."""
    return len(text.encode("utf-16-le")) // 2


def split_message(text: str, limit: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> list[str]:
    """Split ``text`` into chunks of at most ``limit`` UTF-16 code units.

    Prefers paragraph/newline boundaries, then spaces, and only hard-cuts when
    no reasonable boundary exists. The split separators are consumed, so no
    content is duplicated or lost.
    """
    if limit < 2:
        raise ValueError("limit must be at least 2")
    if not text:
        return []
    if utf16_length(text) <= limit:
        return [text]

    chunks: list[str] = []
    rest = text
    while rest:
        if utf16_length(rest) <= limit:
            if rest.strip():
                chunks.append(rest)
            break

        units = 0
        max_idx = 0
        for idx, char in enumerate(rest):
            char_units = 2 if ord(char) > 0xFFFF else 1
            if units + char_units > limit:
                break
            units += char_units
            max_idx = idx + 1

        window = rest[:max_idx]
        cut = -1
        sep_len = 0
        for separator in ("\n\n", "\n", " "):
            pos = window.rfind(separator)
            if pos > 0 and pos >= max_idx // 3:
                cut = pos
                sep_len = len(separator)
                break

        if cut <= 0:
            chunk = window
            rest = rest[max_idx:]
        else:
            chunk = rest[:cut]
            rest = rest[cut + sep_len:]

        if chunk.strip():
            chunks.append(chunk)

    return chunks


def _parse_media_lines(reply: str) -> tuple[list[tuple[bool, str]], bool]:
    """Split ``reply`` into ``(is_media_line, value)`` tokens.

    For media lines the value is the trimmed target after ``MEDIA:``; for text
    lines it is the original line. The second item reports whether any
    ``MEDIA:`` directive line was found so callers can leave plain replies
    untouched.
    """
    tokens: list[tuple[bool, str]] = []
    has_media_line = False
    for line in reply.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(_MEDIA_LINE_PREFIX):
            has_media_line = True
            tokens.append((True, stripped[len(_MEDIA_LINE_PREFIX):].strip()))
        else:
            tokens.append((False, line))
    return tokens, has_media_line


def parse_media_directives(reply: str) -> tuple[str, list[str]]:
    """Return ``(text, media)`` extracted from ``MEDIA:<path_or_url>`` lines.

    Media directive lines are removed from the text; all other lines keep their
    order. A reply without any ``MEDIA:`` line is returned unchanged.
    """
    tokens, has_media_line = _parse_media_lines(reply)
    if not has_media_line:
        return reply, []
    media = [value for is_media, value in tokens if is_media and value]
    text = "\n".join(value for is_media, value in tokens if not is_media).strip()
    return text, media


@dataclass(frozen=True)
class _MediaItem:
    """Resolved media target ready to be sent to Telegram."""

    target: str
    path: Path | None
    as_photo: bool


def _is_remote_url(target: str) -> bool:
    try:
        parsed = urlsplit(target)
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def _url_extension(target: str) -> str:
    try:
        path = urlsplit(target).path
    except ValueError:
        path = target
    return Path(path).suffix.lower()


def _resolve_media(target: str) -> _MediaItem | None:
    """Resolve ``target`` or return ``None`` when a local file is unavailable."""
    if _is_remote_url(target):
        is_image = _url_extension(target) in _PHOTO_EXTENSIONS
        return _MediaItem(target=target, path=None, as_photo=is_image)

    path = Path(target)
    try:
        if not path.is_file() or not os.access(path, os.R_OK):
            return None
        size = path.stat().st_size
    except OSError:
        return None
    suffix = path.suffix.lower()
    as_photo = suffix in _PHOTO_EXTENSIONS and size <= TELEGRAM_MAX_PHOTO_BYTES
    return _MediaItem(target=target, path=path, as_photo=as_photo)


class TelegramClient:
    """Synchronous Telegram Bot API client with rate-limit handling."""

    def __init__(
        self,
        bot_token: str,
        *,
        api_base: str = DEFAULT_API_BASE,
        timeout_seconds: float = 15.0,
        send_interval_seconds: float = 1.0,
        max_retries: int = 3,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._token = bot_token
        self._api_base = api_base.rstrip("/")
        self._send_interval_seconds = max(0.0, send_interval_seconds)
        self._max_retries = max(0, max_retries)
        self._sleep = sleep
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds)),
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def _url(self, method: str) -> str:
        return f"{self._api_base}/bot{self._token}/{method}"

    def _post(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request(method, json_payload=payload)

    def _post_file(
        self,
        method: str,
        form_data: dict[str, str],
        field_name: str,
        file_path: Path,
    ) -> dict[str, Any]:
        return self._request(
            method,
            form_data=form_data,
            file_field=field_name,
            file_path=file_path,
        )

    def _request(
        self,
        method: str,
        *,
        json_payload: dict[str, Any] | None = None,
        form_data: dict[str, str] | None = None,
        file_field: str | None = None,
        file_path: Path | None = None,
    ) -> dict[str, Any]:
        for attempt in range(self._max_retries + 1):
            try:
                if file_path is not None:
                    assert form_data is not None and file_field is not None
                    mime_type = _PHOTO_MIME_TYPES.get(file_path.suffix.lower()) or (
                        mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
                    )
                    with file_path.open("rb") as handle:
                        response = self._client.post(
                            self._url(method),
                            data=form_data,
                            files={file_field: (file_path.name, handle, mime_type)},
                        )
                else:
                    response = self._client.post(self._url(method), json=json_payload)
            except httpx.TimeoutException:
                raise TelegramError("telegram request timed out") from None
            except httpx.HTTPError as exc:
                raise TelegramError(f"telegram request failed: {type(exc).__name__}") from None
            except OSError as exc:
                raise TelegramError(f"could not read media file: {type(exc).__name__}") from None

            if response.status_code == 429 and attempt < self._max_retries:
                self._sleep(_retry_after_seconds(response))
                continue
            if response.status_code != 200:
                raise TelegramError(
                    f"telegram api returned HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            try:
                data = response.json()
            except ValueError:
                raise TelegramError(
                    "telegram returned invalid JSON", status_code=response.status_code
                ) from None
            if isinstance(data, dict) and data.get("ok") is False:
                raise TelegramError("telegram rejected the request", status_code=response.status_code)
            return data if isinstance(data, dict) else {}

        raise TelegramError("telegram api rate limited", status_code=429)

    def send_chat_action(
        self,
        chat_id: int,
        action: str = "typing",
        *,
        message_thread_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "action": action}
        _attach_thread(payload, message_thread_id)
        self._post("sendChatAction", payload)

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
    ) -> int:
        """Send ``text`` (split when needed) and return the number of messages sent.

        ``MEDIA:<path_or_url>`` directive lines are extracted first. A short
        reply (<= 1024 UTF-16 units) with exactly one photo is delivered with
        that text as the photo ``caption``; otherwise the remaining text is
        sent with ``sendMessage`` and each media item follows with
        ``sendPhoto`` or ``sendDocument``. Missing local files fall back to
        plain text lines so the reply is still delivered. The return value
        counts text chunks plus media messages.

        ``message_thread_id`` targets a forum topic; it is omitted when ``None``
        so private chats, regular groups and the forum General topic keep
        replying to the main chat history.
        """
        tokens, has_media_line = _parse_media_lines(text)
        if not has_media_line:
            return self._send_text(chat_id, text, message_thread_id=message_thread_id)

        kept_lines: list[str] = []
        media: list[_MediaItem] = []
        for is_media, value in tokens:
            if not is_media:
                kept_lines.append(value)
                continue
            if not value:
                continue
            item = _resolve_media(value)
            if item is None:
                # Missing/unreadable local file: keep the directive as text.
                kept_lines.append(f"{_MEDIA_LINE_PREFIX}{value}")
            else:
                media.append(item)

        body = "\n".join(kept_lines).strip()
        if not body and not media:
            raise TelegramError("refusing to send an empty message")

        if (
            len(media) == 1
            and media[0].as_photo
            and body
            and utf16_length(body) <= TELEGRAM_MAX_CAPTION_LENGTH
        ):
            self._send_media_item(
                chat_id,
                media[0],
                caption=body,
                message_thread_id=message_thread_id,
            )
            return 1

        sent_chunks = 0
        if body:
            sent_chunks = self._send_text(
                chat_id, body, message_thread_id=message_thread_id
            )
        for index, item in enumerate(media):
            if (body or index > 0) and self._send_interval_seconds > 0:
                self._sleep(self._send_interval_seconds)
            self._send_media_item(
                chat_id, item, caption=None, message_thread_id=message_thread_id
            )
        return sent_chunks + len(media)

    def _send_text(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
    ) -> int:
        chunks = split_message(text)
        if not chunks:
            raise TelegramError("refusing to send an empty message")
        for index, chunk in enumerate(chunks):
            payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": chunk,
                "link_preview_options": {"is_disabled": True},
            }
            _attach_thread(payload, message_thread_id)
            self._post("sendMessage", payload)
            if index < len(chunks) - 1 and self._send_interval_seconds > 0:
                self._sleep(self._send_interval_seconds)
        return len(chunks)

    def send_photo(
        self,
        chat_id: int,
        photo: str | Path,
        *,
        caption: str | None = None,
        message_thread_id: int | None = None,
    ) -> None:
        """Send a local image file (multipart/form-data) or an image URL."""
        self._send_attachment(
            "sendPhoto",
            "photo",
            photo,
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
        )

    def send_document(
        self,
        chat_id: int,
        document: str | Path,
        *,
        caption: str | None = None,
        message_thread_id: int | None = None,
    ) -> None:
        """Send a local file (multipart/form-data) or a URL as a document."""
        self._send_attachment(
            "sendDocument",
            "document",
            document,
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
        )

    def _send_media_item(
        self,
        chat_id: int,
        item: _MediaItem,
        *,
        caption: str | None,
        message_thread_id: int | None,
    ) -> None:
        if item.as_photo:
            self.send_photo(
                chat_id,
                item.path if item.path is not None else item.target,
                caption=caption,
                message_thread_id=message_thread_id,
            )
        else:
            self.send_document(
                chat_id,
                item.path if item.path is not None else item.target,
                caption=caption,
                message_thread_id=message_thread_id,
            )

    def _send_attachment(
        self,
        method: str,
        field_name: str,
        source: str | Path,
        chat_id: int,
        *,
        caption: str | None,
        message_thread_id: int | None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id}
        _attach_thread(payload, message_thread_id)
        if caption:
            payload["caption"] = caption

        if isinstance(source, str) and _is_remote_url(source):
            payload[field_name] = source
            self._post(method, payload)
            return

        path = source if isinstance(source, Path) else Path(source)
        form_data = {key: str(value) for key, value in payload.items()}
        self._post_file(method, form_data, field_name, path)

    def create_forum_topic(self, chat_id: int, name: str) -> int:
        """Create a forum topic with ``createForumTopic`` and return its thread id."""
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name) > TELEGRAM_MAX_TOPIC_NAME_LENGTH
            or any(ch in name for ch in ("\r", "\n", "\x00"))
        ):
            raise ValueError("invalid forum topic name")
        data = self._post("createForumTopic", {"chat_id": chat_id, "name": name})
        result = data.get("result")
        thread_id = result.get("message_thread_id") if isinstance(result, dict) else None
        if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
            raise TelegramError("telegram returned an invalid forum topic")
        return thread_id


def _attach_thread(payload: dict[str, Any], message_thread_id: int | None) -> None:
    """Add ``message_thread_id`` to a Bot API payload when it targets a topic."""
    if message_thread_id is None:
        return
    if (
        isinstance(message_thread_id, bool)
        or not isinstance(message_thread_id, int)
        or message_thread_id <= 0
    ):
        raise ValueError("message_thread_id must be a positive integer")
    payload["message_thread_id"] = message_thread_id


def _retry_after_seconds(response: httpx.Response) -> float:
    try:
        data = response.json()
    except ValueError:
        return 1.0
    parameters = data.get("parameters") if isinstance(data, dict) else None
    retry_after = parameters.get("retry_after") if isinstance(parameters, dict) else None
    if isinstance(retry_after, bool) or not isinstance(retry_after, (int, float)):
        return 1.0
    return float(min(max(retry_after, 0.0), 120.0))
