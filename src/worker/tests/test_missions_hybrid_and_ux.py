from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from worker.channels import ChannelToolError, ToolContextRegistry
from worker.mission_callbacks import MissionCallbackHandler
from worker.mission_delivery import MissionDeliveryClient
from worker.mission_dlp import inspect_commitment_guard
from worker.mission_engine import MissionEngine, MissionNotification
from worker.mission_evaluator import MissionEvaluator
from worker.mission_scheduler import MissionScheduler
from worker.mission_telegram_state import MissionTelegramStateStore
from worker.mission_tools import (
    APPROVE_MISSION_REPLY,
    CREATE_MISSION,
    REJECT_MISSION_REPLY,
    RESOLVE_MISSION_SUGGESTION,
    MissionTelegramNotifier,
    MissionTools,
    render_mission_notification,
)
from worker.missions import MissionAuditLog, MissionStore, hash_opening_message
from worker.payload import CallbackQueryContext, IncomingMessage
from worker.processor import MessageProcessor
from worker.sessions import SessionRegistry
from worker.telegram import TelegramClient
from worker.topics import TopicConfig


# ---------------------------------------------------------------------------
# Helpers & fakes
# ---------------------------------------------------------------------------


@dataclass
class FakeSentMessage:
    chat_id: int
    thread_id: int | None
    text: str
    parse_mode: str | None = None
    reply_markup: dict[str, Any] | None = None
    message_id: int = 0


class FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[FakeSentMessage] = []
        self.answered_callbacks: list[dict[str, Any]] = []
        self.edited_markups: list[dict[str, Any]] = []
        self._next_id = 100

    def send_formatted_message(
        self,
        chat_id: int,
        html_text: str,
        *,
        plain_fallback: str | None = None,
        reply_markup: dict[str, Any] | None = None,
        message_thread_id: int | None = None,
        reply_to_message_id: int | None = None,
    ) -> int:
        self._next_id += 1
        self.sent.append(
            FakeSentMessage(
                chat_id=chat_id,
                thread_id=message_thread_id,
                text=html_text,
                parse_mode="HTML",
                reply_markup=reply_markup,
                message_id=self._next_id,
            )
        )
        return self._next_id

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        reply_to_message_id: int | None = None,
        message_thread_id: int | None = None,
    ) -> int:
        self._next_id += 1
        self.sent.append(
            FakeSentMessage(
                chat_id=chat_id,
                thread_id=message_thread_id,
                text=text,
                parse_mode=None,
                message_id=self._next_id,
            )
        )
        return self._next_id

    def answer_callback_query(
        self,
        callback_query_id: str,
        text: str | None = None,
        *,
        show_alert: bool = False,
    ) -> bool:
        self.answered_callbacks.append(
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": show_alert,
            }
        )
        return True

    def edit_message_reply_markup(
        self,
        chat_id: int,
        message_id: int,
        *,
        reply_markup: dict[str, Any] | None = None,
    ) -> bool:
        self.edited_markups.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": reply_markup,
            }
        )
        return True



class _FakeTopics:
    def __init__(self, topic: TopicConfig) -> None:
        self._topic = topic

    def resolve(self, *args: Any, **kwargs: Any) -> TopicConfig:
        return self._topic


class FakeRouter:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self.payloads = list(payloads)
        self.calls: int = 0

    def client_for(self, profile: str) -> Any:
        return self

    def chat(self, *args: Any, **kwargs: Any) -> str:
        self.calls += 1
        data = self.payloads.pop(0)
        return json.dumps(data)


