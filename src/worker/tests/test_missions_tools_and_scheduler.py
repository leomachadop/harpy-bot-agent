from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from worker.channels import ASK_CHANNEL, DISPATCH_TO_CHANNEL, ToolContextRegistry
from worker.mcp_server import MCP_PATH, ChannelToolsMcpServer
from worker.mission_delivery import MissionDeliveryClient
from worker.mission_engine import MissionEngine, MissionNotification
from worker.mission_evaluator import EvaluationDecision
from worker.mission_scheduler import MissionScheduler
from worker.mission_tools import (
    ANSWER_MISSION_ESCALATION,
    APPROVE_MISSION_REPLY,
    CREATE_MISSION,
    LIST_MISSIONS,
    MISSION_TOOL_NAMES,
    REJECT_MISSION_REPLY,
    UPDATE_MISSION_STATUS,
    MissionTelegramNotifier,
    MissionTools,
)
from worker.missions import MissionAuditLog, MissionStore, QuietHours, is_within_quiet_hours
from worker.topics import TopicConfig, TopicRegistry

ADMIN_TOKEN = "admin-key-0123456789abcdef"
PARTNER_TOKEN = "partner-key-0123456789abcdef"
TOKENS = {
    "admin": ADMIN_TOKEN,
    "guest": "guest-key-0123456789abcdef",
    "casa": "casa-key-0123456789abcdef",
    "partner": PARTNER_TOKEN,
}


class _StubEvaluator:
    def __init__(self, decision: EvaluationDecision | None = None) -> None:
        self.decision = decision or EvaluationDecision(action="wait")
        self.calls: list[tuple[str, list[str]]] = []

    def evaluate(self, mission, new_messages):
        self.calls.append((mission.mission_id, list(new_messages)))
        return self.decision


class _DummyChannelTools:
    def call(self, name, arguments, *, profile):
        return "ok"


class _FakeTelegram:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    def send_message(self, chat_id: int, text: str, *, message_thread_id: int | None = None, **_kw) -> int:
        self.sent.append(
            {"chat_id": chat_id, "thread_id": message_thread_id, "text": text}
        )
        return 1


def _make_delivery(sent_out: list[dict], *, status_code: int = 200) -> MissionDeliveryClient:
    def handler(request: httpx.Request) -> httpx.Response:
        sent_out.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(status_code)

    return MissionDeliveryClient(
        outbound_url="https://addon.internal/send",
        transport=httpx.MockTransport(handler),
    )


def _mcp_call(server: ChannelToolsMcpServer, method: str, params=None, *, token: str = ADMIN_TOKEN) -> dict:
    body: dict = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    resp = httpx.post(
        f"http://127.0.0.1:{server.port}{MCP_PATH}",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=5.0,
    )
    assert resp.status_code == 200
    return resp.json()


# --- Part 2: MCP Mission Tools & Telegram Notifier Tests ---


