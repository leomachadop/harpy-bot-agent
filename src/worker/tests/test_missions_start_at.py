from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from worker.channels import ChannelToolError
from worker.mission_delivery import MissionDeliveryClient
from worker.mission_engine import MissionEngine
from worker.mission_evaluator import EvaluationDecision
from worker.mission_scheduler import MissionScheduler
from worker.mission_tools import (
    APPROVE_MISSION_REPLY,
    CREATE_MISSION,
    LIST_MISSIONS,
    REJECT_MISSION_REPLY,
    UPDATE_MISSION_STATUS,
    MissionTelegramNotifier,
    MissionTools,
    mission_tool_schemas,
)
from worker.missions import MissionAuditLog, MissionStore, parse_missions_document

T0 = datetime(2027, 1, 5, 12, 0, 0, tzinfo=timezone.utc)
START = "2027-01-13T09:00:00-03:00"  # 12:00 UTC
START_UTC = datetime(2027, 1, 13, 12, 0, 0, tzinfo=timezone.utc)
OPENING = "Hello! Is item 41 available?"
CPF_OPENING = "My CPF is 123.456.789-09"


class _StubEvaluator:
    def __init__(self) -> None:
        self.calls: list = []

    def evaluate(self, mission, new_messages):
        self.calls.append((mission.mission_id, list(new_messages)))
        return EvaluationDecision(action="wait")


class _FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_message(self, chat_id, text, *, message_thread_id=None, **_kw):
        self.sent.append({"chat_id": chat_id, "thread_id": message_thread_id, "text": text})
        return 1


def _delivery(sent_out, status_code=200):
    def handler(request):
        sent_out.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(status_code)

    return MissionDeliveryClient(
        outbound_url="https://addon.internal/send", transport=httpx.MockTransport(handler)
    )


class Env:
    """Worker components over on-disk state; a new Env over the same root simulates a restart."""

    def __init__(self, root: Path, clock: list, *, delivery_status: int | None = 200):
        self.root = root
        self.clock = clock
        now_fn = lambda: clock[0]
        self.store = MissionStore(root, now_fn=now_fn)
        self.audit = MissionAuditLog(root, now_fn=now_fn)
        self.sent_out: list[dict] = []
        self.delivery = None if delivery_status is None else _delivery(self.sent_out, delivery_status)
        self.telegram = _FakeTelegram()
        self.evaluator = _StubEvaluator()
        self.engine = MissionEngine(
            store=self.store,
            evaluator=self.evaluator,
            delivery=self.delivery,
            audit_log=self.audit,
            debounce_seconds=0.0,
            on_notify=MissionTelegramNotifier(self.telegram),
            now_fn=now_fn,
        )
        self.scheduler = MissionScheduler(self.engine, interval_seconds=3600.0, now_fn=now_fn)
        self.tools = MissionTools(self.engine)

    def events(self, mission_id):
        return [e["event"] for e in self.audit.read_entries("admin", mission_id=mission_id)]


def _args(**overrides):
    args = {
        "target_chat_id": "contact-sched",
        "target_label": "Store S",
        "objective": "Confirm availability",
        "done_criteria": "Contact confirms",
        "allowed_facts": ["Item 41"],
        "origin_chat_id": -100777,
        "origin_thread_id": 9,
    }
    args.update(overrides)
    return args


def _create(env, **overrides):
    return json.loads(env.tools.call(CREATE_MISSION, _args(**overrides), profile="admin"))


def _get(env, mission_id):
    return env.store.get_mission("admin", mission_id)


# --- validation ---------------------------------------------------------------


def test_schema_exposes_start_at():
    schemas = {s["name"]: s for s in mission_tool_schemas()}
    assert "start_at" in schemas[CREATE_MISSION]["inputSchema"]["properties"]
    assert "start_at" not in schemas[CREATE_MISSION]["inputSchema"]["required"]
    assert "start_at" in schemas[UPDATE_MISSION_STATUS]["inputSchema"]["properties"]
    assert schemas[UPDATE_MISSION_STATUS]["inputSchema"]["required"] == ["mission_id"]


