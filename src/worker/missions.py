"""Locked atomic JSON persistence for provider-agnostic conversation missions.

Each profile stores its missions in ``<workspaces_root>/<profile>/missions.json``.
Writes serialize behind an in-process lock plus a POSIX ``flock`` sidecar lock
file and commit via temp-file ``fsync`` + ``os.replace``, matching ``topics.py``.
Corrupt or unreadable files fail closed (raising ``MissionStoreError``) so a
broken state file is never silently overwritten or ignored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import os
import secrets
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from worker.config import DEFAULT_WORKSPACES_ROOT, PROFILE_NAMES

logger = logging.getLogger("worker.missions")

MISSIONS_FILENAME = "missions.json"
MISSIONS_AUDIT_FILENAME = "missions_audit.jsonl"
MISSIONS_VERSION = 1
MISSIONS_FILE_MODE = 0o600

MISSION_MODES: frozenset[str] = frozenset({"approve", "hybrid", "auto"})
SUGGESTION_KINDS: frozenset[str] = frozenset({"referral", "follow_up_at"})
SUGGESTION_STATUSES: frozenset[str] = frozenset({"pending", "accepted", "rejected"})
MAX_SUGGESTIONS_PER_MISSION = 5
MISSION_STATUSES: frozenset[str] = frozenset(
    {
        "active",
        "pending_approval",
        "waiting_owner",
        "paused",
        "scheduled",
        "closed",
    }
)
HISTORY_ROLES: frozenset[str] = frozenset({"contact", "outbound", "owner"})

DEFAULT_MISSION_CHANNEL = "messaging"
DEFAULT_MISSION_MODE = "approve"
DEFAULT_MAX_OUTBOUND_MESSAGES = 10
MAX_HISTORY_ENTRIES = 50
MAX_PROCESSED_MESSAGE_IDS = 500


class MissionStoreError(Exception):
    """Raised when ``missions.json`` cannot be read, validated, or updated."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class QuietHours:
    """Optional quiet-hours window during which outbound messages are held."""

    start_hour: int
    end_hour: int
    timezone: str = "UTC"

    def to_dict(self) -> dict[str, Any]:
        return {
            "start_hour": self.start_hour,
            "end_hour": self.end_hour,
            "timezone": self.timezone,
        }


@dataclass(frozen=True)
class MissionHistoryEntry:
    """Single bounded conversation entry recorded on a mission."""

    role: str
    text: str
    ts: str
    message_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "role": self.role,
            "text": self.text,
            "ts": self.ts,
        }
        if self.message_id is not None:
            data["message_id"] = self.message_id
        return data


@dataclass(frozen=True)
class MissionSuggestion:
    """Structured next-step suggestion proposed by the evaluator and persisted by the worker."""

    suggestion_id: str
    kind: str
    label: str
    phone: str | None = None
    url_or_handle: str | None = None
    follow_up_at: str | None = None
    note: str = ""
    status: str = "pending"
    created_mission_id: str | None = None
    opening_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "suggestion_id": self.suggestion_id,
            "kind": self.kind,
            "label": self.label,
            "phone": self.phone,
            "url_or_handle": self.url_or_handle,
            "follow_up_at": self.follow_up_at,
            "note": self.note,
            "status": self.status,
            "created_mission_id": self.created_mission_id,
            "opening_message": self.opening_message,
        }


