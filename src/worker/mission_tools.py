"""MCP tools and Telegram notifier for natural-language mission management.

Owners interact with missions in plain natural language in Telegram (no slash
commands) and optionally via inline approval buttons. Hermes translates owner
requests into these narrow, schema-validated MCP tools on the worker; the worker
enforces all state transitions, DLP checks, commitment guards, outbound HTTP
delivery, and audit logging deterministically.
"""

from __future__ import annotations

import html
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from worker.channels import ChannelToolError, ToolContextRegistry
from worker.config import (
    DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
    DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE,
)
from worker.mission_delivery import MissionDeliveryError
from worker.mission_dlp import inspect_commitment_guard, inspect_reply
from worker.mission_engine import MissionEngine, MissionNotification
from worker.mission_evaluator import MAX_REPLY_TEXT_CHARS
from worker.config import (
    DEFAULT_MISSIONS_FOLLOWUP_AFTER_HOURS,
    DEFAULT_MISSIONS_MAX_FOLLOWUPS,
)
from worker.missions import (
    DEFAULT_MAX_OUTBOUND_MESSAGES,
    DEFAULT_MISSION_CHANNEL,
    DEFAULT_MISSION_MODE,
    MISSION_MODES,
    Mission,
    MissionHistoryEntry,
    MissionStoreError,
    MissionSuggestion,
    QuietHours,
    hash_opening_message,
    parse_iso_utc,
    parse_iso_with_offset,
    utc_now_iso,
)
from worker.mission_suggestions import (
    normalize_referral_chat_id,
    parse_follow_up_date,
    suggestion_timezone,
)
from worker.telegram import TELEGRAM_MAX_MESSAGE_LENGTH, utf16_length
from worker.topics import TopicRegistry

logger = logging.getLogger("worker.mission_tools")

CREATE_MISSION = "create_mission"
LIST_MISSIONS = "list_missions"
UPDATE_MISSION_STATUS = "update_mission_status"
APPROVE_MISSION_REPLY = "approve_mission_reply"
REJECT_MISSION_REPLY = "reject_mission_reply"
ANSWER_MISSION_ESCALATION = "answer_mission_escalation"
RESOLVE_MISSION_SUGGESTION = "resolve_mission_suggestion"

MISSION_TOOL_NAMES: tuple[str, ...] = (
    CREATE_MISSION,
    LIST_MISSIONS,
    UPDATE_MISSION_STATUS,
    APPROVE_MISSION_REPLY,
    REJECT_MISSION_REPLY,
    ANSWER_MISSION_ESCALATION,
    RESOLVE_MISSION_SUGGESTION,
)

MAX_NOTIFICATION_EXCERPT_CHARS = 400
MAX_INITIAL_MESSAGE_CHARS = MAX_REPLY_TEXT_CHARS

_CLOSE_REASON_PT_BR: dict[str, str] = {
    "goal_met": "objetivo concluído",
    "declined": "contato recusou ou não atende",
    "irrelevant": "conversa sem relação com o objetivo",
    "deadline_reached": "prazo encerrado",
    "max_outbound_reached": "limite de mensagens atingido",
    "owner_closed": "encerrada por você",
    "owner_cancelled": "cancelada por você",
}

_CLOSE_REASON_EN: dict[str, str] = {
    "goal_met": "goal met",
    "declined": "declined by contact",
    "irrelevant": "irrelevant conversation",
    "deadline_reached": "deadline reached",
    "max_outbound_reached": "message limit reached",
    "owner_closed": "closed by you",
    "owner_cancelled": "cancelled by you",
}

_DLP_FLAG_PT_BR: dict[str, str] = {
    "cpf": "CPF",
    "cnpj": "CNPJ",
    "rg": "RG",
    "payment_card": "cartão de pagamento",
    "pix_key": "chave PIX",
    "bank_account": "dados bancários",
    "email": "e-mail",
    "phone": "telefone",
    "address": "endereço",
}

_GUARD_REASON_PT_BR: dict[str, str] = {
    "appointment_commitment": "agendamento ou confirmação",
    "acceptance_commitment": "aceite ou fechamento",
    "payment_commitment": "pagamento",
    "personal_data_mention": "menção a dado pessoal",
    "repeated_contact_message": "mensagem repetida pelo contato",
    "rapid_auto_replies": "várias respostas automáticas em pouco tempo",
}



@dataclass(frozen=True)
class RenderedNotification:
    """HTML and plain-text renderings of a mission Telegram notification."""

    html_text: str
    plain_text: str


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
                    "subject": {"type": "string", "maxLength": 120, "description": "Optional short subject shown under the contact name in every mission notification."},
                    "inherit_history": {"type": "boolean", "description": "Copy the conversation history of the most recent mission closed for the same chat within the last 7 days. Counters start fresh."},
                    "objective": {"type": "string", "description": "Clear goal for the conversation."},
                    "done_criteria": {"type": "string", "description": "When the mission counts as resolved."},
                    "allowed_facts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Explicit list of private/context facts the evaluator may share.",
                    },
                    "channel": {"type": "string", "description": "Logical channel name (default: messaging)."},
                    "mode": {
                        "type": "string",
                        "enum": ["approve", "hybrid", "auto"],
                        "description": "approve (default), hybrid (auto low-risk info-gathering, approve commitments), or auto.",
                    },
                    "group": {
                        "type": "string",
                        "description": "Optional group name to link related missions for a consolidated comparison once all close.",
                    },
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
                    "followup_after_hours": {"type": "number", "minimum": 0, "description": "Optional silence threshold in hours before sending a follow-up (defaults to configured worker default; pass 0 to disable)."},
                    "max_followups": {"type": "integer", "minimum": 0, "description": "Maximum number of follow-up nudges (defaults to configured worker default; pass 0 to disable)."},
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
                    "preapprove_initial_message": {
                        "type": "boolean",
                        "description": (
                            "Set true ONLY when start_at and initial_message are provided and the owner "
                            "explicitly pre-approved that exact opening text to be sent automatically at "
                            "start_at without a second approval (bound to a hash of the text)."
                        ),
                    },
                    "offer_preapprove_button": {
                        "type": "boolean",
                        "description": (
                            "When true for a scheduled mission with initial_message (not yet pre-approved), "
                            "send a Telegram notice with an inline button so the owner can pre-approve it."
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
            "description": "List conversation missions for the current profile, including scheduled missions, groups, and start_at.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_closed": {"type": "boolean", "description": "Include closed missions (default: false)."},
                    "status": {"type": "string", "description": "Optional status filter."},
                    "group": {"type": "string", "description": "Optional group name filter."},
                },
                "additionalProperties": False,
            },
        },
        {
            "name": UPDATE_MISSION_STATUS,
            "description": (
                "Pause, resume (active), or close/cancel an existing conversation mission. "
                "For a scheduled mission: pass start_at to reschedule it, status active to "
                "start it now, or status closed to cancel it. Pass initial_message alone to "
                "add the opening message to an active or scheduled mission that has not sent "
                "or stored any opening message yet. To change settings of an existing non-closed "
                "mission without recreating it, pass mode, group (null or empty clears it), subject "
                "(null or empty clears it), max_outbound_messages, deadline_at (null clears it), "
                "followup_after_hours (0 or null disables), max_followups (0 disables), or "
                "preapprove_initial_message, without status or start_at. Editing never sends a pending draft."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string"},
                    "initial_message": {
                        "type": "string",
                        "maxLength": MAX_INITIAL_MESSAGE_CHARS,
                        "description": (
                            "Opening message approved by the owner, only for a mission that "
                            "has none yet. Pass without status or start_at."
                        ),
                    },
                    "status": {"type": "string", "enum": ["active", "paused", "closed"]},
                    "summary": {"type": "string", "description": "Optional summary when closing."},
                    "mode": {"type": "string", "enum": ["approve", "hybrid", "auto"], "description": "Change the mode of an existing mission."},
                    "group": {"type": ["string", "null"], "description": "Set the group, or null/empty to remove the mission from its group."},
                    "subject": {"type": ["string", "null"], "maxLength": 120, "description": "Set or clear the short subject shown in notifications."},
                    "max_outbound_messages": {"type": "integer", "minimum": 1, "maximum": 100, "description": "New outbound cap; cannot be below outbound_count."},
                    "deadline_at": {"type": ["string", "null"], "description": "New deadline, ISO-8601 with offset, or null to clear."},
                    "followup_after_hours": {"type": ["number", "null"], "minimum": 0, "description": "New silence threshold in hours before sending a follow-up, or 0/null to disable."},
                    "max_followups": {"type": "integer", "minimum": 0, "description": "New maximum number of follow-up nudges (0 disables follow-ups)."},
                    "preapprove_initial_message": {"type": "boolean", "description": "Pre-approve (true) or revoke (false) the stored opening of a scheduled mission, bound to its current text."},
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
        {
            "name": RESOLVE_MISSION_SUGGESTION,
            "description": (
                "Accept or reject a persisted next-step suggestion (referral or follow_up_at) "
                "from a mission. Accepting creates the new mission deterministically on the worker "
                "and uses the suggestion's opening_message (sent for referrals, stored for scheduled "
                "follow-ups) unless an explicit initial_message overrides it. DLP and commitment "
                "checks may hold the opening message for approval."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "mission_id": {"type": "string", "description": "Source mission ID that holds the suggestion."},
                    "suggestion_id": {"type": "string", "description": "Persisted suggestion ID to accept or reject."},
                    "decision": {"type": "string", "enum": ["accept", "reject"]},
                    "target_chat_id": {"type": "string", "description": "Optional explicit chat/phone ID when accepting a referral. Phone numbers are normalized to the source mission's chat ID format."},
                    "start_at": {"type": "string", "description": "Optional ISO-8601 start_at override when accepting a follow_up_at."},
                    "deadline_at": {"type": "string", "description": "Optional ISO-8601 deadline override."},
                    "initial_message": {"type": "string", "maxLength": MAX_INITIAL_MESSAGE_CHARS, "description": "Opening message override. Pass one when accepting a suggestion that has no opening_message."},
                    "mode": {"type": "string", "enum": ["approve", "hybrid", "auto"]},
                },
                "required": ["mission_id", "suggestion_id", "decision"],
                "additionalProperties": False,
            },
        },
    ]