def test_create_with_future_start_at_is_scheduled_and_normalized(tmp_path):
    env = Env(tmp_path, [T0])
    result = _create(env, start_at=START, initial_message=OPENING)
    assert result["status"] == "scheduled"
    assert result["start_at"] == "2027-01-13T12:00:00Z"
    assert result["sent"] is False
    assert result["initial_message"] == "scheduled"
    m = _get(env, result["mission_id"])
    assert m.status == "scheduled"
    assert m.scheduled_initial_message == OPENING
    assert env.sent_out == []
    assert env.telegram.sent == []
    assert env.events(m.mission_id) == ["mission_created", "mission_scheduled"]


def test_create_with_z_suffix(tmp_path):
    env = Env(tmp_path, [T0])
    result = _create(env, start_at="2027-01-13T12:00:00Z")
    assert result["start_at"] == "2027-01-13T12:00:00Z"
    assert result["status"] == "scheduled"


@pytest.mark.parametrize("bad", ["2027-01-13T09:00:00", "2027-01-13", "next tuesday", "", 12345])
def test_create_rejects_naive_or_invalid_start_at(tmp_path, bad):
    env = Env(tmp_path, [T0])
    with pytest.raises(ChannelToolError) as exc:
        _create(env, start_at=bad)
    assert exc.value.reason == "invalid_start_at"
    assert env.store.list_missions("admin") == []


def test_create_rejects_past_start_at(tmp_path):
    env = Env(tmp_path, [T0])
    with pytest.raises(ChannelToolError) as exc:
        _create(env, start_at="2027-01-04T09:00:00-03:00")
    assert exc.value.reason == "start_at_in_past"
    assert env.store.list_missions("admin") == []


def test_create_rejects_start_at_not_before_deadline(tmp_path):
    env = Env(tmp_path, [T0])
    with pytest.raises(ChannelToolError) as exc:
        _create(env, start_at=START, deadline_at="2027-01-13T12:00:00Z")
    assert exc.value.reason == "start_at_after_deadline"
    with pytest.raises(ChannelToolError):
        _create(env, start_at=START, deadline_at="2027-01-10T00:00:00Z")
    ok = _create(env, start_at=START, deadline_at="2027-01-20T00:00:00Z")
    assert ok["status"] == "scheduled"


def test_create_scheduled_reports_dlp_problem_early(tmp_path):
    env = Env(tmp_path, [T0])
    result = _create(env, start_at=START, initial_message=CPF_OPENING)
    assert result["status"] == "scheduled"
    assert result["initial_message"] == "scheduled_dlp_warning"
    assert result["dlp_violations"]
    assert env.sent_out == []


def test_create_without_start_at_unchanged(tmp_path):
    env = Env(tmp_path, [T0])
    result = _create(env, initial_message=OPENING)
    assert result["status"] == "active"
    assert len(env.sent_out) == 1


# --- persistence compatibility ------------------------------------------------


LEGACY = {
    "version": 1,
    "missions": [
        {
            "mission_id": "m-legacy01",
            "profile": "admin",
            "channel": "messaging",
            "target_chat_id": "contact-legacy",
            "target_label": "Legacy Store",
            "objective": "Old objective",
            "allowed_facts": [],
            "done_criteria": "Done",
            "mode": "approve",
            "status": "active",
            "origin_chat_id": 1,
            "origin_thread_id": None,
            "deadline_at": None,
            "max_outbound_messages": 10,
            "outbound_count": 0,
            "quiet_hours": None,
            "pending_reply": None,
            "pending_question": None,
            "close_reason": None,
            "close_summary": None,
            "processed_message_ids": [],
            "history": [],
            "created_at": "2026-12-01T00:00:00Z",
            "updated_at": "2026-12-01T00:00:00Z",
        }
    ],
}


def test_loads_legacy_missions_file_without_new_fields(tmp_path):
    missions = parse_missions_document(json.dumps(LEGACY))
    assert missions[0].start_at is None
    assert missions[0].scheduled_initial_message is None
    assert missions[0].activation_dispatch_claimed is False
    assert missions[0].schedule_activated is False
    (tmp_path / "admin").mkdir()
    (tmp_path / "admin" / "missions.json").write_text(json.dumps(LEGACY), encoding="utf-8")
    env = Env(tmp_path, [T0])
    env.scheduler.run_once()
    assert _get(env, "m-legacy01").status == "active"