def hash_opening_message(text: str) -> str:
    """Return a deterministic SHA-256 hex digest binding approval to an exact opening text."""
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Mission:
    """Conversation mission state owned deterministically by the worker."""

    mission_id: str
    profile: str
    channel: str
    target_chat_id: str
    target_label: str
    objective: str
    allowed_facts: tuple[str, ...]
    done_criteria: str
    mode: str = DEFAULT_MISSION_MODE
    status: str = "active"
    origin_chat_id: int = 0
    origin_thread_id: int | None = None
    deadline_at: str | None = None
    max_outbound_messages: int = DEFAULT_MAX_OUTBOUND_MESSAGES
    outbound_count: int = 0
    quiet_hours: QuietHours | None = None
    pending_reply: str | None = None
    pending_question: str | None = None
    close_reason: str | None = None
    close_summary: str | None = None
    processed_message_ids: tuple[str, ...] = ()
    history: tuple[MissionHistoryEntry, ...] = ()
    created_at: str = ""
    updated_at: str = ""
    last_contact_at: str | None = None
    last_outbound_at: str | None = None
    followup_after_hours: float | None = None
    max_followups: int = 0
    followup_count: int = 0
    followup_template: str | None = None
    last_followup_at: str | None = None
    # Scheduled start (optional). ``start_at`` is stored normalized to UTC (``Z``).
    start_at: str | None = None
    scheduled_initial_message: str | None = None
    # True while an automatic activation send is in flight; a restart that finds
    # it set fails closed to ``pending_approval`` instead of sending again.
    activation_dispatch_claimed: bool = False
    # True once a scheduled mission has been activated (or closed before start).
    schedule_activated: bool = False
    # Optional logical group name for consolidated outcome comparison.
    group: str | None = None
    # Persisted close intent for reply_and_close held in pending_approval or deferred by quiet hours.
    pending_close_reason: str | None = None
    pending_close_summary: str | None = None
    # Structured next-step suggestions (referral or follow_up_at), awaiting owner decision.
    suggestions: tuple[MissionSuggestion, ...] = ()
    # SHA-256 hash of scheduled_initial_message when pre-approved by the owner.
    scheduled_initial_message_approved_hash: str | None = None
    # Optional short owner-facing subject shown in notifications.
    subject: str | None = None


def utc_now_iso(now: datetime | None = None) -> str:
    """Return an ISO-8601 UTC timestamp string ending in ``Z``."""
    dt = now if now is not None else datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC ``datetime``."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty timestamp")
    normalized = raw.strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)