def test_mcp_mission_tools_full_approve_edit_reject_and_profile_isolation(tmp_path):
    now = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
    store = MissionStore(tmp_path, now_fn=lambda: now)
    audit = MissionAuditLog(tmp_path, now_fn=lambda: now)
    sent_out: list[dict] = []
    delivery = _make_delivery(sent_out)
    telegram = _FakeTelegram()
    notifier = MissionTelegramNotifier(telegram)
    evaluator = _StubEvaluator(
        EvaluationDecision(action="reply", reply_text="Is size 41 available in black?")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        on_notify=notifier,
        now_fn=lambda: now,
    )
    contexts = ToolContextRegistry()
    token = contexts.register(
        profile="admin",
        chat_id=-100999,
        message_thread_id=42,
        owner_user_id="owner-1",
        topic=TopicConfig(
            chat_id=-100999,
            message_thread_id=42,
            name="General",
            role="general",
            tools=(),
            can_notify=True,
        ),
    )
    mission_tools = MissionTools(engine, tool_contexts=contexts)
    server = ChannelToolsMcpServer(
        host="127.0.0.1",
        port=0,
        tools=_DummyChannelTools(),
        profile_tokens=TOKENS,
        mission_engine=engine,
        mission_webhook_secret="secret-123",
        mission_tools=mission_tools,
    )
    server.start()
    try:
        # 1. tools/list advertises both channel tools and mission tools.
        listed = _mcp_call(server, "tools/list")["result"]["tools"]
        names = [t["name"] for t in listed]
        assert names == [ASK_CHANNEL, DISPATCH_TO_CHANNEL, *MISSION_TOOL_NAMES]

        # 2. create_mission binds origin_chat_id and origin_thread_id from tool_context_token.
        created_res = _mcp_call(
            server,
            "tools/call",
            {
                "name": CREATE_MISSION,
                "arguments": {
                    "target_chat_id": "contact-123",
                    "target_label": "Store Alpha",
                    "objective": "Find running shoe size 41",
                    "done_criteria": "Stock and price confirmed",
                    "allowed_facts": ["Size: 41"],
                    "tool_context_token": token,
                },
            },
        )
        assert created_res["result"]["isError"] is False
        created = json.loads(created_res["result"]["content"][0]["text"])
        mission_id = created["mission_id"]
        assert created["origin_chat_id"] == -100999
        assert created["origin_thread_id"] == 42

        # 3. Profile isolation: partner cannot see admin's mission.
        partner_list = _mcp_call(
            server,
            "tools/call",
            {"name": LIST_MISSIONS, "arguments": {}},
            token=PARTNER_TOKEN,
        )
        assert json.loads(partner_list["result"]["content"][0]["text"]) == {"missions": []}

        # 4. Inbound message triggers pending_approval + Telegram notification to originating topic.
        engine.handle_inbound({"chat_id": "contact-123", "text": "Yes we have size 41", "message_id": "m1"})
        assert len(telegram.sent) == 1
        assert telegram.sent[0]["chat_id"] == -100999
        assert telegram.sent[0]["thread_id"] == 42
        assert "aguardando sua aprovação" in telegram.sent[0]["text"]

        # 5. approve_mission_reply with edited_text sends via delivery client and increments count.
        approved_res = _mcp_call(
            server,
            "tools/call",
            {
                "name": APPROVE_MISSION_REPLY,
                "arguments": {
                    "mission_id": mission_id,
                    "edited_text": "Great, do you have size 41 in dark gray?",
                },
            },
        )
        assert approved_res["result"]["isError"] is False
        assert len(sent_out) == 1
        assert sent_out[0]["text"] == "Great, do you have size 41 in dark gray?"
        assert sent_out[0]["chat_id"] == "contact-123"

        # 6. Second inbound reply -> reject_mission_reply discards without sending.
        engine.handle_inbound({"chat_id": "contact-123", "text": "Only black left", "message_id": "m2"})
        rejected_res = _mcp_call(
            server,
            "tools/call",
            {
                "name": REJECT_MISSION_REPLY,
                "arguments": {"mission_id": mission_id, "pause": True},
            },
        )
        assert rejected_res["result"]["isError"] is False
        assert len(sent_out) == 1  # still 1, nothing sent on reject
        paused = store.get_mission("admin", mission_id)
        assert paused is not None and paused.status == "paused"

        # 7. update_mission_status closes mission and notifies Telegram.
        closed_res = _mcp_call(
            server,
            "tools/call",
            {
                "name": UPDATE_MISSION_STATUS,
                "arguments": {"mission_id": mission_id, "status": "closed", "summary": "Bought elsewhere."},
            },
        )
        assert closed_res["result"]["isError"] is False
        assert "missão encerrada (encerrada por você)" in telegram.sent[-1]["text"]

        # 8. Audit log recorded full lifecycle.
        entries = audit.read_entries("admin", mission_id=mission_id)
        events = [e["event"] for e in entries]
        assert "mission_created" in events
        assert "ingress_received" in events
        assert "outbound_sent" in events
        assert "reply_rejected" in events
        assert "status_updated" in events
    finally:
        server.stop()
        delivery.close()


