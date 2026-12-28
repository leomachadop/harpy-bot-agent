"""MCP tools and Telegram notifier for natural-language mission management.

Owners interact with missions in plain natural language in Telegram (no slash
commands). Hermes translates owner requests into these narrow, schema-validated
MCP tools on the worker; the worker enforces all state transitions, DLP checks,
outbound HTTP delivery, and audit logging deterministically.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from worker.channels import ChannelToolError, ToolContextRegistry
from worker.mission_delivery import MissionDeliveryError
from worker.mission_dlp import inspect_reply
from worker.mission_engine import MissionEngine, MissionNotification
from worker.mission_evaluator import MAX_REPLY_TEXT_CHARS
from worker.missions import (
    DEFAULT_MAX_OUTBOUND_MESSAGES,
    DEFAULT_MISSION_CHANNEL,
    DEFAULT_MISSION_MODE,
    MISSION_MODES,
    Mission,
    MissionStoreError,
    QuietHours,
    parse_iso_utc,
    parse_iso_with_offset,
    utc_now_iso,
)
from worker.topics import TopicRegistry

logger = logging.getLogger("worker.mission_tools")

CREATE_MISSION = "create_mission"
LIST_MISSIONS = "list_missions"
UPDATE_MISSION_STATUS = "update_mission_status"
APPROVE_MISSION_REPLY = "approve_mission_reply"
REJECT_MISSION_REPLY = "reject_mission_reply"
ANSWER_MISSION_ESCALATION = "answer_mission_escalation"

MISSION_TOOL_NAMES: tuple[str, ...] = (
    CREATE_MISSION,
    LIST_MISSIONS,
    UPDATE_MISSION_STATUS,
    APPROVE_MISSION_REPLY,
    REJECT_MISSION_REPLY,
    ANSWER_MISSION_ESCALATION,
)

MAX_NOTIFICATION_EXCERPT_CHARS = 400
MAX_INITIAL_MESSAGE_CHARS = MAX_REPLY_TEXT_CHARS


def mission_tool_schemas() -> list[dict[str, Any]]:
    """Return MCP tool schemas for natural-language mission management."""
    optional_token = {
        "type": "string",
        "description": (
            "Optional tool_context_token from the current [HarpyBot request context] block. "
            "When provided, the worker automatically binds notifications to the originating Telegram topic."
        ),
    }
    return [
        {
            "name": CREATE_MISSION,
            "description": (
                "Create a new conversation mission for a target chat. Call once per target "
                "contact. Only facts listed in allowed_facts are visible to the isolated "
                "mission evaluator. Optionally pass initial_message to send the opening "
                "outreach through the worker (DLP-checked and delivered by the harness). "
                "Notifications are sent to the originating Telegram chat/topic."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target_chat_id": {"type": "string", "description": "Provider chat identifier for the contact."},
                    "target_label": {"type": "string", "description": "Human-readable contact or store name."},
                    "objective": {"type": "string", "description": "Clear goal for the conversation."},
                    "done_criteria": {"type": "string", "description": "When the mission counts as resolved."},
                    "allowed_facts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Explicit list of private/context facts the evaluator may share.",
                    },
                    "channel": {"type": "string", "description": "Logical channel name (default: messaging)."},
                    "mode": {"type": "string", "enum": ["approve", "auto"], "description": "approve (default) or auto."},
                    "deadline_at": {"type": "string", "description": "Optional ISO-8601 UTC deadline."},
                    "start_at": {
                        "type": "string",
                        "description": (
                            "Optional scheduled start as ISO-8601 with an explicit timezone offset "
                            "(e.g. 2027-01-13T09:00:00-03:00). Must be in the future and before "
                            "deadline_at. The mission is stored as scheduled and the worker "
                            "scheduler activates it at start_at (or on the next startup if the "
                            "host was off), sending or staging initial_message then."
                        ),
                    },
                    "max_outbound_messages": {"type": "integer", "minimum": 1, "description": "Max outbound replies allowed."},
                    "quiet_hours": {
                        "type": "object",
                        "properties": {
                            "start_hour": {"type": "integer", "minimum": 0, "maximum": 23},
                            "end_hour": {"type": "integer", "minimum": 0, "maximum": 23},
                            "timezone": {"type": "string"},
                        },
                        "required": ["start_hour", "end_hour"],
                        "additionalProperties": False,
                    },
                    "followup_after_hours": {"type": "number", "description": "Optional silence threshold in hours before sending a follow-up."},
                    "max_followups": {"type": "integer", "minimum": 0, "description": "Maximum number of follow-up nudges."},
                    "followup_template": {"type": "string", "description": "Optional fixed follow-up message text."},
                    "initial_message": {
                        "type": "string",
                        "maxLength": MAX_INITIAL_MESSAGE_CHARS,
                        "description": (
                            "Optional opening outreach message to send to the contact right after "
                            "creation. The worker runs the sensitive-data filter and delivers it. "
                            "If the filter flags it or delivery fails, the mission is kept in "
                            "pending_approval with this text as the pending reply for owner approval. "
                            "Omit it to only start tracking replies. When start_at is in the future, the "
                            "opening message is stored (and checked by the sensitive-data filter) "
                            "and only sent or staged for approval when the mission starts."
                        ),
                    },
                    "origin_chat_id": {"type": "integer", "description": "Fallback Telegram chat_id when no tool_context_token is present."},
                    "origin_thread_id": {"type": "integer", "description": "Fallback Telegram message_thread_id."},
                    "tool_context_token": optional_token,
                },
                "required": ["target_chat_id", "target_label", "objective", "done_criteria"],
                "additionalProperties": False,
            },
        },
        {
            "name": LIST_MISSIONS,
            "description": "List conversation missions for the current profile, including scheduled missions and their start_at.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_closed": {"type": "boolean", "description": "Include closed missions (default: false)."},
                    "status": {"type": "string", "description": "Optional status filter."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": UPDATE_MISSION_STATUS,
            "description": (
                "Pause, resume (active), or close/cancel an existing conversation mission. "
                "For a scheduled mission: pass start_at to reschedule it, status active to "
                "start it now, or status closed to cancel it."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string"},
                    "status": {"type": "string", "enum": ["active", "paused", "closed"]},
                    "summary": {"type": "string", "description": "Optional summary when closing."},
                    "start_at": {
                        "type": "string",
                        "description": (
                            "New scheduled start for a scheduled mission, ISO-8601 with an "
                            "explicit timezone offset. Must be in the future and before deadline_at."
                        ),
                    },
                },
                "required": ["mission_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": APPROVE_MISSION_REPLY,
            "description": "Approve and send a pending mission reply (optionally with edited_text).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string"},
                    "edited_text": {"type": "string", "description": "Optional replacement text approved by the owner."},
                },
                "required": ["mission_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": REJECT_MISSION_REPLY,
            "description": "Reject and discard a pending mission reply without sending anything.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string"},
                    "pause": {"type": "boolean", "description": "Also pause the mission (default: false)."},
                },
                "required": ["mission_id"],
                "additionalProperties": False,
            },
        },
        {
            "name": ANSWER_MISSION_ESCALATION,
            "description": (
                "Provide the owner answer to a waiting_owner mission escalation. "
                "Optionally adds the answer to allowed_facts, sends an explicit reply_text, "
                "or runs an isolated re-evaluation turn."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string"},
                    "answer": {"type": "string", "description": "Owner answer or guidance."},
                    "add_to_allowed_facts": {"type": "boolean", "description": "Append answer to allowed_facts (default: false)."},
                    "reply_text": {"type": "string", "description": "Optional explicit message to send immediately to the contact."},
                    "reevaluate": {"type": "boolean", "description": "Trigger isolated re-evaluation when reply_text is omitted (default: true)."},
                },
                "required": ["mission_id", "answer"],
                "additionalProperties": False,
            },
        },
    ]


def _parse_start_at(
    raw: Any, *, now: datetime, deadline_at: str | None
) -> tuple[datetime, str]:
    """Validate a start_at argument and return ``(utc_datetime, normalized_iso)``.

    Requires an explicit timezone offset, a value strictly in the future, and a
    value strictly before ``deadline_at`` when a deadline is set.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ChannelToolError(
            "invalid_start_at",
            "start_at must be an ISO-8601 string with a timezone offset.",
        )
    try:
        start = parse_iso_with_offset(raw)
    except ValueError:
        raise ChannelToolError(
            "invalid_start_at",
            "start_at must be a valid ISO-8601 timestamp with an explicit timezone offset "
            "(for example 2027-01-13T09:00:00-03:00).",
        ) from None
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if start <= now:
        raise ChannelToolError("start_at_in_past", "start_at must be in the future.")
    if deadline_at is not None:
        try:
            deadline = parse_iso_utc(deadline_at)
        except ValueError:
            deadline = None
        if deadline is not None and start >= deadline:
            raise ChannelToolError(
                "start_at_after_deadline", "start_at must be before deadline_at."
            )
    return start, utc_now_iso(start)


