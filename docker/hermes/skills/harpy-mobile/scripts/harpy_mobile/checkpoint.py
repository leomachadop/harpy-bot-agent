"""Asynchronous confirmation checkpoints for sensitive mobile actions.

A checkpoint is a JSON file in the persistent state directory. The run that
prepares a sensitive action stops on the review screen, stores the checkpoint
with ``status=pending`` and a short TTL, sends the summary to Telegram and
ends. A later run, after the user's explicit confirmation, re-validates the
current screen against the saved expectation before the final tap and then
marks the checkpoint ``executed`` so it cannot be replayed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from harpy_mobile.lock import state_dir

DEFAULT_TTL_SECONDS = 600
STATUSES = ("pending", "executed", "cancelled", "expired")
_ACTION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_BOUNDS_RE = re.compile(r'\s(?:bounds|index)="[^"]*"')
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}\b")


class CheckpointError(RuntimeError):
    """Raised when a checkpoint operation is not allowed."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _parse(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def new_action_id(now: datetime | None = None) -> str:
    """Return a unique, filename-safe action id."""
    stamp = (now or _now()).strftime("%Y%m%d%H%M%S")
    return f"chk_{stamp}_{secrets.token_hex(3)}"


def validate_action_id(action_id: str) -> str:
    """Reject ids that could escape the state directory."""
    if not _ACTION_ID_RE.match(action_id or ""):
        raise CheckpointError("invalid action_id")
    return action_id


def checkpoint_path(action_id: str, directory: Path | None = None) -> Path:
    return (directory or state_dir()) / f"{validate_action_id(action_id)}.json"


def normalize_screen(ui_xml: str) -> str:
    """Drop volatile attributes (bounds, index) and clock text from a UI dump."""
    text = _BOUNDS_RE.sub("", ui_xml or "")
    text = _CLOCK_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip()


def screen_fingerprint(ui_xml: str) -> str:
    """Return a stable sha256 fingerprint of the UI hierarchy."""
    return hashlib.sha256(normalize_screen(ui_xml).encode("utf-8")).hexdigest()


def screen_text(ui_xml: str) -> str:
    """Return concatenated visible text and content descriptions of a UI dump."""
    values = re.findall(r'(?:text|content-desc)="([^"]*)"', ui_xml or "")
    return " ".join(v for v in values if v)


def _contains(haystack: str, needle: str) -> bool:
    squash = lambda s: re.sub(r"\s+", "", s).casefold()
    return squash(needle) in squash(haystack)


def _write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load(action_id: str, directory: Path | None = None) -> dict[str, Any]:
    """Load a checkpoint or raise ``CheckpointError``."""
    path = checkpoint_path(action_id, directory)
    if not path.is_file():
        raise CheckpointError(f"checkpoint {action_id} not found")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raise CheckpointError(f"checkpoint {action_id} is unreadable") from None
    if not isinstance(data, dict):
        raise CheckpointError(f"checkpoint {action_id} is invalid")
    return data