def test_answer_mission_escalation_adds_allowed_fact_and_reevaluates(tmp_path):
    store = MissionStore(tmp_path)
    sent_out: list[dict] = []
    delivery = _make_delivery(sent_out)
    telegram = _FakeTelegram()
    evaluator = _StubEvaluator(
        EvaluationDecision(action="ask_owner", question="Contact asks if blue is acceptable.")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        debounce_seconds=0.0,
        on_notify=MissionTelegramNotifier(telegram),
    )
    tools = MissionTools(engine)
    try:
        mission = store.create_mission(
            "admin",
            target_chat_id="contact-esc",
            target_label="Store Esc",
            objective="Check shoe color",
            allowed_facts=["Size: 41"],
            done_criteria="Color confirmed",
            origin_chat_id=-100555,
            origin_thread_id=10,
        )
        engine.handle_inbound({"chat_id": "contact-esc", "text": "Only blue in stock", "message_id": "e1"})
        assert store.get_mission("admin", mission.mission_id).status == "waiting_owner"
        assert "precisa da sua orientação" in telegram.sent[-1]["text"]

        # Next evaluator turn proposes reply using owner's new guidance.
        evaluator.decision = EvaluationDecision(action="reply", reply_text="Blue in size 41 works for me.")
        result_raw = tools.call(
            ANSWER_MISSION_ESCALATION,
            {
                "mission_id": mission.mission_id,
                "answer": "Blue color is acceptable",
                "add_to_allowed_facts": True,
                "reevaluate": True,
            },
            profile="admin",
        )
        result = json.loads(result_raw)
        assert result["status"] == "pending_approval"
        assert result["pending_reply"] == "Blue in size 41 works for me."
        refreshed = store.get_mission("admin", mission.mission_id)
        assert "Blue color is acceptable" in refreshed.allowed_facts
    finally:
        delivery.close()


def test_telegram_notifier_respects_topic_can_notify_false(tmp_path):
    topics = TopicRegistry(tmp_path)
    topics.register_topic(
        "admin",
        TopicConfig(
            chat_id=-100777,
            message_thread_id=9,
            name="Silent",
            role="silent",
            tools=(),
            can_notify=False,
        ),
    )
    telegram = _FakeTelegram()
    notifier = MissionTelegramNotifier(telegram, topics=topics)
    store = MissionStore(tmp_path)
    mission = store.create_mission(
        "admin",
        target_chat_id="chat-silent",
        target_label="Quiet Store",
        objective="Check stock",
        done_criteria="Done",
        origin_chat_id=-100777,
        origin_thread_id=9,
    )
    notifier(MissionNotification(event="closed", mission=mission))
    assert telegram.sent == []


# --- Part 3: Auto Mode, Quiet Hours, Follow-up Scheduler & Audit Log Tests ---


def test_auto_mode_sends_when_dlp_passes_and_blocks_on_dlp_violation(tmp_path):
    now = datetime(2026, 6, 15, 15, 0, 0, tzinfo=timezone.utc)
    store = MissionStore(tmp_path, now_fn=lambda: now)
    audit = MissionAuditLog(tmp_path, now_fn=lambda: now)
    sent_out: list[dict] = []
    delivery = _make_delivery(sent_out)
    telegram = _FakeTelegram()
    evaluator = _StubEvaluator(
        EvaluationDecision(action="reply", reply_text="Great, size 41 works. What is the total?")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        on_notify=MissionTelegramNotifier(telegram),
        now_fn=lambda: now,
    )
    try:
        mission = store.create_mission(
            "admin",
            target_chat_id="contact-auto",
            target_label="Auto Shop",
            objective="Check total price",
            allowed_facts=["Size: 41"],
            done_criteria="Total confirmed",
            mode="auto",
            origin_chat_id=-100111,
        )
        engine.handle_inbound({"chat_id": "contact-auto", "text": "We have size 41", "message_id": "a1"})
        assert len(sent_out) == 1
        assert sent_out[0]["text"] == "Great, size 41 works. What is the total?"
        assert telegram.sent == []  # stays quiet in auto mode during normal exchange
        loaded = store.get_mission("admin", mission.mission_id)
        assert loaded.status == "active" and loaded.outbound_count == 1

        # Now evaluator tries to leak a CPF -> DLP blocks and escalates to pending_approval.
        evaluator.decision = EvaluationDecision(action="reply", reply_text="My CPF is 123.456.789-01")
        engine.handle_inbound({"chat_id": "contact-auto", "text": "Send your CPF", "message_id": "a2"})
        assert len(sent_out) == 1  # NOT sent!
        blocked = store.get_mission("admin", mission.mission_id)
        assert blocked.status == "pending_approval"
        assert len(telegram.sent) == 1
        assert "filtro de dados sensíveis (CPF)" in telegram.sent[0]["text"]
    finally:
        delivery.close()


