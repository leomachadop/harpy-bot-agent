"""Minimal Telegram Bot API client (chat actions, text, photos and documents).

Hermes replies may contain ``MEDIA:<path_or_url>`` directive lines (and
``MEDIA_DOC:<path_or_url>`` to force delivery as a document without Telegram
recompression) and inline ``![alt](data:image/<subtype>;base64,<payload>)``
images (or ``MEDIA:`` lines whose target is a ``data:image/...;base64,...``
URI). Those directives are removed from the reply text and each media item is
delivered with ``sendPhoto``/ ``sendDocument`` (multipart/form-data for local files and decoded base64
images, JSON URL fields for remote media). Local files that do not exist or
are unreadable fall back to plain text so the reply is never lost. Invalid
base64 images are replaced by a short notice so the blob never leaks as text.

The client also downloads inbound attachments (``getFile`` + file download)
for the worker to persist untouched in the sender workspace.

Privacy: the bot token is part of every request URL, so it is never included
in exception messages, logs or return values. HTTP client logs are silenced
by ``worker.logging_setup``.
"""

from __future__ import annotations

import base64
import binascii
import logging
import mimetypes
import os
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx

logger = logging.getLogger("worker.telegram")

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_MAX_CAPTION_LENGTH = 1024
TELEGRAM_MAX_PHOTO_BYTES = 10 * 1024 * 1024
TELEGRAM_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
TELEGRAM_MAX_TOPIC_NAME_LENGTH = 128
DEFAULT_API_BASE = "https://api.telegram.org"
DEFAULT_MARKDOWN_TIMEZONE = "America/Sao_Paulo"
LONG_REPLY_THRESHOLD_CHARS = 3800
LONG_REPLY_PREVIEW_CHARS = 600
MARKDOWN_MIME_TYPE = "text/markdown"
_MARKDOWN_LABEL_MAX_CHARS = 40
_SAO_PAULO_FALLBACK_TZ = timezone(timedelta(hours=-3), DEFAULT_MARKDOWN_TIMEZONE)

_MEDIA_LINE_PREFIX = "MEDIA:"
_MEDIA_DOC_LINE_PREFIX = "MEDIA_DOC:"
_PHOTO_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".webp"})
_PHOTO_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}
_DATA_URI_EXTENSIONS = {
    "jpeg": ".jpg",
    "jpg": ".jpg",
    "png": ".png",
    "webp": ".webp",
}
_INLINE_DATA_IMAGE_RE = re.compile(
    r"!\[[^\]]*\]\(\s*(?P<uri>data:image/[^)]*)\s*\)",
    re.IGNORECASE,
)
_DATA_URI_RE = re.compile(
    r"^data:image/(?P<subtype>[a-z0-9.+-]+)\s*;\s*base64\s*,(?P<payload>.*)$",
    re.IGNORECASE | re.DOTALL,
)
_INLINE_SENTINEL_PREFIX = "\x00HARPY_INLINE_MEDIA:"
_INLINE_SENTINEL_RE = re.compile(r"\x00HARPY_INLINE_MEDIA:(\d+)\x00")
INVALID_EMBEDDED_IMAGE_TEXT = "[invalid embedded image]"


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


def _parse_media_lines(reply: str) -> tuple[list[tuple[bool, str, bool]], bool]:
    """Split ``reply`` into ``(is_media, value, as_document)`` tokens.

    ``MEDIA:`` / ``MEDIA_DOC:`` directive lines and inline Markdown data images
    (``![alt](data:image/...;base64,...)``) become media tokens; the remaining
    text lines are returned unchanged. For media tokens the value is the
    trimmed target after the directive (or the data URI of the inline image).
    ``as_document`` is True only for ``MEDIA_DOC:`` lines. The second item
    reports whether any media was found so callers can leave plain replies
    untouched.
    """
    inline_uris: list[str] = []

    def _mark_inline(match: re.Match[str]) -> str:
        inline_uris.append(match.group("uri").strip())
        return f"{_INLINE_SENTINEL_PREFIX}{len(inline_uris) - 1}\x00"

    marked = _INLINE_DATA_IMAGE_RE.sub(_mark_inline, reply)
    tokens: list[tuple[bool, str, bool]] = []
    has_media_line = False
    for line in marked.splitlines():
        stripped = line.lstrip()
        if stripped.startswith(_MEDIA_DOC_LINE_PREFIX):
            has_media_line = True
            value = stripped[len(_MEDIA_DOC_LINE_PREFIX):].strip()
            tokens.append((True, value, True))
            continue
        if stripped.startswith(_MEDIA_LINE_PREFIX):
            has_media_line = True
            value = stripped[len(_MEDIA_LINE_PREFIX):].strip()
            tokens.append((True, value, False))
            continue
        if not inline_uris:
            tokens.append((False, line, False))
            continue
        sentinel_matches = list(_INLINE_SENTINEL_RE.finditer(line))
        if not sentinel_matches:
            tokens.append((False, line, False))
            continue
        has_media_line = True
        for sentinel_match in sentinel_matches:
            tokens.append((True, inline_uris[int(sentinel_match.group(1))], False))
        line_text = _INLINE_SENTINEL_RE.sub("", line)
        line_text = re.sub(r"[ \t]{2,}", " ", line_text).strip()
        if line_text:
            tokens.append((False, line_text, False))
    return tokens, has_media_line