def parse_iso_with_offset(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp that carries an explicit UTC offset.

    Unlike :func:`parse_iso_utc`, naive timestamps (no ``Z`` or ``+HH:MM``) are
    rejected so a scheduled start is never silently interpreted in the wrong
    timezone. Returns a timezone-aware UTC ``datetime``.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("empty timestamp")
    normalized = raw.strip()
    if normalized.endswith(("Z", "z")):
        normalized = normalized[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        raise ValueError("invalid timestamp") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("timestamp missing timezone offset")
    return dt.astimezone(timezone.utc)


def parse_quiet_hours_spec(
    raw: str | None, *, default_timezone: str = "UTC"
) -> QuietHours | None:
    """Parse an env quiet-hours spec such as 21-8, 21:00-08:00, or 21-8 America/Sao_Paulo.

    Returns None when raw is empty/whitespace. Raises ValueError on invalid syntax.
    """
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    parts = text.split(None, 1)
    window = parts[0]
    tz_name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else default_timezone
    match = re.fullmatch(r"(\d{1,2})(?::00)?-(\d{1,2})(?::00)?", window)
    if not match:
        raise ValueError("invalid quiet hours window; expected START-END (e.g. 21-8)")
    start_hour = int(match.group(1))
    end_hour = int(match.group(2))
    return QuietHours(start_hour=start_hour, end_hour=end_hour, timezone=tz_name)


def is_within_quiet_hours(quiet_hours: QuietHours | None, now: datetime) -> bool:
    """Return True when ``now`` falls inside the mission's configured quiet hours."""
    if quiet_hours is None:
        return False
    if quiet_hours.start_hour == quiet_hours.end_hour:
        return False
    dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(quiet_hours.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    local_hour = dt.astimezone(tz).hour
    if quiet_hours.start_hour < quiet_hours.end_hour:
        return quiet_hours.start_hour <= local_hour < quiet_hours.end_hour
    # Overnight window (e.g. 22 -> 8)
    return local_hour >= quiet_hours.start_hour or local_hour < quiet_hours.end_hour


def mission_to_dict(mission: Mission) -> dict[str, Any]:
    """Serialize a ``Mission`` to a JSON-compatible dictionary."""
    return {
        "mission_id": mission.mission_id,
        "profile": mission.profile,
        "channel": mission.channel,
        "target_chat_id": mission.target_chat_id,
        "target_label": mission.target_label,
        "objective": mission.objective,
        "allowed_facts": list(mission.allowed_facts),
        "done_criteria": mission.done_criteria,
        "mode": mission.mode,
        "status": mission.status,
        "origin_chat_id": mission.origin_chat_id,
        "origin_thread_id": mission.origin_thread_id,
        "deadline_at": mission.deadline_at,
        "max_outbound_messages": mission.max_outbound_messages,
        "outbound_count": mission.outbound_count,
        "quiet_hours": mission.quiet_hours.to_dict() if mission.quiet_hours else None,
        "pending_reply": mission.pending_reply,
        "pending_question": mission.pending_question,
        "close_reason": mission.close_reason,
        "close_summary": mission.close_summary,
        "processed_message_ids": list(mission.processed_message_ids),
        "history": [entry.to_dict() for entry in mission.history],
        "created_at": mission.created_at,
        "updated_at": mission.updated_at,
        "last_contact_at": mission.last_contact_at,
        "last_outbound_at": mission.last_outbound_at,
        "followup_after_hours": mission.followup_after_hours,
        "max_followups": mission.max_followups,
        "followup_count": mission.followup_count,
        "followup_template": mission.followup_template,
        "last_followup_at": mission.last_followup_at,
        "start_at": mission.start_at,
        "scheduled_initial_message": mission.scheduled_initial_message,
        "activation_dispatch_claimed": mission.activation_dispatch_claimed,
        "schedule_activated": mission.schedule_activated,
        "group": mission.group,
        "pending_close_reason": mission.pending_close_reason,
        "pending_close_summary": mission.pending_close_summary,
        "suggestions": [item.to_dict() for item in mission.suggestions],
        "scheduled_initial_message_approved_hash": mission.scheduled_initial_message_approved_hash,
        "subject": mission.subject,
    }


def _parse_quiet_hours(raw: Any) -> QuietHours | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise MissionStoreError("invalid_quiet_hours")
    start_hour = raw.get("start_hour")
    end_hour = raw.get("end_hour")
    tz = raw.get("timezone", "UTC")
    if (
        isinstance(start_hour, bool)
        or not isinstance(start_hour, int)
        or not (0 <= start_hour <= 23)
    ):
        raise MissionStoreError("invalid_quiet_hours")
    if (
        isinstance(end_hour, bool)
        or not isinstance(end_hour, int)
        or not (0 <= end_hour <= 23)
    ):
        raise MissionStoreError("invalid_quiet_hours")
    if not isinstance(tz, str) or not tz.strip():
        raise MissionStoreError("invalid_quiet_hours")
    return QuietHours(start_hour=start_hour, end_hour=end_hour, timezone=tz.strip())


def _parse_history_entry(raw: Any) -> MissionHistoryEntry:
    if not isinstance(raw, Mapping):
        raise MissionStoreError("invalid_history_entry")
    role = raw.get("role")
    text = raw.get("text")
    ts = raw.get("ts")
    message_id = raw.get("message_id")
    if role not in HISTORY_ROLES:
        raise MissionStoreError("invalid_history_role")
    if not isinstance(text, str):
        raise MissionStoreError("invalid_history_text")
    if not isinstance(ts, str) or not ts.strip():
        raise MissionStoreError("invalid_history_ts")
    if message_id is not None and not isinstance(message_id, str):
        raise MissionStoreError("invalid_history_message_id")
    return MissionHistoryEntry(
        role=role,
        text=text,
        ts=ts.strip(),
        message_id=message_id,
    )


def _parse_suggestion(raw: Any) -> MissionSuggestion:
    if not isinstance(raw, Mapping):
        raise MissionStoreError("invalid_suggestions")
    suggestion_id = raw.get("suggestion_id")
    kind = raw.get("kind")
    label = raw.get("label")
    if not isinstance(suggestion_id, str) or not suggestion_id.strip():
        raise MissionStoreError("invalid_suggestions")
    if kind not in SUGGESTION_KINDS:
        raise MissionStoreError("invalid_suggestions")
    if not isinstance(label, str) or not label.strip():
        raise MissionStoreError("invalid_suggestions")
    phone = _optional_str(raw, "phone")
    url_or_handle = _optional_str(raw, "url_or_handle")
    follow_up_at = _optional_str(raw, "follow_up_at")
    note_raw = raw.get("note", "")
    if not isinstance(note_raw, str):
        raise MissionStoreError("invalid_suggestions")
    status = raw.get("status", "pending")
    if status not in SUGGESTION_STATUSES:
        raise MissionStoreError("invalid_suggestions")
    created_mission_id = _optional_str(raw, "created_mission_id")
    opening_message = _optional_str(raw, "opening_message")
    return MissionSuggestion(
        opening_message=(
            opening_message.strip()
            if isinstance(opening_message, str) and opening_message.strip()
            else None
        ),
        suggestion_id=suggestion_id.strip(),
        kind=kind,
        label=label.strip(),
        phone=phone.strip() if isinstance(phone, str) and phone.strip() else None,
        url_or_handle=(
            url_or_handle.strip()
            if isinstance(url_or_handle, str) and url_or_handle.strip()
            else None
        ),
        follow_up_at=(
            follow_up_at.strip()
            if isinstance(follow_up_at, str) and follow_up_at.strip()
            else None
        ),
        note=note_raw.strip(),
        status=status,
        created_mission_id=created_mission_id,
    )


def _require_non_empty_str(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise MissionStoreError(f"invalid_{key}")
    return value.strip()


def _optional_str(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise MissionStoreError(f"invalid_{key}")
    return value


def _require_int(raw: Mapping[str, Any], key: str, *, minimum: int | None = None) -> int:
    value = raw.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise MissionStoreError(f"invalid_{key}")
    if minimum is not None and value < minimum:
        raise MissionStoreError(f"invalid_{key}")
    return value


def parse_mission(raw: Any) -> Mission:
    """Validate and deserialize a single mission object."""
    if not isinstance(raw, Mapping):
        raise MissionStoreError("invalid_mission_entry")

    mission_id = _require_non_empty_str(raw, "mission_id")
    profile = _require_non_empty_str(raw, "profile")
    if profile not in PROFILE_NAMES:
        raise MissionStoreError("invalid_profile")
    channel = _require_non_empty_str(raw, "channel")
    target_chat_id = _require_non_empty_str(raw, "target_chat_id")
    target_label = _require_non_empty_str(raw, "target_label")
    objective = _require_non_empty_str(raw, "objective")
    done_criteria = _require_non_empty_str(raw, "done_criteria")

    allowed_raw = raw.get("allowed_facts")
    if not isinstance(allowed_raw, list) or not all(
        isinstance(item, str) for item in allowed_raw
    ):
        raise MissionStoreError("invalid_allowed_facts")
    allowed_facts = tuple(item.strip() for item in allowed_raw if item.strip())

    mode = raw.get("mode", DEFAULT_MISSION_MODE)
    if mode not in MISSION_MODES:
        raise MissionStoreError("invalid_mode")

    status = raw.get("status", "active")
    if status not in MISSION_STATUSES:
        raise MissionStoreError("invalid_status")

    origin_chat_id = _require_int(raw, "origin_chat_id")
    origin_thread_raw = raw.get("origin_thread_id")
    if origin_thread_raw is not None and (
        isinstance(origin_thread_raw, bool) or not isinstance(origin_thread_raw, int)
    ):
        raise MissionStoreError("invalid_origin_thread_id")

    deadline_at = _optional_str(raw, "deadline_at")
    if deadline_at is not None:
        try:
            parse_iso_utc(deadline_at)
        except ValueError:
            raise MissionStoreError("invalid_deadline_at") from None

    max_outbound_messages = _require_int(raw, "max_outbound_messages", minimum=1)
    outbound_count = _require_int(raw, "outbound_count", minimum=0)
    quiet_hours = _parse_quiet_hours(raw.get("quiet_hours"))

    processed_raw = raw.get("processed_message_ids", [])
    if not isinstance(processed_raw, list) or not all(
        isinstance(item, str) for item in processed_raw
    ):
        raise MissionStoreError("invalid_processed_message_ids")
    processed_message_ids = tuple(processed_raw[-MAX_PROCESSED_MESSAGE_IDS:])

    history_raw = raw.get("history", [])
    if not isinstance(history_raw, list):
        raise MissionStoreError("invalid_history")
    history = tuple(_parse_history_entry(entry) for entry in history_raw[-MAX_HISTORY_ENTRIES:])

    created_at = _require_non_empty_str(raw, "created_at")
    updated_at = _require_non_empty_str(raw, "updated_at")
    last_contact_at = _optional_str(raw, "last_contact_at")
    last_outbound_at = _optional_str(raw, "last_outbound_at")
    followup_after_raw = raw.get("followup_after_hours")
    followup_after_hours: float | None = None
    if followup_after_raw is not None:
        if isinstance(followup_after_raw, bool) or not isinstance(
            followup_after_raw, (int, float)
        ):
            raise MissionStoreError("invalid_followup_after_hours")
        followup_after_hours = float(followup_after_raw)
        if followup_after_hours <= 0.0:
            raise MissionStoreError("invalid_followup_after_hours")
    max_followups = _require_int({"max_followups": raw.get("max_followups", 0)}, "max_followups", minimum=0)
    followup_count = _require_int({"followup_count": raw.get("followup_count", 0)}, "followup_count", minimum=0)
    followup_template = _optional_str(raw, "followup_template")
    last_followup_at = _optional_str(raw, "last_followup_at")

    # Optional scheduled-start fields; absent in files written before this feature.
    start_at = _optional_str(raw, "start_at")
    if start_at is not None:
        try:
            parse_iso_utc(start_at)
        except ValueError:
            raise MissionStoreError("invalid_start_at") from None
    scheduled_initial_message = _optional_str(raw, "scheduled_initial_message")
    claimed_raw = raw.get("activation_dispatch_claimed", False)
    if not isinstance(claimed_raw, bool):
        raise MissionStoreError("invalid_activation_dispatch_claimed")
    activated_raw = raw.get("schedule_activated", False)
    if not isinstance(activated_raw, bool):
        raise MissionStoreError("invalid_schedule_activated")
    group_raw = _optional_str(raw, "group")
    group = group_raw.strip() if isinstance(group_raw, str) and group_raw.strip() else None
    pending_close_reason = _optional_str(raw, "pending_close_reason")
    pending_close_summary = _optional_str(raw, "pending_close_summary")
    suggestions_raw = raw.get("suggestions", [])
    if not isinstance(suggestions_raw, list):
        raise MissionStoreError("invalid_suggestions")
    suggestions = tuple(
        _parse_suggestion(item) for item in suggestions_raw[:MAX_SUGGESTIONS_PER_MISSION]
    )
    approved_hash = _optional_str(raw, "scheduled_initial_message_approved_hash")
    subject_raw = _optional_str(raw, "subject")
    subject = subject_raw.strip() if isinstance(subject_raw, str) and subject_raw.strip() else None

    return Mission(
        mission_id=mission_id,
        profile=profile,
        channel=channel,
        target_chat_id=target_chat_id,
        target_label=target_label,
        objective=objective,
        allowed_facts=allowed_facts,
        done_criteria=done_criteria,
        mode=mode,
        status=status,
        origin_chat_id=origin_chat_id,
        origin_thread_id=origin_thread_raw,
        deadline_at=deadline_at,
        max_outbound_messages=max_outbound_messages,
        outbound_count=outbound_count,
        quiet_hours=quiet_hours,
        pending_reply=_optional_str(raw, "pending_reply"),
        pending_question=_optional_str(raw, "pending_question"),
        close_reason=_optional_str(raw, "close_reason"),
        close_summary=_optional_str(raw, "close_summary"),
        processed_message_ids=processed_message_ids,
        history=history,
        created_at=created_at,
        updated_at=updated_at,
        last_contact_at=last_contact_at,
        last_outbound_at=last_outbound_at,
        followup_after_hours=followup_after_hours,
        max_followups=max_followups,
        followup_count=followup_count,
        followup_template=followup_template,
        last_followup_at=last_followup_at,
        start_at=start_at,
        scheduled_initial_message=scheduled_initial_message,
        activation_dispatch_claimed=claimed_raw,
        schedule_activated=activated_raw,
        group=group,
        pending_close_reason=pending_close_reason,
        pending_close_summary=pending_close_summary,
        suggestions=suggestions,
        scheduled_initial_message_approved_hash=approved_hash,
        subject=subject,
    )


def parse_missions_document(raw: str) -> list[Mission]:
    """Parse and validate a ``missions.json`` file (fail-closed on any error)."""
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise MissionStoreError("invalid_json") from None
    if not isinstance(data, Mapping):
        raise MissionStoreError("invalid_document")
    if data.get("version") != MISSIONS_VERSION:
        raise MissionStoreError("unsupported_version")
    items = data.get("missions")
    if not isinstance(items, list):
        raise MissionStoreError("invalid_missions_list")

    missions: list[Mission] = []
    seen_ids: set[str] = set()
    for item in items:
        mission = parse_mission(item)
        if mission.mission_id in seen_ids:
            raise MissionStoreError("duplicate_mission_id")
        seen_ids.add(mission.mission_id)
        missions.append(mission)
    return missions


class MissionStore:
    """Thread-safe and process-safe atomic JSON store for profile missions."""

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
        """Return ``<workspaces_root>/<profile>/missions.json`` for a valid profile."""
        if profile not in PROFILE_NAMES:
            raise MissionStoreError("unknown_profile")
        return self._root / profile / MISSIONS_FILENAME

    def list_missions(
        self, profile: str, *, include_closed: bool = True
    ) -> list[Mission]:
        """Return all missions for ``profile``.

        Returns an empty list when ``missions.json`` does not exist yet.
        Raises ``MissionStoreError`` if the file exists but is unreadable or corrupt.
        """
        path = self.path_for(profile)
        with self._lock:
            missions = self._read_missions(path)
        if include_closed:
            return list(missions)
        return [m for m in missions if m.status != "closed"]

    def get_mission(self, profile: str, mission_id: str) -> Mission | None:
        """Return a single mission by ID, or ``None`` if not found."""
        for mission in self.list_missions(profile, include_closed=True):
            if mission.mission_id == mission_id:
                return mission
        return None

    def find_active_by_chat(
        self,
        profile: str,
        target_chat_id: str,
        *,
        channel: str | None = None,
    ) -> Mission | None:
        """Find the non-closed mission targeting ``target_chat_id``, if any."""
        wanted_chat = target_chat_id.strip()
        if not wanted_chat:
            return None
        for mission in self.list_missions(profile, include_closed=False):
            if mission.target_chat_id != wanted_chat:
                continue
            if channel is not None and mission.channel != channel:
                continue
            return mission
        return None

    def create_mission(
        self,
        profile: str,
        *,
        target_chat_id: str,
        target_label: str,
        objective: str,
        allowed_facts: Sequence[str] = (),
        done_criteria: str,
        channel: str = DEFAULT_MISSION_CHANNEL,
        mode: str = DEFAULT_MISSION_MODE,
        origin_chat_id: int = 0,
        origin_thread_id: int | None = None,
        deadline_at: str | None = None,
        max_outbound_messages: int = DEFAULT_MAX_OUTBOUND_MESSAGES,
        quiet_hours: QuietHours | None = None,
        followup_after_hours: float | None = None,
        max_followups: int = 0,
        followup_template: str | None = None,
        mission_id: str | None = None,
        start_at: str | None = None,
        scheduled_initial_message: str | None = None,
        status: str = "active",
        group: str | None = None,
        scheduled_initial_message_approved_hash: str | None = None,
        from_suggestion: tuple[str, MissionSuggestion] | None = None,
        subject: str | None = None,
        history: Sequence[MissionHistoryEntry] = (),
    ) -> Mission:
        """Create and persist a new mission atomically."""
        if status not in ("active", "scheduled"):
            raise MissionStoreError("invalid_status")
        path = self.path_for(profile)
        now_iso = utc_now_iso(self._now_fn())
        candidate_id = (mission_id or f"m-{secrets.token_hex(4)}").strip()

        def _create(missions: list[Mission]) -> tuple[list[Mission], Mission]:
            if from_suggestion is not None:
                source_id, expected = from_suggestion
                source = next((m for m in missions if m.mission_id == source_id), None)
                if source is None:
                    raise MissionStoreError("mission_not_found")
                current = next(
                    (s for s in source.suggestions if s.suggestion_id == expected.suggestion_id),
                    None,
                )
                if current is None:
                    raise MissionStoreError("suggestion_not_found")
                if current.status != "pending" or current != expected:
                    raise MissionStoreError("suggestion_already_resolved")
            if any(m.mission_id == candidate_id for m in missions):
                raise MissionStoreError("duplicate_mission_id")
            if any(
                m.status != "closed"
                and m.target_chat_id == target_chat_id.strip()
                and m.channel == channel.strip()
                for m in missions
            ):
                raise MissionStoreError("active_mission_exists")
            new_mission = parse_mission(
                {
                    "mission_id": candidate_id,
                    "profile": profile,
                    "channel": channel,
                    "target_chat_id": target_chat_id,
                    "target_label": target_label,
                    "objective": objective,
                    "allowed_facts": list(allowed_facts),
                    "done_criteria": done_criteria,
                    "mode": mode,
                    "status": status,
                    "origin_chat_id": origin_chat_id,
                    "origin_thread_id": origin_thread_id,
                    "deadline_at": deadline_at,
                    "max_outbound_messages": max_outbound_messages,
                    "outbound_count": 0,
                    "quiet_hours": quiet_hours.to_dict() if quiet_hours else None,
                    "pending_reply": None,
                    "pending_question": None,
                    "close_reason": None,
                    "close_summary": None,
                    "processed_message_ids": [],
                    "history": [entry.to_dict() for entry in history][-MAX_HISTORY_ENTRIES:],
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "last_contact_at": None,
                    "last_outbound_at": None,
                    "followup_after_hours": followup_after_hours,
                    "max_followups": max_followups,
                    "followup_count": 0,
                    "followup_template": followup_template,
                    "last_followup_at": None,
                    "start_at": start_at,
                    "scheduled_initial_message": scheduled_initial_message,
                    "activation_dispatch_claimed": False,
                    "schedule_activated": False,
                    "group": group.strip() if isinstance(group, str) and group.strip() else None,
                    "pending_close_reason": None,
                    "pending_close_summary": None,
                    "suggestions": [],
                    "scheduled_initial_message_approved_hash": scheduled_initial_message_approved_hash,
                    "subject": subject,
                }
            )
            if from_suggestion is not None:
                source_id, expected = from_suggestion
                updated_missions: list[Mission] = []
                for m in missions:
                    if m.mission_id == source_id:
                        m = replace(
                            m,
                            suggestions=tuple(
                                replace(
                                    s,
                                    status="accepted",
                                    created_mission_id=new_mission.mission_id,
                                )
                                if s.suggestion_id == expected.suggestion_id
                                else s
                                for s in m.suggestions
                            ),
                            updated_at=now_iso,
                        )
                    updated_missions.append(m)
                return [*updated_missions, new_mission], new_mission
            return [*missions, new_mission], new_mission

        return self._locked_modify(path, _create)

    def update_mission(
        self,
        profile: str,
        mission_id: str,
        mutator: Callable[[Mission], Mission],
    ) -> Mission:
        """Atomically read-modify-write a mission by ID."""
        path = self.path_for(profile)
        now_iso = utc_now_iso(self._now_fn())

        def _update(missions: list[Mission]) -> tuple[list[Mission], Mission]:
            updated_list: list[Mission] = []
            updated_target: Mission | None = None
            for existing in missions:
                if existing.mission_id != mission_id:
                    updated_list.append(existing)
                    continue
                candidate = mutator(existing)
                if candidate.mission_id != existing.mission_id:
                    raise MissionStoreError("immutable_mission_id")
                if candidate.profile != existing.profile:
                    raise MissionStoreError("immutable_profile")
                bounded = replace(
                    candidate,
                    processed_message_ids=candidate.processed_message_ids[
                        -MAX_PROCESSED_MESSAGE_IDS:
                    ],
                    history=candidate.history[-MAX_HISTORY_ENTRIES:],
                    updated_at=now_iso,
                )
                validated = parse_mission(mission_to_dict(bounded))
                updated_target = validated
                updated_list.append(validated)
            if updated_target is None:
                raise MissionStoreError("mission_not_found")
            return updated_list, updated_target

        return self._locked_modify(path, _update)

    def append_history(
        self,
        profile: str,
        mission_id: str,
        *,
        role: str,
        text: str,
        ts: str | None = None,
        message_id: str | None = None,
    ) -> Mission:
        """Append a bounded history entry and update contact/outbound timestamps."""
        entry_ts = ts or utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(
            role=role,
            text=text,
            ts=entry_ts,
            message_id=message_id,
        )

        def _mutate(mission: Mission) -> Mission:
            updates: dict[str, Any] = {
                "history": (*mission.history, entry)[-MAX_HISTORY_ENTRIES:]
            }
            if role == "contact":
                updates["last_contact_at"] = entry_ts
            elif role == "outbound":
                updates["last_outbound_at"] = entry_ts
            return replace(mission, **updates)

        return self.update_mission(profile, mission_id, _mutate)

    def record_processed_message_id(
        self,
        profile: str,
        mission_id: str,
        message_id: str,
    ) -> tuple[bool, Mission]:
        """Record ``message_id`` for deterministic deduplication.

        Returns ``(True, mission)`` when newly added, or ``(False, mission)``
        when ``message_id`` was already recorded.
        """
        normalized = message_id.strip()
        if not normalized:
            raise MissionStoreError("invalid_message_id")
        added_flag = False

        def _mutate(mission: Mission) -> Mission:
            nonlocal added_flag
            if normalized in mission.processed_message_ids:
                added_flag = False
                return mission
            added_flag = True
            updated_ids = (*mission.processed_message_ids, normalized)[
                -MAX_PROCESSED_MESSAGE_IDS:
            ]
            return replace(mission, processed_message_ids=updated_ids)

        mission = self.update_mission(profile, mission_id, _mutate)
        return added_flag, mission

    def _read_missions(self, path: Path) -> list[Mission]:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("missions_store_unreadable error_type=%s", type(exc).__name__)
            raise MissionStoreError("store_unreadable") from None
        return parse_missions_document(raw)

    def _locked_modify(
        self,
        path: Path,
        transform: Callable[[list[Mission]], tuple[list[Mission], Any]],
    ) -> Any:
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(f"{path.name}.lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    missions = self._read_missions(path)
                    next_missions, result = transform(missions)
                    document = {
                        "version": MISSIONS_VERSION,
                        "missions": [mission_to_dict(m) for m in next_missions],
                    }
                    _atomic_write_text(
                        path, json.dumps(document, ensure_ascii=False, indent=2) + "\n"
                    )
                    return result
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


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
            os.chmod(tmp_path, MISSIONS_FILE_MODE)
        except OSError:
            pass
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


class MissionAuditLog:
    """Append-only JSONL audit log for every mission decision (per profile)."""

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
        return self._root / profile / MISSIONS_AUDIT_FILENAME

    def record(
        self,
        profile: str,
        *,
        mission_id: str,
        event: str,
        decision: str = "",
        reason: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        """Append one structured decision record to ``missions_audit.jsonl``."""
        path = self.path_for(profile)
        entry: dict[str, Any] = {
            "ts": utc_now_iso(self._now_fn()),
            "profile": profile,
            "mission_id": mission_id,
            "event": event,
        }
        if decision:
            entry["decision"] = decision
        if reason:
            entry["reason"] = reason
        if details:
            entry["details"] = dict(details)
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            lock_path = path.with_name(f"{path.name}.lock")
            with open(lock_path, "a+", encoding="utf-8") as lock_file:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    with open(path, "a", encoding="utf-8", newline="\n") as handle:
                        handle.write(line)
                        handle.flush()
                        os.fsync(handle.fileno())
                    try:
                        os.chmod(path, MISSIONS_FILE_MODE)
                    except OSError:
                        pass
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def read_entries(
        self, profile: str, *, mission_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Return parsed audit log entries for ``profile`` (optionally filtered by mission)."""
        path = self.path_for(profile)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        entries: list[dict[str, Any]] = []
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except ValueError:
                continue
            if not isinstance(parsed, dict):
                continue
            if mission_id is not None and parsed.get("mission_id") != mission_id:
                continue
            entries.append(parsed)
        return entries