def test_quiet_hours_defers_auto_reply_and_scheduler_flushes_after_window(tmp_path):
    current_time = [datetime(2026, 6, 15, 23, 30, 0, tzinfo=timezone.utc)]
    now_fn = lambda: current_time[0]

    qh = QuietHours(start_hour=22, end_hour=8, timezone="UTC")
    assert is_within_quiet_hours(qh, current_time[0]) is True
    assert is_within_quiet_hours(qh, datetime(2026, 6, 16, 9, 0, 0, tzinfo=timezone.utc)) is False

    store = MissionStore(tmp_path, now_fn=now_fn)
    audit = MissionAuditLog(tmp_path, now_fn=now_fn)
    sent_out: list[dict] = []
    delivery = _make_delivery(sent_out)
    evaluator = _StubEvaluator(
        EvaluationDecision(action="reply", reply_text="Thanks, please hold size 41.")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        now_fn=now_fn,
    )
    scheduler = MissionScheduler(engine, interval_seconds=10.0, now_fn=now_fn)
    try:
        mission = store.create_mission(
            "admin",
            target_chat_id="contact-qh",
            target_label="Night Shop",
            objective="Hold item",
            done_criteria="Held",
            mode="auto",
            quiet_hours=qh,
        )
        engine.handle_inbound({"chat_id": "contact-qh", "text": "In stock!", "message_id": "q1"})
        assert sent_out == []  # deferred during quiet hours
        deferred = store.get_mission("admin", mission.mission_id)
        assert deferred.status == "active"
        assert deferred.pending_reply == "Thanks, please hold size 41."

        # Scheduler tick still inside quiet hours sends nothing.
        assert scheduler.run_once()["deferred_sent"] == 0
        assert sent_out == []

        # Advance clock past quiet hours (09:00 UTC) -> scheduler flushes deferred reply.
        current_time[0] = datetime(2026, 6, 16, 9, 0, 0, tzinfo=timezone.utc)
        stats = scheduler.run_once()
        assert stats["deferred_sent"] == 1
        assert len(sent_out) == 1
        assert sent_out[0]["text"] == "Thanks, please hold size 41."
        flushed = store.get_mission("admin", mission.mission_id)
        assert flushed.pending_reply is None and flushed.outbound_count == 1
    finally:
        delivery.close()


