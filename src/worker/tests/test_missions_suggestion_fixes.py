from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from worker.channels import ChannelToolError
from worker.mission_evaluator import MissionEvaluator, build_mission_prompt, parse_evaluation_response
from worker.mission_suggestions import normalize_referral_chat_id
from worker.mission_tools import (
    CREATE_MISSION,
    RESOLVE_MISSION_SUGGESTION,
    UPDATE_MISSION_STATUS,
    _choose_deadline,
)
from worker.missions import MissionStore, mission_to_dict, parse_mission, utc_now_iso
from worker.payload import CallbackQueryContext, IncomingMessage
from worker.tests.test_missions_hybrid_and_ux import _make_stack

SOURCE = "5511900000001@c.us"
OPENING = "Olá! Gostaria de saber o valor da consulta e os horários disponíveis."


def _close_with(
    tmp_path: Path,
    suggestions: list[dict[str, Any]],
    *,
    source: str = SOURCE,
    mode: str = "hybrid",
    deadline_at: str | None = None,
) -> tuple[dict[str, Any], str]:
    env = _make_stack(
        tmp_path,
        [
            {
                "action": "close",
                "close_reason": "goal_met",
                "summary": "Contato indicou próximos passos.",
                "suggestions": suggestions,
            }
        ],
    )
    args: dict[str, Any] = {
        "target_chat_id": source,
        "target_label": "Contato Original",
        "objective": "Levantar informações",
        "done_criteria": "Informações recebidas",
        "mode": mode,
    }
    if deadline_at:
        args["deadline_at"] = deadline_at
    created = env["call_tool"](CREATE_MISSION, args)
    env["send_inbound"](source, "Veja as indicações.", "in-1")
    return env, created["mission_id"]


def _suggestions(env: dict[str, Any], mission_id: str) -> tuple[Any, ...]:
    mission = env["store"].get_mission("admin", mission_id)
    assert mission is not None
    return mission.suggestions


def _accept(env: dict[str, Any], mission_id: str, index: int = 0, **extra: Any) -> dict[str, Any]:
    sug = _suggestions(env, mission_id)[index]
    return env["call_tool"](
        RESOLVE_MISSION_SUGGESTION,
        {
            "mission_id": mission_id,
            "suggestion_id": sug.suggestion_id,
            "decision": "accept",
            **extra,
        },
    )


def _click(env: dict[str, Any], column: int = 0) -> str:
    note = next(
        msg for msg in reversed(env["telegram"].sent) if msg.reply_markup is not None
    )
    token = note.reply_markup["inline_keyboard"][0][column]["callback_data"]
    return env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=note.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-test",
                data=token,
                message_id=note.message_id,
            ),
        )
    )


@pytest.mark.parametrize(
    "phone,source,expected",
    [
        ("11 90000-1234", SOURCE, "5511900001234@c.us"),
        ("(11) 90000-1234", "5511900000001@s.whatsapp.net", "5511900001234@s.whatsapp.net"),
        ("11 3000-1234", SOURCE, "551130001234@c.us"),
        ("+55 11 90000-1234", SOURCE, "5511900001234@c.us"),
        ("0055 11 90000-1234", SOURCE, "5511900001234@c.us"),
        ("5511900001234", SOURCE, "5511900001234@c.us"),
        ("011 90000-1234", SOURCE, "5511900001234@c.us"),
        ("55 90000-1234", SOURCE, "5555900001234@c.us"),
        ("5511900001234@c.us", SOURCE, "5511900001234@c.us"),
        ("11 90000-1234", "5511900000001@example.chat", "5511900001234@example.chat"),
        ("11 90000-1234", "5511900000001", "5511900001234"),
        ("+1 202 555 0100", SOURCE, "12025550100@c.us"),
        ("+44 20 7946 0000", "12025550111@c.us", "442079460000@c.us"),
        ("202 555 0100", "12025550111@c.us", None),
        ("12025550100", "12025550111@c.us", None),
        ("90000-1234", SOURCE, None),
        ("123", SOURCE, None),
        ("", SOURCE, None),
        ("call me", SOURCE, None),
        ("11 90000-1234 / 11 90000-5678", SOURCE, None),
        ("+55 11 123", SOURCE, None),
        ("+1234567890123456", SOURCE, None),
        ("11 90000-1234", "100000000000001@lid", None),
        ("11 90000-1234", "100000000000001@g.us", None),
        ("5511900001234@g.us", SOURCE, None),
    ],
)
def test_normalize_referral_chat_id(phone: str, source: str, expected: str | None) -> None:
    assert normalize_referral_chat_id(phone, source) == expected