def _make_stack(
    tmp_path: Path,
    llm_payloads: list[dict[str, Any]],
    *,
    now: datetime | None = None,
    owner_takeover_on_from_me: bool = False,
) -> dict[str, Any]:
    clock = [now or datetime(2027, 1, 15, 14, 0, tzinfo=timezone.utc)]
    store = MissionStore(tmp_path)
    audit = MissionAuditLog(tmp_path)
    tg_state = MissionTelegramStateStore(tmp_path)
    telegram = FakeTelegram()
    outbound_calls: list[dict[str, Any]] = []

    def delivery_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        outbound_calls.append(body)
        return httpx.Response(200, json={"ok": True, "id": f"out-{len(outbound_calls)}"})

    delivery = MissionDeliveryClient(
        outbound_url="https://bridge.internal/send",
        transport=httpx.MockTransport(delivery_handler),
    )
    router = FakeRouter(llm_payloads)
    evaluator = MissionEvaluator(router)
    topics = _FakeTopics(
        TopicConfig(
            chat_id=-100900,
            message_thread_id=77,
            role="admin", can_notify=True,
            owner_user_id="101",
        )
    )
    notifier = MissionTelegramNotifier(
        telegram,
        topics=topics,
        telegram_state=tg_state,
        language="pt-BR",
        display_timezone="America/Sao_Paulo",
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        on_notify=notifier,
        now_fn=lambda: clock[0],
        telegram_state=tg_state,
        owner_takeover_on_from_me=owner_takeover_on_from_me,
    )
    tool_contexts = ToolContextRegistry()
    ctx_token = tool_contexts.register(profile="admin", chat_id=-100900, message_thread_id=77, owner_user_id="101", topic=topics.resolve(-100900, 77))
    tools = MissionTools(engine, tool_contexts=tool_contexts)
    scheduler = MissionScheduler(engine, now_fn=lambda: clock[0])
    callbacks = MissionCallbackHandler(
        engine=engine,
        tools=tools,
        telegram=telegram,
        telegram_state=tg_state,
        topics=topics,  # type: ignore[arg-type]
    )

    def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
        payload = dict(args)
        if name == CREATE_MISSION and "tool_context_token" not in payload:
            payload["tool_context_token"] = ctx_token
        return json.loads(tools.call(name, payload, profile="admin"))

    def send_inbound(
        chat_id: str,
        text: str,
        msg_id: str,
        *,
        from_me: bool = False,
    ) -> dict[str, Any]:
        return engine.handle_inbound(
            {
                "id": msg_id,
                "chat_id": chat_id,
                "text": text,
                "from_me": from_me,
                "is_group": False,
                "profile": "admin",
            }
        )

    return {
        "clock": clock,
        "store": store,
        "audit": audit,
        "tg_state": tg_state,
        "telegram": telegram,
        "outbound": outbound_calls,
        "router": router,
        "engine": engine,
        "tools": tools,
        "call_tool": call_tool,
        "send_inbound": send_inbound,
        "scheduler": scheduler,
        "callbacks": callbacks,
        "notifier": notifier,
        "topic": topics.resolve(-100900, 77),
    }


# ---------------------------------------------------------------------------
# 1. Commitment guard & Hybrid mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,expected_hit",
    [
        ("Oi, qual o valor da consulta particular?", False),
        ("Vocês têm horário na semana que vem?", False),
        ("Perfeito, pode deixar agendado para terça às 14h.", True),
        ("Confirmo o horário de amanhã.", True),
        ("Confirmacao feita, obrigado!", True),
        ("Pode mandar a chave PIX para o pagamento.", True),
        ("Meu endereco é Rua das Flores, CEP 01234-567.", True),
        ("Vou passar meu CPF para o cadastro.", True),
        ("I confirm the appointment and accept the quote.", True),
        ("Please send the wire transfer details.", True),
    ],
)
def test_commitment_guard_ptbr_accents_and_en(text: str, expected_hit: bool) -> None:
    res = inspect_commitment_guard(text)
    assert res.triggered is expected_hit
    if expected_hit:
        assert res.reasons


def test_hybrid_mode_auto_sends_low_risk_and_notifies(tmp_path: Path) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply",
                "reply_text": "Vocês aceitam convênio ou só particular?",
                "risk_level": "low",
                "reason": "Pergunta simples de informação",
            }
        ],
    )
    created = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990001@c.us",
            "target_label": "Clínica Aurora",
            "objective": "Consultar valores e disponibilidade",
            "done_criteria": "Saber valor e horários",
            "mode": "hybrid",
        },
    )
    assert created["status"] == "active"

    env["send_inbound"](
        "5511999990001@c.us", "Olá! Temos agenda na quinta-feira.", "in-1"
    )
    assert len(env["outbound"]) == 1
    assert "convênio" in env["outbound"][0]["text"]
    assert len(env["telegram"].sent) == 1
    note = env["telegram"].sent[0]
    assert "Clínica Aurora" in note.text
    assert "resposta enviada automaticamente" in note.text
    assert "Temos agenda na quinta-feira." in note.text
    assert "Vocês aceitam convênio" in note.text
    assert created["mission_id"] not in note.text