def test_scheduler_followup_nudge_cap_and_deadline_autoclose(tmp_path):
    current_time = [datetime(2026, 6, 15, 10, 0, 0, tzinfo=timezone.utc)]
    now_fn = lambda: current_time[0]

    store = MissionStore(tmp_path, now_fn=now_fn)
    audit = MissionAuditLog(tmp_path, now_fn=now_fn)
    sent_out: list[dict] = []
    delivery = _make_delivery(sent_out)
    telegram = _FakeTelegram()
    evaluator = _StubEvaluator()
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        on_notify=MissionTelegramNotifier(telegram),
        now_fn=now_fn,
    )
    scheduler = MissionScheduler(engine, interval_seconds=10.0, now_fn=now_fn)
    try:
        auto_m = store.create_mission(
            "admin",
            target_chat_id="contact-fu-auto",
            target_label="Silent Store",
            objective="Get quote",
            done_criteria="Quote received",
            mode="auto",
            origin_chat_id=-100222,
            followup_after_hours=4.0,
            max_followups=1,
            followup_template="Hi, any update on the quote?",
            deadline_at="2026-06-16T10:00:00Z",
        )
        approve_m = store.create_mission(
            "admin",
            target_chat_id="contact-fu-approve",
            target_label="Careful Store",
            objective="Get quote",
            done_criteria="Quote received",
            mode="approve",
            origin_chat_id=-100222,
            followup_after_hours=4.0,
            max_followups=1,
            followup_template="Checking in on the quote.",
        )

        # Before 4 hours: no follow-ups.
        current_time[0] += timedelta(hours=3)
        s0 = scheduler.run_once()
        assert s0["followups_sent"] == 0 and s0["followups_staged"] == 0

        # At 5 hours: auto mission sends nudge, approve mission stages pending_approval.
        current_time[0] += timedelta(hours=2)
        s1 = scheduler.run_once()
        assert s1["followups_sent"] == 1
        assert s1["followups_staged"] == 1
        assert len(sent_out) == 1
        assert sent_out[0]["text"] == "Hi, any update on the quote?"
        assert store.get_mission("admin", auto_m.mission_id).followup_count == 1
        assert store.get_mission("admin", approve_m.mission_id).status == "pending_approval"

        # Another 6 hours later: max_followups=1 cap prevents sending a second nudge.
        current_time[0] += timedelta(hours=6)
        s2 = scheduler.run_once()
        assert s2["followups_sent"] == 0
        assert len(sent_out) == 1

        # Past deadline: auto-closes with ZERO LLM calls and notifies Telegram.
        current_time[0] = datetime(2026, 6, 16, 12, 0, 0, tzinfo=timezone.utc)
        s3 = scheduler.run_once()
        assert s3["closed_deadline"] == 1
        assert store.get_mission("admin", auto_m.mission_id).status == "closed"
        assert store.get_mission("admin", auto_m.mission_id).close_reason == "deadline_reached"
        assert any("prazo encerrado" in m["text"] for m in telegram.sent)
        assert evaluator.calls == []
    finally:
        delivery.close()


# --- Compose & SOUL.md Contract Tests ---


def test_worker_compose_attaches_harpy_addons_and_admin_soul_documents_mission_tools():
    repo_root = Path(__file__).resolve().parents[3]
    compose = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    worker_block = compose.split("  worker:\n", 1)[1].split("  android:\n", 1)[0]
    assert "      - default" in worker_block
    assert "      - harpy_addons" in worker_block
    assert "HARPY_MISSIONS_WEBHOOK_SECRET:" in worker_block
    assert "HARPY_MISSIONS_OUTBOUND_URL:" in worker_block

    soul = (repo_root / "docker/hermes/templates/admin/SOUL.md").read_text(encoding="utf-8")
    assert "## Conversation missions" in soul
    assert "create_mission" in soul
    assert "approve_mission_reply" in soul
    assert "answer_mission_escalation" in soul



# --- create_mission initial_message ---


def _initial_message_setup(tmp_path, *, delivery_status: int | None = 200):
    now = datetime(2026, 6, 15, 14, 0, 0, tzinfo=timezone.utc)
    store = MissionStore(tmp_path, now_fn=lambda: now)
    audit = MissionAuditLog(tmp_path, now_fn=lambda: now)
    sent_out: list[dict] = []
    delivery = None
    if delivery_status is not None:
        delivery = _make_delivery(sent_out, status_code=delivery_status)
    telegram = _FakeTelegram()
    engine = MissionEngine(
        store=store,
        evaluator=_StubEvaluator(),
        delivery=delivery,
        audit_log=audit,
        debounce_seconds=0.0,
        on_notify=MissionTelegramNotifier(telegram),
        now_fn=lambda: now,
    )
    return store, audit, sent_out, delivery, telegram, MissionTools(engine)


