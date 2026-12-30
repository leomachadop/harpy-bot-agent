"""Deterministic Telegram mascot video stickers for worker lifecycle events.

Disabled by default when ``MASCOT_STICKER_SET`` is empty. When configured,
sticker ``file_id`` values are resolved at runtime via Telegram's
``getStickerSet`` and cached in memory. Every Telegram call is best-effort and
must never break or delay the main reply path.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from worker.logging_setup import error_status_code

logger = logging.getLogger("worker.mascot")

MASCOT_STATES: tuple[str, ...] = (
    "sleep",
    "wake",
    "idle",
    "listen",
    "think",
    "speak",
    "finance",
    "celebrate",
    "error",
)

STATE_EMOJI_MAP: dict[str, str] = {
    "sleep": "\U0001f634",
    "wake": "\U0001f971",
    "idle": "\U0001f642",
    "listen": "\U0001f442",
    "think": "\U0001f914",
    "speak": "\U0001f4ac",
    "finance": "\U0001f4b0",
    "celebrate": "\U0001f389",
    "error": "\u2753",
}


def _normalize_emoji(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().replace("\ufe0f", "")


_EMOJI_TO_STATE: dict[str, str] = {
    _normalize_emoji(emoji): state for state, emoji in STATE_EMOJI_MAP.items()
}


def map_sticker_set(stickers: list[dict[str, Any]]) -> dict[str, str]:
    """Map Telegram sticker objects from ``getStickerSet`` to mascot states.

    Matches by emoji first so reordered or partial sets work cleanly, then
    falls back to the canonical 9-sticker order for any state not matched by
    emoji.
    """
    mapped: dict[str, str] = {}
    for item in stickers:
        if not isinstance(item, dict):
            continue
        file_id = item.get("file_id")
        if not isinstance(file_id, str) or not file_id.strip():
            continue
        emoji = _normalize_emoji(item.get("emoji"))
        state = _EMOJI_TO_STATE.get(emoji)
        if state and state not in mapped:
            mapped[state] = file_id.strip()

    for idx, state in enumerate(MASCOT_STATES):
        if state in mapped or idx >= len(stickers):
            continue
        item = stickers[idx]
        if not isinstance(item, dict):
            continue
        file_id = item.get("file_id")
        if isinstance(file_id, str) and file_id.strip():
            mapped[state] = file_id.strip()

    return mapped


class ThinkStickerScope:
    """Context manager that sends a temporary ``think`` sticker on slow turns.

    Waits ``delay_seconds`` before sending so fast replies never show a
    sticker. When the scope exits (after the reply is sent, cancelled, or
    failed), any sent ``think`` sticker is deleted best-effort.
    """

    def __init__(
        self,
        mascot: "MascotStickers",
        chat_id: int,
        *,
        message_thread_id: int | None = None,
        delay_seconds: float,
        exit_join_timeout: float = 2.0,
    ) -> None:
        self._mascot = mascot
        self._chat_id = chat_id
        self._message_thread_id = message_thread_id
        self._delay_seconds = max(0.0, delay_seconds)
        self._exit_join_timeout = exit_join_timeout
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._message_id: int | None = None
        self._exited = False

    def __enter__(self) -> "ThinkStickerScope":
        if not self._mascot.enabled:
            return self
        self._thread = threading.Thread(
            target=self._run,
            name="mascot-think-sticker",
            daemon=True,
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._exit_join_timeout)
        with self._lock:
            self._exited = True
            message_id = self._message_id
            self._message_id = None
        if message_id is not None:
            self._mascot._delete_sticker_best_effort(self._chat_id, message_id)
        return False

    def _run(self) -> None:
        if self._stop.wait(self._delay_seconds):
            return
        message_id = self._mascot.send_state(
            "think",
            self._chat_id,
            message_thread_id=self._message_thread_id,
        )
        if message_id is None:
            return
        delete_now = False
        with self._lock:
            if self._exited:
                delete_now = True
            else:
                self._message_id = message_id
        if delete_now:
            self._mascot._delete_sticker_best_effort(self._chat_id, message_id)


class MascotStickers:
    """Resolves, caches, rate-limits, and sends mascot video stickers."""

    def __init__(
        self,
        telegram: Any,
        *,
        sticker_set_name: str = "",
        think_delay_seconds: float = 8.0,
        cooldown_seconds: float = 30.0,
        resolve_retry_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._telegram = telegram
        self._sticker_set_name = sticker_set_name.strip()
        self._think_delay_seconds = max(0.0, float(think_delay_seconds))
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._resolve_retry_seconds = max(0.0, float(resolve_retry_seconds))
        self._clock = clock

        self._lock = threading.Lock()
        self._file_ids: dict[str, str] | None = None
        self._last_resolve_failure: float | None = None
        self._last_sent: dict[tuple[int, int | None, str], float] = {}

    @classmethod
    def from_settings(cls, telegram: Any, settings: Any) -> "MascotStickers":
        return cls(
            telegram,
            sticker_set_name=str(getattr(settings, "mascot_sticker_set", "") or ""),
            think_delay_seconds=float(
                getattr(settings, "mascot_think_delay_seconds", 8.0)
            ),
            cooldown_seconds=float(
                getattr(settings, "mascot_cooldown_seconds", 30.0)
            ),
        )

    @property
    def enabled(self) -> bool:
        return bool(self._sticker_set_name)

    def think_scope(
        self,
        chat_id: int,
        *,
        message_thread_id: int | None = None,
    ) -> ThinkStickerScope:
        return ThinkStickerScope(
            self,
            chat_id,
            message_thread_id=message_thread_id,
            delay_seconds=self._think_delay_seconds,
        )

    def notify_error(
        self,
        chat_id: int,
        *,
        message_thread_id: int | None = None,
    ) -> int | None:
        return self.send_state(
            "error",
            chat_id,
            message_thread_id=message_thread_id,
        )

    def notify_celebrate(
        self,
        chat_id: int,
        *,
        message_thread_id: int | None = None,
    ) -> int | None:
        return self.send_state(
            "celebrate",
            chat_id,
            message_thread_id=message_thread_id,
        )

    def send_state(
        self,
        state: str,
        chat_id: int,
        *,
        message_thread_id: int | None = None,
        respect_cooldown: bool = True,
    ) -> int | None:
        if not self.enabled:
            return None
        file_id = self._resolve_file_id(state)
        if not file_id:
            return None

        key = (chat_id, message_thread_id, state)
        if respect_cooldown and self._cooldown_seconds > 0:
            now = self._clock()
            with self._lock:
                previous = self._last_sent.get(key)
                if previous is not None and (now - previous) < self._cooldown_seconds:
                    return None

        send_fn = getattr(self._telegram, "send_sticker", None)
        if not callable(send_fn):
            return None
        try:
            message_id = send_fn(
                chat_id,
                file_id,
                message_thread_id=message_thread_id,
                disable_notification=True,
            )
        except Exception as exc:  # noqa: BLE001 - sticker failures must never break replies
            logger.warning(
                "mascot_sticker_send_failed state=%s error_type=%s status_code=%s",
                state,
                type(exc).__name__,
                error_status_code(exc),
            )
            return None

        with self._lock:
            self._last_sent[key] = self._clock()
        return message_id if isinstance(message_id, int) else None

    def _resolve_file_id(self, state: str) -> str | None:
        with self._lock:
            if self._file_ids is not None:
                return self._file_ids.get(state)
            now = self._clock()
            if (
                self._last_resolve_failure is not None
                and (now - self._last_resolve_failure) < self._resolve_retry_seconds
            ):
                return None

        get_set = getattr(self._telegram, "get_sticker_set", None)
        if not callable(get_set):
            return None
        try:
            sticker_set = get_set(self._sticker_set_name)
        except Exception as exc:  # noqa: BLE001 - sticker failures must never break replies
            logger.warning(
                "mascot_sticker_set_load_failed error_type=%s status_code=%s",
                type(exc).__name__,
                error_status_code(exc),
            )
            with self._lock:
                self._last_resolve_failure = self._clock()
            return None

        raw_stickers = (
            sticker_set.get("stickers") if isinstance(sticker_set, dict) else None
        )
        mapped = (
            map_sticker_set(raw_stickers) if isinstance(raw_stickers, list) else {}
        )
        with self._lock:
            self._file_ids = mapped
            self._last_resolve_failure = None
        logger.info("mascot_sticker_set_loaded states=%d", len(mapped))
        return mapped.get(state)

    def _delete_sticker_best_effort(self, chat_id: int, message_id: int) -> None:
        delete_fn = getattr(self._telegram, "delete_message", None)
        if not callable(delete_fn):
            return
        try:
            delete_fn(chat_id, message_id)
        except Exception as exc:  # noqa: BLE001 - best-effort cleanup
            logger.warning(
                "mascot_sticker_delete_failed error_type=%s status_code=%s",
                type(exc).__name__,
                error_status_code(exc),
            )
