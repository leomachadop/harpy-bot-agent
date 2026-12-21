"""Per-user workspace resolution, validation and request context formatting.

Every Telegram sender gets a persistent directory under ``/workspaces``:
``/workspaces/<telegram_user_id>/``. The ``casa`` profile additionally gets a
shared household directory at ``/workspaces/shared/casa/``.

The sender identifier is strictly validated (digits/alphanumeric only) before
it is used as a path component so a malformed payload can never traverse out
of the workspaces root. Error messages only carry a short reason code; raw
identifiers are never included.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_WORKSPACES_ROOT = "/workspaces"
CASA_SHARED_PARTS: tuple[str, ...] = ("shared", "casa")

# Telegram user ids are numeric; alphanumeric is accepted for forward
# compatibility with other sender ids while still forbidding separators,
# dots, whitespace and every other path-traversal character.
_TELEGRAM_USER_ID_RE = re.compile(r"^[A-Za-z0-9]{1,64}$")


class WorkspaceError(Exception):
    """Invalid workspace identifier or configuration (never carries the value)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def validate_telegram_user_id(value: Any) -> str:
    """Return the identifier as a safe path component or raise ``WorkspaceError``."""
    if isinstance(value, bool) or value is None:
        raise WorkspaceError("invalid_telegram_user_id")
    if isinstance(value, int):
        candidate = str(value)
    elif isinstance(value, str):
        candidate = value
    else:
        raise WorkspaceError("invalid_telegram_user_id")
    if not _TELEGRAM_USER_ID_RE.fullmatch(candidate):
        raise WorkspaceError("invalid_telegram_user_id")
    return candidate


def workspace_dir_for(
    telegram_user_id: Any,
    *,
    workspaces_root: str | os.PathLike[str] = DEFAULT_WORKSPACES_ROOT,
) -> Path:
    """Return ``<workspaces_root>/<telegram_user_id>`` for a validated sender."""
    validated = validate_telegram_user_id(telegram_user_id)
    root = Path(workspaces_root)
    candidate = root / validated
    if candidate.name != validated or candidate.parent != root:
        raise WorkspaceError("invalid_telegram_user_id")
    return candidate


def casa_shared_workspace_dir(
    *,
    workspaces_root: str | os.PathLike[str] = DEFAULT_WORKSPACES_ROOT,
) -> Path:
    """Return the shared household workspace directory for ``casa``."""
    return Path(workspaces_root).joinpath(*CASA_SHARED_PARTS)


@dataclass(frozen=True)
class WorkspaceContext:
    """Resolved workspace paths for one incoming message."""

    profile: str
    telegram_user_id: str
    workspace_dir: Path
    shared_dir: Path | None = None


def ensure_workspace(
    profile: str,
    telegram_user_id: Any,
    *,
    workspaces_root: str | os.PathLike[str] = DEFAULT_WORKSPACES_ROOT,
) -> WorkspaceContext:
    """Create the sender workspace (and the shared ``casa`` folder) if needed."""
    workspace_dir = workspace_dir_for(
        telegram_user_id, workspaces_root=workspaces_root
    )
    validated = validate_telegram_user_id(telegram_user_id)
    workspace_dir.mkdir(parents=True, exist_ok=True)

    shared_dir: Path | None = None
    if profile == "casa":
        shared_dir = casa_shared_workspace_dir(workspaces_root=workspaces_root)
        shared_dir.mkdir(parents=True, exist_ok=True)

    return WorkspaceContext(
        profile=profile,
        telegram_user_id=validated,
        workspace_dir=workspace_dir,
        shared_dir=shared_dir,
    )


def format_workspace_context(context: WorkspaceContext) -> str:
    """Render the request-context block forwarded to Hermes."""
    lines = [
        "[HarpyBot request context]",
        f"profile: {context.profile}",
        f"telegram_user_id: {context.telegram_user_id}",
        f"workspace: {context.workspace_dir}",
    ]
    if context.shared_dir is not None:
        lines.append(f"shared_workspace: {context.shared_dir}")
    lines.append("[/HarpyBot request context]")
    return "\n".join(lines)


def build_prompt_with_context(
    text: str, context_block: str, *, reference_block: str = ""
) -> str:
    """Prepend the context block (and optional reference block) to the user's message."""
    parts = [part for part in (context_block, reference_block, text) if part]
    return "\n\n".join(parts)