def test_hybrid_mode_holds_high_risk_and_commitment_guard_overrides_low(
    tmp_path: Path,
) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply",
                "reply_text": "Confirmo o agendamento para quinta às 10h!",
                "risk_level": "low",
                "reason": "LLM incorrectly marked low risk",
            },
            {
                "action": "reply",
                "reply_text": "Ok, vamos verificar.",
                # missing risk_level -> fail closed to high
                "reason": "Missing risk level",
            },
        ],
    )
    created = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990002@c.us",
            "target_label": "Dr. Marcos",
            "objective": "Agendar consulta",
            "done_criteria": "Consulta agendada",
            "mode": "hybrid",
        },
    )

    # First reply: LLM says low, commitment guard catches "Confirmo" / "agendamento"
    env["send_inbound"](
        "5511999990002@c.us", "Tenho quinta às 10h, posso agendar?", "in-1"
    )
    assert len(env["outbound"]) == 0
    note = env["telegram"].sent[-1]
    assert "aguardando sua aprovação" in note.text
    assert note.reply_markup is not None
    buttons = [b["text"] for row in note.reply_markup["inline_keyboard"] for b in row]
    assert buttons == ["Enviar", "Editar", "Cancelar"]

    # Reject first draft so mission is active again, then test missing risk_level -> fail closed
    env["call_tool"](REJECT_MISSION_REPLY, {"mission_id": created["mission_id"]})
    env["send_inbound"]("5511999990002@c.us", "Qual horário prefere?", "in-2")
    assert len(env["outbound"]) == 0
    m = env["store"].get_mission("admin", created["mission_id"])
    assert m is not None and m.status == "pending_approval"


def test_owner_takeover_on_from_me_pauses_only_non_echo(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], owner_takeover_on_from_me=True)
    created = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990003@c.us",
            "target_label": "Oficina Central",
            "objective": "Pedir orçamento",
            "done_criteria": "Receber orçamento",
            "mode": "hybrid",
            "initial_message": "Bom dia, quanto custa a revisão?",
        },
    )
    assert len(env["outbound"]) == 1

    # Worker echo (same text/recently sent) should be ignored
    r_echo = env["send_inbound"](
        "5511999990003@c.us",
        "Bom dia, quanto custa a revisão?",
        "echo-1",
        from_me=True,
    )
    assert r_echo["status"] == "ignored"
    m = env["store"].get_mission("admin", created["mission_id"])
    assert m is not None and m.status == "active"

    # Manual owner message pauses the mission and notifies
    r_owner = env["send_inbound"](
        "5511999990003@c.us",
        "Deixa que eu passo aí hoje.",
        "manual-99",
        from_me=True,
    )
    assert r_owner["status"] == "paused"
    m2 = env["store"].get_mission("admin", created["mission_id"])
    assert m2 is not None and m2.status == "paused"
    assert "conversa pausada" in env["telegram"].sent[-1].text


# ---------------------------------------------------------------------------
# 2. reply_and_close (immediate, approval, reject, quiet-hours flush)
# ---------------------------------------------------------------------------


def test_reply_and_close_hybrid_immediate_and_approve_flow(tmp_path: Path) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply_and_close",
                "reply_text": "Muito obrigado pelas informações!",
                "risk_level": "low",
                "close_reason": "goal_met",
                "summary": "Consulta particular R$ 450, agenda para quinta.",
                "reason": "Informações obtidas",
            },
            {
                "action": "close",
                "reply_text": "Obrigado, vou confirmar depois!",
                "risk_level": "high",
                "close_reason": "goal_met",
                "summary": "Orçamento recebido: R$ 300.",
                "reason": "Close with reply text normalized to reply_and_close",
            },
        ],
    )
    # 1) Hybrid low-risk -> sends and closes immediately
    c1 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990010@c.us",
            "target_label": "Clínica Beta",
            "objective": "Saber preço",
            "done_criteria": "Preço informado",
            "mode": "hybrid",
        },
    )
    env["send_inbound"](
        "5511999990010@c.us",
        "A consulta particular é R$ 450 e temos quinta.",
        "in-10",
    )
    assert len(env["outbound"]) == 1
    m1 = env["store"].get_mission("admin", c1["mission_id"])
    assert m1 is not None and m1.status == "closed"
    assert m1.close_reason == "goal_met"
    assert "450" in (m1.close_summary or "")

    # 2) Approve mode -> holds draft + pending close intent; approve sends AND closes
    c2 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990011@c.us",
            "target_label": "Clínica Gama",
            "objective": "Saber preço",
            "done_criteria": "Preço informado",
            "mode": "approve",
        },
    )
    env["send_inbound"]("5511999990011@c.us", "Fica R$ 300.", "in-11")
    m2 = env["store"].get_mission("admin", c2["mission_id"])
    assert m2 is not None and m2.status == "pending_approval"
    assert m2.pending_close_reason == "goal_met"
    assert m2.pending_close_summary == "Orçamento recebido: R$ 300."

    approved = env["call_tool"](APPROVE_MISSION_REPLY, {"mission_id": c2["mission_id"]})
    assert approved["status"] == "closed"
    m2_after = env["store"].get_mission("admin", c2["mission_id"])
    assert m2_after is not None and m2_after.status == "closed"
    assert m2_after.pending_close_reason is None
    assert len(env["outbound"]) == 2