def parse_media_directives(reply: str) -> tuple[str, list[str]]:
    """Return ``(text, media)`` extracted from a reply.

    Extracts ``MEDIA:<path_or_url>`` / ``MEDIA_DOC:<path_or_url>`` lines and
    inline Markdown base64 images (``![alt](data:image/...;base64,...)``, also
    accepted after ``MEDIA:``). Media is removed from the text; all other
    lines keep their order. A reply without any media is returned unchanged.
    """
    tokens, has_media = _parse_media_lines(reply)
    if not has_media:
        return reply, []
    media = [value for is_media, value, _ in tokens if is_media and value]
    text = "\n".join(value for is_media, value, _ in tokens if not is_media).strip()
    return text, media


@dataclass(frozen=True)
class _MediaItem:
    """Resolved media target ready to be sent to Telegram."""

    target: str
    path: Path | None
    as_photo: bool
    data: bytes | None = None
    filename: str | None = None
    mime_type: str | None = None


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


def _is_data_uri(target: str) -> bool:
    return target.strip().lower().startswith("data:")


def _decode_data_uri(target: str) -> tuple[bytes, str] | None:
    """Decode a ``data:image/<subtype>;base64,<payload>`` URI.

    Returns ``(data, suffix)`` where ``suffix`` is derived from the image
    subtype, or ``None`` when the URI or its base64 payload is invalid.
    Whitespace and line breaks inside the payload are ignored.
    """
    match = _DATA_URI_RE.match(target.strip())
    if match is None:
        return None
    suffix = _DATA_URI_EXTENSIONS.get(match.group("subtype").lower())
    if suffix is None:
        return None
    payload = re.sub(r"\s+", "", match.group("payload"))
    if not payload:
        return None
    try:
        data = base64.b64decode(payload, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not data:
        return None
    return data, suffix


def _resolve_media(target: str, *, as_document: bool = False) -> _MediaItem | None:
    """Resolve ``target`` or return ``None`` when it cannot be delivered."""
    if _is_data_uri(target):
        decoded = _decode_data_uri(target)
        if decoded is None:
            return None
        data, suffix = decoded
        filename = f"image{suffix}"
        return _MediaItem(
            target=filename,
            path=None,
            as_photo=len(data) <= TELEGRAM_MAX_PHOTO_BYTES and not as_document,
            data=data,
            filename=filename,
            mime_type=_PHOTO_MIME_TYPES[suffix],
        )

    if _is_remote_url(target):
        is_image = _url_extension(target) in _PHOTO_EXTENSIONS and not as_document
        return _MediaItem(target=target, path=None, as_photo=is_image)

    path = Path(target)
    try:
        if not path.is_file() or not os.access(path, os.R_OK):
            return None
        size = path.stat().st_size
    except OSError:
        return None
    suffix = path.suffix.lower()
    as_photo = (
        suffix in _PHOTO_EXTENSIONS
        and size <= TELEGRAM_MAX_PHOTO_BYTES
        and not as_document
    )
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
        long_reply_threshold_chars: int = LONG_REPLY_THRESHOLD_CHARS,
        timezone_name: str | None = None,
        clock: Callable[[], datetime] | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if (
            isinstance(long_reply_threshold_chars, bool)
            or not isinstance(long_reply_threshold_chars, int)
            or long_reply_threshold_chars < 1
        ):
            raise ValueError("long_reply_threshold_chars must be a positive integer")
        self._token = bot_token
        self._api_base = api_base.rstrip("/")
        self._send_interval_seconds = max(0.0, send_interval_seconds)
        self._max_retries = max(0, max_retries)
        self._long_reply_threshold_chars = long_reply_threshold_chars
        self._timezone = _resolve_markdown_timezone(timezone_name)
        self._clock = clock or (lambda: datetime.now(timezone.utc))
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
        file_bytes: bytes | None = None,
        file_name: str | None = None,
        file_mime: str | None = None,
    ) -> dict[str, Any]:
        for attempt in range(self._max_retries + 1):
            try:
                if file_path is not None or file_bytes is not None:
                    assert form_data is not None and file_field is not None
                    if file_path is not None:
                        mime_type = _PHOTO_MIME_TYPES.get(file_path.suffix.lower()) or (
                            mimetypes.guess_type(file_path.name)[0]
                            or "application/octet-stream"
                        )
                        with file_path.open("rb") as handle:
                            response = self._client.post(
                                self._url(method),
                                data=form_data,
                                files={file_field: (file_path.name, handle, mime_type)},
                            )
                    else:
                        assert file_bytes is not None
                        name = file_name or f"{file_field}.bin"
                        mime_type = file_mime or (
                            mimetypes.guess_type(name)[0] or "application/octet-stream"
                        )
                        response = self._client.post(
                            self._url(method),
                            data=form_data,
                            files={file_field: (name, file_bytes, mime_type)},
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

    def get_file(self, file_id: str) -> dict[str, Any]:
        """Call ``getFile`` and return the Telegram file metadata."""
        if not isinstance(file_id, str) or not file_id.strip():
            raise TelegramError("invalid file_id")
        data = self._post("getFile", {"file_id": file_id})
        result = data.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            raise TelegramError("telegram returned no file path")
        return result

    def download_file(
        self,
        file_path: str,
        destination: Path,
        *,
        max_bytes: int = TELEGRAM_MAX_DOWNLOAD_BYTES,
    ) -> int:
        """Download a ``getFile`` path to ``destination`` and return its size.

        The Telegram bot token is part of the download URL, so it is never
        included in error messages. Raises :class:`TelegramError` when the
        file cannot be fetched or exceeds ``max_bytes``.
        """
        if not isinstance(file_path, str) or not file_path or ".." in Path(file_path).parts:
            raise TelegramError("invalid telegram file path")
        url = f"{self._api_base}/file/bot{self._token}/{file_path.lstrip('/')}"
        for attempt in range(self._max_retries + 1):
            try:
                with self._client.stream("GET", url) as response:
                    if response.status_code == 429 and attempt < self._max_retries:
                        response.read()
                        self._sleep(_retry_after_seconds(response))
                        continue
                    if response.status_code != 200:
                        response.read()
                        raise TelegramError(
                            f"telegram file download returned HTTP {response.status_code}",
                            status_code=response.status_code,
                        )
                    total = 0
                    with destination.open("wb") as handle:
                        for chunk in response.iter_bytes():
                            if not chunk:
                                continue
                            total += len(chunk)
                            if total > max_bytes:
                                raise TelegramError("telegram file exceeds size limit")
                            handle.write(chunk)
                    return total
            except httpx.TimeoutException:
                raise TelegramError("telegram request timed out") from None
            except httpx.HTTPError as exc:
                raise TelegramError(f"telegram request failed: {type(exc).__name__}") from None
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
        reply_to_message_id: int | None = None,
        topic_label: str | None = None,
    ) -> int:
        """Send ``text`` and return the number of Telegram messages sent.

        Replies whose body exceeds the long-reply threshold (default 3800
        UTF-16 units, or the Telegram 4096 limit) are delivered as a UTF-8
        Markdown document (``harpy-<topic|general>-YYYYMMDD-HHMMSS.md``) with
        a short plain-text caption; if ``sendDocument`` fails the original
        text falls back to chunked ``sendMessage`` calls so nothing is lost.

        ``MEDIA:<path_or_url>`` directive lines and inline Markdown base64
        images (``![alt](data:image/...;base64,...)``) are extracted first. A
        short reply (<= 1024 UTF-16 units) with exactly one photo is delivered
        with that text as the photo ``caption``; otherwise the remaining text
        is sent as text (or as the Markdown document when long) and each media
        item follows with ``sendPhoto`` or ``sendDocument``. Missing local
        files fall back to plain text lines so the reply is still delivered;
        invalid base64 images are replaced by a short notice and never sent as
        text. The return value counts delivered messages.

        ``message_thread_id`` targets a forum topic; it is omitted when ``None``
        so private chats, regular groups and the forum General topic keep
        replying to the main chat history. ``reply_to_message_id`` and
        ``topic_label`` (readable topic name/role used only in the Markdown
        filename) are optional and omitted when ``None``.
        """
        tokens, has_media_line = _parse_media_lines(text)
        if not has_media_line:
            return self._send_text(
                chat_id,
                text,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                topic_label=topic_label,
            )

        kept_lines: list[str] = []
        media: list[_MediaItem] = []
        for is_media, value, as_document in tokens:
            if not is_media:
                kept_lines.append(value)
                continue
            if not value:
                continue
            item = _resolve_media(value, as_document=as_document)
            if item is None:
                if _is_data_uri(value):
                    # Never echo the base64 blob back as chat text.
                    logger.warning("embedded_image_invalid")
                    kept_lines.append(INVALID_EMBEDDED_IMAGE_TEXT)
                else:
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
            and not self._exceeds_long_text_limit(body)
        ):
            self._send_media_item(
                chat_id,
                media[0],
                caption=body,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )
            return 1

        sent_chunks = 0
        if body:
            sent_chunks = self._send_text(
                chat_id,
                body,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                topic_label=topic_label,
            )
        for index, item in enumerate(media):
            if (body or index > 0) and self._send_interval_seconds > 0:
                self._sleep(self._send_interval_seconds)
            self._send_media_item(
                chat_id,
                item,
                caption=None,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )
        return sent_chunks + len(media)

    def _exceeds_long_text_limit(self, text: str) -> bool:
        """True when the body exceeds the configured threshold or the 4096 limit."""
        if utf16_length(text) > self._long_reply_threshold_chars:
            return True
        # Plain text is sent without parse_mode, so the final formatted payload
        # equals the body; the check still guards any future formatted variant.
        return utf16_length(_format_telegram_text(text)) > TELEGRAM_MAX_MESSAGE_LENGTH

    def _send_text(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        topic_label: str | None = None,
    ) -> int:
        if self._exceeds_long_text_limit(text):
            return self._send_long_text_document(
                chat_id,
                text,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
                topic_label=topic_label,
            )
        return self._send_text_chunks(
            chat_id,
            text,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
        )

    def _send_text_chunks(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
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
            _attach_reply_to(payload, reply_to_message_id)
            self._post("sendMessage", payload)
            if index < len(chunks) - 1 and self._send_interval_seconds > 0:
                self._sleep(self._send_interval_seconds)
        return len(chunks)

    def _send_long_text_document(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
        topic_label: str | None = None,
    ) -> int:
        filename = self._markdown_document_name(
            message_thread_id=message_thread_id, topic_label=topic_label
        )
        data = text.encode("utf-8")
        caption = _build_markdown_caption(text, filename)
        try:
            self._send_attachment_bytes(
                "sendDocument",
                "document",
                data,
                filename,
                MARKDOWN_MIME_TYPE,
                chat_id,
                caption=caption,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )
            return 1
        except TelegramError as exc:
            logger.warning(
                "long_reply_document_failed error_type=%s status_code=%s",
                type(exc).__name__,
                exc.status_code,
            )
            return self._send_text_chunks(
                chat_id,
                text,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )

    def _markdown_document_name(
        self,
        *,
        message_thread_id: int | None,
        topic_label: str | None = None,
    ) -> str:
        label = _slugify_label(topic_label)
        if not label:
            label = (
                f"topico-{message_thread_id}"
                if message_thread_id is not None
                else "general"
            )
        current = self._clock()
        if current.tzinfo is None:
            current = current.replace(tzinfo=self._timezone)
        else:
            current = current.astimezone(self._timezone)
        return f"harpy-{label}-{current.strftime('%Y%m%d-%H%M%S')}.md"

    def send_photo(
        self,
        chat_id: int,
        photo: str | Path,
        *,
        caption: str | None = None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        """Send a local image file (multipart/form-data) or an image URL."""
        self._send_attachment(
            "sendPhoto",
            "photo",
            photo,
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
        )

    def send_document(
        self,
        chat_id: int,
        document: str | Path,
        *,
        caption: str | None = None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> None:
        """Send a local file (multipart/form-data) or a URL as a document."""
        self._send_attachment(
            "sendDocument",
            "document",
            document,
            chat_id,
            caption=caption,
            message_thread_id=message_thread_id,
            reply_to_message_id=reply_to_message_id,
        )

    def _send_media_item(
        self,
        chat_id: int,
        item: _MediaItem,
        *,
        caption: str | None,
        message_thread_id: int | None,
        reply_to_message_id: int | None = None,
    ) -> None:
        if item.data is not None:
            if item.as_photo:
                method, field_name = "sendPhoto", "photo"
            else:
                method, field_name = "sendDocument", "document"
            self._send_attachment_bytes(
                method,
                field_name,
                item.data,
                item.filename or f"{field_name}.bin",
                item.mime_type or "application/octet-stream",
                chat_id,
                caption=caption,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )
        elif item.as_photo:
            self.send_photo(
                chat_id,
                item.path if item.path is not None else item.target,
                caption=caption,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )
        else:
            self.send_document(
                chat_id,
                item.path if item.path is not None else item.target,
                caption=caption,
                message_thread_id=message_thread_id,
                reply_to_message_id=reply_to_message_id,
            )

    def _send_attachment_bytes(
        self,
        method: str,
        field_name: str,
        data: bytes,
        filename: str,
        mime_type: str,
        chat_id: int,
        *,
        caption: str | None,
        message_thread_id: int | None,
        reply_to_message_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id}
        _attach_thread(payload, message_thread_id)
        _attach_reply_to(payload, reply_to_message_id)
        if caption:
            payload["caption"] = caption
        form_data = {key: str(value) for key, value in payload.items()}
        self._request(
            method,
            form_data=form_data,
            file_field=field_name,
            file_bytes=data,
            file_name=filename,
            file_mime=mime_type,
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
        reply_to_message_id: int | None = None,
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id}
        _attach_thread(payload, message_thread_id)
        _attach_reply_to(payload, reply_to_message_id)
        if caption:
            payload["caption"] = caption

        if isinstance(source, str) and _is_remote_url(source):
            payload[field_name] = source
            self._post(method, payload)
            return

        path = source if isinstance(source, Path) else Path(source)
        form_data = {key: str(value) for key, value in payload.items()}
        self._post_file(method, form_data, field_name, path)


    def send_formatted_message(
        self,
        chat_id: int,
        html_text: str,
        *,
        plain_fallback: str,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int | None:
        """Send an HTML-formatted mission notification, falling back to plain text on error.

        Scoped strictly to mission notifications so regular bot replies stay plain text.
        Returns the Telegram message_id of the sent message when available.
        """
        html_body = _truncate_for_telegram(html_text)
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": html_body,
            "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        _attach_thread(payload, message_thread_id)
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        try:
            result = self._post("sendMessage", payload)
            return _extract_message_id(result)
        except TelegramError:
            logger.warning("telegram_html_send_failed fallback=plain_text")

        plain_body = _truncate_for_telegram(plain_fallback)
        fallback_payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": plain_body,
            "link_preview_options": {"is_disabled": True},
        }
        _attach_thread(fallback_payload, message_thread_id)
        if reply_markup is not None:
            fallback_payload["reply_markup"] = reply_markup
        result = self._post("sendMessage", fallback_payload)
        return _extract_message_id(result)

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        *,
        show_alert: bool = False,
    ) -> None:
        """Acknowledge an inline-button callback query."""
        payload: dict[str, Any] = {"callback_query_id": callback_query_id}
        if text:
            payload["text"] = text[:200]
        if show_alert:
            payload["show_alert"] = True
        self._post("answerCallbackQuery", payload)

    def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        """Update or remove inline buttons on a previously sent Telegram message."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "message_id": message_id,
            "reply_markup": reply_markup if reply_markup is not None else {"inline_keyboard": []},
        }
        self._post("editMessageReplyMarkup", payload)

    def get_sticker_set(self, name: str) -> dict[str, Any]:
        """Fetch metadata and stickers for a Telegram sticker set by short name."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("sticker set name must be a non-empty string")
        data = self._post("getStickerSet", {"name": name.strip()})
        result = data.get("result")
        if not isinstance(result, dict):
            raise TelegramError("telegram getStickerSet returned invalid result")
        return result

    def send_sticker(
        self,
        chat_id: int,
        sticker: str,
        *,
        message_thread_id: int | None = None,
        disable_notification: bool = True,
    ) -> int | None:
        """Send a sticker to chat_id and return its Telegram message_id."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "sticker": sticker,
        }
        if disable_notification:
            payload["disable_notification"] = True
        _attach_thread(payload, message_thread_id)
        data = self._post("sendSticker", payload)
        return _extract_message_id(data)

    def delete_message(self, chat_id: int, message_id: int) -> None:
        """Delete a previously sent Telegram message."""
        self._post(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
        )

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


def _attach_reply_to(payload: dict[str, Any], reply_to_message_id: int | None) -> None:
    """Add ``reply_to_message_id`` to a Bot API payload when a reply target exists."""
    if reply_to_message_id is None:
        return
    if (
        isinstance(reply_to_message_id, bool)
        or not isinstance(reply_to_message_id, int)
        or reply_to_message_id <= 0
    ):
        raise ValueError("reply_to_message_id must be a positive integer")
    payload["reply_to_message_id"] = reply_to_message_id


def _resolve_markdown_timezone(name: str | None) -> tzinfo:
    """Resolve the Markdown filename timezone: explicit name, ``TZ``, or Sao Paulo."""
    candidate = (name or "").strip()
    if not candidate:
        candidate = (os.environ.get("TZ") or "").strip() or DEFAULT_MARKDOWN_TIMEZONE
    try:
        return ZoneInfo(candidate)
    except Exception:  # noqa: BLE001 - invalid key or missing tzdata
        if candidate == DEFAULT_MARKDOWN_TIMEZONE:
            return _SAO_PAULO_FALLBACK_TZ
        logger.warning("markdown_timezone_unavailable")
        try:
            return ZoneInfo(DEFAULT_MARKDOWN_TIMEZONE)
        except Exception:  # noqa: BLE001 - missing tzdata database
            return _SAO_PAULO_FALLBACK_TZ


def _slugify_label(raw: str | None) -> str:
    """Return a safe lowercase ASCII filename label (``[a-z0-9-]``, max 40 chars)."""
    if not isinstance(raw, str) or not raw.strip():
        return ""
    normalized = unicodedata.normalize("NFKD", raw)
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-")
    slug = slug[:_MARKDOWN_LABEL_MAX_CHARS].strip("-")
    return slug


def _format_telegram_text(text: str) -> str:
    """Return text as sent to Telegram; messages use plain text (no parse_mode)."""
    return text


def _truncate_preview(text: str, *, max_chars: int, max_utf16: int) -> str:
    """Truncate a caption preview by code points and UTF-16 units, adding ``…``."""
    if max_chars <= 0 or max_utf16 <= 0:
        return ""
    if len(text) <= max_chars and utf16_length(text) <= max_utf16:
        return text
    budget = max_utf16 - 1  # reserve one UTF-16 unit for the ellipsis
    kept: list[str] = []
    units = 0
    for char in text:
        if len(kept) >= max_chars - 1:
            break
        char_units = 2 if ord(char) > 0xFFFF else 1
        if units + char_units > budget:
            break
        kept.append(char)
        units += char_units
    return "".join(kept).rstrip() + "…"


def _build_markdown_caption(text: str, filename: str) -> str:
    """Build the plain-text caption: response preview + attached-file notice (<= 1024)."""
    notice = f"Full response attached: {filename}"
    fixed_units = utf16_length(notice) + utf16_length("\n\n")
    max_preview_units = TELEGRAM_MAX_CAPTION_LENGTH - fixed_units
    preview = _truncate_preview(
        text.strip(),
        max_chars=LONG_REPLY_PREVIEW_CHARS,
        max_utf16=max_preview_units,
    )
    if not preview:
        return notice
    return f"{preview}\n\n{notice}"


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


def _extract_message_id(response: dict[str, Any]) -> int | None:
    result = response.get("result")
    if isinstance(result, dict):
        mid = result.get("message_id")
        if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
            return mid
    return None


def _truncate_for_telegram(text: str, limit: int = TELEGRAM_MAX_MESSAGE_LENGTH) -> str:
    if utf16_length(text) <= limit:
        return text
    chunks = split_message(text, limit=limit - 3)
    return (chunks[0] + "...") if chunks else text[: limit - 3] + "..."