def test_referral_button_sends_stored_opening_to_normalized_chat(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [
            {
                "kind": "referral",
                "label": "Contato Indicado",
                "phone": "11 90000-1234",
                "opening_message": OPENING + " <ok>",
            }
        ],
    )
    stored = MissionStore(tmp_path).get_mission("admin", mid)
    assert stored is not None
    assert stored.suggestions[0].opening_message == OPENING + " <ok>"
    note = env["telegram"].sent[-1]
    assert OPENING + " &lt;ok&gt;" in note.text
    assert env["outbound"] == []

    assert _click(env) == "suggestion_accepted"
    assert len(env["outbound"]) == 1
    created_id = _suggestions(env, mid)[0].created_mission_id
    created = env["store"].get_mission("admin", created_id)
    assert created.target_chat_id == "5511900001234@c.us"
    assert created.history[-1].text == OPENING + " <ok>"
    assert "A mensagem inicial foi enviada." in env["telegram"].sent[-1].text


def test_explicit_initial_message_overrides_stored_opening(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234",
          "opening_message": OPENING}],
    )
    result = _accept(env, mid, initial_message="Bom dia, qual é o valor?")
    assert result["sent"] is True
    assert env["outbound"][0]["text"] == "Bom dia, qual é o valor?"


@pytest.mark.parametrize(
    "opening,outcome",
    [
        ("Confirmo o horário de amanhã.", "commitment_held"),
        ("Meu e-mail é person@example.com.", "dlp_blocked"),
    ],
)
def test_flagged_referral_opening_is_held(tmp_path: Path, opening: str, outcome: str) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234",
          "opening_message": opening}],
        mode="auto",
    )
    assert _click(env) == "suggestion_accepted"
    created = env["store"].get_mission("admin", _suggestions(env, mid)[0].created_mission_id)
    assert created.status == "pending_approval"
    assert created.pending_reply == opening
    assert env["outbound"] == []
    assert "aguardando sua aprovação" in env["telegram"].sent[-1].text
    expected_event = (
        "initial_message_commitment_held"
        if outcome == "commitment_held"
        else "initial_message_dlp_blocked"
    )
    assert expected_event in (tmp_path / "admin" / "missions_audit.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize("mode", ["approve", "hybrid", "auto"])
def test_follow_up_stores_opening_and_respects_mode(tmp_path: Path, mode: str) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "follow_up_at", "date": "2027-02-10", "opening_message": OPENING}],
        mode=mode,
    )
    assert OPENING in env["telegram"].sent[-1].text
    result = _accept(env, mid)
    created = env["store"].get_mission("admin", result["created_mission_id"])
    assert created.status == "scheduled"
    assert created.scheduled_initial_message == OPENING
    assert created.scheduled_initial_message_approved_hash is None
    assert env["outbound"] == []

    env["clock"][0] = datetime(2027, 2, 10, 12, 1, tzinfo=timezone.utc)
    env["scheduler"].run_once()
    activated = env["store"].get_mission("admin", created.mission_id)
    if mode == "auto":
        assert len(env["outbound"]) == 1
        assert activated.status == "active"
    else:
        assert env["outbound"] == []
        assert activated.status == "pending_approval"
        assert activated.pending_reply == OPENING


@pytest.mark.parametrize("bad_opening", [None, "", 42, "x" * 501])
def test_invalid_opening_is_discarded_without_dropping_suggestion(bad_opening: Any) -> None:
    decision = parse_evaluation_response(
        json.dumps(
            {
                "action": "close",
                "close_reason": "goal_met",
                "summary": "Done.",
                "suggestions": [
                    {
                        "kind": "referral",
                        "label": "Contato Indicado",
                        "phone": "11 90000-1234",
                        "opening_message": bad_opening,
                    }
                ],
            }
        )
    )
    assert len(decision.suggestions) == 1
    assert decision.suggestions[0].opening_message is None


def test_missing_opening_is_reported_and_can_be_added(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234"}],
    )
    assert _click(env) == "suggestion_accepted"
    confirmation = env["telegram"].sent[-1]
    assert "Nenhuma mensagem inicial foi definida" in confirmation.text
    assert env["outbound"] == []
    created_id = _suggestions(env, mid)[0].created_mission_id
    assert env["tg_state"].lookup_message("admin", chat_id=-100900, message_id=confirmation.message_id) == created_id

    added = env["call_tool"](
        UPDATE_MISSION_STATUS, {"mission_id": created_id, "initial_message": OPENING}
    )
    assert added["sent"] is True
    assert len(env["outbound"]) == 1
    with pytest.raises(ChannelToolError, match="invalid_state"):
        env["call_tool"](
            UPDATE_MISSION_STATUS, {"mission_id": created_id, "initial_message": OPENING}
        )
    assert len(env["outbound"]) == 1