def test_reply_and_close_reject_clears_close_intent_and_quiet_hours_flushes(
    tmp_path: Path,
) -> None:
    # Start during quiet hours (23:00 BRT = 02:00 UTC)
    quiet_now = datetime(2027, 1, 16, 2, 0, tzinfo=timezone.utc)
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply_and_close",
                "reply_text": "Perfeito, obrigado!",
                "risk_level": "low",
                "close_reason": "goal_met",
                "summary": "Informação recebida.",
                "reason": "Done",
            },
            {
                "action": "reply_and_close",
                "reply_text": "Valeu!",
                "risk_level": "high",
                "close_reason": "goal_met",
                "summary": "Encerrar se aprovar.",
                "reason": "Done",
            },
        ],
        now=quiet_now,
    )
    c1 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990012@c.us",
            "target_label": "Loja Norte", "quiet_hours": {"start_hour": 22, "end_hour": 8, "timezone": "America/Sao_Paulo"},
            "objective": "Checar estoque",
            "done_criteria": "Estoque confirmado",
            "mode": "hybrid",
        },
    )
    env["send_inbound"]("5511999990012@c.us", "Temos em estoque sim.", "in-12")
    assert len(env["outbound"]) == 0

    # Advance past quiet hours (09:00 BRT = 12:00 UTC) -> scheduler flushes send + close
    env["clock"][0] = datetime(2027, 1, 16, 12, 0, tzinfo=timezone.utc)
    env["scheduler"].run_once()
    assert len(env["outbound"]) == 1
    m1 = env["store"].get_mission("admin", c1["mission_id"])
    assert m1 is not None and m1.status == "closed"

    # Reject clears pending_close_* without sending or closing
    c2 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990013@c.us",
            "target_label": "Loja Sul",
            "objective": "Checar estoque",
            "done_criteria": "Estoque confirmado",
            "mode": "approve",
        },
    )
    env["send_inbound"]("5511999990013@c.us", "Temos sim.", "in-13")
    env["call_tool"](REJECT_MISSION_REPLY, {"mission_id": c2["mission_id"]})
    m2 = env["store"].get_mission("admin", c2["mission_id"])
    assert m2 is not None and m2.status == "active"
    assert m2.pending_close_reason is None
    assert m2.pending_close_summary is None


# ---------------------------------------------------------------------------
# 3. Structured next-step suggestions (referral & follow_up_at)
# ---------------------------------------------------------------------------


