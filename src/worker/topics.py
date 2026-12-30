"""Per-profile forum topic registry loaded from ``/workspaces/<profile>/topics.json``.

Telegram forum supergroups deliver messages with a ``message_thread_id`` that
identifies the topic. Each Hermes profile may declare its topics in
``<workspaces_root>/<profile>/topics.json``::

    {
      "version": 1,
      "topics": [
        {
          "chat_id": -1001234567890,
          "message_thread_id": 42,
          "name": "finance",
          "role": "finance",
          "tools": ["web", "memory"],
          "can_notify": true,
          "owner_user_id": "111"
        }
      ]
    }

Behavior:

- Messages without ``message_thread_id`` (private chats, regular groups, the
  forum General topic) never touch this file and keep the legacy behavior.
- Missing file -> ``None`` (legacy behavior, no topic block in the request
  context).
- Existing file + listed ``(chat_id, message_thread_id)`` -> its permissions.
- Existing file + unlisted topic -> ``unassigned`` (role ``unassigned``, no
  tools, ``can_notify`` disabled).
- Unreadable or invalid file -> ``unassigned`` for every topic (fail closed);
  the warning carries only a short reason code, never file contents or ids.

In Phase 1 the resolved permissions are declarative: they are forwarded in the
Hermes request context and are the source of truth for worker-side capabilities.
In Phase 2 the worker also registers new topics created with Telegram's
``createForumTopic`` through :meth:`TopicRegistry.register_topic`, using a
process lock, a POSIX advisory file lock on a sidecar ``.lock`` file and an
atomic temp-file + ``os.replace`` write.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence, Union

from worker.profiles import PROFILE_NAMES
from worker.workspaces import (
    DEFAULT_WORKSPACES_ROOT,
    WorkspaceError,
    validate_telegram_user_id,
)

try:  # POSIX advisory lock for cross-process writers; Windows local runs skip it.
    import fcntl
except ImportError:  # pragma: no cover - platform dependent
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("worker.topics")

TOPICS_FILENAME = "topics.json"
TOPICS_VERSION = 1
DEFAULT_ROLE = "unassigned"
CONTEXT_END_MARKER = "[/HarpyBot request context]"

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_TOPIC_NAME_LENGTH = 128
TOPICS_FILE_MODE = 0o644


class TopicConfigError(Exception):
    """Invalid topics.json content (carries only a short reason code, never values)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class TopicWriteError(Exception):
    """Refused topics.json write (carries only a short reason code, never values)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class TopicConfig:
    """Resolved topic permissions for one ``(chat_id, message_thread_id)`` pair."""

    chat_id: int
    message_thread_id: int
    role: str
    tools: tuple[str, ...] = ()
    can_notify: bool = False
    name: str = ""
    owner_user_id: str | None = None
    auto_reply_draft: bool = False


def unassigned_topic(chat_id: int, message_thread_id: int) -> TopicConfig:
    """Default for topics that are not explicitly registered (no permissions)."""
    return TopicConfig(
        chat_id=chat_id,
        message_thread_id=message_thread_id,
        role=DEFAULT_ROLE,
    )


def parse_topics(raw: str) -> dict[tuple[int, int], TopicConfig]:
    """Validate ``topics.json`` content and index it by ``(chat_id, thread_id)``."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise TopicConfigError("invalid_json") from None
    if not isinstance(data, dict):
        raise TopicConfigError("topics_not_object")

    version = data.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version != TOPICS_VERSION:
        raise TopicConfigError("unsupported_version")

    entries = data.get("topics")
    if not isinstance(entries, list):
        raise TopicConfigError("invalid_topics")

    index: dict[tuple[int, int], TopicConfig] = {}
    for entry in entries:
        topic = _parse_topic(entry)
        key = (topic.chat_id, topic.message_thread_id)
        if key in index:
            raise TopicConfigError("duplicate_topic")
        index[key] = topic
    return index


