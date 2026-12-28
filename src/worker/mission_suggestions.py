"""Deterministic normalization of mission next-step suggestions."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from worker.config import DEFAULT_MISSIONS_DISPLAY_TIMEZONE
from worker.missions import Mission, MissionSuggestion, parse_iso_with_offset

MAX_SUGGESTION_OPENING_CHARS = 500

_SOURCE_ID_RE = re.compile(r"^(\+?)([0-9]+)(?:@([A-Za-z0-9._-]+))?$")
_PHONE_RE = re.compile(r"^\+?[0-9\s().\-\u2010-\u2015]+$")
_NON_PHONE_SUFFIXES = frozenset({"lid", "g.us", "broadcast", "newsletter"})
_DATE_ONLY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DAY_MONTH_RE = re.compile(r"^([0-9]{1,2})/([0-9]{1,2})(?:/([0-9]{4}))?$")


def _brazilian_local(digits: str) -> bool:
    """True for a Brazilian area code followed by a landline or mobile number."""
    if len(digits) not in (10, 11):
        return False
    if digits[0] == "0" or digits[1] == "0":
        return False
    if len(digits) == 11:
        return digits[2] == "9"
    return digits[2] in "23456789"


def normalize_referral_chat_id(phone: str, source_chat_id: str) -> str | None:
    """Convert a referral phone into the same chat-id format as the source mission.

    Returns None when the number cannot be normalized unambiguously.
    """
    source = _SOURCE_ID_RE.fullmatch(source_chat_id.strip())
    if source is None:
        return None
    source_plus, source_digits, source_suffix = source.groups()
    if source_suffix and source_suffix.lower() in _NON_PHONE_SUFFIXES:
        return None

    value = phone.strip()
    if value.lower().startswith("tel:"):
        value = value[4:].strip()
    if "@" in value:
        value, _, suffix = value.partition("@")
        if not source_suffix or suffix != source_suffix:
            return None
    if not value or _PHONE_RE.fullmatch(value) is None:
        return None

    digits = "".join(ch for ch in value if "0" <= ch <= "9")
    international = value.startswith("+")
    if not international and digits.startswith("00"):
        international = True
        digits = digits[2:]

    brazilian_source = source_digits.startswith("55") and _brazilian_local(source_digits[2:])

    if international:
        normalized = digits
        if normalized.startswith("55") and not _brazilian_local(normalized[2:]):
            return None
    elif brazilian_source:
        if _brazilian_local(digits):
            normalized = "55" + digits
        elif digits.startswith("0") and _brazilian_local(digits[1:]):
            normalized = "55" + digits[1:]
        elif digits.startswith("55") and _brazilian_local(digits[2:]):
            normalized = digits
        else:
            return None
    else:
        # Without a known local numbering plan, only explicit international
        # numbers are unambiguous.
        return None

    if not (8 <= len(normalized) <= 15) or normalized.startswith("0"):
        return None
    if len(set(normalized)) == 1:
        return None

    if source_suffix:
        return f"{source_plus}{normalized}@{source_suffix}"
    return f"{source_plus}{normalized}"


def suggestion_timezone(
    mission: Mission, display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE
) -> str:
    return (mission.quiet_hours.timezone if mission.quiet_hours else None) or display_timezone


def _zone(tz_name: str) -> ZoneInfo | timezone:
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def local_datetime(now: datetime, tz_name: str) -> datetime:
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(_zone(tz_name))


def parse_follow_up_date(raw: object, *, now: datetime, tz_name: str) -> datetime:
    """Parse a future follow-up date; raise ValueError('invalid') or ValueError('past')."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("invalid")
    cleaned = raw.strip()
    try:
        if _DATE_ONLY_RE.match(cleaned):
            year, month, day = (int(part) for part in cleaned.split("-"))
            start = datetime(year, month, day, 9, 0, 0, tzinfo=_zone(tz_name)).astimezone(
                timezone.utc
            )
        else:
            start = parse_iso_with_offset(cleaned)
    except (ValueError, OverflowError):
        raise ValueError("invalid") from None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if start <= now:
        raise ValueError("past")
    return start


def sanitize_follow_up_suggestions(
    suggestions: tuple[MissionSuggestion, ...], *, now: datetime, tz_name: str
) -> tuple[MissionSuggestion, ...]:
    """Drop invalid/past follow-ups and resolve day/month dates to the next occurrence."""
    result: list[MissionSuggestion] = []
    local_now = local_datetime(now, tz_name)
    for item in suggestions:
        if item.kind != "follow_up_at":
            result.append(item)
            continue
        raw = (item.follow_up_at or "").strip()
        match = _DAY_MONTH_RE.fullmatch(raw)
        if match:
            day, month = int(match.group(1)), int(match.group(2))
            years = (
                [int(match.group(3))]
                if match.group(3)
                else list(range(local_now.year, min(local_now.year + 9, 10000)))
            )
            resolved: str | None = None
            for year in years:
                candidate = f"{year:04d}-{month:02d}-{day:02d}"
                try:
                    parse_follow_up_date(candidate, now=now, tz_name=tz_name)
                except ValueError:
                    continue
                resolved = candidate
                break
            if resolved is None:
                continue
            label = f"Retomar em {resolved}" if item.label == f"Retomar em {raw}" else item.label
            result.append(replace(item, follow_up_at=resolved, label=label))
            continue
        try:
            parse_follow_up_date(raw, now=now, tz_name=tz_name)
        except ValueError:
            continue
        result.append(item)
    return tuple(result)