def test_suggestions_parsed_rendered_and_resolved_without_auto_sending(
    tmp_path: Path,
) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply_and_close",
                "reply_text": "Obrigado pela indicação!",
                "risk_level": "low",
                "close_reason": "goal_met",
                "summary": "Indicou a Dra. Ana e pediu para retornar em fevereiro.",
                "suggestions": [
                    {
                        "kind": "referral",
                        "label": "Dra. Ana",
                        "phone": "+55 11 98888-7777",
                        "note": "Especialista em joelho",
                    },
                    {
                        "kind": "referral",
                        "label": "Clínica Sem Telefone",
                        "url_or_handle": "@clinicasemtel",
                        "note": "Só tem Instagram",
                    },
                    {
                        "kind": "follow_up_at",
                        "label": "Retornar na Clínica Original",
                        "follow_up_at": "2027-02-10T09:00:00-03:00",
                        "note": "Agenda de março abre nesse dia",
                    },
                ],
                "reason": "Encaminhou para outro contato",
            }
        ],
    )
    c = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990020@c.us",
            "target_label": "Clínica Original",
            "objective": "Agendar ortopedista",
            "done_criteria": "Conseguir horário",
            "mode": "hybrid",
        },
    )
    env["send_inbound"](
        "5511999990020@c.us",
        "Não atendemos joelho, fale com a Dra. Ana (11 98888-7777) ou @clinicasemtel. Nossa agenda abre 10/02.",
        "in-20",
    )
    m = env["store"].get_mission("admin", c["mission_id"])
    assert m is not None and len(m.suggestions) == 3

    note = env["telegram"].sent[-1]
    assert "Próximos passos sugeridos" in note.text
    assert "Dra. Ana" in note.text
    assert "para abrir missão" in note.text
    assert "@clinicasemtel" in note.text
    assert note.reply_markup is not None

    s_ref, s_nophone, s_followup = m.suggestions
    outbound_before = len(env["outbound"])

    # Accept referral with phone -> creates active mission, does NOT send any message
    acc_ref = env["call_tool"](
        RESOLVE_MISSION_SUGGESTION,
        {
            "mission_id": c["mission_id"],
            "suggestion_id": s_ref.suggestion_id,
            "decision": "accept",
        },
    )
    assert acc_ref["status"] == "accepted"
    created_ref = env["store"].get_mission("admin", acc_ref["created_mission_id"])
    assert created_ref is not None
    assert created_ref.target_chat_id == "5511988887777@c.us"
    assert created_ref.status == "active"
    assert len(env["outbound"]) == outbound_before

    # Accepting referral without phone returns clean error
    with pytest.raises(ChannelToolError, match="missing_contact_number"):
        env["call_tool"](
            RESOLVE_MISSION_SUGGESTION,
            {
                "mission_id": c["mission_id"],
                "suggestion_id": s_nophone.suggestion_id,
                "decision": "accept",
            },
        )

    # Reject referral without phone
    rej = env["call_tool"](
        RESOLVE_MISSION_SUGGESTION,
        {
            "mission_id": c["mission_id"],
            "suggestion_id": s_nophone.suggestion_id,
            "decision": "reject",
        },
    )
    assert rej["status"] == "rejected"

    # Accept follow_up_at -> creates scheduled mission with future start_at, sends nothing
    acc_fu = env["call_tool"](
        RESOLVE_MISSION_SUGGESTION,
        {
            "mission_id": c["mission_id"],
            "suggestion_id": s_followup.suggestion_id,
            "decision": "accept",
        },
    )
    assert acc_fu["status"] == "accepted"
    created_fu = env["store"].get_mission("admin", acc_fu["created_mission_id"])
    assert created_fu is not None
    assert created_fu.status == "scheduled"
    assert created_fu.start_at == "2027-02-10T12:00:00Z"
    assert len(env["outbound"]) == outbound_before


# ---------------------------------------------------------------------------
# 4. Pre-approved scheduled opening
# ---------------------------------------------------------------------------


def test_preapproved_scheduled_opening_auto_sends_and_edit_invalidates_hash(
    tmp_path: Path,
) -> None:
    now = datetime(2027, 1, 15, 14, 0, tzinfo=timezone.utc)
    start_at = (now + timedelta(hours=2)).isoformat()
    env = _make_stack(tmp_path, [], now=now)

    # 1) Pre-approved in approve mode -> sends automatically at start_at
    c1 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990030@c.us",
            "target_label": "Contato Pré-Aprovado",
            "objective": "Abrir conversa na hora marcada",
            "done_criteria": "Resposta recebida",
            "mode": "approve",
            "start_at": start_at,
            "initial_message": "Bom dia! Podemos confirmar o envio?",
            "preapprove_initial_message": True,
        },
    )
    m1_pre = env["store"].get_mission("admin", c1["mission_id"])
    assert m1_pre is not None and m1_pre.scheduled_initial_message_approved_hash is not None
    assert len(env["outbound"]) == 0

    env["clock"][0] = now + timedelta(hours=2, minutes=1)
    env["scheduler"].run_once()
    assert len(env["outbound"]) == 1
    assert "Podemos confirmar o envio?" in env["outbound"][0]["text"]
    # Second tick must not double-send
    env["scheduler"].run_once()
    assert len(env["outbound"]) == 1

    # 2) Offer pre-approve button -> click button -> hash stored -> edit invalidates hash
    start_at_2 = (env["clock"][0] + timedelta(hours=2)).isoformat()
    c2 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990031@c.us",
            "target_label": "Contato Botão",
            "objective": "Testar botão de pré-aprovação",
            "done_criteria": "Resposta recebida",
            "mode": "hybrid",
            "start_at": start_at_2,
            "initial_message": "Olá, tudo bem?",
            "offer_preapprove_button": True,
        },
    )
    offer_msg = env["telegram"].sent[-1]
    assert offer_msg.reply_markup is not None
    preapprove_token = offer_msg.reply_markup["inline_keyboard"][0][0]["callback_data"]

    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=offer_msg.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-pre-1",
                data=preapprove_token,
                message_id=offer_msg.message_id,
            ),
        )
    )
    m2 = env["store"].get_mission("admin", c2["mission_id"])
    assert m2 is not None
    assert m2.scheduled_initial_message_approved_hash == hash_opening_message(
        "Olá, tudo bem?"
    )

    # Mutating the text invalidates the hash -> falls back to pending_approval at start_at
    from dataclasses import replace as _replace

    env["store"].update_mission(
        "admin",
        m2.mission_id,
        lambda cur: _replace(cur, scheduled_initial_message="Texto alterado depois!"),
    )
    env["clock"][0] = env["clock"][0] + timedelta(hours=2, minutes=1)
    env["scheduler"].run_once()
    m2_after = env["store"].get_mission("admin", c2["mission_id"])
    assert m2_after is not None and m2_after.status == "pending_approval"
    assert len(env["outbound"]) == 1  # not sent automatically