# --- activation ---------------------------------------------------------------


def test_not_activated_before_start_at_and_no_followups(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(
        env, start_at=START, initial_message=OPENING, followup_after_hours=1.0, max_followups=3
    )["mission_id"]
    env.clock[0] = START_UTC - timedelta(minutes=1)
    stats = env.scheduler.run_once()
    assert stats["scheduled_activated"] == 0
    assert stats["followups_staged"] == 0 and stats["followups_sent"] == 0
    assert _get(env, mid).status == "scheduled"
    assert env.telegram.sent == []


def test_approve_mode_activation_stages_opening_for_approval(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="approve")["mission_id"]
    env.clock[0] = START_UTC
    assert env.scheduler.run_once()["scheduled_activated"] == 1
    m = _get(env, mid)
    assert m.status == "pending_approval"
    assert m.pending_reply == OPENING
    assert m.scheduled_initial_message is None
    assert env.sent_out == []
    note = env.telegram.sent[-1]
    assert note["chat_id"] == -100777 and note["thread_id"] == 9
    assert "aguardando sua aprovação" in note["text"] and OPENING in note["text"]
    assert "scheduled_initial_message_staged" in env.events(mid)

    env.tools.call(APPROVE_MISSION_REPLY, {"mission_id": mid}, profile="admin")
    assert len(env.sent_out) == 1 and env.sent_out[0]["text"] == OPENING
    assert _get(env, mid).status == "active"


def test_approve_mode_activation_reject_sends_nothing(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING)["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    env.tools.call(REJECT_MISSION_REPLY, {"mission_id": mid}, profile="admin")
    assert env.sent_out == []
    assert _get(env, mid).status == "active"


def test_approve_cannot_send_opening_while_scheduled(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING)["mission_id"]
    with pytest.raises(ChannelToolError):
        env.tools.call(APPROVE_MISSION_REPLY, {"mission_id": mid}, profile="admin")
    assert env.sent_out == []


def test_auto_mode_activation_sends_opening_once(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    env.scheduler.run_once()
    m = _get(env, mid)
    assert m.status == "active"
    assert m.outbound_count == 1
    assert len(env.sent_out) == 1 and env.sent_out[0]["text"] == OPENING
    assert "scheduled_initial_message_sent" in env.events(mid)
    assert any("mensagem inicial enviada" in n["text"] for n in env.telegram.sent)


def test_auto_mode_activation_dlp_recheck_fails_closed(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=CPF_OPENING, mode="auto")["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    m = _get(env, mid)
    assert m.status == "pending_approval"
    assert m.pending_reply == CPF_OPENING
    assert env.sent_out == []
    assert "filtro de dados sensíveis" in env.telegram.sent[-1]["text"]


def test_approve_mode_activation_dlp_recheck_notifies_block(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=CPF_OPENING, mode="approve")["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    assert _get(env, mid).status == "pending_approval"
    assert env.sent_out == []
    assert "filtro de dados sensíveis" in env.telegram.sent[-1]["text"]


@pytest.mark.parametrize("delivery_status", [500, None])
def test_auto_mode_activation_delivery_failure_fails_closed(tmp_path, delivery_status):
    env = Env(tmp_path, [T0], delivery_status=delivery_status)
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    m = _get(env, mid)
    assert m.status == "pending_approval"
    assert m.pending_reply == OPENING
    assert m.activation_dispatch_claimed is False
    assert "não foi possível entregar" in env.telegram.sent[-1]["text"]


def test_activation_without_opening_message_starts_and_notifies(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, mode="auto")["mission_id"]
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    assert _get(env, mid).status == "active"
    assert env.sent_out == []
    assert "missão agendada iniciada" in env.telegram.sent[-1]["text"]


# --- quiet hours --------------------------------------------------------------


def test_auto_activation_during_quiet_hours_defers_until_window_ends(tmp_path):
    # Quiet 22 -> 8 UTC. Start at 23:00 UTC.
    clock = [T0]
    env = Env(tmp_path, clock)
    start = "2027-01-13T23:00:00Z"
    mid = _create(
        env,
        start_at=start,
        initial_message=OPENING,
        mode="auto",
        quiet_hours={"start_hour": 22, "end_hour": 8, "timezone": "UTC"},
    )["mission_id"]
    clock[0] = datetime(2027, 1, 13, 23, 0, tzinfo=timezone.utc)
    env.scheduler.run_once()
    m = _get(env, mid)
    assert m.status == "active"
    assert m.pending_reply == OPENING
    assert env.sent_out == []
    assert "horário silencioso" in env.telegram.sent[-1]["text"]
    env.scheduler.run_once()
    assert env.sent_out == []

    clock[0] = datetime(2027, 1, 14, 8, 0, tzinfo=timezone.utc)
    assert env.scheduler.run_once()["deferred_sent"] == 1
    assert len(env.sent_out) == 1 and env.sent_out[0]["text"] == OPENING
    env.scheduler.run_once()
    assert len(env.sent_out) == 1


def test_approve_activation_during_quiet_hours_still_only_stages(tmp_path):
    clock = [T0]
    env = Env(tmp_path, clock)
    mid = _create(
        env,
        start_at="2027-01-13T23:00:00Z",
        initial_message=OPENING,
        mode="approve",
        quiet_hours={"start_hour": 22, "end_hour": 8, "timezone": "UTC"},
    )["mission_id"]
    clock[0] = datetime(2027, 1, 14, 9, 0, tzinfo=timezone.utc)
    env.scheduler.run_once()
    assert _get(env, mid).status == "pending_approval"
    assert env.sent_out == []


# --- restart / catch-up / idempotency -----------------------------------------


@pytest.mark.parametrize("mode", ["approve", "auto"])
@pytest.mark.parametrize("late", [timedelta(hours=5), timedelta(days=3)])
def test_restart_after_start_at_catches_up_exactly_once(tmp_path, mode, late):
    clock = [T0]
    env = Env(tmp_path, clock)
    mid = _create(env, start_at=START, initial_message=OPENING, mode=mode)["mission_id"]
    # Host powered off before start_at; worker comes back hours/days later.
    clock[0] = START_UTC + late
    restarted = Env(tmp_path, clock)
    restarted.scheduler.start()  # first tick runs immediately on startup
    try:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and _get(restarted, mid).status == "scheduled":
            time.sleep(0.02)
    finally:
        restarted.scheduler.stop()
    for _ in range(3):
        restarted.scheduler.run_once()
    again = Env(tmp_path, clock)  # another restart
    again.scheduler.run_once()

    m = _get(again, mid)
    assert m.status != "scheduled"
    assert again.events(mid).count("mission_activated") == 1
    if mode == "auto":
        assert len(restarted.sent_out) + len(again.sent_out) == 1
        assert m.status == "active"
    else:
        assert restarted.sent_out == [] and again.sent_out == []
        assert m.status == "pending_approval" and m.pending_reply == OPENING
    notes = restarted.telegram.sent + again.telegram.sent
    assert len(notes) == 1


def test_restart_after_deadline_closes_without_sending(tmp_path):
    clock = [T0]
    env = Env(tmp_path, clock)
    mid = _create(
        env,
        start_at=START,
        initial_message=OPENING,
        mode="auto",
        deadline_at="2027-01-15T00:00:00Z",
    )["mission_id"]
    clock[0] = datetime(2027, 1, 18, 12, 0, tzinfo=timezone.utc)
    restarted = Env(tmp_path, clock)
    stats = restarted.scheduler.run_once()
    restarted.scheduler.run_once()
    m = _get(restarted, mid)
    assert stats["closed_deadline"] == 1
    assert m.status == "closed" and m.close_reason == "deadline_reached"
    assert restarted.sent_out == []
    assert len(restarted.telegram.sent) == 1
    assert "prazo encerrado" in restarted.telegram.sent[0]["text"]
    assert "mission_activated" not in restarted.events(mid)


def test_interrupted_auto_dispatch_recovers_to_pending_approval(tmp_path):
    clock = [T0]
    env = Env(tmp_path, clock)
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    clock[0] = START_UTC
    # Simulate a crash after claiming the dispatch but before recording the send.
    from dataclasses import replace

    env.store.update_mission(
        "admin",
        mid,
        lambda m: replace(m, status="active", activation_dispatch_claimed=True, schedule_activated=True),
    )
    restarted = Env(tmp_path, clock)
    assert restarted.scheduler.run_once()["activations_recovered"] == 1
    restarted.scheduler.run_once()
    m = _get(restarted, mid)
    assert m.status == "pending_approval" and m.pending_reply == OPENING
    assert restarted.sent_out == []
    assert "scheduled_activation_interrupted" in restarted.events(mid)


def test_activation_is_idempotent_across_repeated_calls(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    env.clock[0] = START_UTC
    assert env.engine.activate_scheduled_mission("admin", mid) is not None
    assert env.engine.activate_scheduled_mission("admin", mid) is None
    env.scheduler.run_once()
    assert len(env.sent_out) == 1


# --- management: list, reschedule, start now, cancel, pause -------------------


def test_list_missions_shows_scheduled_and_start_at(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING)["mission_id"]
    listed = json.loads(env.tools.call(LIST_MISSIONS, {}, profile="admin"))["missions"]
    row = next(r for r in listed if r["mission_id"] == mid)
    assert row["status"] == "scheduled"
    assert row["start_at"] == "2027-01-13T12:00:00Z"
    assert row["scheduled_initial_message"] == OPENING
    filtered = json.loads(
        env.tools.call(LIST_MISSIONS, {"status": "scheduled"}, profile="admin")
    )["missions"]
    assert [r["mission_id"] for r in filtered] == [mid]


def test_reschedule_scheduled_mission(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    res = json.loads(
        env.tools.call(
            UPDATE_MISSION_STATUS,
            {"mission_id": mid, "start_at": "2027-01-14T10:00:00-03:00"},
            profile="admin",
        )
    )
    assert res["status"] == "scheduled"
    assert res["start_at"] == "2027-01-14T13:00:00Z"
    assert "mission_rescheduled" in env.events(mid)
    env.clock[0] = START_UTC + timedelta(hours=1)
    env.scheduler.run_once()
    assert _get(env, mid).status == "scheduled" and env.sent_out == []
    env.clock[0] = datetime(2027, 1, 14, 13, 0, tzinfo=timezone.utc)
    env.scheduler.run_once()
    assert len(env.sent_out) == 1


@pytest.mark.parametrize(
    "bad,code",
    [
        ("2027-01-14T10:00:00", "invalid_start_at"),
        ("2027-01-01T10:00:00Z", "start_at_in_past"),
    ],
)
def test_reschedule_validates_start_at(tmp_path, bad, code):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START)["mission_id"]
    with pytest.raises(ChannelToolError) as exc:
        env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "start_at": bad}, profile="admin")
    assert exc.value.reason == code
    assert _get(env, mid).start_at == "2027-01-13T12:00:00Z"


def test_reschedule_rejects_after_deadline_and_non_scheduled(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, deadline_at="2027-01-15T00:00:00Z")["mission_id"]
    with pytest.raises(ChannelToolError) as exc:
        env.tools.call(
            UPDATE_MISSION_STATUS,
            {"mission_id": mid, "start_at": "2027-01-16T00:00:00Z"},
            profile="admin",
        )
    assert exc.value.reason == "start_at_after_deadline"
    active = _create(env, target_chat_id="contact-other")["mission_id"]
    with pytest.raises(ChannelToolError) as exc:
        env.tools.call(
            UPDATE_MISSION_STATUS,
            {"mission_id": active, "start_at": "2027-01-10T00:00:00Z"},
            profile="admin",
        )
    assert exc.value.reason == "invalid_state"


def test_start_now_approve_stages_opening(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING)["mission_id"]
    res = json.loads(
        env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "active"}, profile="admin")
    )
    assert res["status"] == "pending_approval" and res["pending_reply"] == OPENING
    assert env.sent_out == []
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    assert env.sent_out == []
    assert env.events(mid).count("mission_activated") == 1


def test_start_now_auto_sends_once(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(
        env, start_at=START, initial_message=OPENING, mode="auto", max_followups=0
    )["mission_id"]
    res = json.loads(
        env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "active"}, profile="admin")
    )
    assert res["status"] == "active"
    env.clock[0] = START_UTC + timedelta(days=1)
    env.scheduler.run_once()
    assert len(env.sent_out) == 1


def test_cancel_scheduled_mission(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    res = json.loads(
        env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "closed"}, profile="admin")
    )
    assert res["status"] == "closed"
    m = _get(env, mid)
    assert m.close_reason == "owner_cancelled" and m.scheduled_initial_message is None
    assert "mission_cancelled" in env.events(mid)
    env.clock[0] = START_UTC + timedelta(days=2)
    env.scheduler.run_once()
    assert env.sent_out == []
    assert _get(env, mid).status == "closed"


