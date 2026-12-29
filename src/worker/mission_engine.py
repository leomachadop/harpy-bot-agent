"""Deterministic ingress, deduplication, debounce, auto-mode, and state coordinator.

All ingress gates run deterministically before any LLM call:
- Ignore unsupported event types, self-sent messages (``from_me``), group chats,
  and empty text.
- Ignore chats that have no active (non-closed) mission (zero LLM tokens).
- Deduplicate by ``message_id`` against ``processed_message_ids``.
- Record incoming messages for paused/waiting/pending missions without triggering
  duplicate evaluations or replies.
- Auto-close missions that reached their deadline or outbound message cap without
  invoking the LLM.
- Debounce consecutive inbound messages per mission before running a single
  isolated evaluation turn.
- Validate replies with the deterministic DLP filter. In ``auto`` mode, send
  only when schema is valid, DLP passes, outside quiet hours, within deadline,
  and under ``max_outbound_messages``; any DLP violation or delivery error
  fails closed to ``pending_approval``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from worker.config import DEFAULT_MISSIONS_DISPLAY_TIMEZONE, PROFILE_NAMES
from worker.mission_delivery import MissionDeliveryClient, MissionDeliveryError
from worker.mission_dlp import inspect_commitment_guard, inspect_reply
from worker.mission_evaluator import EvaluationDecision, MissionEvaluator
from worker.mission_suggestions import sanitize_follow_up_suggestions, suggestion_timezone
from worker.missions import (
    DEFAULT_MISSION_CHANNEL,
    MAX_HISTORY_ENTRIES,
    MAX_PROCESSED_MESSAGE_IDS,
    Mission,
    MissionAuditLog,
    MissionHistoryEntry,
    MissionStore,
    hash_opening_message,
    is_within_quiet_hours,
    parse_iso_utc,
    utc_now_iso,
)

logger = logging.getLogger("worker.mission_engine")

RAPID_AUTO_REPLY_WINDOW = timedelta(minutes=10)
RAPID_AUTO_REPLY_THRESHOLD = 3
REPEATED_CONTACT_MIN_CHARS = 15


def _normalized_text(text: str) -> str:
    return " ".join(text.casefold().split())


def detect_reply_loop(mission: Mission, now: datetime) -> str | None:
    """Return a loop reason when automatic replies should be held for the owner.

    - repeated_contact_message: the latest contact message, if at least 15 characters
      long, repeats an earlier one.
    - rapid_auto_replies: at least 3 outbound messages were sent in the last 10 minutes.
    """
    contact_texts = [
        _normalized_text(entry.text) for entry in mission.history if entry.role == "contact"
    ]
    if (
        len(contact_texts) >= 2
        and len(contact_texts[-1]) >= REPEATED_CONTACT_MIN_CHARS
        and contact_texts[-1] in contact_texts[:-1]
    ):
        return "repeated_contact_message"
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    recent = 0
    for entry in mission.history:
        if entry.role != "outbound":
            continue
        try:
            sent_at = parse_iso_utc(entry.ts)
        except ValueError:
            continue
        if timedelta(0) <= now - sent_at <= RAPID_AUTO_REPLY_WINDOW:
            recent += 1
    if recent >= RAPID_AUTO_REPLY_THRESHOLD:
        return "rapid_auto_replies"
    return None


_OWNER_END_REASONS = frozenset({"owner_closed", "owner_cancelled"})


def _owner_ended(mission: Mission) -> bool:
    return mission.status == "closed" and mission.close_reason in _OWNER_END_REASONS


def _newer_mission(candidate: Mission, mission: Mission, candidate_index: int, index: int) -> bool:
    try:
        if candidate.created_at and mission.created_at:
            left, right = parse_iso_utc(candidate.created_at), parse_iso_utc(mission.created_at)
            if left != right:
                return left > right
    except (ValueError, TypeError):
        pass
    return candidate_index > index


def _group_summary_members(members: list[Mission]) -> list[Mission]:
    """Keep real results while dropping superseded and unused cancelled missions."""
    relevant: list[Mission] = []
    for index, mission in enumerate(members):
        if _owner_ended(mission):
            superseded = any(
                other.channel == mission.channel
                and other.target_chat_id.strip() == mission.target_chat_id.strip()
                and other.mission_id != mission.mission_id
                and _newer_mission(other, mission, other_index, index)
                for other_index, other in enumerate(members)
            )
            if superseded:
                continue
            if mission.close_reason == "owner_cancelled" and not (
                mission.last_contact_at
                or any(entry.role == "contact" for entry in mission.history)
            ):
                continue
        relevant.append(mission)
    return relevant


DEFAULT_DEBOUNCE_SECONDS = 12.0
# Upper bound on how long the first message of a burst waits, even if later
# messages keep resetting the debounce timer.
DEFAULT_DEBOUNCE_MAX_WAIT_SECONDS = 30.0
_GROUP_CHAT_SUFFIXES: tuple[str, ...] = ("@g.us", "@broadcast")
_SUPPORTED_ENVELOPE_EVENTS: frozenset[str] = frozenset({"message"})


@dataclass(frozen=True)
class InboundMissionMessage:
    """Provider-agnostic inbound message normalized from a webhook payload."""

    message_id: str
    chat_id: str
    text: str
    from_me: bool
    is_group: bool
    channel: str = DEFAULT_MISSION_CHANNEL
    profile: str = "admin"
    timestamp: str | None = None


@dataclass(frozen=True)
class MissionNotification:
    """Structured notification emitted for owner visibility (Telegram notifier)."""

    event: str
    mission: Mission
    violations: tuple[str, ...] = ()
    guard_reasons: tuple[str, ...] = ()
    group_members: tuple[Mission, ...] = ()


def _first_str(mapping: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _first_bool(mapping: Mapping[str, Any], *keys: str) -> bool:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, bool):
            return value
    return False


def parse_inbound_webhook(
    payload: Any,
    *,
    default_profile: str = "admin",
    default_channel: str = DEFAULT_MISSION_CHANNEL,
) -> InboundMissionMessage | None:
    """Normalize flat or nested webhook payloads into ``InboundMissionMessage``.

    Returns ``None`` when the payload represents an unsupported event type.
    """
    if not isinstance(payload, Mapping):
        return None

    event_name = payload.get("event")
    if event_name is not None:
        if not isinstance(event_name, str) or event_name not in _SUPPORTED_ENVELOPE_EVENTS:
            return None

    nested = payload.get("payload")
    source: Mapping[str, Any] = nested if isinstance(nested, Mapping) else payload

    chat_id = _first_str(source, "chat_id", "chatId", "from")
    text = _first_str(source, "text", "body")
    message_id = _first_str(source, "message_id", "messageId", "id")
    from_me = _first_bool(source, "from_me", "fromMe")
    is_group = _first_bool(source, "is_group", "isGroup") or any(
        chat_id.endswith(suffix) for suffix in _GROUP_CHAT_SUFFIXES
    )
    channel = _first_str(payload, "channel") or _first_str(source, "channel") or default_channel
    profile = _first_str(payload, "profile") or _first_str(source, "profile") or default_profile
    if profile not in PROFILE_NAMES:
        profile = default_profile

    raw_ts = source.get("timestamp") or payload.get("timestamp")
    timestamp: str | None = None
    if isinstance(raw_ts, str) and raw_ts.strip():
        timestamp = raw_ts.strip()
    elif isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool):
        try:
            timestamp = utc_now_iso(datetime.fromtimestamp(float(raw_ts), tz=timezone.utc))
        except (ValueError, OSError, OverflowError):
            timestamp = None

    return InboundMissionMessage(
        message_id=message_id,
        chat_id=chat_id,
        text=text,
        from_me=from_me,
        is_group=is_group,
        channel=channel,
        profile=profile,
        timestamp=timestamp,
    )


class MissionEngine:
    """Coordinates webhook ingress, deduplication, debouncing, and mission evaluation."""

    def __init__(
        self,
        *,
        store: MissionStore,
        evaluator: MissionEvaluator,
        delivery: MissionDeliveryClient | None = None,
        audit_log: MissionAuditLog | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        debounce_max_wait_seconds: float = DEFAULT_DEBOUNCE_MAX_WAIT_SECONDS,
        default_profile: str = "admin",
        default_channel: str = DEFAULT_MISSION_CHANNEL,
        on_notify: Callable[[MissionNotification], None] | None = None,
        now_fn: Callable[[], datetime] | None = None,
        telegram_state: Any | None = None,
        owner_takeover_on_from_me: bool = False,
        display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
    ) -> None:
        self._store = store
        self._evaluator = evaluator
        self._delivery = delivery
        self._audit = audit_log
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._debounce_max_wait_seconds = max(
            self._debounce_seconds, float(debounce_max_wait_seconds)
        )
        self._default_profile = default_profile
        self._default_channel = default_channel
        self._on_notify = on_notify
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._telegram_state = telegram_state
        self._owner_takeover_on_from_me = bool(owner_takeover_on_from_me)
        self.display_timezone = display_timezone
        self._notified_groups_mem: set[str] = set()
        self._group_lock = threading.Lock()

        self._debounce_lock = threading.Lock()
        self._timers: dict[tuple[str, str], threading.Timer] = {}
        self._buffers: dict[tuple[str, str], list[str]] = {}
        self._buffer_started: dict[tuple[str, str], float] = {}
        self._buffer_received: dict[tuple[str, str], float] = {}
        self._stopped = False

    @property
    def store(self) -> MissionStore:
        return self._store

    def now(self) -> datetime:
        """Return the engine clock (injectable for tests)."""
        return self._now_fn()

    @property
    def delivery(self) -> MissionDeliveryClient | None:
        return self._delivery

    @property
    def audit_log(self) -> MissionAuditLog | None:
        return self._audit

    @property
    def telegram_state(self) -> Any | None:
        return self._telegram_state

    def stop(self) -> None:
        """Cancel all pending debounce timers cleanly."""
        with self._debounce_lock:
            self._stopped = True
            timers = list(self._timers.values())
            self._timers.clear()
            self._buffers.clear()
            self._buffer_started.clear()
            self._buffer_received.clear()
        for timer in timers:
            timer.cancel()

    def audit(
        self,
        profile: str,
        *,
        mission_id: str,
        event: str,
        decision: str = "",
        reason: str = "",
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if self._audit is None:
            return
        try:
            self._audit.record(
                profile,
                mission_id=mission_id,
                event=event,
                decision=decision,
                reason=reason,
                details=details,
            )
        except Exception as exc:  # noqa: BLE001 - audit failure must not break state
            logger.warning(
                "mission_audit_write_failed mission_id=%s error_type=%s",
                mission_id,
                type(exc).__name__,
            )

    def handle_inbound(self, payload: Any) -> dict[str, Any]:
        """Process one inbound webhook payload through deterministic gates."""
        msg = parse_inbound_webhook(
            payload,
            default_profile=self._default_profile,
            default_channel=self._default_channel,
        )
        if msg is None:
            return {"status": "ignored", "reason": "unsupported_event"}
        if msg.from_me:
            if self._owner_takeover_on_from_me and not msg.is_group and msg.chat_id and msg.text:
                takeover = self._handle_owner_takeover(msg)
                if takeover is not None:
                    return takeover
            return {"status": "ignored", "reason": "from_me"}
        if msg.is_group:
            return {"status": "ignored", "reason": "group_chat"}
        if not msg.chat_id:
            return {"status": "ignored", "reason": "missing_chat_id"}
        if not msg.text:
            return {"status": "ignored", "reason": "empty_text"}

        mission = self._store.find_active_by_chat(msg.profile, msg.chat_id)
        if mission is None:
            return {"status": "ignored", "reason": "no_active_mission"}

        duplicate = False
        entry_ts = msg.timestamp or utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(
            role="contact",
            text=msg.text,
            ts=entry_ts,
            message_id=msg.message_id or None,
        )

        def _record_inbound(current: Mission) -> Mission:
            nonlocal duplicate
            if msg.message_id and msg.message_id in current.processed_message_ids:
                duplicate = True
                return current
            next_ids = current.processed_message_ids
            if msg.message_id:
                next_ids = (*next_ids, msg.message_id)[-MAX_PROCESSED_MESSAGE_IDS:]
            next_history = (*current.history, entry)[-MAX_HISTORY_ENTRIES:]
            return replace(
                current,
                processed_message_ids=next_ids,
                history=next_history,
                last_contact_at=entry_ts,
            )

        mission = self._store.update_mission(msg.profile, mission.mission_id, _record_inbound)
        if duplicate:
            self.audit(
                msg.profile,
                mission_id=mission.mission_id,
                event="ingress_ignored",
                reason="duplicate_message",
            )
            return {
                "status": "ignored",
                "reason": "duplicate_message",
                "mission_id": mission.mission_id,
            }

        self.audit(
            msg.profile,
            mission_id=mission.mission_id,
            event="ingress_received",
            decision=mission.status,
            details={"message_id": msg.message_id} if msg.message_id else None,
        )
        logger.info(
            "mission_ingress_received mission_id=%s status=%s",
            mission.mission_id,
            mission.status,
        )

        if mission.status == "scheduled":
            # Scheduled missions have not started: keep the inbound message in
            # history, tell the owner, and never evaluate, reply, or start early.
            self.audit(
                mission.profile,
                mission_id=mission.mission_id,
                event="inbound_while_scheduled",
                decision="recorded",
                reason="mission_not_started",
            )
            self.emit_notification(
                MissionNotification(event="inbound_while_scheduled", mission=mission)
            )
            return {
                "status": "recorded",
                "reason": "mission_scheduled",
                "mission_id": mission.mission_id,
            }

        if mission.status != "active":
            return {
                "status": "recorded",
                "reason": f"mission_{mission.status}",
                "mission_id": mission.mission_id,
            }

        closed_reason = self.check_deterministic_limits(mission)
        if closed_reason is not None:
            self.close_for_limit(mission, closed_reason)
            return {
                "status": "closed",
                "reason": closed_reason,
                "mission_id": mission.mission_id,
            }

        self._schedule_evaluation(msg.profile, mission.mission_id, msg.text)
        return {"status": "accepted", "mission_id": mission.mission_id}

    def check_deterministic_limits(self, mission: Mission) -> str | None:
        if mission.deadline_at is not None:
            try:
                deadline = parse_iso_utc(mission.deadline_at)
            except ValueError:
                deadline = None
            if deadline is not None and self._now_fn() >= deadline:
                return "deadline_reached"
        if mission.outbound_count >= mission.max_outbound_messages:
            return "max_outbound_reached"
        return None

    def close_for_limit(self, mission: Mission, reason: str) -> Mission:
        summary = (
            "Mission closed automatically because the deadline was reached."
            if reason == "deadline_reached"
            else "Mission closed automatically because the maximum outbound message limit was reached."
        )

        def _close(current: Mission) -> Mission:
            return replace(
                current,
                status="closed",
                close_reason=reason,
                close_summary=summary,
                pending_reply=None,
                pending_question=None,
                scheduled_initial_message=None,
                schedule_activated=(
                    True if current.status == "scheduled" else current.schedule_activated
                ),
            )

        closed = self._store.update_mission(mission.profile, mission.mission_id, _close)
        logger.info(
            "mission_auto_closed mission_id=%s reason=%s",
            closed.mission_id,
            reason,
        )
        self.audit(
            closed.profile,
            mission_id=closed.mission_id,
            event="mission_closed",
            decision="auto_close",
            reason=reason,
        )
        self.notify_mission_closed(closed)
        return closed

    def deliver_outbound_reply(
        self,
        mission: Mission,
        text: str,
        *,
        source: str,
        mark_followup: bool = False,
    ) -> Mission:
        """Send ``text`` via the configured delivery client and update mission state."""
        if self._delivery is None or not self._delivery.is_configured:
            raise MissionDeliveryError("outbound delivery URL is not configured")
        self._delivery.send_message(
            channel=mission.channel,
            chat_id=mission.target_chat_id,
            text=text,
            mission_id=mission.mission_id,
        )
        sent_ts = utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(role="outbound", text=text, ts=sent_ts)

        closed_by_intent = False

        def _record_sent(current: Mission) -> Mission:
            nonlocal closed_by_intent
            closed_by_intent = False
            updates: dict[str, Any] = {
                "status": "active",
                "outbound_count": current.outbound_count + 1,
                "last_outbound_at": sent_ts,
                "pending_reply": None,
                "pending_question": None,
                "history": (*current.history, entry)[-MAX_HISTORY_ENTRIES:],
            }
            if mark_followup:
                updates["followup_count"] = current.followup_count + 1
                updates["last_followup_at"] = sent_ts
            if current.pending_close_reason:
                closed_by_intent = True
                updates["status"] = "closed"
                updates["close_reason"] = current.pending_close_reason
                updates["close_summary"] = current.pending_close_summary or "Missão encerrada."
                updates["pending_close_reason"] = None
                updates["pending_close_summary"] = None
            return replace(current, **updates)

        updated = self._store.update_mission(mission.profile, mission.mission_id, _record_sent)
        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="outbound_sent",
            decision=source,
            details={"outbound_count": updated.outbound_count},
        )
        if closed_by_intent:
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="mission_closed",
                decision="reply_and_close",
                reason=updated.close_reason or "closed",
            )
            self.notify_mission_closed(
                updated, auto_sent=(source in ("hybrid_auto", "auto_deferred") and updated.mode == "hybrid")
            )
        return updated

    def dispatch_initial_message(
        self, mission: Mission, text: str, *, check_commitments: bool = False
    ) -> tuple[Mission, str, tuple[str, ...]]:
        """Send an owner-requested opening message for a freshly created mission.

        Runs the deterministic DLP check first and always fails closed: a DLP
        violation, an unconfigured delivery client, or a delivery error parks
        ``text`` as ``pending_reply`` in ``pending_approval`` so the owner can
        approve, edit, or reject it. The mission itself is never lost.

        Returns ``(mission, outcome, violations)`` where ``outcome`` is one of
        ``"sent"``, ``"dlp_blocked"``, or ``"delivery_failed"``.
        """
        dlp = inspect_reply(text, mission.allowed_facts)
        if not dlp.ok:
            updated = self._hold_initial_message(mission, text)
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="initial_message_dlp_blocked",
                decision="pending_approval",
                reason="dlp_violation",
                details={"violations": list(dlp.violations)},
            )
            self.emit_notification(
                MissionNotification(
                    event="initial_message_dlp_blocked",
                    mission=updated,
                    violations=dlp.violations,
                )
            )
            return updated, "dlp_blocked", dlp.violations

        if check_commitments:
            guard = inspect_commitment_guard(text)
            if guard.triggered:
                updated = self._hold_initial_message(mission, text)
                self.audit(
                    updated.profile,
                    mission_id=updated.mission_id,
                    event="initial_message_commitment_held",
                    decision="pending_approval",
                    reason="commitment_guard",
                    details={"guard_reasons": list(guard.reasons)},
                )
                self.emit_notification(
                    MissionNotification(
                        event="pending_approval",
                        mission=updated,
                        guard_reasons=guard.reasons,
                    )
                )
                return updated, "commitment_held", ()

        failure_reason = ""
        status_code: int | None = None
        if self._delivery is None or not self._delivery.is_configured:
            failure_reason = "delivery_not_configured"
        else:
            try:
                self._delivery.send_message(
                    channel=mission.channel,
                    chat_id=mission.target_chat_id,
                    text=text,
                    mission_id=mission.mission_id,
                )
            except MissionDeliveryError as exc:
                failure_reason = "delivery_error"
                status_code = exc.status_code
                logger.warning(
                    "mission_initial_delivery_failed mission_id=%s status_code=%s",
                    mission.mission_id,
                    exc.status_code,
                )

        if failure_reason:
            updated = self._hold_initial_message(mission, text)
            details: dict[str, Any] = {"reason": failure_reason}
            if status_code is not None:
                details["status_code"] = status_code
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="initial_message_delivery_failed",
                decision="pending_approval",
                reason=failure_reason,
                details=details,
            )
            self.emit_notification(
                MissionNotification(
                    event="initial_message_delivery_failed", mission=updated
                )
            )
            return updated, "delivery_failed", ()

        sent_ts = utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(role="outbound", text=text, ts=sent_ts)

        def _record_sent(current: Mission) -> Mission:
            return replace(
                current,
                status="active",
                outbound_count=current.outbound_count + 1,
                last_outbound_at=sent_ts,
                pending_reply=None,
                pending_question=None,
                history=(*current.history, entry)[-MAX_HISTORY_ENTRIES:],
            )

        updated = self._store.update_mission(
            mission.profile, mission.mission_id, _record_sent
        )
        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="initial_message_sent",
            decision="sent",
            details={"outbound_count": updated.outbound_count},
        )
        return updated, "sent", ()

    def _hold_initial_message(self, mission: Mission, text: str) -> Mission:
        return self._store.update_mission(
            mission.profile,
            mission.mission_id,
            lambda m: replace(
                m,
                status="pending_approval",
                pending_reply=text,
                pending_question=None,
            ),
        )

    def evaluate_now(
        self, profile: str, mission_id: str, messages: list[str]
    ) -> None:
        """Run an isolated evaluation turn synchronously (used after owner answers)."""
        self._evaluate_mission(profile, mission_id, messages)

    def _schedule_evaluation(
        self, profile: str, mission_id: str, message_text: str
    ) -> None:
        if self._debounce_seconds <= 0.0:
            self._evaluate_mission(profile, mission_id, [message_text])
            return

        key = (profile, mission_id)
        with self._debounce_lock:
            if self._stopped:
                return
            now = time.monotonic()
            self._buffers.setdefault(key, []).append(message_text)
            started = self._buffer_started.setdefault(key, now)
            self._buffer_received[key] = now
            existing = self._timers.pop(key, None)
            if existing is not None:
                existing.cancel()
            # Each new message restarts the quiet period, but never beyond the
            # maximum wait measured from the first message of the burst.
            remaining_cap = self._debounce_max_wait_seconds - (now - started)
            delay = max(0.0, min(self._debounce_seconds, remaining_cap))
            timer = threading.Timer(
                delay,
                self._flush_debounced,
                args=(profile, mission_id),
            )
            timer.daemon = True
            self._timers[key] = timer
            timer.start()

    def _flush_debounced(self, profile: str, mission_id: str) -> None:
        key = (profile, mission_id)
        with self._debounce_lock:
            if self._stopped:
                return
            self._timers.pop(key, None)
            messages = self._buffers.pop(key, [])
            self._buffer_started.pop(key, None)
            received = self._buffer_received.pop(key, None)
        if not messages:
            return
        waited_ms = (
            int((time.monotonic() - received) * 1000) if received is not None else -1
        )
        logger.info(
            "mission_debounce_elapsed mission_id=%s messages=%d since_last_ingress_ms=%d",
            mission_id,
            len(messages),
            waited_ms,
        )
        try:
            self._evaluate_mission(profile, mission_id, messages)
        except Exception as exc:  # noqa: BLE001 - timer thread must not crash silently
            logger.warning(
                "mission_debounce_eval_failed mission_id=%s error_type=%s",
                mission_id,
                type(exc).__name__,
            )

    def _evaluate_mission(
        self, profile: str, mission_id: str, new_messages: list[str]
    ) -> None:
        mission = self._store.get_mission(profile, mission_id)
        if mission is None or mission.status != "active":
            return

        closed_reason = self.check_deterministic_limits(mission)
        if closed_reason is not None:
            self.close_for_limit(mission, closed_reason)
            return

        started = time.monotonic()
        logger.info(
            "mission_evaluation_started mission_id=%s messages=%d",
            mission_id,
            len(new_messages),
        )
        outcome = "error"
        try:
            if isinstance(self._evaluator, MissionEvaluator):
                decision = self._evaluator.evaluate(mission, new_messages, now=self.now())
            else:
                decision = self._evaluator.evaluate(mission, new_messages)
            outcome = str(getattr(decision, "action", "unknown"))
        finally:
            logger.info(
                "mission_evaluation_finished mission_id=%s outcome=%s duration_ms=%d",
                mission_id,
                outcome,
                int((time.monotonic() - started) * 1000),
            )
        self._apply_decision(mission, decision)

    def _handle_owner_takeover(self, msg: InboundMissionMessage) -> dict[str, Any] | None:
        mission = self._store.find_active_by_chat(msg.profile, msg.chat_id)
        if mission is None or mission.status not in ("active", "pending_approval", "waiting_owner"):
            return None
        for entry in reversed(mission.history):
            if entry.role == "outbound":
                if entry.text.strip() == msg.text.strip():
                    return {"status": "ignored", "reason": "from_me_echo", "mission_id": mission.mission_id}
                break
        entry_ts = msg.timestamp or utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(
            role="owner",
            text=msg.text,
            ts=entry_ts,
            message_id=msg.message_id or None,
        )

        def _pause(current: Mission) -> Mission:
            return replace(
                current,
                status="paused",
                pending_reply=None,
                pending_question=None,
                pending_close_reason=None,
                pending_close_summary=None,
                history=(*current.history, entry)[-MAX_HISTORY_ENTRIES:],
            )

        updated = self._store.update_mission(msg.profile, mission.mission_id, _pause)
        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="owner_takeover",
            decision="paused",
            reason="from_me_outbound",
        )
        self.emit_notification(MissionNotification(event="owner_takeover", mission=updated))
        return {"status": "paused", "reason": "owner_takeover", "mission_id": updated.mission_id}

    def notify_mission_closed(self, closed: Mission, *, auto_sent: bool = False) -> None:
        """Emit close notification and, when all members of a group are closed, a consolidated summary.

        Owner-ended missions are left out only when a newer mission for the same
        chat exists in the group, or when they were cancelled before any contact
        message. Pending suggestions are still shown to the owner. A scheduled
        member that has not finished still holds the summary; move it to another
        group to get the comparison of the members that finished.
        """
        event = "hybrid_auto_sent_and_closed" if auto_sent else "closed"
        if closed.group:
            members = [
                m for m in self._store.list_missions(closed.profile, include_closed=True)
                if m.group == closed.group
            ]
            if len(members) > 1:
                relevant = _group_summary_members(members)
                owner_ended = _owner_ended(closed)
                has_pending_suggestions = any(s.status == "pending" for s in closed.suggestions)
                included = any(m.mission_id == closed.mission_id for m in relevant)
                if len(relevant) > 1:
                    all_closed = all(m.status == "closed" for m in relevant)
                    if not all_closed:
                        # Suppress routine per-mission close notices while sibling missions are still
                        # running, unless there are actionable suggestions or a hybrid auto-send to show.
                        if has_pending_suggestions or (auto_sent and not owner_ended):
                            self.emit_notification(MissionNotification(event=event, mission=closed))
                        return
                    sent = self._emit_group_summary(
                        closed.profile, closed.group, relevant, anchor=closed
                    )
                    if has_pending_suggestions and (not included or (owner_ended and not sent)):
                        self.emit_notification(MissionNotification(event=event, mission=closed))
                    return
                if owner_ended and not has_pending_suggestions:
                    return
        self.emit_notification(MissionNotification(event=event, mission=closed))

    def maybe_emit_group_summary(self, profile: str, group: str) -> None:
        """Send the group comparison if a group edit left every remaining member closed."""
        members = [
            m for m in self._store.list_missions(profile, include_closed=True) if m.group == group
        ]
        relevant = _group_summary_members(members)
        if len(relevant) > 1 and all(m.status == "closed" for m in relevant):
            self._emit_group_summary(profile, group, relevant, anchor=relevant[-1])

    def _emit_group_summary(
        self, profile: str, group: str, members: list[Mission], *, anchor: Mission
    ) -> bool:
        if self._claim_group_summary(profile, group, [m.mission_id for m in members]):
            self.audit(
                profile,
                mission_id=anchor.mission_id,
                event="group_completed",
                decision="summary_sent",
                details={"group": group, "member_count": len(members)},
            )
            self.emit_notification(
                MissionNotification(
                    event="group_completed",
                    mission=anchor,
                    group_members=tuple(members),
                )
            )
            return True
        return False

    def _claim_group_summary(self, profile: str, group: str, member_ids: list[str]) -> bool:
        if self._telegram_state is not None:
            return bool(
                self._telegram_state.claim_group_summary(
                    profile, group=group, member_ids=member_ids
                )
            )
        sig = f"{profile}:{group}::" + ",".join(sorted(member_ids))
        with self._group_lock:
            if sig in self._notified_groups_mem:
                return False
            self._notified_groups_mem.add(sig)
            return True

    def _apply_decision(self, mission: Mission, decision: EvaluationDecision) -> None:
        if decision.suggestions:
            decision = replace(
                decision,
                suggestions=sanitize_follow_up_suggestions(
                    decision.suggestions,
                    now=self.now(),
                    tz_name=suggestion_timezone(mission, self.display_timezone),
                ),
            )
        if decision.action == "wait":
            logger.info("mission_eval_decision mission_id=%s action=wait", mission.mission_id)
            self.audit(
                mission.profile,
                mission_id=mission.mission_id,
                event="evaluation",
                decision="wait",
            )
            return

        if decision.action == "ask_owner":
            updated = self._store.update_mission(
                mission.profile,
                mission.mission_id,
                lambda m: replace(
                    m,
                    status="waiting_owner",
                    pending_question=decision.question,
                    pending_reply=None,
                ),
            )
            logger.info(
                "mission_eval_decision mission_id=%s action=ask_owner fallback=%s",
                updated.mission_id,
                decision.fallback_reason or "none",
            )
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="evaluation",
                decision="ask_owner",
                reason=decision.fallback_reason or "owner_input_needed",
            )
            self.emit_notification(MissionNotification(event="ask_owner", mission=updated))
            return

        if decision.action == "close":
            updated = self._store.update_mission(
                mission.profile,
                mission.mission_id,
                lambda m: replace(
                    m,
                    status="closed",
                    close_reason=decision.close_reason,
                    close_summary=decision.summary,
                    pending_reply=None,
                    pending_question=None,
                    pending_close_reason=None,
                    pending_close_summary=None,
                    suggestions=decision.suggestions or m.suggestions,
                ),
            )
            logger.info(
                "mission_eval_decision mission_id=%s action=close reason=%s",
                updated.mission_id,
                decision.close_reason,
            )
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="mission_closed",
                decision="close",
                reason=decision.close_reason or "closed",
                details={"suggestion_count": len(updated.suggestions)} if updated.suggestions else None,
            )
            self.notify_mission_closed(updated)
            return

        if decision.action in ("reply", "reply_and_close") and decision.reply_text:
            is_close = decision.action == "reply_and_close"
            pending_close_reason = decision.close_reason if is_close else None
            pending_close_summary = decision.summary if is_close else None
            suggestions = decision.suggestions if is_close else ()

            dlp = inspect_reply(decision.reply_text, mission.allowed_facts)
            if not dlp.ok:
                updated = self._store.update_mission(
                    mission.profile,
                    mission.mission_id,
                    lambda m: replace(
                        m,
                        status="pending_approval",
                        pending_reply=decision.reply_text,
                        pending_question=None,
                        pending_close_reason=pending_close_reason,
                        pending_close_summary=pending_close_summary,
                        suggestions=suggestions or m.suggestions,
                    ),
                )
                logger.info(
                    "mission_eval_decision mission_id=%s action=%s dlp_ok=False violations=%s",
                    updated.mission_id,
                    decision.action,
                    ",".join(dlp.violations),
                )
                self.audit(
                    updated.profile,
                    mission_id=updated.mission_id,
                    event="dlp_blocked",
                    decision="pending_approval",
                    reason="dlp_violation",
                    details={"violations": list(dlp.violations)},
                )
                self.emit_notification(
                    MissionNotification(
                        event="dlp_blocked",
                        mission=updated,
                        violations=dlp.violations,
                    )
                )
                return

            guard_reasons: tuple[str, ...] = ()
            hold_reason = "approval_required"
            auto_eligible = False

            if mission.mode == "auto":
                auto_eligible = self._delivery is not None and self._delivery.is_configured
            elif mission.mode == "hybrid":
                guard = inspect_commitment_guard(decision.reply_text)
                if guard.triggered:
                    guard_reasons = guard.reasons
                    hold_reason = "hybrid_commitment_guard"
                elif decision.risk_level != "low":
                    hold_reason = "hybrid_high_risk"
                elif self._delivery is not None and self._delivery.is_configured:
                    auto_eligible = True
                else:
                    hold_reason = "delivery_not_configured"

            if auto_eligible:
                loop_reason = detect_reply_loop(mission, self._now_fn())
                if loop_reason is not None:
                    auto_eligible = False
                    hold_reason = loop_reason
                    guard_reasons = (loop_reason,)

            if auto_eligible:
                closed_reason = self.check_deterministic_limits(mission)
                if closed_reason is not None:
                    self.close_for_limit(mission, closed_reason)
                    return
                if is_within_quiet_hours(mission.quiet_hours, self._now_fn()):
                    self._store.update_mission(
                        mission.profile,
                        mission.mission_id,
                        lambda m: replace(
                            m,
                            pending_reply=decision.reply_text,
                            pending_close_reason=pending_close_reason,
                            pending_close_summary=pending_close_summary,
                            suggestions=suggestions or m.suggestions,
                        ),
                    )
                    logger.info(
                        "mission_reply_deferred_quiet_hours mission_id=%s",
                        mission.mission_id,
                    )
                    self.audit(
                        mission.profile,
                        mission_id=mission.mission_id,
                        event="quiet_hours_deferred",
                        decision="defer",
                        reason="within_quiet_hours",
                        details={"reply_and_close": is_close} if is_close else None,
                    )
                    return
                try:
                    if is_close:
                        # Stage close intent atomically right before send so deliver_outbound_reply
                        # closes the mission in the same write after delivery succeeds.
                        mission = self._store.update_mission(
                            mission.profile,
                            mission.mission_id,
                            lambda m: replace(
                                m,
                                pending_close_reason=pending_close_reason,
                                pending_close_summary=pending_close_summary,
                                suggestions=suggestions or m.suggestions,
                            ),
                        )
                    source = "hybrid_auto" if mission.mode == "hybrid" else "auto"
                    updated = self.deliver_outbound_reply(
                        mission, decision.reply_text, source=source
                    )
                    if mission.mode == "hybrid" and not is_close:
                        self.emit_notification(
                            MissionNotification(event="hybrid_auto_sent", mission=updated)
                        )
                    return
                except MissionDeliveryError as exc:
                    logger.warning(
                        "mission_auto_delivery_failed mission_id=%s status_code=%s",
                        mission.mission_id,
                        exc.status_code,
                    )
                    self.audit(
                        mission.profile,
                        mission_id=mission.mission_id,
                        event="delivery_failed",
                        decision="pending_approval",
                        reason="auto_delivery_error",
                        details={"status_code": exc.status_code},
                    )
                    hold_reason = "auto_delivery_error"

            updated = self._store.update_mission(
                mission.profile,
                mission.mission_id,
                lambda m: replace(
                    m,
                    status="pending_approval",
                    pending_reply=decision.reply_text,
                    pending_question=None,
                    pending_close_reason=pending_close_reason,
                    pending_close_summary=pending_close_summary,
                    suggestions=suggestions or m.suggestions,
                ),
            )
            logger.info(
                "mission_eval_decision mission_id=%s action=%s dlp_ok=True mode=%s reason=%s",
                updated.mission_id,
                decision.action,
                updated.mode,
                hold_reason,
            )
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="evaluation",
                decision="pending_approval",
                reason=hold_reason,
                details={"guard_reasons": list(guard_reasons)} if guard_reasons else None,
            )
            self.emit_notification(
                MissionNotification(
                    event="pending_approval",
                    mission=updated,
                    guard_reasons=guard_reasons,
                )
            )

    # ------------------------------------------------------------------
    # Scheduled start (start_at) activation. Deterministic, no LLM.
    # ------------------------------------------------------------------

    def activate_scheduled_mission(
        self, profile: str, mission_id: str, *, trigger: str = "scheduler"
    ) -> Mission | None:
        """Activate a ``scheduled`` mission exactly once.

        The transition out of ``scheduled`` happens inside one locked
        read-modify-write, so concurrent ticks, an owner "start now", or a
        restart can never activate (or send for) the same mission twice.

        - Deadline already passed: close for ``deadline_reached`` without sending.
        - No stored opening message: become ``active`` and notify the owner.
        - ``approve`` mode: stage the opening message as ``pending_reply`` in
          ``pending_approval`` and notify the originating topic. Never sends.
        - ``auto`` mode: send through the normal dispatch path unless quiet
          hours apply (then defer as an active mission with ``pending_reply``,
          flushed by the scheduler after quiet hours). DLP is re-checked, and
          any DLP violation, outbound cap, missing delivery, or delivery error
          fails closed to ``pending_approval``.
        """
        outcome = ""

        def _claim(current: Mission) -> Mission:
            nonlocal outcome
            outcome = ""
            if current.status != "scheduled":
                return current
            now = self._now_fn()
            if current.deadline_at is not None:
                try:
                    deadline = parse_iso_utc(current.deadline_at)
                except ValueError:
                    deadline = None
                if deadline is not None and now >= deadline:
                    outcome = "deadline_reached"
                    return replace(
                        current,
                        schedule_activated=True,
                        status="closed",
                        close_reason="deadline_reached",
                        close_summary=(
                            "Mission closed automatically because the deadline was reached "
                            "before the scheduled start."
                        ),
                        scheduled_initial_message=None,
                        pending_reply=None,
                        pending_question=None,
                    )
            text = (current.scheduled_initial_message or "").strip()
            if not text:
                outcome = "started"
                return replace(
                    current,
                    schedule_activated=True,
                    status="active",
                    scheduled_initial_message=None,
                    activation_dispatch_claimed=False,
                )
            is_preapproved = (
                current.scheduled_initial_message_approved_hash is not None
                and current.scheduled_initial_message_approved_hash == hash_opening_message(text)
            )
            if current.mode in ("approve", "hybrid") and not is_preapproved:
                outcome = "staged"
                return replace(
                    current,
                    schedule_activated=True,
                    status="pending_approval",
                    pending_reply=text,
                    pending_question=None,
                    scheduled_initial_message=None,
                )
            if current.outbound_count >= current.max_outbound_messages:
                outcome = "max_outbound_reached"
                return replace(
                    current,
                    schedule_activated=True,
                    status="closed",
                    close_reason="max_outbound_reached",
                    close_summary=(
                        "Mission closed automatically because the maximum outbound "
                        "message limit was reached."
                    ),
                    scheduled_initial_message=None,
                )
            if is_within_quiet_hours(current.quiet_hours, now):
                outcome = "deferred"
                return replace(
                    current,
                    schedule_activated=True,
                    status="active",
                    pending_reply=text,
                    scheduled_initial_message=None,
                )
            outcome = "dispatch"
            return replace(
                current,
                schedule_activated=True,
                status="active",
                activation_dispatch_claimed=True,
            )

        updated = self._store.update_mission(profile, mission_id, _claim)
        if not outcome:
            return None

        if outcome in ("deadline_reached", "max_outbound_reached"):
            logger.info(
                "mission_auto_closed mission_id=%s reason=%s",
                updated.mission_id,
                outcome,
            )
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="mission_closed",
                decision="auto_close",
                reason=outcome,
                details={"trigger": trigger, "was_scheduled": True},
            )
            self.notify_mission_closed(updated)
            return updated

        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="mission_activated",
            decision=outcome,
            reason=trigger,
            details={"start_at": updated.start_at, "mode": updated.mode},
        )

        if outcome == "started":
            self.emit_notification(
                MissionNotification(event="scheduled_started", mission=updated)
            )
            return updated

        if outcome == "staged":
            return self._stage_scheduled_opening(updated, updated.pending_reply or "")

        if outcome == "deferred":
            text = updated.pending_reply or ""
            dlp = inspect_reply(text, updated.allowed_facts)
            if not dlp.ok:
                return self._fail_scheduled_opening(
                    updated, text, "dlp_blocked", dlp.violations
                )
            self.audit(
                updated.profile,
                mission_id=updated.mission_id,
                event="scheduled_initial_message_deferred",
                decision="defer",
                reason="within_quiet_hours",
            )
            self.emit_notification(
                MissionNotification(
                    event="scheduled_initial_message_deferred", mission=updated
                )
            )
            return updated

        # outcome == "dispatch": auto mode, outside quiet hours.
        return self._dispatch_scheduled_opening(updated)

    def _stage_scheduled_opening(self, mission: Mission, text: str) -> Mission:
        dlp = inspect_reply(text, mission.allowed_facts)
        if not dlp.ok:
            self.audit(
                mission.profile,
                mission_id=mission.mission_id,
                event="scheduled_initial_message_dlp_blocked",
                decision="pending_approval",
                reason="dlp_violation",
                details={"violations": list(dlp.violations)},
            )
            self.emit_notification(
                MissionNotification(
                    event="scheduled_initial_message_dlp_blocked",
                    mission=mission,
                    violations=dlp.violations,
                )
            )
            return mission
        self.audit(
            mission.profile,
            mission_id=mission.mission_id,
            event="scheduled_initial_message_staged",
            decision="pending_approval",
            reason="approval_required",
        )
        self.emit_notification(
            MissionNotification(
                event="scheduled_initial_message_pending_approval", mission=mission
            )
        )
        return mission

    def _fail_scheduled_opening(
        self,
        mission: Mission,
        text: str,
        kind: str,
        violations: tuple[str, ...] = (),
        details: Mapping[str, Any] | None = None,
    ) -> Mission:
        held = self._store.update_mission(
            mission.profile,
            mission.mission_id,
            lambda m: replace(
                m,
                status="pending_approval",
                pending_reply=text,
                pending_question=None,
                scheduled_initial_message=None,
                activation_dispatch_claimed=False,
            ),
        )
        event = (
            "scheduled_initial_message_dlp_blocked"
            if kind == "dlp_blocked"
            else "scheduled_initial_message_delivery_failed"
        )
        self.audit(
            held.profile,
            mission_id=held.mission_id,
            event=event,
            decision="pending_approval",
            reason=kind,
            details=details if details is not None else (
                {"violations": list(violations)} if violations else None
            ),
        )
        self.emit_notification(
            MissionNotification(event=event, mission=held, violations=violations)
        )
        return held

    def _dispatch_scheduled_opening(self, mission: Mission) -> Mission:
        text = (mission.scheduled_initial_message or "").strip()
        dlp = inspect_reply(text, mission.allowed_facts)
        if not dlp.ok:
            return self._fail_scheduled_opening(mission, text, "dlp_blocked", dlp.violations)
        if self._delivery is None or not self._delivery.is_configured:
            return self._fail_scheduled_opening(
                mission, text, "delivery_not_configured"
            )
        try:
            self._delivery.send_message(
                channel=mission.channel,
                chat_id=mission.target_chat_id,
                text=text,
                mission_id=mission.mission_id,
            )
        except MissionDeliveryError as exc:
            logger.warning(
                "mission_scheduled_initial_delivery_failed mission_id=%s status_code=%s",
                mission.mission_id,
                exc.status_code,
            )
            return self._fail_scheduled_opening(
                mission,
                text,
                "delivery_error",
                details={"reason": "delivery_error", "status_code": exc.status_code},
            )
        sent_ts = utc_now_iso(self._now_fn())
        entry = MissionHistoryEntry(role="outbound", text=text, ts=sent_ts)

        def _record_sent(current: Mission) -> Mission:
            return replace(
                current,
                status="active",
                outbound_count=current.outbound_count + 1,
                last_outbound_at=sent_ts,
                pending_reply=None,
                pending_question=None,
                scheduled_initial_message=None,
                scheduled_initial_message_approved_hash=None,
                activation_dispatch_claimed=False,
                history=(*current.history, entry)[-MAX_HISTORY_ENTRIES:],
            )

        updated = self._store.update_mission(
            mission.profile, mission.mission_id, _record_sent
        )
        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="scheduled_initial_message_sent",
            decision="sent",
            details={"outbound_count": updated.outbound_count},
        )
        self.emit_notification(
            MissionNotification(event="scheduled_initial_message_sent", mission=updated)
        )
        return updated

    def recover_interrupted_activation(self, mission: Mission) -> Mission | None:
        """Fail closed when a restart interrupted an automatic activation send.

        The opening message may or may not have reached the contact, so it is
        never resent automatically: it is staged for owner approval instead.
        """
        recovered = False

        def _recover(current: Mission) -> Mission:
            nonlocal recovered
            recovered = False
            if not current.activation_dispatch_claimed or current.status != "active":
                return current
            recovered = True
            return replace(
                current,
                status="pending_approval",
                pending_reply=current.scheduled_initial_message or current.pending_reply,
                scheduled_initial_message=None,
                activation_dispatch_claimed=False,
            )

        updated = self._store.update_mission(
            mission.profile, mission.mission_id, _recover
        )
        if not recovered:
            return None
        self.audit(
            updated.profile,
            mission_id=updated.mission_id,
            event="scheduled_activation_interrupted",
            decision="pending_approval",
            reason="restart_during_dispatch",
        )
        self.emit_notification(
            MissionNotification(
                event="scheduled_initial_message_delivery_failed", mission=updated
            )
        )
        return updated

    def emit_notification(self, notification: MissionNotification) -> None:
        if self._on_notify is None:
            return
        try:
            self._on_notify(notification)
        except Exception as exc:  # noqa: BLE001 - notification failure never breaks state
            logger.warning(
                "mission_notify_failed mission_id=%s event=%s error_type=%s",
                notification.mission.mission_id,
                notification.event,
                type(exc).__name__,
            )
