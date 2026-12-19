"""Admin ``/newtopic`` control command parsing.

Syntax (sent inside the forum supergroup, or in the admin private chat when the
admin profile has exactly one forum chat registered in ``topics.json``)::

    /newtopic role=<role> [name=<topic name>] [tools=<tool1,tool2>] [notify=<true|false>]

Options may appear in any order; ``name`` may contain spaces and runs until the
next ``key=`` option. ``tools`` is a comma-separated list of tool names (empty
by default); ``notify`` defaults to ``false``. The parser is pure and never
echoes raw text in errors: only a short reason code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

NEW_TOPIC_COMMAND = "/newtopic"
USAGE_TEXT = (
    "Usage: /newtopic role=<role> [name=<topic name>] "
    "[tools=<tool1,tool2>] [notify=<true|false>]"
)

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_OPTION_RE = re.compile(r"(?:^|\s)([A-Za-z_][A-Za-z0-9_]*)=")
_OPTION_KEYS = frozenset({"role", "name", "tools", "notify"})
_TRUE_VALUES = frozenset({"true", "1", "yes", "on"})
_FALSE_VALUES = frozenset({"false", "0", "no", "off"})
_MAX_NAME_LENGTH = 128


class TopicCommandError(Exception):
    """Invalid ``/newtopic`` command (short reason code only, never raw text)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class NewTopicRequest:
    role: str
    name: str
    tools: tuple[str, ...] = ()
    can_notify: bool = False


def is_newtopic_command(text: str) -> bool:
    """True when ``text`` is a worker-handled ``/newtopic`` command."""
    if not isinstance(text, str):
        return False
    stripped = text.lstrip()
    if not stripped.startswith(NEW_TOPIC_COMMAND):
        return False
    rest = _strip_mention(stripped[len(NEW_TOPIC_COMMAND):])
    return rest == "" or rest[0].isspace()


def parse_newtopic_command(text: str) -> NewTopicRequest:
    """Parse ``/newtopic`` options into a validated request."""
    body = _strip_mention(text.lstrip()[len(NEW_TOPIC_COMMAND):]).strip()
    if not body:
        raise TopicCommandError("missing_options")

    matches = list(_OPTION_RE.finditer(body))
    if not matches:
        raise TopicCommandError("missing_options")
    if body[: matches[0].start()].strip():
        raise TopicCommandError("invalid_syntax")

    options: dict[str, str] = {}
    for index, match in enumerate(matches):
        key = match.group(1).lower()
        value_start = match.end()
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(body)
        if key not in _OPTION_KEYS:
            raise TopicCommandError("unknown_option")
        if key in options:
            raise TopicCommandError("duplicate_option")
        options[key] = body[value_start:value_end].strip()

    raw_role = options.get("role", "").strip()
    if not raw_role:
        raise TopicCommandError("missing_role")
    if not _TOKEN_RE.fullmatch(raw_role):
        raise TopicCommandError("invalid_role")

    name = options["name"].strip() if "name" in options else raw_role
    if (
        not name
        or len(name) > _MAX_NAME_LENGTH
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
    ):
        raise TopicCommandError("invalid_name")

    tools: list[str] = []
    raw_tools = options.get("tools", "").strip()
    if raw_tools:
        for raw_tool in raw_tools.split(","):
            tool = raw_tool.strip()
            if not tool or not _TOKEN_RE.fullmatch(tool):
                raise TopicCommandError("invalid_tools")
            if tool not in tools:
                tools.append(tool)

    can_notify = False
    if "notify" in options:
        raw_notify = options["notify"].strip().casefold()
        if raw_notify in _TRUE_VALUES:
            can_notify = True
        elif raw_notify in _FALSE_VALUES:
            can_notify = False
        else:
            raise TopicCommandError("invalid_notify")

    return NewTopicRequest(
        role=raw_role, name=name, tools=tuple(tools), can_notify=can_notify
    )


def _strip_mention(rest: str) -> str:
    if not rest.startswith("@"):
        return rest
    end = 0
    while end < len(rest) and not rest[end].isspace():
        end += 1
    return rest[end:]