def _parse_start_at(
    raw: Any, *, now: datetime, deadline_at: str | None
) -> tuple[datetime, str]:
    """Validate a start_at argument and return (utc_datetime, normalized_iso)."""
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


def _format_local_datetime(raw: str | None, tz_name: str) -> str:
    if not raw:
        return "não definida"
    try:
        dt = parse_iso_utc(raw)
    except ValueError:
        return raw
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    local = dt.astimezone(tz)
    return local.strftime("%d/%m/%Y às %H:%M")


def _human_close_reason(reason: str | None, *, language: str = "pt-BR") -> str:
    key = (reason or "").strip()
    if language.lower().startswith("en"):
        return _CLOSE_REASON_EN.get(key, "closed")
    return _CLOSE_REASON_PT_BR.get(key, "encerrada")


def _human_dlp_flags(violations: tuple[str, ...]) -> str:
    if not violations:
        return "dado sensível"
    mapped = [_DLP_FLAG_PT_BR.get(v, "dado sensível") for v in violations]
    # Deduplicate preserving order
    unique = list(dict.fromkeys(mapped))
    return ", ".join(unique)


def _human_guard_reasons(reasons: tuple[str, ...]) -> str:
    if not reasons:
        return ""
    mapped = [_GUARD_REASON_PT_BR.get(r, "compromisso") for r in reasons]
    unique = list(dict.fromkeys(mapped))
    return ", ".join(unique)


def _excerpt(text: str | None) -> str:
    if not text:
        return "(sem texto)"
    cleaned = text.strip()
    if len(cleaned) <= MAX_NOTIFICATION_EXCERPT_CHARS:
        return cleaned
    return cleaned[: MAX_NOTIFICATION_EXCERPT_CHARS - 3] + "..."


def _latest_contact_text(mission: Mission) -> str:
    for entry in reversed(mission.history):
        if entry.role == "contact":
            return _excerpt(entry.text)
    return "(nenhuma mensagem recebida ainda)"


def _latest_outbound_text(mission: Mission) -> str:
    for entry in reversed(mission.history):
        if entry.role == "outbound":
            return _excerpt(entry.text)
    return "(nenhuma mensagem enviada)"


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _render_suggestions_blocks(
    suggestions: tuple[MissionSuggestion, ...],
    *,
    source_chat_id: str | None = None,
    openings_sent_separately: bool = False,
) -> tuple[list[str], list[str]]:
    pending = [s for s in suggestions if s.status == "pending"]
    if not pending:
        return [], []
    html_lines = ["Próximos passos sugeridos:"]
    plain_lines = ["Próximos passos sugeridos:"]
    for item in pending:
        if item.kind == "referral":
            note_part = f" — {item.note}" if item.note else ""
            usable = bool(item.phone) and (
                source_chat_id is None
                or normalize_referral_chat_id(item.phone or "", source_chat_id) is not None
            )
            if item.phone and usable:
                contact_info = f"tel. {item.phone}"
                html_lines.append(f"• Indicação: <b>{_esc(item.label)}</b> ({_esc(contact_info)}){_esc(note_part)}")
                plain_lines.append(f"• Indicação: {item.label} ({contact_info}){note_part}")
            else:
                ref = (
                    f"tel. {item.phone}"
                    if item.phone
                    else item.url_or_handle or "sem telefone"
                )
                html_lines.append(
                    f"• Indicação: <b>{_esc(item.label)}</b> ({_esc(ref)} — precisa de número para abrir missão){_esc(note_part)}"
                )
                plain_lines.append(
                    f"• Indicação: {item.label} ({ref} — precisa de número para abrir missão){note_part}"
                )
        else:
            when = item.follow_up_at or "data sugerida"
            note_part = f" — {item.note}" if item.note else ""
            html_lines.append(f"• Retomar contato em <b>{_esc(when)}</b>{_esc(note_part)}")
            plain_lines.append(f"• Retomar contato em {when}{note_part}")
        if item.opening_message:
            heading = (
                "Mensagem inicial sugerida:"
                if item.kind == "referral"
                else "Mensagem inicial para a data agendada:"
            )
            if openings_sent_separately:
                html_lines.append("Mensagem inicial: veja a mensagem anterior.")
                plain_lines.append("Mensagem inicial: veja a mensagem anterior.")
            else:
                html_lines.append(f"{heading}\n<blockquote>{_esc(item.opening_message)}</blockquote>")
                plain_lines.append(f"{heading}\n{item.opening_message}")
        else:
            html_lines.append("Sem mensagem inicial sugerida.")
            plain_lines.append("Sem mensagem inicial sugerida.")
    return html_lines, plain_lines


