"""Locked atomic JSON state for mission Telegram notifications, buttons, and groups.

Stores per-profile UI bindings in <workspaces_root>/<profile>/mission_telegram_state.json:
- messages: maps "<chat_id>:<telegram_message_id>" -> mission_id so replying to
  a mission notification invisibly injects replied_mission_id into Hermes context.
- callbacks: maps opaque callback tokens (mcb:<hex>) to mission/action/draft_hash
  so inline Telegram buttons are authorized, bound to the exact pending draft, and idempotent.
- pending_edits: maps "<chat_id>:<thread_id>:<user_id>" to an active "Editar" prompt
  so the owner's next message is routed deterministically to approve_mission_reply with
  edited_text.
- notified_groups: deduplicates consolidated group-completion summaries per group +
  closed member-ID set.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Union

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from worker.config import DEFAULT_WORKSPACES_ROOT, PROFILE_NAMES
from worker.missions import MISSIONS_FILE_MODE, MissionStoreError, utc_now_iso

logger = logging.getLogger("worker.mission_telegram_state")

TELEGRAM_STATE_FILENAME = "mission_telegram_state.json"
TELEGRAM_STATE_VERSION = 1
MAX_TRACKED_MESSAGES = 500
MAX_TRACKED_CALLBACKS = 500
MAX_PENDING_EDITS = 100
MAX_NOTIFIED_GROUPS = 200


def _empty_doc() -> dict[str, Any]:
    return {
        "version": TELEGRAM_STATE_VERSION,
        "messages": {},
        "callbacks": {},
        "pending_edits": {},
        "notified_groups": {},
    }


def _trim_dict(mapping: dict[str, Any], limit: int) -> dict[str, Any]:
    if len(mapping) <= limit:
        return mapping
    keys = list(mapping.keys())[-limit:]
    return {k: mapping[k] for k in keys}


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    text = json.dumps(doc, ensure_ascii=False, indent=2) + "\n"
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, MISSIONS_FILE_MODE)
        except OSError:
            pass
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class MissionTelegramStateStore:
    """Thread-safe and process-safe store for Telegram mission UI state."""

    def __init__(
        self,
        workspaces_root: Union[str, os.PathLike[str]] = DEFAULT_WORKSPACES_ROOT,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._root = Path(workspaces_root)
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def path_for(self, profile: str) -> Path:
        if profile not in PROFILE_NAMES:
            raise MissionStoreError("unknown_profile")
        return self._root / profile / TELEGRAM_STATE_FILENAME

    def _read_doc(self, path: Path) -> dict[str, Any]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return _empty_doc()
        except (OSError, UnicodeDecodeError):
            return _empty_doc()
        try:
            parsed = json.loads(raw)
        except ValueError:
            return _empty_doc()
        if not isinstance(parsed, dict):
            return _empty_doc()
        doc = _empty_doc()
        for key in ("messages", "callbacks", "pending_edits", "notified_groups"):
            val = parsed.get(key)
            if isinstance(val, dict):
                doc[key] = dict(val)
        return doc

    def _modify(self, profile: str, fn: Callable[[dict[str, Any]], Any]) -> Any:
        path = self.path_for(profile)
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(f"{path.name}.lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    doc = self._read_doc(path)
                    result = fn(doc)
                    doc["messages"] = _trim_dict(doc["messages"], MAX_TRACKED_MESSAGES)
                    doc["callbacks"] = _trim_dict(doc["callbacks"], MAX_TRACKED_CALLBACKS)
                    doc["pending_edits"] = _trim_dict(doc["pending_edits"], MAX_PENDING_EDITS)
                    doc["notified_groups"] = _trim_dict(doc["notified_groups"], MAX_NOTIFIED_GROUPS)
                    _atomic_write_json(path, doc)
                    return result
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _msg_key(chat_id: int, message_id: int) -> str:
        return f"{chat_id}:{message_id}"

    def record_message(
        self,
        profile: str,
        *,
        chat_id: int,
        message_id: int,
        mission_id: str,
        event: str = "",
    ) -> None:
        ts = utc_now_iso(self._now_fn())
        key = self._msg_key(chat_id, message_id)

        def _fn(doc: dict[str, Any]) -> None:
            doc["messages"][key] = {
                "mission_id": mission_id,
                "profile": profile,
                "event": event,
                "ts": ts,
            }

        self._modify(profile, _fn)

    def lookup_message(self, profile: str, *, chat_id: int, message_id: int) -> str | None:
        path = self.path_for(profile)
        with self._lock:
            doc = self._read_doc(path)
        entry = doc["messages"].get(self._msg_key(chat_id, message_id))
        if isinstance(entry, dict):
            mid = entry.get("mission_id")
            if isinstance(mid, str) and mid.strip():
                return mid.strip()
        return None

    def register_callback(
        self,
        profile: str,
        *,
        mission_id: str,
        action: str,
        chat_id: int,
        thread_id: int | None = None,
        draft_hash: str | None = None,
        suggestion_id: str | None = None,
        message_id: int | None = None,
    ) -> str:
        token = f"mcb:{secrets.token_hex(6)}"
        ts = utc_now_iso(self._now_fn())

        def _fn(doc: dict[str, Any]) -> str:
            doc["callbacks"][token] = {
                "profile": profile,
                "mission_id": mission_id,
                "action": action,
                "chat_id": chat_id,
                "thread_id": thread_id,
                "draft_hash": draft_hash,
                "suggestion_id": suggestion_id,
                "message_id": message_id,
                "consumed": False,
                "ts": ts,
            }
            return token

        return self._modify(profile, _fn)

    def attach_message_id_to_callbacks(
        self, profile: str, tokens: Iterable[str], message_id: int
    ) -> None:
        token_list = [t for t in tokens if t]
        if not token_list:
            return

        def _fn(doc: dict[str, Any]) -> None:
            for token in token_list:
                entry = doc["callbacks"].get(token)
                if isinstance(entry, dict):
                    entry["message_id"] = message_id

        self._modify(profile, _fn)

    def get_callback(self, profile: str, token: str) -> dict[str, Any] | None:
        path = self.path_for(profile)
        with self._lock:
            doc = self._read_doc(path)
        entry = doc["callbacks"].get(token)
        return dict(entry) if isinstance(entry, dict) else None

    def consume_callback(
        self, profile: str, token: str
    ) -> tuple[bool, dict[str, Any] | None]:
        """Atomically mark token (and sibling tokens for the same draft/suggestion) consumed."""

        def _fn(doc: dict[str, Any]) -> tuple[bool, dict[str, Any] | None]:
            entry = doc["callbacks"].get(token)
            if not isinstance(entry, dict):
                return False, None
            if entry.get("consumed"):
                return False, dict(entry)
            entry["consumed"] = True
            mid = entry.get("mission_id")
            draft_hash = entry.get("draft_hash")
            suggestion_id = entry.get("suggestion_id")
            for other_token, other in doc["callbacks"].items():
                if other_token == token or not isinstance(other, dict):
                    continue
                if other.get("mission_id") != mid:
                    continue
                if suggestion_id is not None and other.get("suggestion_id") == suggestion_id:
                    other["consumed"] = True
                elif (
                    suggestion_id is None
                    and draft_hash is not None
                    and other.get("draft_hash") == draft_hash
                    and other.get("suggestion_id") is None
                ):
                    other["consumed"] = True
            return True, dict(entry)

        return self._modify(profile, _fn)

    @staticmethod
    def _edit_key(chat_id: int, thread_id: int | None, user_id: str) -> str:
        return f"{chat_id}:{thread_id or 0}:{user_id}"

    def set_pending_edit(
        self,
        profile: str,
        *,
        chat_id: int,
        thread_id: int | None,
        user_id: str,
        mission_id: str,
        draft_hash: str,
        prompt_message_id: int | None = None,
    ) -> None:
        key = self._edit_key(chat_id, thread_id, user_id)
        ts = utc_now_iso(self._now_fn())

        def _fn(doc: dict[str, Any]) -> None:
            doc["pending_edits"][key] = {
                "profile": profile,
                "mission_id": mission_id,
                "draft_hash": draft_hash,
                "prompt_message_id": prompt_message_id,
                "ts": ts,
            }

        self._modify(profile, _fn)

    def get_pending_edit(
        self,
        profile: str,
        *,
        chat_id: int,
        thread_id: int | None,
        user_id: str,
    ) -> dict[str, Any] | None:
        path = self.path_for(profile)
        with self._lock:
            doc = self._read_doc(path)
        entry = doc["pending_edits"].get(self._edit_key(chat_id, thread_id, user_id))
        return dict(entry) if isinstance(entry, dict) else None

    def pop_pending_edit(
        self,
        profile: str,
        *,
        chat_id: int,
        thread_id: int | None,
        user_id: str,
    ) -> dict[str, Any] | None:
        key = self._edit_key(chat_id, thread_id, user_id)

        def _fn(doc: dict[str, Any]) -> dict[str, Any] | None:
            entry = doc["pending_edits"].pop(key, None)
            return dict(entry) if isinstance(entry, dict) else None

        return self._modify(profile, _fn)

    def claim_group_summary(
        self, profile: str, *, group: str, member_ids: Iterable[str]
    ) -> bool:
        """Atomically claim emission of a consolidated group summary."""
        signature = f"{group.strip()}::" + ",".join(sorted(member_ids))
        ts = utc_now_iso(self._now_fn())

        def _fn(doc: dict[str, Any]) -> bool:
            if signature in doc["notified_groups"]:
                return False
            doc["notified_groups"][signature] = ts
            return True

        return self._modify(profile, _fn)