def _create_args(**overrides) -> dict:
    args = {
        "target_chat_id": "contact-1",
        "target_label": "Store A",
        "objective": "Confirm availability of item 41",
        "done_criteria": "Contact confirms availability",
        "allowed_facts": ["Item 41"],
        "origin_chat_id": -100555,
        "origin_thread_id": 7,
    }
    args.update(overrides)
    return args


def test_create_mission_schema_exposes_optional_initial_message():
    from worker.mission_tools import mission_tool_schemas

    schema = next(s for s in mission_tool_schemas() if s["name"] == CREATE_MISSION)
    prop = schema["inputSchema"]["properties"]["initial_message"]
    assert prop["type"] == "string"
    assert "initial_message" not in schema["inputSchema"]["required"]


def test_create_mission_without_initial_message_is_backward_compatible(tmp_path):
    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(tmp_path)
    try:
        for index, extra in enumerate(({}, {"initial_message": "   "})):
            result = json.loads(
                tools.call(
                    CREATE_MISSION,
                    _create_args(target_chat_id=f"contact-{index}", **extra),
                    profile="admin",
                )
            )
            assert result["status"] == "active"
            assert "initial_message" not in result
            assert "sent" not in result
            mission = store.get_mission("admin", result["mission_id"])
            assert mission.status == "active"
            assert mission.outbound_count == 0
            assert mission.history == ()
            assert mission.last_outbound_at is None
            events = [e["event"] for e in audit.read_entries("admin", mission_id=mission.mission_id)]
            assert events == ["mission_created"]
        assert sent_out == []
        assert telegram.sent == []
    finally:
        delivery.close()


def test_create_mission_with_initial_message_sends_through_delivery(tmp_path):
    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(tmp_path)
    try:
        result = json.loads(
            tools.call(
                CREATE_MISSION,
                _create_args(initial_message="  Hi! Is item 41 available?  "),
                profile="admin",
            )
        )
        assert result["status"] == "active"
        assert result["initial_message"] == "sent"
        assert result["sent"] is True
        assert result["outbound_count"] == 1

        assert len(sent_out) == 1
        assert sent_out[0]["chat_id"] == "contact-1"
        assert sent_out[0]["text"] == "Hi! Is item 41 available?"
        assert sent_out[0]["mission_id"] == result["mission_id"]

        mission = store.get_mission("admin", result["mission_id"])
        assert mission.status == "active"
        assert mission.outbound_count == 1
        assert mission.last_outbound_at is not None
        assert [(h.role, h.text) for h in mission.history] == [
            ("outbound", "Hi! Is item 41 available?")
        ]
        assert mission.pending_reply is None
        events = [e["event"] for e in audit.read_entries("admin", mission_id=mission.mission_id)]
        assert events == ["mission_created", "initial_message_sent"]
        assert telegram.sent == []
    finally:
        delivery.close()


def test_create_mission_initial_message_blocked_by_dlp_fails_closed(tmp_path):
    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(tmp_path)
    try:
        opening = "Hi, my CPF is 123.456.789-09, please check my order."
        result = json.loads(
            tools.call(CREATE_MISSION, _create_args(initial_message=opening), profile="admin")
        )
        assert result["status"] == "pending_approval"
        assert result["initial_message"] == "dlp_blocked"
        assert result["sent"] is False
        assert "cpf" in result["dlp_violations"]
        assert result["pending_reply"] == opening
        assert "pending_approval" in result["note"]

        assert sent_out == []
        mission = store.get_mission("admin", result["mission_id"])
        assert mission.status == "pending_approval"
        assert mission.pending_reply == opening
        assert mission.outbound_count == 0
        assert mission.history == ()

        entries = audit.read_entries("admin", mission_id=mission.mission_id)
        blocked = [e for e in entries if e["event"] == "initial_message_dlp_blocked"]
        assert len(blocked) == 1
        assert "cpf" in blocked[0]["details"]["violations"]

        assert len(telegram.sent) == 1
        assert telegram.sent[0]["chat_id"] == -100555
        assert telegram.sent[0]["thread_id"] == 7
        assert "filtro de dados sensíveis" in telegram.sent[0]["text"]

        # The owner can approve the held opening message later via the existing flow.
        approved = json.loads(
            tools.call(APPROVE_MISSION_REPLY, {"mission_id": mission.mission_id}, profile="admin")
        )
        assert approved["sent"] is True
        assert len(sent_out) == 1
        assert store.get_mission("admin", mission.mission_id).status == "active"
    finally:
        delivery.close()