def test_pause_and_resume_scheduled_mission(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "paused"}, profile="admin")
    env.clock[0] = START_UTC + timedelta(hours=1)
    env.scheduler.run_once()
    assert _get(env, mid).status == "paused" and env.sent_out == []
    # Still paused after start passed: resume activates (catch-up on resume).
    env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": mid, "status": "active"}, profile="admin")
    assert len(env.sent_out) == 1

    env.clock[0] = T0
    env2_mid = _create(env, target_chat_id="contact-2", start_at=START, mode="auto")["mission_id"]
    env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": env2_mid, "status": "paused"}, profile="admin")
    env.tools.call(UPDATE_MISSION_STATUS, {"mission_id": env2_mid, "status": "active"}, profile="admin")
    assert _get(env, env2_mid).status == "scheduled"


# --- inbound while scheduled --------------------------------------------------


def test_inbound_while_scheduled_records_and_notifies_without_evaluation(tmp_path):
    env = Env(tmp_path, [T0])
    mid = _create(env, start_at=START, initial_message=OPENING, mode="auto")["mission_id"]
    payload = {"chat_id": "contact-sched", "text": "Hi, who is this?", "message_id": "in-1"}
    result = env.engine.handle_inbound(payload)
    assert result["status"] == "recorded" and result["reason"] == "mission_scheduled"
    dup = env.engine.handle_inbound(payload)
    assert dup["reason"] == "duplicate_message"
    m = _get(env, mid)
    assert m.status == "scheduled"
    assert [h.text for h in m.history if h.role == "contact"] == ["Hi, who is this?"]
    assert env.evaluator.calls == []
    assert env.sent_out == []
    assert len(env.telegram.sent) == 1
    note = env.telegram.sent[0]
    assert note["thread_id"] == 9
    assert "antes do início agendado" in note["text"] and "Hi, who is this?" in note["text"]
    assert "inbound_while_scheduled" in env.events(mid)

    # Activation still happens at start_at and does not evaluate the earlier message.
    env.clock[0] = START_UTC
    env.scheduler.run_once()
    assert len(env.sent_out) == 1
    assert env.evaluator.calls == []


# --- uniqueness ---------------------------------------------------------------


def test_scheduled_mission_counts_for_one_open_mission_per_chat(tmp_path):
    env = Env(tmp_path, [T0])
    _create(env, start_at=START)
    with pytest.raises(ChannelToolError) as exc:
        _create(env)
    assert exc.value.reason == "active_mission_exists"
    with pytest.raises(ChannelToolError):
        _create(env, start_at="2027-01-14T12:00:00Z")


# --- docs ---------------------------------------------------------------------


def test_admin_soul_requires_start_at_instead_of_cron():
    repo_root = Path(__file__).resolve().parents[3]
    soul = (repo_root / "docker/hermes/templates/admin/SOUL.md").read_text(encoding="utf-8")
    section = soul.split("## Conversation missions", 1)[1]
    assert "start_at" in section
    assert "NEVER create a Hermes cron job" in section
