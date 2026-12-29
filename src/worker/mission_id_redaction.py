"""Remove internal mission and suggestion ids from owner-facing replies."""

from __future__ import annotations

import re

from worker.missions import Mission, MissionStore, MissionStoreError

_ID_RE = re.compile(r"(?<![\w-])([ms]-[0-9a-f]{8})(?![\w-])")
WRAPPERS = (("`", "`"), ("(", ")"), ("[", "]"), ("<", ">"))


def redact_mission_ids(text: str, missions: list[Mission]) -> str:
    """Replace known mission ids with the contact label and remove suggestion ids.

    Only ids that belong to ``missions`` are touched. When the contact label is
    already written right before the id, the id (and its wrapper) is removed.
    """
    if not text or ("m-" not in text and "s-" not in text):
        return text
    labels: dict[str, str | None] = {}
    for mission in missions:
        labels[mission.mission_id] = mission.target_label
        for suggestion in mission.suggestions:
            labels[suggestion.suggestion_id] = None
            if suggestion.created_mission_id and suggestion.created_mission_id not in labels:
                labels[suggestion.created_mission_id] = suggestion.label

    out: list[str] = []
    pos = 0
    for match in _ID_RE.finditer(text):
        if match.start() < pos:
            continue
        token = match.group(1)
        if token not in labels:
            continue
        start, end = match.start(1), match.end(1)
        for left, right in WRAPPERS:
            if start > 0 and text[start - 1] == left and text[end : end + 1] == right:
                start -= 1
                end += 1
                break
        label = labels[token]
        chunk = text[pos:start]
        before = "".join(out) + chunk
        if label is not None and not before.rstrip().casefold().endswith(label.casefold()):
            out.append(chunk)
            out.append(label)
            pos = end
            continue
        if chunk.endswith(" ") or chunk.endswith("\n"):
            chunk = chunk[:-1]
        out.append(chunk)
        pos = end
        rest = text[pos:]
        if rest.startswith(" ") and (len(rest) == 1 or rest[1] in ".,;:!?"):
            pos += 1
    out.append(text[pos:])
    cleaned = "".join(out)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    return cleaned


def redact_profile_reply(store: MissionStore | None, profile: str, text: str) -> str:
    if store is None or not isinstance(text, str):
        return text
    try:
        missions = store.list_missions(profile, include_closed=True)
    except MissionStoreError:
        return text
    return redact_mission_ids(text, missions)
