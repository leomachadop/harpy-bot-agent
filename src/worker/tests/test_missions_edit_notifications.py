from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from worker.channels import ChannelToolError
from worker.mission_engine import detect_reply_loop
from worker.mission_id_redaction import redact_mission_ids
from worker.mission_tools import (
    CREATE_MISSION,
    LIST_MISSIONS,
    UPDATE_MISSION_STATUS,
    mission_subject_line,
    render_mission_notification,
)
from worker.mission_engine import MissionNotification
from worker.missions import MissionHistoryEntry, mission_to_dict, parse_mission
from worker.tests.test_missions_hybrid_and_ux import _make_stack

NOW = datetime(2027, 1, 15, 14, 0, tzinfo=timezone.utc)
CHAT = "5511900000200@c.us"


def _create(env: dict[str, Any], **extra: Any) -> dict[str, Any]:
    args = {
        "target_chat_id": CHAT,
        "target_label": "Clinica Exemplo",
        "objective": "Saber o valor da consulta. Depois comparar horarios.",
        "done_criteria": "Valor recebido",
        "mode": "hybrid",
    }
    args.update(extra)
    return env["call_tool"](CREATE_MISSION, args)


def test_edit_settings_in_place_without_sending_pending_draft(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(env, mode="approve", group="grupo-a", subject="Orcamento")
    mid = created["mission_id"]
    env["store"].update_mission(
        "admin",
        mid,
        lambda m: replace(m, status="pending_approval", pending_reply="Rascunho pendente"),
    )
    result = env["call_tool"](
        UPDATE_MISSION_STATUS,
        {
            "mission_id": mid,
            "mode": "hybrid",
            "group": "",
            "subject": "Consulta",
            "max_outbound_messages": 6,
            "deadline_at": "2027-02-01T12:00:00-03:00",
        },
    )
    assert result["sent"] is False
    assert set(result["changed"]) == {
        "mode",
        "group",
        "subject",
        "max_outbound_messages",
        "deadline_at",
    }
    mission = env["store"].get_mission("admin", mid)
    assert mission.mode == "hybrid"
    assert mission.group is None
    assert mission.subject == "Consulta"
    assert mission.max_outbound_messages == 6
    assert mission.status == "pending_approval"
    assert mission.pending_reply == "Rascunho pendente"
    assert env["outbound"] == []
    audit = (tmp_path / "admin" / "missions_audit.jsonl").read_text(encoding="utf-8")
    assert audit.count("mission_settings_updated") == 5


def test_edit_validation_rejects_bad_values(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    mid = _create(env)["mission_id"]
    env["store"].update_mission("admin", mid, lambda m: replace(m, outbound_count=2))
    with pytest.raises(ChannelToolError, match="invalid_max_outbound"):
        env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": mid, "max_outbound_messages": 1})
    with pytest.raises(ChannelToolError, match="invalid_mode"):
        env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": mid, "mode": "turbo"})
    with pytest.raises(ChannelToolError, match="invalid_deadline_at"):
        env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": mid, "deadline_at": "2027-02-01T12:00:00"})
    with pytest.raises(ChannelToolError, match="invalid_arguments"):
        env["call_tool"](
            UPDATE_MISSION_STATUS, {"mission_id": mid, "mode": "auto", "status": "paused"}
        )
    env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "closed"})
    with pytest.raises(ChannelToolError, match="invalid_state"):
        env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": mid, "mode": "auto"})