class MissionTelegramNotifier:
    """Sends deterministic worker notifications to the originating Telegram topic."""

    def __init__(
        self,
        telegram: Any,
        *,
        topics: TopicRegistry | None = None,
    ) -> None:
        self._telegram = telegram
        self._topics = topics

    def __call__(self, notification: MissionNotification) -> None:
        mission = notification.mission
        if not mission.origin_chat_id:
            return
        if self._topics is not None and mission.origin_thread_id is not None:
            topic = self._topics.resolve(
                mission.profile, mission.origin_chat_id, mission.origin_thread_id
            )
            if topic is not None and not topic.can_notify:
                logger.info(
                    "mission_notify_skipped_can_notify_false mission_id=%s",
                    mission.mission_id,
                )
                return
        text = format_mission_notification(notification)
        self._telegram.send_message(
            mission.origin_chat_id,
            text,
            message_thread_id=mission.origin_thread_id,
        )


def _excerpt(text: str | None) -> str:
    if not text:
        return "(none)"
    cleaned = text.strip()
    if len(cleaned) <= MAX_NOTIFICATION_EXCERPT_CHARS:
        return cleaned
    return cleaned[: MAX_NOTIFICATION_EXCERPT_CHARS - 3] + "..."


def _latest_contact_text(mission: Mission) -> str:
    for entry in reversed(mission.history):
        if entry.role == "contact":
            return _excerpt(entry.text)
    return "(no contact message yet)"


