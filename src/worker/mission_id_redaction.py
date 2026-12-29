"""Remove internal mission and suggestion ids from owner-facing replies."""

from __future__ import annotations

import re

from worker.missions import Mission, MissionStore, MissionStoreError

_ID_RE = re.compile(r"(?<![\w-])([ms]-[0-9a-f]{8})(?![\w-])")
_LABEL_SPLIT_RE = re.compile(r"\s*\(|\s+[-–—]\s+")
_CONNECTOR = (
    r"(?:agora|antes|anteriormente|anterior|antiga|antigo|nova|novo|atual|"
    r"id|ids|c[oó]digo|miss[aã]o|now|previously|previous|former|old|new|current)"
)
_SEP = r"(?:->|[-–—|:,/]|→)"
_BEFORE_RE = re.compile(
    r"[ \t]*" + _SEP
    + r"(?:[ \t]*(?:" + _SEP + r"|(?<!\w)" + _CONNECTOR + r"(?!\w)))*[ \t]*$",
    re.IGNORECASE,
)
_ID_CONNECTOR_RE = re.compile(
    r"[ \t]+(?<!\w)(?:id|c[oó]digo)[ \t]*[:=]?[ \t]*$",
    re.IGNORECASE,
)
_TRAILING_CONNECTOR_RE = re.compile(
    r"[ \t]+(?:agora|antes|anteriormente|now|previously)[ \t]*[:=]?[ \t]*$",
    re.IGNORECASE,
)
_AFTER_RE = re.compile(r"^[ \t]*(?:[-–—|:,/]|->|→)[ \t]*")
_PAREN_CONNECTOR = (
    r"(?:substitu[ií]d[ao]|recriad[ao]|criad[ao]|substituindo|recriando|"
    r"sugest[aã]o|suggestion|por|pela|pelo|como|em|replaced|recreated|created|"
    r"by|with|as|e|and|vers[aã]o|version|nova|antigo)"
)
_PAREN_FILLER_RE = re.compile(
    r"(?:[\s,;:/|→-]|->|(?<!\w)(?:" + _CONNECTOR + r"|" + _PAREN_CONNECTOR
    + r")(?!\w))*",
    re.IGNORECASE,
)
_LIST_MARKER_RE = re.compile(r"[ \t]*(?:[-*•]|\d+[.)])[ \t]*")


def _line_mentions(line: str, label: str) -> bool:
    names = {label.strip(), _LABEL_SPLIT_RE.split(label.strip(), maxsplit=1)[0].strip()}
    for name in names:
        if name and re.search(
            r"(?<!\w)" + re.escape(name) + r"(?!\w)", line, re.IGNORECASE
        ):
            return True
    return False


def _formatting_bounds(line: str, start: int, end: int) -> tuple[int, int]:
    for marker in ("**", "__", "`"):
        size = len(marker)
        if (
            start >= size
            and line[start - size : start] == marker
            and line[end : end + size] == marker
        ):
            return start - size, end + size
    return start, end


def _enclosing_group(line: str, start: int, end: int) -> tuple[int, int] | None:
    for left, right in ("(", ")"), ("[", "]"), ("<", ">"):
        opening = line.rfind(left, 0, start)
        closing = line.find(right, end)
        if opening < 0 or closing < 0:
            continue
        if right in line[opening + 1 : start] or left in line[end:closing]:
            continue
        return opening, closing
    return None


def _remove_span(line: str, start: int, end: int) -> tuple[str, int]:
    """Remove a span and its dangling separator, returning the new line and cursor."""
    before, after = line[:start], line[end:]
    if before.rstrip(" \t").endswith(("(", "[", "<")):
        trailing = _AFTER_RE.match(after)
        if trailing is not None:
            before = before.rstrip(" \t")
            after = after[trailing.end() :]
        elif after.startswith((" ", "\t")) and before.endswith((" ", "\t")):
            after = after.lstrip(" \t")
        return before + after, len(before)
    at_beginning = not before.strip() or _LIST_MARKER_RE.fullmatch(before) is not None
    if at_beginning:
        trailing = _AFTER_RE.match(after)
        if trailing is not None:
            return before + after[trailing.end() :], len(before)
    else:
        prefix = _BEFORE_RE.search(before) or _ID_CONNECTOR_RE.search(before)
        if prefix is None and (not after.strip() or after.lstrip(" \t")[:1] in ".,;:!?)]}"):
            prefix = _TRAILING_CONNECTOR_RE.search(before)
        if prefix is not None and prefix.start() < len(before):
            remaining = before[: prefix.start()]
            if remaining.strip() and _LIST_MARKER_RE.fullmatch(remaining) is None:
                return remaining + after, len(remaining)
    if before.endswith((" ", "\t")):
        before = before.rstrip(" \t")
    if after.startswith((" ", "\t")):
        rest = after.lstrip(" \t")
        if not before.strip() or not rest or rest[0] in ".,;:!?)]}":
            after = rest
        else:
            after = " " + rest
    return before + after, len(before)


def redact_mission_ids(text: str, missions: list[Mission]) -> str:
    """Replace known mission ids with the contact label and remove suggestion ids.

    Only ids that belong to ``missions`` are touched. When the same line already
    mentions the contact label or its short name, the id is removed together with
    its separator or parenthetical wrapper.
    """
    if not text or ("m-" not in text and "s-" not in text):
        return text
    labels: dict[str, str | None] = {}
    for mission in missions:
        labels[mission.mission_id] = mission.target_label
        for suggestion in mission.suggestions:
            labels[suggestion.suggestion_id] = None
    for mission in missions:
        for suggestion in mission.suggestions:
            if suggestion.created_mission_id and suggestion.created_mission_id not in labels:
                labels[suggestion.created_mission_id] = suggestion.label

    def _drops(line: str, token: str) -> bool:
        label = labels[token]
        if label is None:
            return True
        without_ids = _ID_RE.sub(
            lambda m: "" if m.group(1) in labels else m.group(1), line
        )
        return _line_mentions(without_ids, label)

    def _line(line: str) -> str:
        pos = 0
        while True:
            match = next(
                (m for m in _ID_RE.finditer(line, pos) if m.group(1) in labels),
                None,
            )
            if match is None:
                return line
            token = match.group(1)
            start, end = match.start(1), match.end(1)
            fstart, fend = _formatting_bounds(line, start, end)
            if fstart >= pos:
                start, end = fstart, fend
            if not _drops(line, token):
                label = labels[token] or ""
                line = line[:start] + label + line[end:]
                pos = start + len(label)
                continue

            group = _enclosing_group(line, start, end)
            if group is not None and group[0] >= pos:
                opening, closing = group
                inside = line[opening + 1 : closing]
                found_ids = [m.group(1) for m in _ID_RE.finditer(inside)]
                removable = all(
                    found in labels and _drops(line, found) for found in found_ids
                )
                remainder = _ID_RE.sub("", inside).replace("`", "").replace("**", "")
                if removable and _PAREN_FILLER_RE.fullmatch(remainder):
                    line, pos = _remove_span(line, opening, closing + 1)
                    continue

            line, pos = _remove_span(line, start, end)

    return "\n".join(_line(line) for line in text.split("\n"))


def redact_profile_reply(store: MissionStore | None, profile: str, text: str) -> str:
    if store is None or not isinstance(text, str):
        return text
    try:
        missions = store.list_missions(profile, include_closed=True)
    except MissionStoreError:
        return text
    return redact_mission_ids(text, missions)
