"""Active Hermes session ids per chat and recovery after paused sessions.

The base transcript id for a (profile, chat) pair is
``harpy-<profile>-<chat_id>`` (plus ``-t<message_thread_id>`` for forum topic
messages). When Hermes pauses a session with
``unknown_execution`` after a restart mid-turn, the worker continues the
conversation on a new session id (forking the transcript when Hermes supports
it, or starting a fresh session as a fallback) and remembers the override so
later messages and worker restarts stay on the recovered session.

The mapping is persisted as JSON in a best-effort host state file. Only
session ids are stored, never message text or credentials; read/write failures
degrade to an in-memory mapping without failing message processing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from pathlib import Path
from typing import Union

from worker.profiles import session_id_for

logger = logging.getLogger("worker.sessions")

DEFAULT_SESSION_STATE_PATH = "/state/hermes-sessions.json"
RECOVERY_SUFFIX_LENGTH = 12

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,256}$")
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,256}$")


class SessionRegistry:
    """Tracks the active session id for each chat, with persisted overrides."""

    def __init__(
        self, state_path: Union[str, os.PathLike[str], None] = None
    ) -> None:
        self._state_path = Path(state_path) if state_path else None
        self._runs_path = (
            self._state_path.with_name(f"{self._state_path.name}.runs.json")
            if self._state_path is not None
            else None
        )
        self._lock = threading.Lock()
        self._sessions: dict[str, str] = {}
        self._last_runs: dict[str, str] = {}
        self._persistence_warned = False
        self._load()
        self._load_runs()

    def current(
        self, profile: str, chat_id: int, message_thread_id: int | None = None
    ) -> str:
        """Return the active session id for the chat/topic (base id by default)."""
        base = session_id_for(profile, chat_id, message_thread_id)
        with self._lock:
            return self._sessions.get(base, base)

    def new_recovery_id(
        self, profile: str, chat_id: int, message_thread_id: int | None = None
    ) -> str:
        """Return a fresh, unused session id derived from the chat/topic base id."""
        base = session_id_for(profile, chat_id, message_thread_id)
        return f"{base}-r{uuid.uuid4().hex[:RECOVERY_SUFFIX_LENGTH]}"

    def activate(
        self,
        profile: str,
        chat_id: int,
        session_id: str,
        message_thread_id: int | None = None,
    ) -> None:
        """Remember ``session_id`` as the active session for the chat/topic."""
        base = session_id_for(profile, chat_id, message_thread_id)
        with self._lock:
            if self._sessions.get(base) == session_id:
                return
            self._sessions[base] = session_id
            self._persist_locked()

    def last_run_id(self, session_id: str) -> str | None:
        """Return the most recent in-flight run id recorded for ``session_id``."""
        with self._lock:
            return self._last_runs.get(session_id)

    def record_run(self, session_id: str, run_id: str) -> None:
        """Record an active run id for ``session_id`` so restarts can detect unknown heads."""
        if not isinstance(session_id, str) or not isinstance(run_id, str):
            return
        if not _SESSION_ID_RE.fullmatch(session_id) or not _RUN_ID_RE.fullmatch(run_id):
            return
        with self._lock:
            if self._last_runs.get(session_id) == run_id:
                return
            self._last_runs[session_id] = run_id
            self._persist_runs_locked()

    def clear_run(self, session_id: str, run_id: str | None = None) -> None:
        """Clear the recorded active run id once the run reaches a terminal state."""
        with self._lock:
            current = self._last_runs.get(session_id)
            if current is None:
                return
            if run_id is not None and current != run_id:
                return
            self._last_runs.pop(session_id, None)
            self._persist_runs_locked()

    def _load(self) -> None:
        if self._state_path is None:
            return
        try:
            raw = self._state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError as exc:
            self._warn_persistence(type(exc).__name__)
            return
        try:
            data = json.loads(raw)
        except ValueError:
            logger.warning("session_state_invalid action=ignore")
            return
        if not isinstance(data, dict):
            logger.warning("session_state_invalid action=ignore")
            return
        loaded: dict[str, str] = {}
        for base, session_id in data.items():
            if not isinstance(base, str) or not isinstance(session_id, str):
                continue
            if not _SESSION_ID_RE.fullmatch(base):
                continue
            if not session_id.startswith(f"{base}-r"):
                continue
            if not _SESSION_ID_RE.fullmatch(session_id):
                continue
            loaded[base] = session_id
        if not loaded:
            return
        with self._lock:
            self._sessions.update(loaded)

    def _load_runs(self) -> None:
        if self._runs_path is None:
            return
        try:
            raw = self._runs_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except OSError:
            return
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        loaded: dict[str, str] = {}
        for sid, rid in data.items():
            if (
                isinstance(sid, str)
                and isinstance(rid, str)
                and _SESSION_ID_RE.fullmatch(sid)
                and _RUN_ID_RE.fullmatch(rid)
            ):
                loaded[sid] = rid
        if loaded:
            with self._lock:
                self._last_runs.update(loaded)

    def _persist_locked(self) -> None:
        if self._state_path is None:
            return
        payload = json.dumps(self._sessions, sort_keys=True) + "\n"
        tmp_path = self._state_path.with_name(f"{self._state_path.name}.tmp")
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self._state_path)
        except OSError as exc:
            self._warn_persistence(type(exc).__name__)

    def _persist_runs_locked(self) -> None:
        if self._runs_path is None:
            return
        payload = json.dumps(self._last_runs, sort_keys=True) + "\n"
        tmp_path = self._runs_path.with_name(f"{self._runs_path.name}.tmp")
        try:
            self._runs_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(payload, encoding="utf-8")
            os.replace(tmp_path, self._runs_path)
        except OSError:
            pass

    def _warn_persistence(self, error_type: str) -> None:
        if not self._persistence_warned:
            self._persistence_warned = True
            logger.warning("session_state_unavailable error_type=%s", error_type)