def format_mission_notification(notification: MissionNotification) -> str:
    """Render a concise owner notification for Telegram."""
    m = notification.mission
    header = f"[Mission {m.mission_id} | {m.target_label}]"
    if notification.event == "dlp_blocked":
        flags = ", ".join(notification.violations) if notification.violations else "sensitive_data"
        return (
            f"{header} Automatic reply blocked by sensitive-data filter ({flags}).\n"
            f"Contact said: {_latest_contact_text(m)}\n"
            f"Draft reply: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve, edit, or reject."
        )
    if notification.event == "pending_approval":
        return (
            f"{header} Draft reply awaiting your approval.\n"
            f"Contact said: {_latest_contact_text(m)}\n"
            f"Draft reply: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve, edit, or reject."
        )
    if notification.event == "initial_message_dlp_blocked":
        flags = ", ".join(notification.violations) if notification.violations else "sensitive_data"
        return (
            f"{header} Opening message blocked by sensitive-data filter ({flags}); nothing was sent.\n"
            f"Draft opening message: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve, edit, or reject."
        )
    if notification.event == "initial_message_delivery_failed":
        return (
            f"{header} Opening message could not be delivered; nothing was sent.\n"
            f"Draft opening message: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve (retry), edit, or reject."
        )
    if notification.event == "ask_owner":
        return (
            f"{header} Needs your input before continuing.\n"
            f"Contact said: {_latest_contact_text(m)}\n"
            f"Question: {_excerpt(m.pending_question)}\n"
            "Reply here with your answer."
        )
    if notification.event == "scheduled_started":
        return (
            f"{header} Scheduled mission started.\n"
            "No opening message was set; replies from the contact are now tracked."
        )
    if notification.event == "scheduled_initial_message_pending_approval":
        return (
            f"{header} Scheduled mission started. Opening message awaiting your approval; nothing was sent.\n"
            f"Draft opening message: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve, edit, or reject."
        )
    if notification.event == "scheduled_initial_message_dlp_blocked":
        flags = ", ".join(notification.violations) if notification.violations else "sensitive_data"
        return (
            f"{header} Scheduled mission started, but the opening message was blocked by "
            f"sensitive-data filter ({flags}); nothing was sent.\n"
            f"Draft opening message: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve, edit, or reject."
        )
    if notification.event == "scheduled_initial_message_delivery_failed":
        return (
            f"{header} Scheduled mission started, but the opening message could not be delivered; nothing was sent.\n"
            f"Draft opening message: {_excerpt(m.pending_reply)}\n"
            "Reply here to approve (retry), edit, or reject."
        )
    if notification.event == "scheduled_initial_message_deferred":
        return (
            f"{header} Scheduled mission started. Opening message held until quiet hours end.\n"
            f"Opening message: {_excerpt(m.pending_reply)}"
        )
    if notification.event == "scheduled_initial_message_sent":
        sent_text = "(none)"
        for entry in reversed(m.history):
            if entry.role == "outbound":
                sent_text = _excerpt(entry.text)
                break
        return (
            f"{header} Scheduled mission started and the opening message was sent.\n"
            f"Opening message: {sent_text}"
        )
    if notification.event == "inbound_while_scheduled":
        return (
            f"{header} Contact wrote before the scheduled start ({m.start_at or 'not set'}).\n"
            f"Contact said: {_latest_contact_text(m)}\n"
            "The message was saved; nothing was evaluated or sent. "
            "Reply here to start the mission now, reschedule, or cancel it."
        )
    if notification.event == "closed":
        reason = m.close_reason or "closed"
        summary = _excerpt(m.close_summary or "Mission finished.")
        return (
            f"{header} Mission closed ({reason}).\n"
            f"Summary: {summary}"
        )
    return f"{header} Status update: {m.status}"