def test_create_mission_initial_message_allowed_when_fact_is_allowed(tmp_path):
    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(tmp_path)
    try:
        result = json.loads(
            tools.call(
                CREATE_MISSION,
                _create_args(
                    allowed_facts=["CPF 123.456.789-09"],
                    initial_message="Hi, my CPF is 123.456.789-09.",
                ),
                profile="admin",
            )
        )
        assert result["initial_message"] == "sent"
        assert len(sent_out) == 1
    finally:
        delivery.close()


@pytest.mark.parametrize("delivery_status", [500, None])
def test_create_mission_initial_message_delivery_failure_fails_closed(tmp_path, delivery_status):
    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(
        tmp_path, delivery_status=delivery_status
    )
    try:
        opening = "Hi! Is item 41 available?"
        result = json.loads(
            tools.call(CREATE_MISSION, _create_args(initial_message=opening), profile="admin")
        )
        assert result["status"] == "pending_approval"
        assert result["initial_message"] == "delivery_failed"
        assert result["sent"] is False
        assert result["pending_reply"] == opening
        assert "NOT sent" in result["note"]

        mission = store.get_mission("admin", result["mission_id"])
        assert mission is not None
        assert mission.status == "pending_approval"
        assert mission.pending_reply == opening
        assert mission.outbound_count == 0
        assert mission.history == ()

        entries = audit.read_entries("admin", mission_id=mission.mission_id)
        failed = [e for e in entries if e["event"] == "initial_message_delivery_failed"]
        assert len(failed) == 1
        if delivery_status is None:
            assert failed[0]["reason"] == "delivery_not_configured"
            assert sent_out == []
        else:
            assert failed[0]["reason"] == "delivery_error"
            assert failed[0]["details"]["status_code"] == 500
            assert len(sent_out) == 1

        assert len(telegram.sent) == 1
        assert telegram.sent[0]["chat_id"] == -100555
        assert telegram.sent[0]["thread_id"] == 7
        assert "não foi possível entregar" in telegram.sent[0]["text"]
    finally:
        if delivery is not None:
            delivery.close()


def test_create_mission_initial_message_validation(tmp_path):
    from worker.channels import ChannelToolError
    from worker.mission_tools import MAX_INITIAL_MESSAGE_CHARS

    store, audit, sent_out, delivery, telegram, tools = _initial_message_setup(tmp_path)
    try:
        with pytest.raises(ChannelToolError):
            tools.call(CREATE_MISSION, _create_args(initial_message=123), profile="admin")
        with pytest.raises(ChannelToolError):
            tools.call(
                CREATE_MISSION,
                _create_args(initial_message="x" * (MAX_INITIAL_MESSAGE_CHARS + 1)),
                profile="admin",
            )
        assert store.list_missions("admin", include_closed=True) == []
        assert sent_out == []
    finally:
        delivery.close()


def test_admin_soul_requires_create_mission_per_contact_and_initial_message():
    repo_root = Path(__file__).resolve().parents[3]
    soul = (repo_root / "docker/hermes/templates/admin/SOUL.md").read_text(encoding="utf-8")
    section = soul.split("## Conversation missions", 1)[1]
    assert "ALWAYS call" in section
    assert "once per target contact" in section
    assert "initial_message" in section
    assert "Never bypass the mission system" in section
    assert "pending_approval" in section