def test_missing_opening_reported_in_tool_result(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path, [{"kind": "follow_up_at", "date": "2027-02-10"}]
    )
    result = _accept(env, mid)
    assert result["initial_message"] == "missing"
    assert result["sent"] is False
    assert "without an opening message" in result["note"]
    added = env["call_tool"](
        UPDATE_MISSION_STATUS,
        {"mission_id": result["created_mission_id"], "initial_message": OPENING},
    )
    assert added["initial_message"] == "scheduled"
    created = env["store"].get_mission("admin", result["created_mission_id"])
    assert created.scheduled_initial_message == OPENING
    assert env["outbound"] == []


def test_unusable_referral_requires_number_and_button_error_is_readable(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "202 555 0100",
          "opening_message": OPENING}],
        source="12025550111@c.us",
    )
    note = env["telegram"].sent[-1]
    assert "precisa de número" in note.text
    assert note.reply_markup is None
    with pytest.raises(ChannelToolError, match="missing_contact_number"):
        _accept(env, mid)
    assert _suggestions(env, mid)[0].status == "pending"
    assert len(env["store"].list_missions("admin")) == 1

    token = env["tg_state"].register_callback(
        "admin",
        mission_id=mid,
        action="accept_suggestion",
        chat_id=-100900,
        thread_id=77,
        suggestion_id=_suggestions(env, mid)[0].suggestion_id,
    )
    env["callbacks"].handle_callback(
        IncomingMessage(
            profile="admin",
            chat_id=-100900,
            chat_type="supergroup",
            raw_update={},
            message_id=note.message_id,
            text="",
            from_id=101,
            message_thread_id=77,
            callback_query=CallbackQueryContext(
                callback_query_id="cb-missing", data=token, message_id=note.message_id
            ),
        )
    )
    answer = env["telegram"].answered_callbacks[-1]["text"]
    assert "preciso de um número de telefone válido" in answer
    assert "missing_contact_number" not in answer

    result = _accept(env, mid, target_chat_id="+1 202 555 0100")
    created = env["store"].get_mission("admin", result["created_mission_id"])
    assert created.target_chat_id == "12025550100@c.us"


def test_callback_errors_are_mapped_to_portuguese() -> None:
    from worker.mission_callbacks import _error_text

    assert _error_text("active_mission_exists") == "já existe uma missão aberta com esse contato."
    assert _error_text("some_unknown_internal_code") == (
        "ocorreu um erro inesperado. Tente novamente respondendo aqui."
    )


def test_evaluator_prompt_uses_current_date_in_display_timezone(tmp_path: Path) -> None:
    env, mid = _close_with(tmp_path, [])
    mission = env["store"].get_mission("admin", mid)
    now = datetime(2027, 1, 1, 1, 30, tzinfo=timezone.utc)
    prompt = build_mission_prompt(mission, ["Volte em 13/01"], now=now)
    assert "CURRENT_DATE: 2026-12-31 (Thursday, 22:30, timezone America/Sao_Paulo)" in prompt

    captured: list[str] = []

    class Router:
        def client_for(self, profile: str) -> Any:
            return self

        def chat(self, **kwargs: Any) -> str:
            captured.append(kwargs["text"])
            return json.dumps({"action": "wait"})

    evaluator = MissionEvaluator(Router(), display_timezone="Asia/Tokyo")
    evaluator.evaluate(mission, ["hello"], now=now)
    assert "CURRENT_DATE: 2027-01-01" in captured[0]
    assert "Asia/Tokyo" in captured[0]

    env["store"].create_mission(
        "admin",
        target_chat_id="5511900000099@c.us",
        target_label="Outro Contato",
        objective="Levantar informações",
        done_criteria="Informações recebidas",
    )
    other = env["store"].find_active_by_chat("admin", "5511900000099@c.us")
    env["engine"]._evaluator = evaluator
    env["clock"][0] = now
    env["engine"].evaluate_now("admin", other.mission_id, ["hello"])
    assert "CURRENT_DATE: 2027-01-01" in captured[1]


def test_invalid_and_past_follow_ups_are_filtered_when_persisted(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [
            {"kind": "follow_up_at", "date": "2027-02-31"},
            {"kind": "follow_up_at", "date": "2027-01-10"},
            {"kind": "follow_up_at", "date": "next week"},
            {"kind": "follow_up_at", "date": "13/01"},
            {"kind": "follow_up_at", "date": "2027-02-10"},
        ],
    )
    stored = _suggestions(env, mid)
    assert [s.follow_up_at for s in stored] == ["2028-01-13", "2027-02-10"]
    assert stored[0].label == "Retomar em 2028-01-13"