class MissionTools:
    """Executes profile-scoped mission MCP tools deterministically."""

    def __init__(
        self,
        engine: MissionEngine,
        *,
        tool_contexts: ToolContextRegistry | None = None,
    ) -> None:
        self._engine = engine
        self._store = engine.store
        self._tool_contexts = tool_contexts

    def call(self, name: str, arguments: Mapping[str, Any], *, profile: str) -> str:
        try:
            if name == CREATE_MISSION:
                return self._create_mission(arguments, profile=profile)
            if name == LIST_MISSIONS:
                return self._list_missions(arguments, profile=profile)
            if name == UPDATE_MISSION_STATUS:
                return self._update_mission_status(arguments, profile=profile)
            if name == APPROVE_MISSION_REPLY:
                return self._approve_mission_reply(arguments, profile=profile)
            if name == REJECT_MISSION_REPLY:
                return self._reject_mission_reply(arguments, profile=profile)
            if name == ANSWER_MISSION_ESCALATION:
                return self._answer_mission_escalation(arguments, profile=profile)
            raise ChannelToolError("unknown_tool", "Unknown mission tool.")
        except MissionStoreError as exc:
            raise ChannelToolError(exc.reason, f"Mission store error: {exc.reason}.") from None
        except MissionDeliveryError as exc:
            raise ChannelToolError(
                "delivery_failed",
                f"Failed to deliver outbound message: {exc}.",
            ) from None

    def _resolve_origin(
        self, arguments: Mapping[str, Any], *, profile: str
    ) -> tuple[int, int | None]:
        token = arguments.get("tool_context_token")
        if isinstance(token, str) and token.strip() and self._tool_contexts is not None:
            ctx = self._tool_contexts.lookup(token.strip(), profile=profile)
            if ctx is None or ctx.profile != profile:
                raise ChannelToolError("invalid_context", "Invalid or expired tool context token.")
            return ctx.chat_id, ctx.message_thread_id
        chat_id = arguments.get("origin_chat_id", 0)
        thread_id = arguments.get("origin_thread_id")
        if isinstance(chat_id, bool) or not isinstance(chat_id, int):
            raise ChannelToolError("invalid_origin", "origin_chat_id must be an integer.")
        if thread_id is not None and (isinstance(thread_id, bool) or not isinstance(thread_id, int)):
            raise ChannelToolError("invalid_origin", "origin_thread_id must be an integer.")
        return chat_id, thread_id

    def _create_mission(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        target_chat_id = _req_str(arguments, "target_chat_id")
        target_label = _req_str(arguments, "target_label")
        objective = _req_str(arguments, "objective")
        done_criteria = _req_str(arguments, "done_criteria")
        allowed_facts = arguments.get("allowed_facts", [])
        if not isinstance(allowed_facts, list) or not all(isinstance(x, str) for x in allowed_facts):
            raise ChannelToolError("invalid_allowed_facts", "allowed_facts must be a list of strings.")
        channel = str(arguments.get("channel") or DEFAULT_MISSION_CHANNEL).strip() or DEFAULT_MISSION_CHANNEL
        mode = str(arguments.get("mode") or DEFAULT_MISSION_MODE).strip()
        if mode not in MISSION_MODES:
            raise ChannelToolError("invalid_mode", "mode must be approve or auto.")
        deadline_at = arguments.get("deadline_at")
        if deadline_at is not None and not isinstance(deadline_at, str):
            raise ChannelToolError("invalid_deadline_at", "deadline_at must be an ISO-8601 string.")
        max_outbound = arguments.get("max_outbound_messages", DEFAULT_MAX_OUTBOUND_MESSAGES)
        if isinstance(max_outbound, bool) or not isinstance(max_outbound, int) or max_outbound < 1:
            raise ChannelToolError("invalid_max_outbound", "max_outbound_messages must be >= 1.")

        qh_raw = arguments.get("quiet_hours")
        quiet_hours: QuietHours | None = None
        if qh_raw is not None:
            if not isinstance(qh_raw, Mapping):
                raise ChannelToolError("invalid_quiet_hours", "quiet_hours must be an object.")
            quiet_hours = QuietHours(
                start_hour=qh_raw.get("start_hour"),  # type: ignore[arg-type]
                end_hour=qh_raw.get("end_hour"),  # type: ignore[arg-type]
                timezone=str(qh_raw.get("timezone") or "UTC"),
            )

        followup_after = arguments.get("followup_after_hours")
        if followup_after is not None and (
            isinstance(followup_after, bool) or not isinstance(followup_after, (int, float))
        ):
            raise ChannelToolError("invalid_followup", "followup_after_hours must be a positive number.")
        max_followups = arguments.get("max_followups", 0)
        if isinstance(max_followups, bool) or not isinstance(max_followups, int) or max_followups < 0:
            raise ChannelToolError("invalid_followup", "max_followups must be >= 0.")
        followup_template = arguments.get("followup_template")
        if followup_template is not None and not isinstance(followup_template, str):
            raise ChannelToolError("invalid_followup", "followup_template must be a string.")

        initial_message = ""
        initial_raw = arguments.get("initial_message")
        if initial_raw is not None:
            if not isinstance(initial_raw, str):
                raise ChannelToolError("invalid_initial_message", "initial_message must be a string.")
            initial_message = initial_raw.strip()
            if len(initial_message) > MAX_INITIAL_MESSAGE_CHARS:
                raise ChannelToolError(
                    "initial_message_too_long",
                    f"initial_message must be at most {MAX_INITIAL_MESSAGE_CHARS} characters.",
                )

        start_at_norm: str | None = None
        scheduled = False
        start_raw = arguments.get("start_at")
        if start_raw is not None:
            start_dt, start_at_norm = _parse_start_at(
                start_raw,
                now=self._engine.now(),
                deadline_at=deadline_at,
            )
            scheduled = True
            del start_dt

        origin_chat_id, origin_thread_id = self._resolve_origin(arguments, profile=profile)
        mission = self._store.create_mission(
            profile,
            target_chat_id=target_chat_id,
            target_label=target_label,
            objective=objective,
            allowed_facts=allowed_facts,
            done_criteria=done_criteria,
            channel=channel,
            mode=mode,
            origin_chat_id=origin_chat_id,
            origin_thread_id=origin_thread_id,
            deadline_at=deadline_at,
            max_outbound_messages=max_outbound,
            quiet_hours=quiet_hours,
            followup_after_hours=float(followup_after) if followup_after is not None else None,
            max_followups=max_followups,
            followup_template=followup_template,
            start_at=start_at_norm,
            scheduled_initial_message=(initial_message or None) if scheduled else None,
            status="scheduled" if scheduled else "active",
        )
        self._engine.audit(
            profile,
            mission_id=mission.mission_id,
            event="mission_created",
            decision=mission.mode,
            details={"target_label": mission.target_label},
        )
        if scheduled:
            dlp_violations: tuple[str, ...] = ()
            if initial_message:
                dlp_violations = inspect_reply(initial_message, mission.allowed_facts).violations
            self._engine.audit(
                profile,
                mission_id=mission.mission_id,
                event="mission_scheduled",
                decision=mission.mode,
                details={
                    "start_at": start_at_norm,
                    "has_initial_message": bool(initial_message),
                    "initial_message_dlp_ok": not dlp_violations,
                },
            )
            result = {
                "mission_id": mission.mission_id,
                "status": mission.status,
                "mode": mission.mode,
                "target_label": mission.target_label,
                "origin_chat_id": mission.origin_chat_id,
                "origin_thread_id": mission.origin_thread_id,
                "start_at": mission.start_at,
                "sent": False,
            }
            if initial_message:
                result["initial_message"] = (
                    "scheduled_dlp_warning" if dlp_violations else "scheduled"
                )
                result["scheduled_initial_message"] = mission.scheduled_initial_message
            if dlp_violations:
                result["dlp_violations"] = list(dlp_violations)
                result["note"] = (
                    "Mission scheduled, but the opening message is flagged by the sensitive-data "
                    "filter (" + ", ".join(dlp_violations) + "). Nothing was sent. Unless the "
                    "message or allowed_facts change, at start it will be held in pending_approval "
                    "for the owner; tell the owner now so they can adjust it."
                )
            elif initial_message:
                result["note"] = (
                    "Mission scheduled. The opening message is stored and will be "
                    + (
                        "staged for owner approval"
                        if mission.mode == "approve"
                        else "sent by the worker"
                    )
                    + " when the mission starts at start_at. Nothing was sent now."
                )
            else:
                result["note"] = (
                    "Mission scheduled. The worker starts it at start_at and notifies the owner."
                )
            return json.dumps(result, ensure_ascii=False)
        result: dict[str, Any] = {
            "mission_id": mission.mission_id,
            "status": mission.status,
            "mode": mission.mode,
            "target_label": mission.target_label,
            "origin_chat_id": mission.origin_chat_id,
            "origin_thread_id": mission.origin_thread_id,
        }
        if initial_message:
            mission, outcome, violations = self._engine.dispatch_initial_message(
                mission, initial_message
            )
            result["status"] = mission.status
            result["initial_message"] = outcome
            result["outbound_count"] = mission.outbound_count
            if outcome == "sent":
                result["sent"] = True
                result["note"] = "Mission created and the opening message was sent to the contact."
            else:
                result["sent"] = False
                result["pending_reply"] = mission.pending_reply
                if outcome == "dlp_blocked":
                    result["dlp_violations"] = list(violations)
                    result["note"] = (
                        "Mission created, but the opening message was NOT sent because the "
                        "sensitive-data filter flagged it. The mission is pending_approval "
                        "awaiting owner approval; tell the owner so they can approve, edit, or reject it."
                    )
                else:
                    result["note"] = (
                        "Mission created, but the opening message was NOT sent because delivery "
                        "failed or is not configured. The mission is kept in pending_approval "
                        "awaiting owner approval; tell the owner so they can approve (retry), edit, or reject it."
                    )
        return json.dumps(result, ensure_ascii=False)

    def _list_missions(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        include_closed = bool(arguments.get("include_closed", False))
        status_filter = arguments.get("status")
        missions = self._store.list_missions(profile, include_closed=include_closed)
        if isinstance(status_filter, str) and status_filter.strip():
            missions = [m for m in missions if m.status == status_filter.strip()]
        summary = [
            {
                "mission_id": m.mission_id,
                "target_label": m.target_label,
                "target_chat_id": m.target_chat_id,
                "status": m.status,
                "mode": m.mode,
                "objective": m.objective,
                "outbound_count": m.outbound_count,
                "max_outbound_messages": m.max_outbound_messages,
                "pending_reply": m.pending_reply,
                "pending_question": m.pending_question,
                "close_reason": m.close_reason,
                "close_summary": m.close_summary,
                "start_at": m.start_at,
                "deadline_at": m.deadline_at,
                "scheduled_initial_message": m.scheduled_initial_message,
            }
            for m in missions
        ]
        return json.dumps({"missions": summary}, ensure_ascii=False)

    def _update_mission_status(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        status_raw = arguments.get("status")
        start_raw = arguments.get("start_at")
        if status_raw is None and start_raw is None:
            raise ChannelToolError("invalid_status", "Provide status, start_at, or both.")
        new_status: str | None = None
        if status_raw is not None:
            new_status = _req_str(arguments, "status")
            if new_status not in ("active", "paused", "closed"):
                raise ChannelToolError("invalid_status", "status must be active, paused, or closed.")
        summary = arguments.get("summary")
        if summary is not None and not isinstance(summary, str):
            raise ChannelToolError("invalid_summary", "summary must be a string.")

        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")

        if start_raw is not None:
            if new_status not in (None,):
                raise ChannelToolError(
                    "invalid_arguments",
                    "Pass start_at alone to reschedule; use status active to start now or closed to cancel.",
                )
            if mission.status not in ("scheduled", "paused") or (
                mission.status == "paused" and mission.start_at is None
            ):
                raise ChannelToolError(
                    "invalid_state", "Only a scheduled mission can be rescheduled."
                )
            if mission.status == "paused" and not _paused_before_start(mission):
                raise ChannelToolError(
                    "invalid_state", "Only a scheduled mission can be rescheduled."
                )
            _, start_norm = _parse_start_at(
                start_raw, now=self._engine.now(), deadline_at=mission.deadline_at
            )
            previous = mission.start_at

            def _reschedule(m: Mission) -> Mission:
                if m.status not in ("scheduled", "paused"):
                    raise MissionStoreError("invalid_state")
                return replace(m, start_at=start_norm)

            updated = self._store.update_mission(profile, mission_id, _reschedule)
            self._engine.audit(
                profile,
                mission_id=updated.mission_id,
                event="mission_rescheduled",
                decision=updated.status,
                reason="owner_request",
                details={"previous_start_at": previous, "start_at": start_norm},
            )
            return json.dumps(
                {
                    "mission_id": updated.mission_id,
                    "status": updated.status,
                    "start_at": updated.start_at,
                    "previous_start_at": previous,
                },
                ensure_ascii=False,
            )

        was_scheduled = mission.status == "scheduled" or (
            mission.status == "paused" and _paused_before_start(mission)
        )

        resume_to_scheduled = False
        if mission.status == "paused" and _paused_before_start(mission) and new_status == "active":
            try:
                resume_to_scheduled = (
                    mission.start_at is not None
                    and parse_iso_utc(mission.start_at) > self._engine.now()
                )
            except ValueError:
                resume_to_scheduled = False

        if was_scheduled and new_status == "active" and not resume_to_scheduled:
            if mission.status == "paused":
                self._store.update_mission(
                    profile,
                    mission_id,
                    lambda m: replace(m, status="scheduled") if m.status == "paused" else m,
                )
            activated = self._engine.activate_scheduled_mission(
                profile, mission_id, trigger="owner_start_now"
            )
            updated = self._store.get_mission(profile, mission_id) or mission
            self._engine.audit(
                profile,
                mission_id=mission_id,
                event="status_updated",
                decision=updated.status,
                reason="owner_start_now",
            )
            del activated
            return json.dumps(
                {
                    "mission_id": updated.mission_id,
                    "status": updated.status,
                    "start_at": updated.start_at,
                    "pending_reply": updated.pending_reply,
                    "outbound_count": updated.outbound_count,
                },
                ensure_ascii=False,
            )

        def _mutate(m: Mission) -> Mission:
            if new_status == "closed":
                return replace(
                    m,
                    status="closed",
                    close_reason=(
                        "owner_cancelled"
                        if m.status == "scheduled" or _paused_before_start(m)
                        else "owner_closed"
                    ),
                    close_summary=(
                        summary
                        or (
                            "Cancelled by owner."
                            if m.status == "scheduled" or _paused_before_start(m)
                            else "Closed by owner."
                        )
                    ).strip(),
                    pending_reply=None,
                    pending_question=None,
                    scheduled_initial_message=None,
                    activation_dispatch_claimed=False,
                )
            if new_status == "active" and _paused_before_start(m):
                # Resumed before its scheduled start: go back to scheduled.
                try:
                    still_future = (
                        m.start_at is not None
                        and parse_iso_utc(m.start_at) > self._engine.now()
                    )
                except ValueError:
                    still_future = False
                if still_future:
                    return replace(m, status="scheduled")
            if new_status == "paused" and m.status == "scheduled":
                return replace(m, status="paused")
            return replace(m, status=new_status)  # type: ignore[arg-type]

        updated = self._store.update_mission(profile, mission_id, _mutate)
        self._engine.audit(
            profile,
            mission_id=updated.mission_id,
            event="mission_cancelled" if (was_scheduled and new_status == "closed") else "status_updated",
            decision=new_status or "",
            reason="owner_request",
        )
        if new_status == "closed":
            self._engine.emit_notification(MissionNotification(event="closed", mission=updated))
        return json.dumps(
            {"mission_id": updated.mission_id, "status": updated.status, "start_at": updated.start_at},
            ensure_ascii=False,
        )

    def _approve_mission_reply(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        edited_text = arguments.get("edited_text")
        if edited_text is not None and (not isinstance(edited_text, str) or not edited_text.strip()):
            raise ChannelToolError("invalid_edited_text", "edited_text must be a non-empty string.")

        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")
        if mission.status != "pending_approval":
            raise ChannelToolError("invalid_state", "Mission is not awaiting reply approval.")
        text_to_send = (edited_text or mission.pending_reply or "").strip()
        if not text_to_send:
            raise ChannelToolError("no_pending_reply", "No pending reply text to send.")

        updated = self._engine.deliver_outbound_reply(
            mission,
            text_to_send,
            source="owner_approved_edited" if edited_text else "owner_approved",
        )
        return json.dumps(
            {
                "mission_id": updated.mission_id,
                "status": updated.status,
                "sent": True,
                "outbound_count": updated.outbound_count,
            },
            ensure_ascii=False,
        )

    def _reject_mission_reply(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        pause = bool(arguments.get("pause", False))
        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")
        if mission.status != "pending_approval":
            raise ChannelToolError("invalid_state", "Mission is not awaiting reply approval.")

        next_status = "paused" if pause else "active"
        updated = self._store.update_mission(
            profile,
            mission_id,
            lambda m: replace(m, status=next_status, pending_reply=None),
        )
        self._engine.audit(
            profile,
            mission_id=updated.mission_id,
            event="reply_rejected",
            decision=next_status,
            reason="owner_rejected",
        )
        return json.dumps(
            {"mission_id": updated.mission_id, "status": updated.status, "sent": False},
            ensure_ascii=False,
        )

    def _answer_mission_escalation(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        answer = _req_str(arguments, "answer")
        add_fact = bool(arguments.get("add_to_allowed_facts", False))
        reply_text = arguments.get("reply_text")
        if reply_text is not None and (not isinstance(reply_text, str) or not reply_text.strip()):
            raise ChannelToolError("invalid_reply_text", "reply_text must be a non-empty string.")
        reevaluate = bool(arguments.get("reevaluate", True))

        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")
        if mission.status != "waiting_owner":
            raise ChannelToolError("invalid_state", "Mission is not waiting for owner input.")

        def _apply_answer(m: Mission) -> Mission:
            facts = m.allowed_facts
            if add_fact and answer not in facts:
                facts = (*facts, answer)
            return replace(
                m,
                status="active",
                pending_question=None,
                allowed_facts=facts,
            )

        updated = self._store.update_mission(profile, mission_id, _apply_answer)
        updated = self._store.append_history(
            profile, mission_id, role="owner", text=answer
        )
        self._engine.audit(
            profile,
            mission_id=updated.mission_id,
            event="escalation_answered",
            decision="reply_sent" if reply_text else ("reevaluate" if reevaluate else "resumed"),
            details={"added_to_allowed_facts": add_fact},
        )

        if isinstance(reply_text, str) and reply_text.strip():
            dlp = inspect_reply(reply_text.strip(), updated.allowed_facts)
            updated = self._engine.deliver_outbound_reply(
                updated,
                reply_text.strip(),
                source="owner_escalation_reply",
            )
            return json.dumps(
                {
                    "mission_id": updated.mission_id,
                    "status": updated.status,
                    "sent": True,
                    "dlp_ok": dlp.ok,
                },
                ensure_ascii=False,
            )

        if reevaluate:
            self._engine.evaluate_now(profile, mission_id, [f"Owner guidance: {answer}"])
            refreshed = self._store.get_mission(profile, mission_id) or updated
            return json.dumps(
                {
                    "mission_id": refreshed.mission_id,
                    "status": refreshed.status,
                    "pending_reply": refreshed.pending_reply,
                    "pending_question": refreshed.pending_question,
                },
                ensure_ascii=False,
            )

        return json.dumps(
            {"mission_id": updated.mission_id, "status": updated.status},
            ensure_ascii=False,
        )


def _paused_before_start(mission: Mission) -> bool:
    """True when a paused mission was paused while still scheduled (never started)."""
    return (
        mission.status == "paused"
        and mission.start_at is not None
        and not mission.schedule_activated
    )


def _req_str(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ChannelToolError(f"invalid_{key}", f"{key} must be a non-empty string.")
    return value.strip()