# ---------------------------------------------------------------------------
# 5. Inline Telegram buttons, callback_query auth/idempotency, & Editar flow
# ---------------------------------------------------------------------------


def test_inline_buttons_send_cancel_edit_and_security(tmp_path: Path) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "reply",
                "reply_text": "Rascunho original para envio.",
                "risk_level": "high",
                "reason": "Need approval",
            },
            {
                "action": "reply",
                "reply_text": "Segundo rascunho para edição.",
                "risk_level": "high",
                "reason": "Need approval",
            },
        ],
    )
    env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990040@c.us",
            "target_label": "Contato Botões",
            "objective": "Testar botões",
            "done_criteria": "Concluído",
            "mode": "approve",
        },
    )
    env["send_inbound"]("5511999990040@c.us", "Oi, pode confirmar?", "in-40")
    approval_msg = env["telegram"].sent[-1]
    assert approval_msg.reply_markup is not None
    row = approval_msg.reply_markup["inline_keyboard"][0]
    send_tok = row[0]["callback_data"]
    assert send_tok.startswith("mcb:")

    # Unauthorized user is rejected without consuming token
    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=approval_msg.message_id,
            text="",
            from_id=9999,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-unauth",
                data=send_tok,
                message_id=approval_msg.message_id,
            ),
        )
    )
    assert len(env["outbound"]) == 0
    assert env["telegram"].answered_callbacks[-1]["show_alert"] is True

    # Authorized user clicks Enviar -> sends draft and clears markup
    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=approval_msg.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-send-1",
                data=send_tok,
                message_id=approval_msg.message_id,
            ),
        )
    )
    assert len(env["outbound"]) == 1
    assert env["outbound"][0]["text"] == "Rascunho original para envio."
    assert len(env["telegram"].edited_markups) == 1

    # Double click is idempotent and does NOT send twice
    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=approval_msg.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-send-2",
                data=send_tok,
                message_id=approval_msg.message_id,
            ),
        )
    )
    assert len(env["outbound"]) == 1

    # Second inbound -> click Editar -> reply with edited text -> sent deterministically
    env["send_inbound"]("5511999990040@c.us", "E o endereço?", "in-41")
    approval_msg2 = env["telegram"].sent[-1]
    edit_tok = approval_msg2.reply_markup["inline_keyboard"][0][1]["callback_data"]
    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=approval_msg2.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-edit-1",
                data=edit_tok,
                message_id=approval_msg2.message_id,
            ),
        )
    )
    assert "novo texto" in env["telegram"].sent[-1].text

    handled = env["callbacks"].try_handle_pending_edit(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=501,
            text="Pode mandar o link do mapa, por favor.",
            from_id=101,
            message_thread_id=77,
        )
    )
    assert handled is True
    assert len(env["outbound"]) == 2
    assert env["outbound"][1]["text"] == "Pode mandar o link do mapa, por favor."


# ---------------------------------------------------------------------------
# 6. Mission groups: single deduplicated consolidated comparison
# ---------------------------------------------------------------------------