def create(
    *,
    app: str,
    summary: str,
    ui_xml: str,
    expected_text: str | None = None,
    expected_total: str | None = None,
    screenshot_path: str | None = None,
    novnc_url: str | None = None,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    action_id: str | None = None,
    directory: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Create a pending checkpoint for a sensitive action."""
    if ttl_seconds <= 0:
        raise CheckpointError("ttl_seconds must be > 0")
    if not summary.strip():
        raise CheckpointError("summary must not be empty")
    created = now or _now()
    identifier = validate_action_id(action_id) if action_id else new_action_id(created)
    path = checkpoint_path(identifier, directory)
    if path.exists():
        raise CheckpointError(f"checkpoint {identifier} already exists")
    data: dict[str, Any] = {
        "action_id": identifier,
        "status": "pending",
        "app": app,
        "summary": summary,
        "expected_screen_fingerprint": screen_fingerprint(ui_xml) if ui_xml else None,
        "expected_text": expected_text or None,
        "expected_total": expected_total or None,
        "novnc_url": novnc_url if novnc_url is not None else os.environ.get("HARPY_MOBILE_NOVNC_URL", ""),
        "screenshot_path": screenshot_path,
        "created_at": _iso(created),
        "expires_at": _iso(created + timedelta(seconds=ttl_seconds)),
        "ttl_seconds": ttl_seconds,
        "updated_at": _iso(created),
    }
    _write(path, data)
    return data


def _expire_if_needed(data: dict[str, Any], directory: Path | None, now: datetime) -> dict[str, Any]:
    if data.get("status") == "pending" and now > _parse(str(data["expires_at"])):
        data["status"] = "expired"
        data["updated_at"] = _iso(now)
        _write(checkpoint_path(str(data["action_id"]), directory), data)
    return data


def get(action_id: str, directory: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Return a checkpoint, marking it expired when its TTL has passed."""
    return _expire_if_needed(load(action_id, directory), directory, now or _now())


def compare_screen(data: dict[str, Any], ui_xml: str) -> list[str]:
    """Return the list of expectation mismatches (empty when the screen matches)."""
    problems: list[str] = []
    text = screen_text(ui_xml) or ui_xml or ""
    expected_text = data.get("expected_text")
    expected_total = data.get("expected_total")
    fingerprint = data.get("expected_screen_fingerprint")
    if expected_text and not _contains(text, str(expected_text)):
        problems.append(f"expected text not found: {expected_text}")
    if expected_total and not _contains(text, str(expected_total)):
        problems.append(f"expected total not found: {expected_total}")
    if not expected_text and not expected_total:
        if not fingerprint:
            problems.append("checkpoint has no screen expectation")
        elif not ui_xml:
            problems.append("current screen could not be read")
        elif screen_fingerprint(ui_xml) != fingerprint:
            problems.append("screen changed since the checkpoint was created")
    return problems


def confirm(
    action_id: str,
    ui_xml: str,
    directory: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate a confirmation: pending, not expired, and screen still matches.

    Does not change the status on success; call ``mark_executed`` right after
    the final action. Raises ``CheckpointError`` when execution is not allowed.
    """
    current = now or _now()
    data = _expire_if_needed(load(action_id, directory), directory, current)
    status = data.get("status")
    if status != "pending":
        raise CheckpointError(f"checkpoint {action_id} is {status}, not pending")
    problems = compare_screen(data, ui_xml)
    if problems:
        raise CheckpointError("screen revalidation failed: " + "; ".join(problems))
    data["confirmed_at"] = _iso(current)
    data["updated_at"] = _iso(current)
    _write(checkpoint_path(action_id, directory), data)
    return data


def _transition(
    action_id: str,
    new_status: str,
    directory: Path | None,
    now: datetime | None,
    require_confirmed: bool = False,
) -> dict[str, Any]:
    current = now or _now()
    data = _expire_if_needed(load(action_id, directory), directory, current)
    if data.get("status") != "pending":
        raise CheckpointError(f"checkpoint {action_id} is {data.get('status')}, not pending")
    if require_confirmed and not data.get("confirmed_at"):
        raise CheckpointError(f"checkpoint {action_id} was not confirmed")
    data["status"] = new_status
    data["updated_at"] = _iso(current)
    _write(checkpoint_path(action_id, directory), data)
    return data


def mark_executed(action_id: str, directory: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Mark a confirmed checkpoint as executed (prevents replay)."""
    return _transition(action_id, "executed", directory, now, require_confirmed=True)


def cancel(action_id: str, directory: Path | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Cancel a pending checkpoint."""
    return _transition(action_id, "cancelled", directory, now)


def list_checkpoints(directory: Path | None = None, now: datetime | None = None) -> list[dict[str, Any]]:
    """Return all checkpoints, newest first, with expiry applied."""
    base = directory or state_dir()
    if not base.is_dir():
        return []
    items = []
    for path in base.glob("*.json"):
        try:
            items.append(get(path.stem, base, now))
        except CheckpointError:
            continue
    return sorted(items, key=lambda d: str(d.get("created_at", "")), reverse=True)