def render_mission_notification(
    notification: MissionNotification,
    *,
    language: str = DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE,
    display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
    openings_sent_separately: bool = False,
) -> RenderedNotification:
    """Render a clean pt-BR (default) HTML notification and its plain-text fallback.

    Never exposes internal mission IDs (m-...) or raw internal status/reason codes.
    All dynamic content is HTML-escaped.
    """
    m = notification.mission
    tz_name = (m.quiet_hours.timezone if m.quiet_hours else None) or display_timezone
    contact_html = f"<b>{_esc(m.target_label)}</b>"
    contact_plain = m.target_label
    subject_line = "" if notification.event == "group_completed" else mission_subject_line(m)
    context_plain_lines: list[str] = []
    if subject_line:
        context_plain_lines.append(f"Assunto: {subject_line}")
    if m.group and notification.event != "group_completed":
        context_plain_lines.append(f"Grupo: {m.group}")
    context_plain = "\n".join(context_plain_lines)
    context_html = "\n".join(_esc(line) for line in context_plain_lines)

    def _pack(html_blocks: list[str], plain_blocks: list[str]) -> RenderedNotification:
        if context_plain and html_blocks:
            html_blocks = [html_blocks[0] + ("\n" + context_html if context_html else ""), *html_blocks[1:]]
            plain_blocks = [plain_blocks[0] + ("\n" + context_plain if context_plain else ""), *plain_blocks[1:]]
        return RenderedNotification(
            html_text="\n\n".join(b for b in html_blocks if b),
            plain_text="\n\n".join(b for b in plain_blocks if b),
        )

    event = notification.event

    if event == "dlp_blocked":
        flags = _human_dlp_flags(notification.violations)
        contact_msg = _latest_contact_text(m)
        draft = _excerpt(m.pending_reply)
        close_note = (
            "Se você enviar, a missão será encerrada em seguida."
            if m.pending_close_reason
            else ""
        )
        return _pack(
            [
                f"{contact_html} — resposta retida pelo filtro de dados sensíveis ({_esc(flags)})",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                f"Rascunho de resposta:\n<blockquote>{_esc(draft)}</blockquote>",
                close_note,
                "Use os botões abaixo ou responda aqui para enviar, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — resposta retida pelo filtro de dados sensíveis ({flags})",
                f"Mensagem recebida:\n{contact_msg}",
                f"Rascunho de resposta:\n{draft}",
                close_note,
                "Responda aqui para enviar, editar ou cancelar.",
            ],
        )

    if event == "pending_approval":
        contact_msg = _latest_contact_text(m)
        draft = _excerpt(m.pending_reply)
        guard_note = ""
        if notification.guard_reasons:
            guard_note = (
                f"Motivo da revisão: possível {_human_guard_reasons(notification.guard_reasons)}."
            )
        close_note = (
            "Se você enviar, a missão será encerrada em seguida."
            if m.pending_close_reason
            else ""
        )
        return _pack(
            [
                f"{contact_html} — rascunho aguardando sua aprovação",
                _esc(guard_note) if guard_note else "",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                f"Rascunho de resposta:\n<blockquote>{_esc(draft)}</blockquote>",
                close_note,
                "Use os botões abaixo ou responda aqui para enviar, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — rascunho aguardando sua aprovação",
                guard_note,
                f"Mensagem recebida:\n{contact_msg}",
                f"Rascunho de resposta:\n{draft}",
                close_note,
                "Responda aqui para enviar, editar ou cancelar.",
            ],
        )

    if event == "hybrid_auto_sent":
        contact_msg = _latest_contact_text(m)
        sent_msg = _latest_outbound_text(m)
        return _pack(
            [
                f"{contact_html} — resposta enviada automaticamente",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                f"Mensagem enviada:\n<blockquote>{_esc(sent_msg)}</blockquote>",
                "Se quiser assumir a conversa, responda aqui dizendo \"pausa\" ou \"eu assumo\".",
            ],
            [
                f"{contact_plain} — resposta enviada automaticamente",
                f"Mensagem recebida:\n{contact_msg}",
                f"Mensagem enviada:\n{sent_msg}",
                "Se quiser assumir a conversa, responda aqui dizendo \"pausa\" ou \"eu assumo\".",
            ],
        )

    if event == "hybrid_auto_sent_and_closed":
        contact_msg = _latest_contact_text(m)
        sent_msg = _latest_outbound_text(m)
        reason = _human_close_reason(m.close_reason, language=language)
        summary = _excerpt(m.close_summary or "Missão finalizada.")
        sug_html, sug_plain = _render_suggestions_blocks(
            m.suggestions,
            source_chat_id=m.target_chat_id,
            openings_sent_separately=openings_sent_separately,
        )
        return _pack(
            [
                f"{contact_html} — resposta final enviada e missão encerrada ({_esc(reason)})",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                f"Mensagem enviada:\n<blockquote>{_esc(sent_msg)}</blockquote>",
                f"Resumo:\n<blockquote>{_esc(summary)}</blockquote>",
                "\n".join(sug_html) if sug_html else "",
            ],
            [
                f"{contact_plain} — resposta final enviada e missão encerrada ({reason})",
                f"Mensagem recebida:\n{contact_msg}",
                f"Mensagem enviada:\n{sent_msg}",
                f"Resumo:\n{summary}",
                "\n".join(sug_plain) if sug_plain else "",
            ],
        )

    if event == "owner_takeover":
        return _pack(
            [
                f"{contact_html} — conversa pausada porque você respondeu diretamente",
                "Não vou enviar respostas automáticas enquanto estiver pausada. Avise aqui se quiser retomar.",
            ],
            [
                f"{contact_plain} — conversa pausada porque você respondeu diretamente",
                "Não vou enviar respostas automáticas enquanto estiver pausada. Avise aqui se quiser retomar.",
            ],
        )

    if event == "initial_message_dlp_blocked":
        flags = _human_dlp_flags(notification.violations)
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — mensagem inicial retida pelo filtro de dados sensíveis ({_esc(flags)}); nada foi enviado",
                f"Rascunho inicial:\n<blockquote>{_esc(draft)}</blockquote>",
                "Use os botões abaixo ou responda aqui para enviar, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — mensagem inicial retida pelo filtro de dados sensíveis ({flags}); nada foi enviado",
                f"Rascunho inicial:\n{draft}",
                "Responda aqui para enviar, editar ou cancelar.",
            ],
        )

    if event == "initial_message_delivery_failed":
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — não foi possível entregar a mensagem inicial; nada foi enviado",
                f"Rascunho inicial:\n<blockquote>{_esc(draft)}</blockquote>",
                "Use os botões abaixo ou responda aqui para tentar enviar novamente, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — não foi possível entregar a mensagem inicial; nada foi enviado",
                f"Rascunho inicial:\n{draft}",
                "Responda aqui para tentar enviar novamente, editar ou cancelar.",
            ],
        )

    if event == "ask_owner":
        contact_msg = _latest_contact_text(m)
        question = _excerpt(m.pending_question)
        return _pack(
            [
                f"{contact_html} — precisa da sua orientação para continuar",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                f"Pergunta:\n<blockquote>{_esc(question)}</blockquote>",
                "Responda aqui com sua orientação.",
            ],
            [
                f"{contact_plain} — precisa da sua orientação para continuar",
                f"Mensagem recebida:\n{contact_msg}",
                f"Pergunta:\n{question}",
                "Responda aqui com sua orientação.",
            ],
        )

    if event == "scheduled_started":
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada",
                "Nenhuma mensagem inicial foi definida; as respostas do contato agora estão sendo acompanhadas.",
            ],
            [
                f"{contact_plain} — missão agendada iniciada",
                "Nenhuma mensagem inicial foi definida; as respostas do contato agora estão sendo acompanhadas.",
            ],
        )

    if event == "scheduled_preapprove_offer":
        when = _format_local_datetime(m.start_at, tz_name)
        draft = _excerpt(m.scheduled_initial_message)
        return _pack(
            [
                f"{contact_html} — missão agendada para {_esc(when)}",
                f"Mensagem inicial programada:\n<blockquote>{_esc(draft)}</blockquote>",
                "Se quiser que ela seja enviada automaticamente no horário sem pedir nova aprovação, clique em pré-aprovar abaixo.",
            ],
            [
                f"{contact_plain} — missão agendada para {when}",
                f"Mensagem inicial programada:\n{draft}",
                "Se quiser que ela seja enviada automaticamente no horário, pré-aprove abaixo.",
            ],
        )

    if event == "scheduled_initial_message_pending_approval":
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada; mensagem inicial aguardando sua aprovação",
                f"Rascunho inicial:\n<blockquote>{_esc(draft)}</blockquote>",
                "Use os botões abaixo ou responda aqui para enviar, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — missão agendada iniciada; mensagem inicial aguardando sua aprovação",
                f"Rascunho inicial:\n{draft}",
                "Responda aqui para enviar, editar ou cancelar.",
            ],
        )

    if event == "scheduled_initial_message_dlp_blocked":
        flags = _human_dlp_flags(notification.violations)
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada, mas a mensagem inicial foi retida pelo filtro de dados sensíveis ({_esc(flags)}); nada foi enviado",
                f"Rascunho inicial:\n<blockquote>{_esc(draft)}</blockquote>",
                "Use os botões abaixo ou responda aqui para enviar, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — missão agendada iniciada, mas a mensagem inicial foi retida pelo filtro de dados sensíveis ({flags}); nada foi enviado",
                f"Rascunho inicial:\n{draft}",
                "Responda aqui para enviar, editar ou cancelar.",
            ],
        )

    if event == "scheduled_initial_message_delivery_failed":
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada, mas não foi possível entregar a mensagem inicial; nada foi enviado",
                f"Rascunho inicial:\n<blockquote>{_esc(draft)}</blockquote>",
                "Use os botões abaixo ou responda aqui para tentar novamente, editar ou cancelar.",
            ],
            [
                f"{contact_plain} — missão agendada iniciada, mas não foi possível entregar a mensagem inicial; nada foi enviado",
                f"Rascunho inicial:\n{draft}",
                "Responda aqui para tentar novamente, editar ou cancelar.",
            ],
        )

    if event == "scheduled_initial_message_deferred":
        draft = _excerpt(m.pending_reply)
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada; mensagem inicial aguardando o fim do horário silencioso",
                f"Mensagem programada:\n<blockquote>{_esc(draft)}</blockquote>",
            ],
            [
                f"{contact_plain} — missão agendada iniciada; mensagem inicial aguardando o fim do horário silencioso",
                f"Mensagem programada:\n{draft}",
            ],
        )

    if event == "scheduled_initial_message_sent":
        sent_text = _latest_outbound_text(m)
        return _pack(
            [
                f"{contact_html} — missão agendada iniciada e mensagem inicial enviada",
                f"Mensagem enviada:\n<blockquote>{_esc(sent_text)}</blockquote>",
            ],
            [
                f"{contact_plain} — missão agendada iniciada e mensagem inicial enviada",
                f"Mensagem enviada:\n{sent_text}",
            ],
        )

    if event == "inbound_while_scheduled":
        when = _format_local_datetime(m.start_at, tz_name)
        contact_msg = _latest_contact_text(m)
        return _pack(
            [
                f"{contact_html} — contato escreveu antes do início agendado ({_esc(when)})",
                f"Mensagem recebida:\n<blockquote>{_esc(contact_msg)}</blockquote>",
                "A mensagem foi salva no histórico e nada foi respondido. Responda aqui se quiser iniciar agora, remarcar ou cancelar.",
            ],
            [
                f"{contact_plain} — contato escreveu antes do início agendado ({when})",
                f"Mensagem recebida:\n{contact_msg}",
                "A mensagem foi salva no histórico e nada foi respondido. Responda aqui se quiser iniciar agora, remarcar ou cancelar.",
            ],
        )

    if event == "group_completed":
        group_name = m.group or "grupo"
        members = notification.group_members or (m,)
        html_blocks = [f"<b>Resumo do grupo: {_esc(group_name)}</b>"]
        plain_blocks = [f"Resumo do grupo: {group_name}"]
        all_suggestions: list[MissionSuggestion] = []
        for member in members:
            reason = _human_close_reason(member.close_reason, language=language)
            summary = _excerpt(member.close_summary or "Missão finalizada.")
            member_subject = mission_subject_line(member)
            subject_html = f"\nAssunto: {_esc(member_subject)}" if member_subject else ""
            subject_plain = f"\nAssunto: {member_subject}" if member_subject else ""
            html_blocks.append(
                f"• <b>{_esc(member.target_label)}</b> ({_esc(reason)}){subject_html}\n"
                f"<blockquote>{_esc(summary)}</blockquote>"
            )
            plain_blocks.append(
                f"• {member.target_label} ({reason}){subject_plain}\n{summary}"
            )
            all_suggestions.extend(s for s in member.suggestions if s.status == "pending")
        if all_suggestions:
            sug_html, sug_plain = [], []
            for member in members:
                member_html, member_plain = _render_suggestions_blocks(
                    member.suggestions,
                    source_chat_id=member.target_chat_id,
                    openings_sent_separately=openings_sent_separately,
                )
                if member_html:
                    if sug_html:
                        member_html = member_html[1:]
                        member_plain = member_plain[1:]
                    sug_html.extend(member_html)
                    sug_plain.extend(member_plain)
            html_blocks.append("\n".join(sug_html))
            plain_blocks.append("\n".join(sug_plain))
        return _pack(html_blocks, plain_blocks)

    if event == "closed":
        reason = _human_close_reason(m.close_reason, language=language)
        summary = _excerpt(m.close_summary or "Missão finalizada.")
        sug_html, sug_plain = _render_suggestions_blocks(
            m.suggestions,
            source_chat_id=m.target_chat_id,
            openings_sent_separately=openings_sent_separately,
        )
        return _pack(
            [
                f"{contact_html} — missão encerrada ({_esc(reason)})",
                f"Resumo:\n<blockquote>{_esc(summary)}</blockquote>",
                "\n".join(sug_html) if sug_html else "",
            ],
            [
                f"{contact_plain} — missão encerrada ({reason})",
                f"Resumo:\n{summary}",
                "\n".join(sug_plain) if sug_plain else "",
            ],
        )

    return _pack(
        [f"{contact_html} — atualização da conversa"],
        [f"{contact_plain} — atualização da conversa"],
    )


