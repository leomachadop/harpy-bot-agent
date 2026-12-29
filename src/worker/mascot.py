"""Best-effort mascot state publisher.

The worker records the mascot's current state (``sleep``, ``wake``, ``idle``,
``listen``, ``think``, ``speak``, ``finance``, ``celebrate`` or ``error``) and
profile in a small JSON file under the worker state directory. A local page
or dashboard widget can poll that file and drive the animated component in
``mascot/harpy-mascot.js``.

Privacy: the file only ever contains the state, the profile name, the event
label and a timestamp — never message text, chat/user ids or tokens. Writes
are atomic (temp file + rename) and failures are swallowed: the mascot must
never break message processing.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger("worker.mascot")

DEFAULT_MASCOT_STATE_PATH = "/state/mascot-state.json"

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
MASCOT_PROFILES: tuple[str, ...] = ("admin", "partner", "casa", "guest")

# Backend event -> mascot state. Mirrors HARPY_EVENT_STATES in
# mascot/harpy-mascot.js; keep the two in sync.
EVENT_STATES: dict[str, str] = {
    "pc_off": "sleep",
    "worker_stopped": "sleep",
    "shutdown_requested": "sleep",
    "pc_on": "wake",
    "power_on_requested": "wake",
    "worker_started": "wake",
    "boot_complete": "idle",
    "message_received": "listen",
    "audio_received": "listen",
    "model_started": "think",
    "tool_started": "think",
    "reply_sending": "speak",
    "transcribing": "speak",
    "aerie_workflow": "finance",
    "finance_review": "finance",
    "task_done": "celebrate",
    "caixinha_complete": "celebrate",
    "turn_failed": "error",
    "poison_pill": "error",
}


def state_for_event(event: str) -> str:
    """Return the mascot state for a backend event (``idle`` if unknown)."""
    return EVENT_STATES.get(event, "idle")


class MascotStateStore:
    """Atomically publish the current mascot state to a JSON file."""

    def __init__(self, path: str | Path = DEFAULT_MASCOT_STATE_PATH) -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._warned = False
        self._current: dict[str, Any] = {
            "state": "sleep",
            "profile": "admin",
            "event": "init",
            "updated_at": 0,
        }

    @property
    def current(self) -> dict[str, Any]:
        return dict(self._current)

    def publish(
        self,
        state: str,
        *,
        profile: str | None = None,
        event: str | None = None,
    ) -> dict[str, Any]:
        """Record ``state`` (invalid values fall back to ``idle``)."""
        if state not in MASCOT_STATES:
            state = "idle"
        if profile is not None and profile not in MASCOT_PROFILES:
            profile = None
        with self._lock:
            self._current = {
                "state": state,
                "profile": profile or self._current["profile"],
                "event": event or state,
                "updated_at": int(time.time()),
            }
            snapshot = dict(self._current)
            self._write_locked(snapshot)
        return snapshot

    def apply_event(self, event: str, *, profile: str | None = None) -> dict[str, Any]:
        return self.publish(state_for_event(event), profile=profile, event=event)

    def _write_locked(self, snapshot: dict[str, Any]) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(self._path.suffix + ".tmp")
            tmp.write_text(json.dumps(snapshot) + "\n", encoding="utf-8")
            os.replace(tmp, self._path)
        except OSError as exc:
            if not self._warned:
                self._warned = True
                logger.warning(
                    "mascot_state_unavailable error_type=%s", type(exc).__name__
                )
