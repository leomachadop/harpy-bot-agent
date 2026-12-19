"""Minimal Telegram Bot API client (sendChatAction + sendMessage).

Privacy: the bot token is part of every request URL, so it is never included
in exception messages, logs or return values. HTTP client logs are silenced
by ``worker.logging_setup``.
"""

from __future__ import annotations

import time
from typing import Any, Callable

import httpx

TELEGRAM_MAX_MESSAGE_LENGTH = 4096
TELEGRAM_MAX_TOPIC_NAME_LENGTH = 128
DEFAULT_API_BASE = "https://api.telegram.org"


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
        for attempt in range(self._max_retries + 1):
            try:
                response = self._client.post(self._url(method), json=payload)
            except httpx.TimeoutException:
                raise TelegramError("telegram request timed out") from None
            except httpx.HTTPError as exc:
                raise TelegramError(f"telegram request failed: {type(exc).__name__}") from None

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
        """Send ``text`` (split when needed) and return the number of chunks sent.

        ``message_thread_id`` targets a forum topic; it is omitted when ``None``
        so private chats, regular groups and the forum General topic keep
        replying to the main chat history.
        """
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