def format_mission_notification(
    notification: MissionNotification,
    *,
    language: str = DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE,
    display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
) -> str:
    """Return the HTML-formatted notification string (never exposes mission IDs or raw codes)."""
    return render_mission_notification(
        notification, language=language, display_timezone=display_timezone
    ).html_text


def _is_celebration_worthy_completion(notification: MissionNotification) -> bool:
    """Return True when a mission notification represents a successful goal completion."""
    if notification.event in ("closed", "hybrid_auto_sent_and_closed"):
        return notification.mission.close_reason == "goal_met"
    if notification.event == "group_completed":
        members = notification.group_members or (notification.mission,)
        return any(member.close_reason == "goal_met" for member in members)
    return False


class MissionTelegramNotifier:
    """Sends deterministic worker notifications to the originating Telegram topic."""

    def __init__(
        self,
        telegram: Any,
        *,
        topics: TopicRegistry | None = None,
        telegram_state: Any | None = None,
        language: str = DEFAULT_MISSIONS_NOTIFICATION_LANGUAGE,
        display_timezone: str = DEFAULT_MISSIONS_DISPLAY_TIMEZONE,
        mascot: Any | None = None,
    ) -> None:
        self._telegram = telegram
        self._topics = topics
        self._telegram_state = telegram_state
        self._language = language
        self._display_timezone = display_timezone
        self._mascot = mascot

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

        rendered = render_mission_notification(
            notification,
            language=self._language,
            display_timezone=self._display_timezone,
        )
        # The owner accepts suggestions based on the opening text shown, so make
        # sure every opening message is delivered in full before the buttons.
        if (
            notification.event in ("closed", "hybrid_auto_sent_and_closed", "group_completed")
            and utf16_length(rendered.html_text) > TELEGRAM_MAX_MESSAGE_LENGTH
        ):
            sources = (
                (notification.group_members or (mission,))
                if notification.event == "group_completed"
                else (mission,)
            )
            previews = [
                (src, sug)
                for src in sources
                for sug in src.suggestions
                if sug.status == "pending" and sug.opening_message
            ]
            if previews:
                for src, sug in previews:
                    opening = sug.opening_message or ""
                    heading = f"Mensagem inicial sugerida para {sug.label}:"
                    preview_id: int | None = None
                    if hasattr(self._telegram, "send_formatted_message"):
                        preview_id = self._telegram.send_formatted_message(
                            mission.origin_chat_id,
                            f"<b>{_esc(heading)}</b>\n<blockquote>{_esc(opening)}</blockquote>",
                            plain_fallback=f"{heading}\n{opening}",
                            message_thread_id=mission.origin_thread_id,
                        )
                    else:
                        preview_res = self._telegram.send_message(
                            mission.origin_chat_id,
                            f"{heading}\n{opening}",
                            message_thread_id=mission.origin_thread_id,
                        )
                        if isinstance(preview_res, int) and preview_res > 0:
                            preview_id = preview_res
                    if self._telegram_state is not None and preview_id is not None:
                        self._telegram_state.record_message(
                            src.profile,
                            chat_id=mission.origin_chat_id,
                            message_id=preview_id,
                            mission_id=src.mission_id,
                            event=notification.event,
                        )
                rendered = render_mission_notification(
                    notification,
                    language=self._language,
                    display_timezone=self._display_timezone,
                    openings_sent_separately=True,
                )
        reply_markup, tokens = self._build_reply_markup(notification)

        sent_message_id: int | None = None
        if hasattr(self._telegram, "send_formatted_message"):
            sent_message_id = self._telegram.send_formatted_message(
                mission.origin_chat_id,
                rendered.html_text,
                plain_fallback=rendered.plain_text,
                message_thread_id=mission.origin_thread_id,
                reply_markup=reply_markup,
            )
        else:
            res = self._telegram.send_message(
                mission.origin_chat_id,
                rendered.html_text,
                message_thread_id=mission.origin_thread_id,
            )
            if isinstance(res, int) and res > 0:
                sent_message_id = res

        if self._telegram_state is not None and sent_message_id is not None:
            self._telegram_state.record_message(
                mission.profile,
                chat_id=mission.origin_chat_id,
                message_id=sent_message_id,
                mission_id=mission.mission_id,
                event=notification.event,
            )
            if tokens:
                self._telegram_state.attach_message_id_to_callbacks(
                    mission.profile, tokens, sent_message_id
                )

        if self._mascot is not None and _is_celebration_worthy_completion(notification):
            self._mascot.notify_celebrate(
                mission.origin_chat_id,
                message_thread_id=mission.origin_thread_id,
            )

    def _build_reply_markup(
        self, notification: MissionNotification
    ) -> tuple[dict[str, Any] | None, list[str]]:
        if self._telegram_state is None:
            return None, []
        m = notification.mission
        event = notification.event
        tokens: list[str] = []

        approval_events = {
            "pending_approval",
            "dlp_blocked",
            "initial_message_dlp_blocked",
            "initial_message_delivery_failed",
            "scheduled_initial_message_pending_approval",
            "scheduled_initial_message_dlp_blocked",
            "scheduled_initial_message_delivery_failed",
        }
        if event in approval_events and m.pending_reply:
            draft_hash = hash_opening_message(m.pending_reply)
            send_tok = self._telegram_state.register_callback(
                m.profile,
                mission_id=m.mission_id,
                action="send",
                chat_id=m.origin_chat_id,
                thread_id=m.origin_thread_id,
                draft_hash=draft_hash,
            )
            edit_tok = self._telegram_state.register_callback(
                m.profile,
                mission_id=m.mission_id,
                action="edit",
                chat_id=m.origin_chat_id,
                thread_id=m.origin_thread_id,
                draft_hash=draft_hash,
            )
            cancel_tok = self._telegram_state.register_callback(
                m.profile,
                mission_id=m.mission_id,
                action="cancel",
                chat_id=m.origin_chat_id,
                thread_id=m.origin_thread_id,
                draft_hash=draft_hash,
            )
            tokens.extend([send_tok, edit_tok, cancel_tok])
            return (
                {
                    "inline_keyboard": [
                        [
                            {"text": "Enviar", "callback_data": send_tok},
                            {"text": "Editar", "callback_data": edit_tok},
                            {"text": "Cancelar", "callback_data": cancel_tok},
                        ]
                    ]
                },
                tokens,
            )

        if event == "scheduled_preapprove_offer" and m.scheduled_initial_message:
            draft_hash = hash_opening_message(m.scheduled_initial_message)
            pre_tok = self._telegram_state.register_callback(
                m.profile,
                mission_id=m.mission_id,
                action="preapprove",
                chat_id=m.origin_chat_id,
                thread_id=m.origin_thread_id,
                draft_hash=draft_hash,
            )
            cancel_tok = self._telegram_state.register_callback(
                m.profile,
                mission_id=m.mission_id,
                action="cancel_scheduled",
                chat_id=m.origin_chat_id,
                thread_id=m.origin_thread_id,
                draft_hash=draft_hash,
            )
            tokens.extend([pre_tok, cancel_tok])
            return (
                {
                    "inline_keyboard": [
                        [
                            {"text": "Pré-aprovar envio", "callback_data": pre_tok},
                            {"text": "Cancelar missão", "callback_data": cancel_tok},
                        ]
                    ]
                },
                tokens,
            )

        if event in ("closed", "hybrid_auto_sent_and_closed", "group_completed"):
            rows: list[list[dict[str, str]]] = []
            sources = notification.group_members if event == "group_completed" else (m,)
            for src in sources:
                for sug in src.suggestions:
                    if sug.status != "pending":
                        continue
                    if sug.kind == "referral" and (
                        not sug.phone
                        or normalize_referral_chat_id(sug.phone, src.target_chat_id) is None
                    ):
                        continue
                    acc_tok = self._telegram_state.register_callback(
                        src.profile,
                        mission_id=src.mission_id,
                        action="accept_suggestion",
                        chat_id=m.origin_chat_id,
                        thread_id=m.origin_thread_id,
                        suggestion_id=sug.suggestion_id,
                    )
                    rej_tok = self._telegram_state.register_callback(
                        src.profile,
                        mission_id=src.mission_id,
                        action="reject_suggestion",
                        chat_id=m.origin_chat_id,
                        thread_id=m.origin_thread_id,
                        suggestion_id=sug.suggestion_id,
                    )
                    tokens.extend([acc_tok, rej_tok])
                    short_label = sug.label[:24]
                    accept_text = (
                        f"Criar missão: {short_label}"
                        if sug.kind == "referral"
                        else f"Agendar: {short_label}"
                    )
                    rows.append(
                        [
                            {"text": accept_text, "callback_data": acc_tok},
                            {"text": "Ignorar", "callback_data": rej_tok},
                        ]
                    )
            if rows:
                return {"inline_keyboard": rows}, tokens

        return None, []