def _parse_topic(entry: Any) -> TopicConfig:
    if not isinstance(entry, dict):
        raise TopicConfigError("invalid_topic")

    chat_id = entry.get("chat_id")
    if isinstance(chat_id, bool) or not isinstance(chat_id, int):
        raise TopicConfigError("invalid_chat_id")

    thread_id = entry.get("message_thread_id")
    if isinstance(thread_id, bool) or not isinstance(thread_id, int) or thread_id <= 0:
        raise TopicConfigError("invalid_message_thread_id")

    role = entry.get("role")
    if not isinstance(role, str) or not _TOKEN_RE.fullmatch(role):
        raise TopicConfigError("invalid_role")

    name = entry.get("name", "")
    if (
        not isinstance(name, str)
        or len(name) > _MAX_TOPIC_NAME_LENGTH
        or any(ch in name for ch in ("\r", "\n", "\x00"))
    ):
        raise TopicConfigError("invalid_name")

    raw_tools = entry.get("tools", [])
    if not isinstance(raw_tools, list):
        raise TopicConfigError("invalid_tools")
    tools: list[str] = []
    for tool in raw_tools:
        if not isinstance(tool, str) or not _TOKEN_RE.fullmatch(tool):
            raise TopicConfigError("invalid_tools")
        if tool not in tools:
            tools.append(tool)

    can_notify = entry.get("can_notify", False)
    if not isinstance(can_notify, bool):
        raise TopicConfigError("invalid_can_notify")

    auto_reply_draft = entry.get("auto_reply_draft", False)
    if not isinstance(auto_reply_draft, bool):
        raise TopicConfigError("invalid_auto_reply_draft")

    owner_raw = entry.get("owner_user_id")
    owner_user_id: str | None = None
    if owner_raw is not None:
        try:
            owner_user_id = validate_telegram_user_id(owner_raw)
        except WorkspaceError:
            raise TopicConfigError("invalid_owner_user_id") from None

    return TopicConfig(
        chat_id=chat_id,
        message_thread_id=thread_id,
        role=role,
        tools=tuple(tools),
        can_notify=can_notify,
        name=name,
        owner_user_id=owner_user_id,
        auto_reply_draft=auto_reply_draft,
    )


def topic_to_dict(topic: TopicConfig) -> dict[str, Any]:
    """Serialize a ``TopicConfig`` to its ``topics.json`` entry shape."""
    entry: dict[str, Any] = {
        "chat_id": topic.chat_id,
        "message_thread_id": topic.message_thread_id,
        "name": topic.name,
        "role": topic.role,
        "tools": list(topic.tools),
        "can_notify": topic.can_notify,
    }
    if topic.owner_user_id is not None:
        entry["owner_user_id"] = topic.owner_user_id
    if topic.auto_reply_draft:
        entry["auto_reply_draft"] = True
    return entry


def _normalize_alias(value: str) -> str:
    return value.strip().casefold()


