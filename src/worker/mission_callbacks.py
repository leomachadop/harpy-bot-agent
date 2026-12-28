"""Deterministic Telegram inline-button callback and edit-reply handler for missions.

Handles callback_query updates and pending "Editar" replies directly in the worker
with ZERO LLM calls. Enforces authorization (profile, originating chat/topic, and
topic owner_user_id), draft-hash freshness, and idempotency.
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import replace
from typing import Any

from worker.channels import ChannelToolError
from worker.mission_engine import MissionEngine
from worker.mission_telegram_state import MissionTelegramStateStore
from worker.mission_tools import (
    APPROVE_MISSION_REPLY,
    REJECT_MISSION_REPLY,
    RESOLVE_MISSION_SUGGESTION,
    UPDATE_MISSION_STATUS,
    MissionTools,
)
from worker.missions import hash_opening_message
from worker.payload import IncomingMessage
from worker.topics import TopicRegistry

logger = logging.getLogger("worker.mission_callbacks")

_CANCEL_WORDS: frozenset[str] = frozenset({"cancelar", "cancela", "cancel"})


class MissionCallbackHandler:
    """Executes authorized, idempotent inline-button actions for missions."""

    def __init__(
        self,
        *,
        engine: MissionEngine,
        tools: MissionTools,
        telegram: Any,
        telegram_state: MissionTelegramStateStore,
        topics: TopicRegistry | None = None,
    ) -> None:
        self._engine = engine
        self._store = engine.store
        self._tools = tools
        self._telegram = telegram
        self._state = telegram_state
        self._topics = topics

    def _is_authorized(self, incoming: IncomingMessage, entry: dict[str, Any]) -> bool:
        if entry.get("profile") != incoming.profile:
            return False
        if entry.get("chat_id") != incoming.chat_id:
            return False
        expected_thread = entry.get("thread_id")
        if expected_thread is not None and incoming.message_thread_id != expected_thread:
            return False
        if self._topics is not None and incoming.message_thread_id is not None:
            topic = self._topics.resolve(
                incoming.profile, incoming.chat_id, incoming.message_thread_id
            )
            if topic is not None and topic.owner_user_id:
                if incoming.telegram_user_id != topic.owner_user_id:
                    return False
        return True

    def _answer(self, cb_id: str, text: str, *, show_alert: bool = False) -> None:
        if hasattr(self._telegram, "answer_callback_query"):
            try:
                self._telegram.answer_callback_query(cb_id, text, show_alert=show_alert)
            except Exception as exc:  # noqa: BLE001
                logger.warning("callback_answer_failed error_type=%s", type(exc).__name__)

    def _clear_buttons(self, chat_id: int, message_id: int | None) -> None:
        if not message_id or not hasattr(self._telegram, "edit_message_reply_markup"):
            return
        try:
            self._telegram.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
        except Exception as exc:  # noqa: BLE001
            logger.warning("callback_clear_buttons_failed error_type=%s", type(exc).__name__)

    def _reply_topic(self, incoming: IncomingMessage, html_text: str, plain_text: str) -> int | None:
        if hasattr(self._telegram, "send_formatted_message"):
            return self._telegram.send_formatted_message(
                incoming.chat_id,
                html_text,
                plain_fallback=plain_text,
                message_thread_id=incoming.message_thread_id,
            )
        self._telegram.send_message(
            incoming.chat_id,
            plain_text,
            message_thread_id=incoming.message_thread_id,
        )
        return None

    def handle_callback(self, incoming: IncomingMessage) -> str:
        """Handle an incoming Telegram callback_query update deterministically."""
        cb = incoming.callback_query
        if cb is None:
            return "ignored"
        token = cb.data
        entry = self._state.get_callback(incoming.profile, token)
        if entry is None:
            self._answer(cb.callback_query_id, "Botão expirado ou desconhecido.", show_alert=True)
            return "unknown_callback"

        if not self._is_authorized(incoming, entry):
            self._answer(cb.callback_query_id, "Ação não autorizada.", show_alert=True)
            return "unauthorized"

        newly_consumed, entry = self._state.consume_callback(incoming.profile, token)
        if entry is None:
            self._answer(cb.callback_query_id, "Botão expirado ou desconhecido.", show_alert=True)
            return "unknown_callback"
        if not newly_consumed:
            self._answer(cb.callback_query_id, "Ação já processada.")
            return "already_consumed"

        action = str(entry.get("action") or "")
        mission_id = str(entry.get("mission_id") or "")
        draft_hash = entry.get("draft_hash")
        suggestion_id = entry.get("suggestion_id")
        msg_id = cb.message_id or entry.get("message_id")
        profile = incoming.profile

        mission = self._store.get_mission(profile, mission_id)
        if mission is None:
            self._clear_buttons(incoming.chat_id, msg_id)
            self._answer(cb.callback_query_id, "Missão não encontrada.", show_alert=True)
            return "mission_not_found"

        if action in ("send", "edit", "cancel"):
            if (
                mission.status != "pending_approval"
                or not mission.pending_reply
                or (draft_hash and hash_opening_message(mission.pending_reply) != draft_hash)
            ):
                self._clear_buttons(incoming.chat_id, msg_id)
                self._answer(
                    cb.callback_query_id,
                    "Este rascunho não está mais pendente.",
                    show_alert=True,
                )
                return "stale_draft"

            self._clear_buttons(incoming.chat_id, msg_id)
            if action == "send":
                try:
                    self._tools.call(
                        APPROVE_MISSION_REPLY, {"mission_id": mission_id}, profile=profile
                    )
                except ChannelToolError as exc:
                    self._answer(cb.callback_query_id, f"Falha ao enviar: {exc.reason}.", show_alert=True)
                    return "send_failed"
                self._answer(cb.callback_query_id, "Mensagem enviada.")
                self._reply_topic(
                    incoming,
                    f"<b>{html.escape(mission.target_label)}</b> — mensagem enviada.",
                    f"{mission.target_label} — mensagem enviada.",
                )
                return "sent"

            if action == "cancel":
                try:
                    self._tools.call(
                        REJECT_MISSION_REPLY, {"mission_id": mission_id}, profile=profile
                    )
                except ChannelToolError:
                    self._answer(cb.callback_query_id, "Não foi possível cancelar.", show_alert=True)
                    return "cancel_failed"
                self._answer(cb.callback_query_id, "Rascunho cancelado.")
                self._reply_topic(
                    incoming,
                    f"<b>{html.escape(mission.target_label)}</b> — rascunho descartado; nada foi enviado.",
                    f"{mission.target_label} — rascunho descartado; nada foi enviado.",
                )
                return "cancelled"

            # action == "edit"
            prompt_id = self._reply_topic(
                incoming,
                (
                    f"Responda aqui com o novo texto para enviar para "
                    f"<b>{html.escape(mission.target_label)}</b> (ou diga cancelar)."
                ),
                f"Responda aqui com o novo texto para enviar para {mission.target_label} (ou diga cancelar).",
            )
            self._state.set_pending_edit(
                profile,
                chat_id=incoming.chat_id,
                thread_id=incoming.message_thread_id,
                user_id=incoming.telegram_user_id,
                mission_id=mission_id,
                draft_hash=str(draft_hash or hash_opening_message(mission.pending_reply)),
                prompt_message_id=prompt_id,
            )
            self._answer(cb.callback_query_id, "Responda com o novo texto.")
            return "edit_prompted"

        if action in ("preapprove", "cancel_scheduled"):
            if (
                mission.status != "scheduled"
                or not mission.scheduled_initial_message
                or (
                    draft_hash
                    and hash_opening_message(mission.scheduled_initial_message) != draft_hash
                )
            ):
                self._clear_buttons(incoming.chat_id, msg_id)
                self._answer(
                    cb.callback_query_id,
                    "Esta mensagem agendada não está mais pendente.",
                    show_alert=True,
                )
                return "stale_draft"
            self._clear_buttons(incoming.chat_id, msg_id)
            if action == "preapprove":
                expected_hash = hash_opening_message(mission.scheduled_initial_message)
                self._store.update_mission(
                    profile,
                    mission_id,
                    lambda m: replace(m, scheduled_initial_message_approved_hash=expected_hash),
                )
                self._engine.audit(
                    profile,
                    mission_id=mission_id,
                    event="scheduled_initial_message_preapproved",
                    decision="preapproved",
                    reason="owner_button",
                )
                self._answer(cb.callback_query_id, "Envio pré-aprovado.")
                self._reply_topic(
                    incoming,
                    f"<b>{html.escape(mission.target_label)}</b> — mensagem inicial pré-aprovada para envio no horário agendado.",
                    f"{mission.target_label} — mensagem inicial pré-aprovada para envio no horário agendado.",
                )
                return "preapproved"

            self._tools.call(
                UPDATE_MISSION_STATUS,
                {"mission_id": mission_id, "status": "closed"},
                profile=profile,
            )
            self._answer(cb.callback_query_id, "Missão agendada cancelada.")
            return "scheduled_cancelled"

        if action in ("accept_suggestion", "reject_suggestion") and suggestion_id:
            decision = "accept" if action == "accept_suggestion" else "reject"
            self._clear_buttons(incoming.chat_id, msg_id)
            try:
                raw_res = self._tools.call(
                    RESOLVE_MISSION_SUGGESTION,
                    {
                        "mission_id": mission_id,
                        "suggestion_id": str(suggestion_id),
                        "decision": decision,
                    },
                    profile=profile,
                )
            except ChannelToolError as exc:
                self._answer(cb.callback_query_id, f"Não foi possível concluir: {exc.reason}.", show_alert=True)
                return "suggestion_failed"
            if decision == "reject":
                self._answer(cb.callback_query_id, "Sugestão ignorada.")
                return "suggestion_rejected"
            parsed = json.loads(raw_res)
            self._answer(cb.callback_query_id, "Nova missão criada.")
            status_txt = "agendada" if parsed.get("created_status") == "scheduled" else "criada"
            self._reply_topic(
                incoming,
                f"Próximo passo aceito: nova missão {status_txt} com sucesso.",
                f"Próximo passo aceito: nova missão {status_txt} com sucesso.",
            )
            return "suggestion_accepted"

        self._answer(cb.callback_query_id, "Ação desconhecida.", show_alert=True)
        return "unknown_action"

    def try_handle_pending_edit(self, incoming: IncomingMessage) -> bool:
        """If the owner clicked Editar, route their next reply deterministically to approve with edited_text."""
        if incoming.callback_query is not None or not incoming.text.strip():
            return False
        pending = self._state.get_pending_edit(
            incoming.profile,
            chat_id=incoming.chat_id,
            thread_id=incoming.message_thread_id,
            user_id=incoming.telegram_user_id,
        )
        if pending is None:
            return False

        self._state.pop_pending_edit(
            incoming.profile,
            chat_id=incoming.chat_id,
            thread_id=incoming.message_thread_id,
            user_id=incoming.telegram_user_id,
        )
        cleaned = incoming.text.strip()
        if cleaned.lower() in _CANCEL_WORDS:
            self._reply_topic(
                incoming,
                "Edição cancelada. O rascunho anterior continua aguardando.",
                "Edição cancelada. O rascunho anterior continua aguardando.",
            )
            return True

        mission_id = str(pending.get("mission_id") or "")
        draft_hash = str(pending.get("draft_hash") or "")
        mission = self._store.get_mission(incoming.profile, mission_id)
        if (
            mission is None
            or mission.status != "pending_approval"
            or not mission.pending_reply
            or (draft_hash and hash_opening_message(mission.pending_reply) != draft_hash)
        ):
            self._reply_topic(
                incoming,
                "Este rascunho não está mais aguardando aprovação; nada foi enviado.",
                "Este rascunho não está mais aguardando aprovação; nada foi enviado.",
            )
            return True

        try:
            self._tools.call(
                APPROVE_MISSION_REPLY,
                {"mission_id": mission_id, "edited_text": cleaned},
                profile=incoming.profile,
            )
        except ChannelToolError as exc:
            self._reply_topic(
                incoming,
                f"Não foi possível enviar o texto editado ({html.escape(exc.reason)}).",
                f"Não foi possível enviar o texto editado ({exc.reason}).",
            )
            return True

        self._reply_topic(
            incoming,
            f"<b>{html.escape(mission.target_label)}</b> — mensagem editada enviada.",
            f"{mission.target_label} — mensagem editada enviada.",
        )
        return True