def test_mission_group_suppresses_intermediate_close_and_deduplicates_summary(
    tmp_path: Path,
) -> None:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "close",
                "close_reason": "goal_met",
                "summary": "Consulta R$ 400, agenda terça 10h.",
                "reason": "Done",
            },
            {
                "action": "close",
                "close_reason": "goal_met",
                "summary": "Consulta R$ 320, agenda quarta 15h.",
                "reason": "Done",
            },
        ],
    )
    c1 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990050@c.us",
            "target_label": "Clínica Um",
            "objective": "Comparar ortopedistas",
            "done_criteria": "Saber preço e data",
            "mode": "hybrid",
            "group": "ortopedista",
        },
    )
    c2 = env["call_tool"](
        CREATE_MISSION,
        {
            "target_chat_id": "5511999990051@c.us",
            "target_label": "Clínica Dois",
            "objective": "Comparar ortopedistas",
            "done_criteria": "Saber preço e data",
            "mode": "hybrid",
            "group": "ortopedista",
        },
    )

    # First member closes -> routine per-mission close suppressed because sibling is still open
    env["send_inbound"]("5511999990050@c.us", "R$ 400 terça 10h.", "in-50")
    assert len(env["telegram"].sent) == 0

    # Second member closes -> ONE consolidated group comparison emitted
    env["send_inbound"]("5511999990051@c.us", "R$ 320 quarta 15h.", "in-51")
    assert len(env["telegram"].sent) == 1
    summary = env["telegram"].sent[0].text
    assert "Resumo do grupo" in summary
    assert "ortopedista" in summary
    assert "Clínica Um" in summary and "R$ 400" in summary
    assert "Clínica Dois" in summary and "R$ 320" in summary
    assert c1["mission_id"] not in summary
    assert c2["mission_id"] not in summary

    # Calling notify_mission_closed again must NOT duplicate the group summary
    m2 = env["store"].get_mission("admin", c2["mission_id"])
    assert m2 is not None
    env["engine"].notify_mission_closed(m2)
    assert len(env["telegram"].sent) == 1


# ---------------------------------------------------------------------------
# 7. Formatting, HTML escaping, plain-text fallback, & invisible reply routing
# ---------------------------------------------------------------------------


def test_notification_html_escaping_and_no_internal_codes(tmp_path: Path) -> None:
    store = MissionStore(tmp_path)
    m = store.create_mission(
        "admin",
        target_chat_id="5511999990099@c.us",
        target_label="Clínica <A & B>",
        objective="Testar escape",
        done_criteria="Ok",
        origin_chat_id=-100900,
        origin_thread_id=77,
    )
    from dataclasses import replace
    from worker.missions import MissionHistoryEntry

    m = replace(
        m,
        pending_reply="Pode ser <amanhã> & obrigado!",
        history=(
            MissionHistoryEntry(role="contact", text="<b>Oi</b> & preço < 500", ts="2027-01-15T14:00:00Z"),
        ),
    )
    note = MissionNotification(
        event="pending_approval",
        mission=m,
    )
    rendered = render_mission_notification(
        note, language="pt-BR", display_timezone="America/Sao_Paulo"
    )
    assert m.mission_id not in rendered.html_text
    assert "<b>Clínica &lt;A &amp; B&gt;</b>" in rendered.html_text
    assert (
        "<blockquote>&lt;b&gt;Oi&lt;/b&gt; &amp; preço &lt; 500</blockquote>"
        in rendered.html_text
    )
    assert (
        "<blockquote>Pode ser &lt;amanhã&gt; &amp; obrigado!</blockquote>"
        in rendered.html_text
    )
    assert m.mission_id not in rendered.plain_text


def test_telegram_send_formatted_message_falls_back_to_plain_text() -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(body)
        if body.get("parse_mode") == "HTML":
            return httpx.Response(
                400,
                json={"ok": False, "description": "Bad Request: can't parse entities"},
            )
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})

    tg = TelegramClient(
        bot_token="test-token",
        transport=httpx.MockTransport(handler),
        send_interval_seconds=0.0,
    )
    mid = tg.send_formatted_message(
        -100900,
        "<b>Broken",
        plain_fallback="Plain text fallback",

        message_thread_id=77,
    )
    assert mid == 777
    assert len(calls) == 2
    assert calls[0]["parse_mode"] == "HTML"
    assert "parse_mode" not in calls[1]
    assert calls[1]["text"] == "Plain text fallback"