def test_preapprove_scheduled_opening_is_bound_to_stored_text(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(
        env,
        mode="approve",
        start_at="2027-01-20T09:00:00-03:00",
        initial_message="Bom dia, qual o valor?",
    )
    mid = created["mission_id"]
    result = env["call_tool"](
        UPDATE_MISSION_STATUS,
        {"mission_id": mid, "preapprove_initial_message": True},
    )
    assert result["preapproved_opening"] is True
    assert env["outbound"] == []
    env["clock"][0] = datetime(2027, 1, 20, 12, 1, tzinfo=timezone.utc)
    env["scheduler"].run_once()
    assert len(env["outbound"]) == 1


def test_subject_rendering_fallback_group_and_persistence(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(env, subject="Avaliacao", group="clinicas")
    mission = env["store"].get_mission("admin", created["mission_id"])
    rendered = render_mission_notification(MissionNotification(event="ask_owner", mission=mission))
    lines = rendered.plain_text.splitlines()
    assert lines[1] == "Assunto: Avaliacao"
    assert lines[2] == "Grupo: clinicas"
    assert "Assunto: Avaliacao" in rendered.html_text

    fallback = replace(mission, subject=None)
    assert mission_subject_line(fallback) == "Saber o valor da consulta"
    long_objective = "palavra " * 30
    shortened = mission_subject_line(replace(mission, subject=None, objective=long_objective))
    assert len(shortened) <= 80
    assert shortened.endswith("…")
    assert "<" not in render_mission_notification(
        MissionNotification(event="closed", mission=replace(mission, subject="<b>x</b>"))
    ).html_text.split("Assunto:")[1][:20]

    listed = env["call_tool"](LIST_MISSIONS, {})
    assert listed["missions"][0]["subject"] == "Avaliacao"
    data = mission_to_dict(mission)
    del data["subject"]
    assert parse_mission(data).subject is None


def test_inherit_history_copies_recent_closed_history_only(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=datetime.now(timezone.utc))
    first = _create(env)
    env["store"].append_history("admin", first["mission_id"], role="contact", text="Oi, posso ajudar?")
    env["store"].update_mission(
        "admin", first["mission_id"], lambda m: replace(m, outbound_count=3)
    )
    env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": first["mission_id"], "status": "closed"})
    second = _create(env, inherit_history=True, subject="Retorno")
    mission = env["store"].get_mission("admin", second["mission_id"])
    assert [entry.text for entry in mission.history] == ["Oi, posso ajudar?"]
    assert mission.outbound_count == 0
    assert second["history_inherited"] is True

    env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": second["mission_id"], "status": "closed"})
    third = _create(env)
    fresh = env["store"].get_mission("admin", third["mission_id"])
    assert fresh.history == ()


def test_redacts_only_known_profile_ids(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(env)
    mission = env["store"].get_mission("admin", created["mission_id"])
    text = f"A missao {mission.mission_id} e Clinica Exemplo ({mission.mission_id}). Outro m-deadbeef."
    cleaned = redact_mission_ids(text, [mission])
    assert mission.mission_id not in cleaned
    assert "Clinica Exemplo" in cleaned
    assert "m-deadbeef" in cleaned


@pytest.mark.parametrize("mode", ["hybrid", "auto"])
def test_hybrid_followup_sends_when_safe(tmp_path: Path, mode: str) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(
        env,
        mode=mode,
        followup_after_hours=1,
        max_followups=1,
        followup_template="Ola, conseguiu ver minha mensagem?",
    )
    env["clock"][0] = NOW + timedelta(hours=2)
    env["scheduler"].run_once()
    mission = env["store"].get_mission("admin", created["mission_id"])
    assert len(env["outbound"]) == 1
    assert mission.status == "active"
    if mode == "hybrid":
        assert any("enviada automaticamente" in msg.text for msg in env["telegram"].sent)


def test_hybrid_followup_holds_commitment(tmp_path: Path) -> None:
    env = _make_stack(tmp_path, [], now=NOW)
    created = _create(
        env,
        mode="hybrid",
        followup_after_hours=1,
        max_followups=1,
        followup_template="Confirmo o horario de amanha.",
    )
    env["clock"][0] = NOW + timedelta(hours=2)
    env["scheduler"].run_once()
    mission = env["store"].get_mission("admin", created["mission_id"])
    assert env["outbound"] == []
    assert mission.status == "pending_approval"


def test_loop_guard_repeated_message_and_rapid_replies(tmp_path: Path) -> None:
    env = _make_stack(
        tmp_path,
        [
            {"action": "reply", "reply_text": "Qual o valor?", "risk_level": "low"},
            {"action": "reply", "reply_text": "Pode me passar os horarios?", "risk_level": "low"},
        ],
        now=NOW,
    )
    created = _create(env, mode="hybrid")
    mid = created["mission_id"]
    env["send_inbound"](CHAT, "Menu principal", "in-a")
    assert len(env["outbound"]) == 1
    env["send_inbound"](CHAT, "Menu principal", "in-b")
    mission = env["store"].get_mission("admin", mid)
    assert mission.status == "pending_approval"
    assert len(env["outbound"]) == 1
    assert detect_reply_loop(mission, NOW) == "repeated_contact_message"

    history = tuple(
        MissionHistoryEntry(role="outbound", text=f"msg {i}", ts=(NOW - timedelta(minutes=i)).isoformat())
        for i in range(3)
    )
    rapid = replace(mission, history=history)
    assert detect_reply_loop(rapid, NOW) == "rapid_auto_replies"


def test_group_summary_ignores_owner_closed_migrations(tmp_path: Path) -> None:
    env = _make_stack(
        tmp_path,
        [
            {"action": "close", "close_reason": "goal_met", "summary": "Primeiro terminou."},
            {"action": "close", "close_reason": "goal_met", "summary": "Segundo terminou."},
        ],
        now=NOW,
    )
    _create(env, target_chat_id="5511900000201@c.us", target_label="Contato A", group="cmp")
    _create(env, target_chat_id="5511900000202@c.us", target_label="Contato B", group="cmp")
    old = _create(env, target_chat_id="5511900000203@c.us", target_label="Contato Antigo", group="cmp")
    env["call_tool"](UPDATE_MISSION_STATUS, {"mission_id": old["mission_id"], "status": "closed"})
    env["send_inbound"]("5511900000201@c.us", "Pronto", "g1")
    env["send_inbound"]("5511900000202@c.us", "Pronto", "g2")
    texts = [msg.text for msg in env["telegram"].sent]
    assert any("Resumo do grupo" in text for text in texts)
    summary = next(text for text in texts if "Resumo do grupo" in text)
    assert "Contato Antigo" not in summary
    assert "Contato A" in summary and "Contato B" in summary


def test_admin_soul_requires_edit_instead_of_recreate() -> None:
    soul = Path("docker/hermes/templates/admin/SOUL.md").read_text(encoding="utf-8")
    assert "Never close and recreate a mission" in soul
    assert "inherit_history" in soul
    assert "subject" in soul