class TopicRegistry:
    """Resolves topic permissions, reloading ``topics.json`` when it changes."""

    def __init__(
        self, workspaces_root: Union[str, os.PathLike[str]] = DEFAULT_WORKSPACES_ROOT
    ) -> None:
        self._root = Path(workspaces_root)
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._cache: dict[
            str, tuple[tuple[int, int], dict[tuple[int, int], TopicConfig]]
        ] = {}

    def path_for(self, profile: str) -> Path:
        """Return ``<workspaces_root>/<profile>/topics.json`` for a known profile."""
        if profile not in PROFILE_NAMES:
            raise ValueError("unknown profile")
        return self._root / profile / TOPICS_FILENAME

    def resolve(
        self, profile: str, chat_id: int, message_thread_id: int | None
    ) -> TopicConfig | None:
        """Return the topic permissions, or ``None`` for non-topic/legacy messages."""
        if message_thread_id is None:
            return None
        path = self.path_for(profile)
        index = self._load_index(profile, path)
        if index is None:
            return None
        return index.get((chat_id, message_thread_id)) or unassigned_topic(
            chat_id, message_thread_id
        )

    def list_topics(self, profile: str) -> list[TopicConfig]:
        """Return every registered topic for ``profile`` (empty when no file exists)."""
        index = self._load_index(profile, self.path_for(profile))
        return list(index.values()) if index else []

    def find_channel(self, profile: str, alias: str) -> TopicConfig | None:
        """Find a registered topic by its ``role`` or ``name`` (case-insensitive).

        Returns ``None`` when the file is missing or nothing matches, and raises
        ``TopicConfigError("ambiguous_channel")`` when several topics match.
        """
        wanted = _normalize_alias(alias)
        if not wanted:
            return None
        index = self._load_index(profile, self.path_for(profile))
        if not index:
            return None
        matches = [
            topic
            for topic in index.values()
            if _normalize_alias(topic.role) == wanted
            or (topic.name and _normalize_alias(topic.name) == wanted)
        ]
        if len(matches) > 1:
            raise TopicConfigError("ambiguous_channel")
        return matches[0] if matches else None

    def precheck_new_topic(self, profile: str, *, role: str, name: str) -> None:
        """Validate that a new topic does not collide, without writing anything."""
        path = self.path_for(profile)
        _document, existing = self._read_document_for_write(path)
        _check_new_topic_aliases(existing, role=role, name=name)

    def register_topic(self, profile: str, topic: TopicConfig) -> None:
        """Append ``topic`` to ``topics.json`` with a lock and an atomic replace.

        Raises ``TopicWriteError`` for invalid existing content or collisions
        (the existing file is never overwritten) and ``OSError`` when the file
        or directory cannot be written.
        """
        path = self.path_for(profile)
        entry = topic_to_dict(topic)
        try:
            _parse_topic(entry)
        except TopicConfigError:
            raise TopicWriteError("invalid_topic") from None

        with self._write_lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(f"{path.name}.lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    document, existing = self._read_document_for_write(path)
                    if (topic.chat_id, topic.message_thread_id) in existing:
                        raise TopicWriteError("duplicate_topic")
                    _check_new_topic_aliases(existing, role=topic.role, name=topic.name)
                    document["topics"].append(entry)
                    _atomic_write_text(
                        path, json.dumps(document, ensure_ascii=False, indent=2) + "\n"
                    )
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            with self._lock:
                self._cache.pop(profile, None)

    def _read_document_for_write(
        self, path: Path
    ) -> tuple[dict[str, Any], dict[tuple[int, int], TopicConfig]]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {"version": TOPICS_VERSION, "topics": []}, {}
        try:
            index = parse_topics(raw)
        except TopicConfigError:
            raise TopicWriteError("invalid_existing_config") from None
        try:
            document = json.loads(raw)
        except (ValueError, TypeError):
            raise TopicWriteError("invalid_existing_config") from None
        if not isinstance(document, dict) or not isinstance(document.get("topics"), list):
            raise TopicWriteError("invalid_existing_config")
        return document, index

    def _load_index(
        self, profile: str, path: Path
    ) -> dict[tuple[int, int], TopicConfig] | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            with self._lock:
                self._cache.pop(profile, None)
            return None
        except OSError as exc:
            logger.warning(
                "topics_config_unavailable profile=%s error_type=%s",
                profile,
                type(exc).__name__,
            )
            return {}

        signature = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            cached = self._cache.get(profile)
            if cached is not None and cached[0] == signature:
                return cached[1]

        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            with self._lock:
                self._cache.pop(profile, None)
            return None
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning(
                "topics_config_unavailable profile=%s error_type=%s",
                profile,
                type(exc).__name__,
            )
            index: dict[tuple[int, int], TopicConfig] = {}
        else:
            try:
                index = parse_topics(raw)
            except TopicConfigError as exc:
                logger.warning(
                    "topics_config_invalid profile=%s reason=%s", profile, exc.reason
                )
                index = {}

        with self._lock:
            self._cache[profile] = (signature, index)
        return index


def _check_new_topic_aliases(
    existing: dict[tuple[int, int], TopicConfig], *, role: str, name: str
) -> None:
    new_aliases = {_normalize_alias(role)}
    if name.strip():
        new_aliases.add(_normalize_alias(name))
    for topic in existing.values():
        aliases = {_normalize_alias(topic.role)}
        if topic.name.strip():
            aliases.add(_normalize_alias(topic.name))
        if aliases & new_aliases:
            raise TopicWriteError("duplicate_alias")


def _atomic_write_text(path: Path, content: str) -> None:
    tmp_path = path.with_name(
        f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    )
    try:
        with open(tmp_path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.chmod(tmp_path, TOPICS_FILE_MODE)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def format_topic_context(topic: TopicConfig) -> str:
    """Render the topic lines injected into the Hermes request context."""
    lines = [
        f"chat_id: {topic.chat_id}",
        f"message_thread_id: {topic.message_thread_id}",
    ]
    if topic.name:
        lines.append(f"topic_name: {topic.name}")
    lines.append(f"topic_role: {topic.role}")
    lines.append(f"topic_tools: {', '.join(topic.tools) if topic.tools else 'none'}")
    lines.append(f"topic_can_notify: {'true' if topic.can_notify else 'false'}")
    if topic.owner_user_id:
        lines.append(f"topic_owner_user_id: {topic.owner_user_id}")
    return "\n".join(lines)


def build_context_with_topic(
    workspace_block: str,
    topic: TopicConfig | None,
    *,
    extra_lines: Sequence[str] = (),
) -> str:
    """Append topic lines and optional extra context lines to a request-context block."""
    lines: list[str] = []
    if topic is not None:
        lines.append(format_topic_context(topic))
    lines.extend(str(line) for line in extra_lines if line)
    if not lines:
        return workspace_block
    appended = "\n".join(lines)
    if workspace_block.endswith(CONTEXT_END_MARKER):
        head = workspace_block[: -len(CONTEXT_END_MARKER)]
        if head and not head.endswith("\n"):
            head += "\n"
        return f"{head}{appended}\n{CONTEXT_END_MARKER}"
    if not workspace_block:
        return appended
    return f"{workspace_block}\n{appended}"