def test_processor_injects_invisible_replied_mission_id_and_routes_callbacks(
    tmp_path: Path,
) -> None:
    tg_state = MissionTelegramStateStore(tmp_path)
    tg_state.record_message(
        "admin", chat_id=-100900, message_id=444, mission_id="m-abc12345"
    )
    topics = _FakeTopics(
        TopicConfig(
            chat_id=-100900,
            message_thread_id=77,
            role="admin", can_notify=True,
            owner_user_id="101",
        )
    )
    from worker.config import Settings

    settings = Settings.from_env(
        {
            "TELEGRAM_BOT_TOKEN": "123456:TESTTOKEN",
            "SQS_QUEUE_URL": "https://sqs.us-east-1.amazonaws.com/123456789012/test-queue",
            "AWS_REGION": "us-east-1", "AWS_ACCESS_KEY_ID": "test-ak", "AWS_SECRET_ACCESS_KEY": "test-sk",
            "HERMES_PROFILES": "admin",
            "HERMES_ADMIN_API_KEY": "admin-key-0123456789", "HERMES_GUEST_API_KEY": "guest-key-0123456789", "HERMES_CASA_API_KEY": "casa-key-0123456789", "HERMES_PARTNER_API_KEY": "partner-key-0123456789",
            "WORKSPACES_ROOT": str(tmp_path), "SESSION_STATE_PATH": str(tmp_path / "sessions.json"),
            "ALLOWED_USER_IDS": "101",
            "ALLOWED_CHAT_IDS": "-100900",
        }
    )
    sqs = MagicMock()
    router = MagicMock()
    telegram = FakeTelegram()
    cb_handler = MagicMock()
    cb_handler.handle_callback.return_value = True
    cb_handler.try_handle_pending_edit.return_value = False

    proc = MessageProcessor(
        settings,
        sqs,
        telegram,
        router,
        session_registry=SessionRegistry(tmp_path / "sessions.json"),
        topic_registry=topics,  # type: ignore[arg-type]
        mission_telegram_state=tg_state,
        mission_callbacks=cb_handler,
    )

    # 1) Reply to mapped mission notification injects replied_mission_id into router prompt
    hermes_client = MagicMock()
    hermes_client.chat.return_value = "Pausado!"
    router.client_for.return_value = hermes_client
    reply_sqs_msg = {
        "MessageId": "sqs-rep-1",
        "ReceiptHandle": "rh-rep-1",
        "Body": json.dumps(
            {
                "v": 1, "profile": "admin", "chat_type": "supergroup", "date": 1736949600,
                "chat_id": -100900,
                "message_id": 445,
                "message_thread_id": 77,
                "from_id": 101,
                "text": "Pode pausar",
                "raw_update": {},
                "reply_to": {
                    "message_id": 444,
                    "from_is_bot": True,
                    "source": "text",
                    "text": "Clínica Aurora — resposta enviada",
                },
            }
        ),
    }
    proc.handle_message(reply_sqs_msg)
    assert hermes_client.chat.call_count == 1
    sent_prompt = hermes_client.chat.call_args.kwargs.get("text") or hermes_client.chat.call_args.args[0]
    assert "replied_mission_id: m-abc12345" in sent_prompt
    hermes_client.chat.reset_mock()

    # 2) callback_query is routed to mission_callbacks without calling Hermes
    sqs_msg = {
        "MessageId": "sqs-cb-1",
        "ReceiptHandle": "rh-1",
        "Body": json.dumps(
            {
                "v": 1, "profile": "admin", "chat_type": "supergroup", "date": 1736949600, "raw_update": {},
                "chat_id": -100900,
                "message_id": 444,
                "message_thread_id": 77,
                "from_id": 101,
                "text": "",
                "callback_query": {
                    "id": "cb-1",
                    "data": "mcb:deadbeef",
                    "message_id": 444,
                },
            }
        ),
    }
    proc.handle_message(sqs_msg)
    cb_handler.handle_callback.assert_called_once()
    hermes_client.chat.assert_not_called()


def test_admin_soul_template_documents_hybrid_groups_suggestions_and_no_ids() -> None:
    soul = Path("docker/hermes/templates/admin/SOUL.md").read_text(encoding="utf-8")
    assert 'mode: "hybrid"' in soul
    assert "resolve_mission_suggestion" in soul
    assert "preapprove_initial_message" in soul
    assert "group" in soul
    assert "replied_mission_id" in soul
    assert "Never show internal mission IDs" in soul