class MissionTools:
    """Executes profile-scoped mission MCP tools deterministically."""

    def __init__(
        self,
        engine: MissionEngine,
        *,
        tool_contexts: ToolContextRegistry | None = None,
        default_followup_after_hours: float = DEFAULT_MISSIONS_FOLLOWUP_AFTER_HOURS,
        default_max_followups: int = DEFAULT_MISSIONS_MAX_FOLLOWUPS,
        default_quiet_hours: QuietHours | None = None,
    ) -> None:
        self._engine = engine
        self._store = engine.store
        self._tool_contexts = tool_contexts
        self._default_followup_after_hours = max(0.0, float(default_followup_after_hours))
        self._default_max_followups = max(0, int(default_max_followups))
        self._default_quiet_hours = default_quiet_hours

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
            if name == RESOLVE_MISSION_SUGGESTION:
                return self._resolve_mission_suggestion(arguments, profile=profile)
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
            raise ChannelToolError("invalid_mode", "mode must be approve, hybrid, or auto.")
        group_raw = arguments.get("group")
        if group_raw is not None and not isinstance(group_raw, str):
            raise ChannelToolError("invalid_group", "group must be a string.")
        group = group_raw.strip() if isinstance(group_raw, str) and group_raw.strip() else None
        subject = _parse_subject(arguments.get("subject"))
        inherit_history = arguments.get("inherit_history", False)
        if not isinstance(inherit_history, bool):
            raise ChannelToolError("invalid_inherit_history", "inherit_history must be a boolean.")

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
        elif self._default_quiet_hours is not None:
            quiet_hours = self._default_quiet_hours

        followup_after_provided = "followup_after_hours" in arguments and arguments.get("followup_after_hours") is not None
        max_followups_provided = "max_followups" in arguments and arguments.get("max_followups") is not None

        followup_after_raw = arguments.get("followup_after_hours")
        followup_after: float | None = None
        followup_explicitly_disabled = False
        if followup_after_provided:
            if isinstance(followup_after_raw, bool) or not isinstance(followup_after_raw, (int, float)) or float(followup_after_raw) < 0:
                raise ChannelToolError("invalid_followup", "followup_after_hours must be >= 0.")
            if float(followup_after_raw) == 0.0:
                followup_explicitly_disabled = True
                followup_after = None
            else:
                followup_after = float(followup_after_raw)

        if max_followups_provided:
            max_followups_raw = arguments.get("max_followups")
            if isinstance(max_followups_raw, bool) or not isinstance(max_followups_raw, int) or max_followups_raw < 0:
                raise ChannelToolError("invalid_followup", "max_followups must be >= 0.")
            max_followups = max_followups_raw
        elif followup_explicitly_disabled:
            max_followups = 0
        else:
            max_followups = self._default_max_followups

        if not followup_after_provided:
            if max_followups > 0 and self._default_followup_after_hours > 0.0:
                followup_after = self._default_followup_after_hours
            else:
                followup_after = None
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

        preapprove = bool(arguments.get("preapprove_initial_message", False))
        offer_preapprove = bool(arguments.get("offer_preapprove_button", False))

        start_at_norm: str | None = None
        scheduled = False
        start_raw = arguments.get("start_at")
        if start_raw is not None:
            _, start_at_norm = _parse_start_at(
                start_raw,
                now=self._engine.now(),
                deadline_at=deadline_at,
            )
            scheduled = True

        approved_hash: str | None = None
        if scheduled and initial_message and preapprove:
            approved_hash = hash_opening_message(initial_message)

        origin_chat_id, origin_thread_id = self._resolve_origin(arguments, profile=profile)
        inherited: tuple[MissionHistoryEntry, ...] = ()
        inherited_from: str | None = None
        if inherit_history:
            previous = _recent_closed_mission(
                self._store.list_missions(profile, include_closed=True),
                target_chat_id=target_chat_id,
                channel=channel,
                now=self._engine.now(),
            )
            if previous is not None:
                inherited = previous.history
                inherited_from = previous.mission_id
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
            group=group,
            scheduled_initial_message_approved_hash=approved_hash,
            subject=subject,
            history=inherited,
        )
        if inherit_history:
            self._engine.audit(
                profile,
                mission_id=mission.mission_id,
                event="history_inherited" if inherited_from else "history_inherit_skipped",
                decision="created",
                details={"source_mission_id": inherited_from, "entries": len(inherited)},
            )
        self._engine.audit(
            profile,
            mission_id=mission.mission_id,
            event="mission_created",
            decision=mission.mode,
            details={"target_label": mission.target_label, "group": mission.group},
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
                    "preapproved": bool(approved_hash),
                },
            )
            if offer_preapprove and initial_message and not approved_hash:
                self._engine.emit_notification(
                    MissionNotification(event="scheduled_preapprove_offer", mission=mission)
                )
            result: dict[str, Any] = {
                "mission_id": mission.mission_id,
                "status": mission.status,
                "mode": mission.mode,
                "group": mission.group,
                "subject": mission.subject,
                "target_label": mission.target_label,
                "origin_chat_id": mission.origin_chat_id,
                "origin_thread_id": mission.origin_thread_id,
                "start_at": mission.start_at,
                "sent": False,
                "preapproved_opening": bool(approved_hash),
            }
            if inherit_history:
                result["history_inherited"] = bool(inherited_from)
                result["inherited_history_entries"] = len(inherited)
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
                will_auto = mission.mode == "auto" or bool(approved_hash)
                result["note"] = (
                    "Mission scheduled. The opening message is stored and will be "
                    + ("sent by the worker" if will_auto else "staged for owner approval")
                    + " when the mission starts at start_at. Nothing was sent now."
                )
            else:
                result["note"] = (
                    "Mission scheduled. The worker starts it at start_at and notifies the owner."
                )
            return json.dumps(result, ensure_ascii=False)

        result = {
            "mission_id": mission.mission_id,
            "status": mission.status,
            "mode": mission.mode,
            "group": mission.group,
            "subject": mission.subject,
            "target_label": mission.target_label,
            "origin_chat_id": mission.origin_chat_id,
            "origin_thread_id": mission.origin_thread_id,
        }
        if inherit_history:
            result["history_inherited"] = bool(inherited_from)
            result["inherited_history_entries"] = len(inherited)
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
        group_filter = arguments.get("group")
        missions = self._store.list_missions(profile, include_closed=include_closed)
        if isinstance(status_filter, str) and status_filter.strip():
            missions = [m for m in missions if m.status == status_filter.strip()]
        if isinstance(group_filter, str) and group_filter.strip():
            missions = [m for m in missions if m.group == group_filter.strip()]
        summary = [
            {
                "mission_id": m.mission_id,
                "target_label": m.target_label,
                "target_chat_id": m.target_chat_id,
                "status": m.status,
                "mode": m.mode,
                "group": m.group,
                "subject": m.subject,
                "objective": m.objective,
                "outbound_count": m.outbound_count,
                "max_outbound_messages": m.max_outbound_messages,
                "pending_reply": m.pending_reply,
                "pending_question": m.pending_question,
                "pending_close_reason": m.pending_close_reason,
                "close_reason": m.close_reason,
                "close_summary": m.close_summary,
                "start_at": m.start_at,
                "deadline_at": m.deadline_at,
                "scheduled_initial_message": m.scheduled_initial_message,
                "preapproved_opening": bool(
                    m.scheduled_initial_message
                    and m.scheduled_initial_message_approved_hash
                    == hash_opening_message(m.scheduled_initial_message)
                ),
                "suggestions": [s.to_dict() for s in m.suggestions],
            }
            for m in missions
        ]
        return json.dumps({"missions": summary}, ensure_ascii=False)

    def _add_missing_initial_message(
        self, arguments: Mapping[str, Any], *, profile: str, mission_id: str
    ) -> str:
        if any(arguments.get(key) is not None for key in ("status", "start_at", "summary")):
            raise ChannelToolError(
                "invalid_arguments", "Pass initial_message without other update arguments."
            )
        text = _req_str(arguments, "initial_message")
        if len(text) > MAX_INITIAL_MESSAGE_CHARS:
            raise ChannelToolError(
                "initial_message_too_long",
                f"initial_message must be at most {MAX_INITIAL_MESSAGE_CHARS} characters.",
            )
        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")
        limit = self._engine.check_deterministic_limits(mission)
        if limit is not None:
            raise ChannelToolError("invalid_state", "Mission reached its deadline or message limit.")

        def _claim(m: Mission) -> Mission:
            if (
                m.status not in ("active", "scheduled")
                or m.outbound_count != 0
                or m.pending_reply
                or m.scheduled_initial_message
                or m.activation_dispatch_claimed
            ):
                raise MissionStoreError("invalid_state")
            if m.status == "scheduled":
                return replace(
                    m,
                    scheduled_initial_message=text,
                    scheduled_initial_message_approved_hash=None,
                )
            # Reserve the opening before sending so concurrent calls cannot send twice.
            return replace(m, status="pending_approval", pending_reply=text)

        claimed = self._store.update_mission(profile, mission_id, _claim)
        if claimed.status == "scheduled":
            violations = inspect_reply(text, claimed.allowed_facts).violations
            result: dict[str, Any] = {
                "mission_id": mission_id,
                "status": claimed.status,
                "initial_message": "scheduled_dlp_warning" if violations else "scheduled",
                "sent": False,
                "scheduled_initial_message": text,
            }
            if violations:
                result["dlp_violations"] = list(violations)
            return json.dumps(result, ensure_ascii=False)

        updated, outcome, violations = self._engine.dispatch_initial_message(claimed, text)
        result = {
            "mission_id": mission_id,
            "status": updated.status,
            "initial_message": outcome,
            "sent": outcome == "sent",
        }
        if outcome != "sent":
            result["pending_reply"] = updated.pending_reply
        if violations:
            result["dlp_violations"] = list(violations)
        return json.dumps(result, ensure_ascii=False)

    def _edit_mission_settings(
        self, arguments: Mapping[str, Any], *, profile: str, mission_id: str
    ) -> str:
        if any(
            arguments.get(key) is not None
            for key in ("status", "start_at", "summary", "initial_message")
        ):
            raise ChannelToolError(
                "invalid_arguments",
                "Edit mode, group, subject, max_outbound_messages, deadline_at, or "
                "preapprove_initial_message without status, start_at, summary, or initial_message.",
            )
        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")
        if mission.status == "closed":
            raise ChannelToolError("invalid_state", "A closed mission cannot be edited.")

        changes: dict[str, Any] = {}
        if "mode" in arguments and arguments.get("mode") is not None:
            mode = arguments.get("mode")
            if not isinstance(mode, str) or mode.strip() not in MISSION_MODES:
                raise ChannelToolError("invalid_mode", "mode must be approve, hybrid, or auto.")
            changes["mode"] = mode.strip()
        if "group" in arguments:
            group_raw = arguments.get("group")
            if group_raw is not None and not isinstance(group_raw, str):
                raise ChannelToolError("invalid_group", "group must be a string or null.")
            changes["group"] = (
                group_raw.strip() if isinstance(group_raw, str) and group_raw.strip() else None
            )
        if "subject" in arguments:
            changes["subject"] = _parse_subject(arguments.get("subject"))
        if "max_outbound_messages" in arguments and arguments.get("max_outbound_messages") is not None:
            limit = arguments.get("max_outbound_messages")
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or limit < 1
                or limit > MAX_OUTBOUND_MESSAGES_LIMIT
            ):
                raise ChannelToolError(
                    "invalid_max_outbound",
                    f"max_outbound_messages must be an integer between 1 and {MAX_OUTBOUND_MESSAGES_LIMIT}.",
                )
            if limit < mission.outbound_count:
                raise ChannelToolError(
                    "invalid_max_outbound",
                    "max_outbound_messages cannot be lower than the messages already sent.",
                )
            changes["max_outbound_messages"] = limit
        if "deadline_at" in arguments:
            deadline_raw = arguments.get("deadline_at")
            if deadline_raw is None or (isinstance(deadline_raw, str) and not deadline_raw.strip()):
                changes["deadline_at"] = None
            elif not isinstance(deadline_raw, str):
                raise ChannelToolError("invalid_deadline_at", "deadline_at must be an ISO-8601 string.")
            else:
                try:
                    deadline = parse_iso_with_offset(deadline_raw)
                except ValueError:
                    raise ChannelToolError(
                        "invalid_deadline_at",
                        "deadline_at must be a valid ISO-8601 timestamp with an explicit timezone offset.",
                    ) from None
                if deadline <= self._engine.now():
                    raise ChannelToolError("invalid_deadline_at", "deadline_at must be in the future.")
                if mission.start_at and mission.status in ("scheduled", "paused"):
                    try:
                        start = parse_iso_utc(mission.start_at)
                    except ValueError:
                        start = None
                    if start is not None and deadline <= start and not mission.schedule_activated:
                        raise ChannelToolError(
                            "start_at_after_deadline", "deadline_at must be after start_at."
                        )
                changes["deadline_at"] = utc_now_iso(deadline)
        if "followup_after_hours" in arguments:
            fa_raw = arguments.get("followup_after_hours")
            if fa_raw is None:
                changes["followup_after_hours"] = None
            elif isinstance(fa_raw, bool) or not isinstance(fa_raw, (int, float)) or float(fa_raw) < 0:
                raise ChannelToolError(
                    "invalid_followup", "followup_after_hours must be >= 0 or null."
                )
            elif float(fa_raw) == 0.0:
                changes["followup_after_hours"] = None
            else:
                changes["followup_after_hours"] = float(fa_raw)
        if "max_followups" in arguments and arguments.get("max_followups") is not None:
            mf_raw = arguments.get("max_followups")
            if isinstance(mf_raw, bool) or not isinstance(mf_raw, int) or mf_raw < 0:
                raise ChannelToolError("invalid_followup", "max_followups must be >= 0.")
            changes["max_followups"] = mf_raw
        if "preapprove_initial_message" in arguments and arguments.get("preapprove_initial_message") is not None:
            flag = arguments.get("preapprove_initial_message")
            if not isinstance(flag, bool):
                raise ChannelToolError(
                    "invalid_preapprove", "preapprove_initial_message must be a boolean."
                )
            scheduled_like = mission.status == "scheduled" or _paused_before_start(mission)
            if not scheduled_like or not mission.scheduled_initial_message:
                raise ChannelToolError(
                    "invalid_state",
                    "preapprove_initial_message only applies to a scheduled mission with a stored opening message.",
                )
            changes["scheduled_initial_message_approved_hash"] = (
                hash_opening_message(mission.scheduled_initial_message) if flag else None
            )
        if not changes:
            raise ChannelToolError("invalid_arguments", "No editable setting was provided.")

        previous_group = mission.group
        applied: dict[str, tuple[Any, Any]] = {}

        def _apply(m: Mission) -> Mission:
            applied.clear()
            if m.status == "closed":
                raise MissionStoreError("invalid_state")
            updates = dict(changes)
            if "max_outbound_messages" in updates and updates["max_outbound_messages"] < m.outbound_count:
                raise MissionStoreError("invalid_max_outbound")
            if "scheduled_initial_message_approved_hash" in updates:
                if not (m.status == "scheduled" or _paused_before_start(m)) or not m.scheduled_initial_message:
                    raise MissionStoreError("invalid_state")
                if updates["scheduled_initial_message_approved_hash"] is not None:
                    updates["scheduled_initial_message_approved_hash"] = hash_opening_message(
                        m.scheduled_initial_message
                    )
            for key, value in updates.items():
                if getattr(m, key) != value:
                    applied[key] = (getattr(m, key), value)
            # Changing settings never sends or alters a pending draft.
            return replace(m, **updates)

        updated = self._store.update_mission(profile, mission_id, _apply)
        for key, (before, after) in applied.items():
            details: dict[str, Any] = {"field": key}
            if key == "scheduled_initial_message_approved_hash":
                details = {"field": "preapprove_initial_message", "preapproved": after is not None}
            else:
                details.update({"previous": before, "new": after})
            self._engine.audit(
                profile,
                mission_id=mission_id,
                event="mission_settings_updated",
                decision=updated.status,
                reason="owner_request",
                details=details,
            )
        if "group" in applied:
            for group_name in {previous_group, updated.group}:
                if group_name:
                    self._engine.maybe_emit_group_summary(profile, group_name)
        return json.dumps(
            {
                "mission_id": updated.mission_id,
                "status": updated.status,
                "mode": updated.mode,
                "group": updated.group,
                "subject": updated.subject,
                "max_outbound_messages": updated.max_outbound_messages,
                "outbound_count": updated.outbound_count,
                "deadline_at": updated.deadline_at,
                "followup_after_hours": updated.followup_after_hours,
                "max_followups": updated.max_followups,
                "preapproved_opening": bool(
                    updated.scheduled_initial_message
                    and updated.scheduled_initial_message_approved_hash
                    == hash_opening_message(updated.scheduled_initial_message)
                ),
                "changed": sorted(
                    "preapprove_initial_message" if k == "scheduled_initial_message_approved_hash" else k
                    for k in applied
                ),
                "sent": False,
            },
            ensure_ascii=False,
        )

    def _update_mission_status(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        if any(
            key in arguments
            and (key in ("group", "followup_after_hours") or arguments.get(key) is not None)
            for key in (
                "mode",
                "group",
                "subject",
                "max_outbound_messages",
                "deadline_at",
                "followup_after_hours",
                "max_followups",
                "preapprove_initial_message",
            )
        ):
            return self._edit_mission_settings(arguments, profile=profile, mission_id=mission_id)
        if arguments.get("initial_message") is not None:
            return self._add_missing_initial_message(
                arguments, profile=profile, mission_id=mission_id
            )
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
            self._engine.activate_scheduled_mission(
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
                is_sched = m.status == "scheduled" or _paused_before_start(m)
                return replace(
                    m,
                    status="closed",
                    close_reason="owner_cancelled" if is_sched else "owner_closed",
                    close_summary=(
                        summary or ("Cancelada por você." if is_sched else "Encerrada por você.")
                    ).strip(),
                    pending_reply=None,
                    pending_question=None,
                    pending_close_reason=None,
                    pending_close_summary=None,
                    scheduled_initial_message=None,
                    scheduled_initial_message_approved_hash=None,
                    activation_dispatch_claimed=False,
                )
            if new_status == "active" and _paused_before_start(m):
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
            self._engine.notify_mission_closed(updated)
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
            lambda m: replace(
                m,
                status=next_status,
                pending_reply=None,
                pending_close_reason=None,
                pending_close_summary=None,
            ),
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

    def _resolve_mission_suggestion(self, arguments: Mapping[str, Any], *, profile: str) -> str:
        mission_id = _req_str(arguments, "mission_id")
        suggestion_id = _req_str(arguments, "suggestion_id")
        decision = _req_str(arguments, "decision")
        if decision not in ("accept", "reject"):
            raise ChannelToolError("invalid_decision", "decision must be accept or reject.")

        source = self._store.get_mission(profile, mission_id)
        if source is None:
            raise ChannelToolError("mission_not_found", "Mission not found.")

        suggestion = next(
            (s for s in source.suggestions if s.suggestion_id == suggestion_id),
            None,
        )
        if suggestion is None:
            raise ChannelToolError("suggestion_not_found", "Suggestion not found.")
        if suggestion.status != "pending":
            raise ChannelToolError("suggestion_already_resolved", "Suggestion was already resolved.")

        if decision == "reject":
            def _reject(m: Mission) -> Mission:
                current = next(
                    (s for s in m.suggestions if s.suggestion_id == suggestion_id), None
                )
                if current is None:
                    raise MissionStoreError("suggestion_not_found")
                if current.status != "pending":
                    raise MissionStoreError("suggestion_already_resolved")
                return replace(
                    m,
                    suggestions=tuple(
                        replace(s, status="rejected") if s.suggestion_id == suggestion_id else s
                        for s in m.suggestions
                    ),
                )

            self._store.update_mission(profile, mission_id, _reject)
            self._engine.audit(
                profile,
                mission_id=mission_id,
                event="suggestion_rejected",
                decision="rejected",
                details={"suggestion_id": suggestion_id, "kind": suggestion.kind},
            )
            return json.dumps(
                {"mission_id": mission_id, "suggestion_id": suggestion_id, "status": "rejected"},
                ensure_ascii=False,
            )

        # decision == "accept"
        now = self._engine.now()
        mode_raw = arguments.get("mode")
        new_mode = str(mode_raw).strip() if isinstance(mode_raw, str) and mode_raw.strip() else source.mode
        if new_mode not in MISSION_MODES:
            raise ChannelToolError("invalid_mode", "mode must be approve, hybrid, or auto.")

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

        if not initial_message and suggestion.opening_message:
            initial_message = suggestion.opening_message

        opening_outcome = "missing"
        opening_violations: tuple[str, ...] = ()
        guard_reasons: tuple[str, ...] = ()

        if suggestion.kind == "referral":
            override_chat = arguments.get("target_chat_id")
            if override_chat is not None and not isinstance(override_chat, str):
                raise ChannelToolError(
                    "missing_contact_number", "target_chat_id must be a phone number or chat ID."
                )
            if isinstance(override_chat, str) and override_chat.strip():
                explicit = override_chat.strip()
                if "@" in explicit:
                    # The owner supplied a complete chat ID; keep it as given.
                    local_part, _, suffix = explicit.partition("@")
                    if not local_part or not suffix or "@" in suffix or any(
                        ch.isspace() for ch in explicit
                    ):
                        raise ChannelToolError(
                            "missing_contact_number",
                            "The provided target_chat_id is invalid; provide a usable number.",
                        )
                    normalized_explicit = normalize_referral_chat_id(
                        explicit, source.target_chat_id
                    )
                    new_chat_id = normalized_explicit or explicit
                else:
                    normalized_override = normalize_referral_chat_id(
                        explicit, source.target_chat_id
                    )
                    if normalized_override is None:
                        raise ChannelToolError(
                            "missing_contact_number",
                            "The provided number cannot be normalized; provide a complete "
                            "target_chat_id in the same format as the source mission.",
                        )
                    new_chat_id = normalized_override
            elif suggestion.phone:
                normalized = normalize_referral_chat_id(suggestion.phone, source.target_chat_id)
                if normalized is None:
                    raise ChannelToolError(
                        "missing_contact_number",
                        "This referral's phone number is unusable or ambiguous; provide "
                        "target_chat_id to create a messaging mission.",
                    )
                new_chat_id = normalized
            else:
                raise ChannelToolError(
                    "missing_contact_number",
                    "This referral has no phone number; provide target_chat_id to create a messaging mission.",
                )
            deadline_at = _choose_deadline(
                arguments.get("deadline_at"),
                source_deadline=source.deadline_at,
                reference=now,
                fallback_days=14,
            )
            new_mission = self._store.create_mission(
                profile,
                target_chat_id=new_chat_id,
                target_label=suggestion.label,
                objective=source.objective,
                allowed_facts=source.allowed_facts,
                done_criteria=source.done_criteria,
                channel=source.channel,
                mode=new_mode,
                origin_chat_id=source.origin_chat_id,
                origin_thread_id=source.origin_thread_id,
                deadline_at=deadline_at,
                max_outbound_messages=source.max_outbound_messages,
                quiet_hours=source.quiet_hours,
                followup_after_hours=source.followup_after_hours,
                max_followups=source.max_followups,
                followup_template=source.followup_template,
                group=source.group,
                subject=source.subject,
                from_suggestion=(mission_id, suggestion),
            )
            if initial_message:
                new_mission, opening_outcome, opening_violations = (
                    self._engine.dispatch_initial_message(
                        new_mission, initial_message, check_commitments=True
                    )
                )
                if opening_outcome == "commitment_held":
                    guard_reasons = inspect_commitment_guard(initial_message).reasons
        else:
            # kind == "follow_up_at"
            raw_start = arguments.get("start_at") or suggestion.follow_up_at
            tz_name = suggestion_timezone(source, self._engine.display_timezone)
            start_dt, start_iso = _parse_suggestion_follow_up_date(raw_start, now=now, tz_name=tz_name)
            deadline_at = _choose_deadline(
                arguments.get("deadline_at"),
                source_deadline=source.deadline_at,
                reference=start_dt,
                fallback_days=7,
            )
            new_mission = self._store.create_mission(
                profile,
                target_chat_id=source.target_chat_id,
                target_label=source.target_label,
                objective=source.objective,
                allowed_facts=source.allowed_facts,
                done_criteria=source.done_criteria,
                channel=source.channel,
                mode=new_mode,
                origin_chat_id=source.origin_chat_id,
                origin_thread_id=source.origin_thread_id,
                deadline_at=deadline_at,
                max_outbound_messages=source.max_outbound_messages,
                quiet_hours=source.quiet_hours,
                followup_after_hours=source.followup_after_hours,
                max_followups=source.max_followups,
                followup_template=source.followup_template,
                start_at=start_iso,
                scheduled_initial_message=initial_message or None,
                status="scheduled",
                group=source.group,
                subject=source.subject,
                from_suggestion=(mission_id, suggestion),
            )
            if initial_message:
                opening_violations = inspect_reply(
                    initial_message, new_mission.allowed_facts
                ).violations
                opening_outcome = (
                    "scheduled_dlp_warning" if opening_violations else "scheduled"
                )

        self._engine.audit(
            profile,
            mission_id=mission_id,
            event="suggestion_accepted",
            decision="accepted",
            details={
                "suggestion_id": suggestion_id,
                "kind": suggestion.kind,
                "created_mission_id": new_mission.mission_id,
            },
        )
        result: dict[str, Any] = {
            "mission_id": mission_id,
            "suggestion_id": suggestion_id,
            "status": "accepted",
            "created_mission_id": new_mission.mission_id,
            "created_status": new_mission.status,
            "target_chat_id": new_mission.target_chat_id,
            "start_at": new_mission.start_at,
            "deadline_at": new_mission.deadline_at,
            "initial_message": opening_outcome,
            "sent": opening_outcome == "sent",
        }
        if opening_violations:
            result["dlp_violations"] = list(opening_violations)
        if guard_reasons:
            result["guard_reasons"] = list(guard_reasons)
        if opening_outcome == "missing":
            result["note"] = (
                "Mission created without an opening message; nothing was sent and no opening "
                "message is stored. Tell the owner and ask them for an opening message."
            )
        elif opening_outcome == "sent":
            result["note"] = "Mission created and the opening message was sent to the contact."
        elif opening_outcome == "scheduled":
            result["note"] = (
                "Mission scheduled with the opening message stored. Nothing was sent now. "
                + (
                    "The worker will send it at start_at."
                    if new_mission.mode == "auto"
                    else "At start_at it will wait for the owner's approval."
                )
            )
        elif opening_outcome == "scheduled_dlp_warning":
            result["note"] = (
                "Mission scheduled, but the opening message is flagged by the sensitive-data "
                "filter. Nothing was sent; at start_at it will be held for the owner's approval."
            )
        else:
            result["pending_reply"] = new_mission.pending_reply
            result["note"] = (
                "Mission created, but the opening message was NOT sent. It is held in "
                "pending_approval; tell the owner so they can approve, edit, or reject it."
            )
        return json.dumps(result, ensure_ascii=False)


def _parse_suggestion_follow_up_date(
    raw: Any, *, now: datetime, tz_name: str
) -> tuple[datetime, str]:
    try:
        start = parse_follow_up_date(raw, now=now, tz_name=tz_name)
    except ValueError as exc:
        if str(exc) == "past":
            raise ChannelToolError("start_at_in_past", "follow_up_at must be in the future.") from None
        raise ChannelToolError("invalid_start_at", "follow_up_at date is missing or invalid.") from None
    return start, utc_now_iso(start)


def _choose_deadline(
    override: Any, *, source_deadline: str | None, reference: datetime, fallback_days: int
) -> str:
    if isinstance(override, str) and override.strip():
        try:
            dt = parse_iso_utc(override)
        except ValueError:
            raise ChannelToolError("invalid_deadline_at", "deadline_at must be an ISO-8601 string.") from None
        if dt <= reference:
            raise ChannelToolError("start_at_after_deadline", "deadline_at must be after start_at.")
        return utc_now_iso(dt)
    if source_deadline:
        try:
            src_dt = parse_iso_utc(source_deadline)
        except ValueError:
            src_dt = None
        ref = reference if reference.tzinfo is not None else reference.replace(tzinfo=timezone.utc)
        if src_dt is not None and src_dt - ref >= timedelta(days=2):
            return utc_now_iso(src_dt)
    return utc_now_iso(reference + timedelta(days=fallback_days))


def _paused_before_start(mission: Mission) -> bool:
    """True when a paused mission was paused while still scheduled (never started)."""
    return (
        mission.status == "paused"
        and mission.start_at is not None
        and not mission.schedule_activated
    )



MAX_SUBJECT_CHARS = 120
SUBJECT_FALLBACK_CHARS = 80
INHERIT_HISTORY_WINDOW = timedelta(days=7)
MAX_OUTBOUND_MESSAGES_LIMIT = 100


def _parse_subject(raw: Any) -> str | None:
    """Validate an optional subject; an empty string means no subject."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ChannelToolError("invalid_subject", "subject must be a string.")
    cleaned = " ".join(raw.split())
    if len(cleaned) > MAX_SUBJECT_CHARS:
        raise ChannelToolError(
            "invalid_subject", f"subject must be at most {MAX_SUBJECT_CHARS} characters."
        )
    return cleaned or None


def _recent_closed_mission(
    missions: list[Mission], *, target_chat_id: str, channel: str, now: datetime
) -> Mission | None:
    """Return the latest mission closed for the same chat within the inheritance window."""
    best: Mission | None = None
    best_closed: datetime | None = None
    for mission in missions:
        if (
            mission.status != "closed"
            or mission.target_chat_id != target_chat_id.strip()
            or mission.channel != channel.strip()
            or not mission.history
        ):
            continue
        try:
            closed_at = parse_iso_utc(mission.updated_at)
        except ValueError:
            continue
        if now - closed_at > INHERIT_HISTORY_WINDOW or closed_at > now + timedelta(minutes=5):
            continue
        if best_closed is None or closed_at >= best_closed:
            best, best_closed = mission, closed_at
    return best


_SUBJECT_ABBREVIATIONS = frozenset({
    "dra", "dr", "dras", "drs", "sra", "sr", "sras", "srs", "srta", "srto",
    "prof", "profa", "profs", "profas", "eng", "enga", "adv", "arq",
    "sta", "sto", "st", "av", "nº", "num", "etc", "ex", "pp", "pág", "pag",
    "obs", "tel", "cel", "aprox", "ref", "cia", "ltda", "mr", "mrs",
    "ms", "jr", "vs", "fig", "art", "inc", "dept",
})


def mission_subject_line(mission: Mission) -> str:
    """Return the subject, or a deterministic one-line shortening of the objective."""
    if mission.subject:
        return mission.subject
    text = " ".join((mission.objective or "").split())
    if not text:
        return ""
    sentence = text
    for index, char in enumerate(text):
        if char in ".!?" and (index + 1 == len(text) or text[index + 1] == " "):
            if char == "." and index + 1 < len(text):
                token = text[:index].rsplit(" ", 1)[-1]
                parts = "".join(
                    c if c.isalnum() or c in ".º" else " " for c in token
                ).split()
                token = parts[-1].casefold() if parts and any(c.isalnum() for c in parts[-1]) else ""
                single_or_dotted = bool(token) and all(
                    len(part) == 1 and part.isalpha() for part in token.split(".")
                )
                if single_or_dotted or token in _SUBJECT_ABBREVIATIONS:
                    continue
            sentence = text[: index + 1]
            break
    sentence = sentence.rstrip(".!?").strip() or sentence
    if len(sentence) <= SUBJECT_FALLBACK_CHARS:
        return sentence
    cut = sentence[: SUBJECT_FALLBACK_CHARS - 1]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:") + "…"


def _req_str(arguments: Mapping[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ChannelToolError(f"invalid_{key}", f"{key} must be a non-empty string.")
    return value.strip()