@pytest.mark.parametrize(
    "delta,inherits",
    [
        (timedelta(hours=-1), False),
        (timedelta(hours=1), False),
        (timedelta(days=2) - timedelta(seconds=1), False),
        (timedelta(days=2), True),
        (timedelta(days=5), True),
    ],
)
def test_deadline_requires_at_least_two_days(delta: timedelta, inherits: bool) -> None:
    reference = datetime(2027, 1, 15, 14, 0, tzinfo=timezone.utc)
    source = reference + delta
    chosen = _choose_deadline(
        None, source_deadline=utc_now_iso(source), reference=reference, fallback_days=7
    )
    expected = source if inherits else reference + timedelta(days=7)
    assert chosen == utc_now_iso(expected)


def test_explicit_short_deadline_override_is_preserved() -> None:
    reference = datetime(2027, 1, 15, 14, 0, tzinfo=timezone.utc)
    override = utc_now_iso(reference + timedelta(hours=3))
    assert (
        _choose_deadline(override, source_deadline=None, reference=reference, fallback_days=7)
        == override
    )


@pytest.mark.parametrize("second_decision", ["accept", "reject"])
def test_concurrent_resolution_creates_at_most_one_mission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second_decision: str
) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234",
          "opening_message": OPENING}],
    )
    sug = _suggestions(env, mid)[0]
    store = env["store"]
    original = store.get_mission
    barrier = threading.Barrier(2)
    local = threading.local()

    def synced_get(profile: str, mission_id: str) -> Any:
        mission = original(profile, mission_id)
        if mission_id == mid and not getattr(local, "synced", False):
            local.synced = True
            barrier.wait(timeout=5)
        return mission

    monkeypatch.setattr(store, "get_mission", synced_get)
    results: list[Any] = []

    def run(index: int, decision: str) -> None:
        try:
            raw = env["tools"].call(
                RESOLVE_MISSION_SUGGESTION,
                {
                    "mission_id": mid,
                    "suggestion_id": sug.suggestion_id,
                    "decision": decision,
                    # Different targets ensure uniqueness per contact cannot hide a race.
                    "target_chat_id": f"551190000010{index}@c.us",
                },
                profile="admin",
            )
            results.append(json.loads(raw)["status"])
        except ChannelToolError as exc:
            results.append(exc.reason)

    threads = [
        threading.Thread(target=run, args=(1, "accept")),
        threading.Thread(target=run, args=(2, second_decision)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    monkeypatch.setattr(store, "get_mission", original)

    assert len(results) == 2
    assert results.count("suggestion_already_resolved") == 1
    final = _suggestions(env, mid)[0]
    missions = store.list_missions("admin")
    if final.status == "accepted":
        assert len(missions) == 2
        assert len(env["outbound"]) == 1
    else:
        assert final.status == "rejected"
        assert len(missions) == 1
        assert env["outbound"] == []


def test_failed_creation_leaves_suggestion_pending(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234"}],
    )
    env["store"].create_mission(
        "admin",
        target_chat_id="5511900001234@c.us",
        target_label="Contato Existente",
        objective="Levantar informações",
        done_criteria="Informações recebidas",
    )
    with pytest.raises(ChannelToolError, match="active_mission_exists"):
        _accept(env, mid)
    assert _suggestions(env, mid)[0].status == "pending"


def test_legacy_suggestion_without_opening_loads(tmp_path: Path) -> None:
    env, mid = _close_with(
        tmp_path,
        [{"kind": "referral", "label": "Contato Indicado", "phone": "11 90000-1234"}],
    )
    data = mission_to_dict(env["store"].get_mission("admin", mid))
    del data["suggestions"][0]["opening_message"]
    assert parse_mission(data).suggestions[0].opening_message is None


def test_long_notification_shows_all_opening_messages_in_full(tmp_path: Path) -> None:
    openings = [f"Mensagem {i}: " + "a" * 480 for i in range(5)]
    env, _ = _close_with(
        tmp_path,
        [
            {
                "kind": "referral",
                "label": f"Contato {i}",
                "phone": f"11 90000-100{i}",
                "opening_message": openings[i],
            }
            for i in range(5)
        ],
    )
    sent = env["telegram"].sent
    for opening in openings:
        assert any(opening in msg.text for msg in sent)
    assert sent[-1].reply_markup is not None
    assert all(len(msg.text) <= 4096 for msg in sent)
