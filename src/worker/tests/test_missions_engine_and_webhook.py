from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import datetime, timezone

import httpx
import pytest

from worker.config import ConfigError, Settings
from worker.mcp_server import (
    MISSION_WEBHOOK_SECRET_HEADER,
    MISSIONS_WEBHOOK_PATH,
    ChannelToolsMcpServer,
)
from worker.mission_delivery import MissionDeliveryClient, MissionDeliveryError
from worker.mission_engine import MissionEngine, MissionNotification
from worker.mission_evaluator import EvaluationDecision
from worker.missions import MissionStore

WEBHOOK_SECRET = "test-mission-webhook-secret-123456"
TOKENS = {
    "admin": "admin-key-0123456789abcdef",
    "guest": "guest-key-0123456789abcdef",
    "casa": "casa-key-0123456789abcdef",
    "partner": "partner-key-0123456789abcdef",
}


class _StubEvaluator:
    def __init__(self, decision: EvaluationDecision | None = None) -> None:
        self.decision = decision or EvaluationDecision(action="wait")
        self.calls: list[tuple[str, list[str]]] = []
        self.called_event = threading.Event()

    def evaluate(self, mission, new_messages):
        self.calls.append((mission.mission_id, list(new_messages)))
        self.called_event.set()
        return self.decision


class _DummyTools:
    def call(self, name, arguments, *, profile):
        return "ok"


def _base_env() -> dict[str, str]:
    return {
        "AWS_ACCESS_KEY_ID": "test-key",
        "AWS_SECRET_ACCESS_KEY": "test-secret",
        "SQS_QUEUE_URL": "https://sqs.sa-east-1.amazonaws.com/123/queue",
        "TELEGRAM_BOT_TOKEN": "123:token",
        "HERMES_ADMIN_API_KEY": "admin-key-0123456789abcdef",
        "HERMES_GUEST_API_KEY": "guest-key-0123456789abcdef",
        "HERMES_CASA_API_KEY": "casa-key-0123456789abcdef",
        "HERMES_PARTNER_API_KEY": "partner-key-0123456789abcdef",
    }


# --- Outbound Delivery Client Tests ---


def test_delivery_client_posts_normalized_payload_and_auth_header():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True})

    client = MissionDeliveryClient(
        outbound_url="https://addon.internal/send",
        auth_header="X-Addon-Token",
        auth_value="secret-token-value",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert client.is_configured is True
        client.send_message(
            channel="messaging",
            chat_id="chat-456",
            text="Hello contact",
            mission_id="m-001",
        )
    finally:
        client.close()

    assert len(captured) == 1
    assert captured[0].headers["X-Addon-Token"] == "secret-token-value"
    assert json.loads(captured[0].content.decode("utf-8")) == {
        "channel": "messaging",
        "chat_id": "chat-456",
        "text": "Hello contact",
        "mission_id": "m-001",
    }


def test_delivery_client_errors_when_unconfigured_or_non_2xx():
    unconfigured = MissionDeliveryClient(outbound_url="")
    try:
        assert unconfigured.is_configured is False
        with pytest.raises(MissionDeliveryError):
            unconfigured.send_message(
                channel="messaging", chat_id="chat-1", text="hi", mission_id="m-1"
            )
    finally:
        unconfigured.close()

    failing = MissionDeliveryClient(
        outbound_url="https://addon.internal/send",
        transport=httpx.MockTransport(lambda _req: httpx.Response(502)),
    )
    try:
        with pytest.raises(MissionDeliveryError) as exc_info:
            failing.send_message(
                channel="messaging", chat_id="chat-1", text="hi", mission_id="m-1"
            )
        assert exc_info.value.status_code == 502
    finally:
        failing.close()


# --- Deterministic Ingress, Dedup, Limits, Debounce & Approval Tests ---


def test_ingress_drops_non_mission_from_me_groups_and_empty_with_zero_llm_calls(tmp_path):
    store = MissionStore(tmp_path)
    evaluator = _StubEvaluator()
    engine = MissionEngine(store=store, evaluator=evaluator, debounce_seconds=0.0)

    assert engine.handle_inbound(
        {"chat_id": "unknown-chat", "text": "hello", "message_id": "m1"}
    ) == {"status": "ignored", "reason": "no_active_mission"}

    assert engine.handle_inbound(
        {"event": "message", "payload": {"id": "m2", "from": "chat-1", "body": "self", "fromMe": True}}
    ) == {"status": "ignored", "reason": "from_me"}

    assert engine.handle_inbound(
        {"event": "message", "payload": {"id": "m3", "from": "group-1@g.us", "body": "hi", "fromMe": False}}
    ) == {"status": "ignored", "reason": "group_chat"}

    assert engine.handle_inbound(
        {"chat_id": "chat-1", "text": "   ", "message_id": "m4"}
    ) == {"status": "ignored", "reason": "empty_text"}

    assert engine.handle_inbound(
        {"event": "message.ack", "payload": {"id": "m5", "from": "chat-1", "body": "hi"}}
    ) == {"status": "ignored", "reason": "unsupported_event"}

    assert evaluator.calls == []


def test_message_id_dedup_and_approve_mode_pending_approval(tmp_path):
    store = MissionStore(tmp_path)
    notifications: list[MissionNotification] = []
    evaluator = _StubEvaluator(
        EvaluationDecision(action="reply", reply_text="Thanks, is size 41 available in black?")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        debounce_seconds=0.0,
        on_notify=notifications.append,
    )
    mission = store.create_mission(
        "admin",
        target_chat_id="contact-123",
        target_label="Shop One",
        objective="Find shoe size 41",
        allowed_facts=["Size: 41"],
        done_criteria="Stock confirmed",
    )

    first = engine.handle_inbound(
        {
            "event": "message",
            "payload": {
                "id": "msg-100",
                "from": "contact-123",
                "body": "Yes we have size 41",
                "fromMe": False,
                "isGroup": False,
            },
        }
    )
    assert first == {"status": "accepted", "mission_id": mission.mission_id}
    assert len(evaluator.calls) == 1

    updated = store.get_mission("admin", mission.mission_id)
    assert updated is not None
    assert updated.status == "pending_approval"
    assert updated.pending_reply == "Thanks, is size 41 available in black?"
    assert len(notifications) == 1
    assert notifications[0].event == "pending_approval"

    # Duplicate message_id is ignored with zero extra LLM calls.
    dup = engine.handle_inbound(
        {"chat_id": "contact-123", "text": "Yes we have size 41", "message_id": "msg-100"}
    )
    assert dup["reason"] == "duplicate_message"
    assert len(evaluator.calls) == 1

    # New message while pending_approval is recorded in history without double-evaluating.
    extra = engine.handle_inbound(
        {"chat_id": "contact-123", "text": "Also we close at 6pm", "message_id": "msg-101"}
    )
    assert extra["status"] == "recorded"
    assert extra["reason"] == "mission_pending_approval"
    assert len(evaluator.calls) == 1


def test_dlp_violation_forces_pending_approval_with_dlp_blocked_event(tmp_path):
    store = MissionStore(tmp_path)
    notifications: list[MissionNotification] = []
    evaluator = _StubEvaluator(
        EvaluationDecision(action="reply", reply_text="My CPF is 123.456.789-01, please confirm the purchase.")
    )
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        debounce_seconds=0.0,
        on_notify=notifications.append,
    )
    mission = store.create_mission(
        "admin",
        target_chat_id="contact-dlp",
        target_label="Shop DLP",
        objective="Check price",
        allowed_facts=["Size: 41"],
        done_criteria="Price received",
        mode="auto",
    )

    engine.handle_inbound({"chat_id": "contact-dlp", "text": "Need CPF to quote", "message_id": "m-dlp-1"})
    updated = store.get_mission("admin", mission.mission_id)
    assert updated is not None
    assert updated.status == "pending_approval"
    assert len(notifications) == 1
    assert notifications[0].event == "dlp_blocked"
    assert "cpf" in notifications[0].violations
    assert "payment_commitment" in notifications[0].violations


def test_deterministic_deadline_and_outbound_cap_close_without_llm(tmp_path):
    now = datetime(2026, 6, 20, 12, 0, 0, tzinfo=timezone.utc)
    store = MissionStore(tmp_path, now_fn=lambda: now)
    notifications: list[MissionNotification] = []
    evaluator = _StubEvaluator()
    engine = MissionEngine(
        store=store,
        evaluator=evaluator,
        debounce_seconds=0.0,
        on_notify=notifications.append,
        now_fn=lambda: now,
    )

    expired = store.create_mission(
        "admin",
        target_chat_id="contact-expired",
        target_label="Late Contact",
        objective="Check stock",
        done_criteria="Done",
        deadline_at="2026-06-19T12:00:00Z",
    )
    res1 = engine.handle_inbound({"chat_id": "contact-expired", "text": "Hi", "message_id": "e1"})
    assert res1 == {"status": "closed", "reason": "deadline_reached", "mission_id": expired.mission_id}

    capped = store.create_mission(
        "admin",
        target_chat_id="contact-capped",
        target_label="Chatty Contact",
        objective="Check stock",
        done_criteria="Done",
        max_outbound_messages=2,
    )
    store.update_mission("admin", capped.mission_id, lambda m: replace(m, outbound_count=2))
    res2 = engine.handle_inbound({"chat_id": "contact-capped", "text": "Still here", "message_id": "c1"})
    assert res2 == {"status": "closed", "reason": "max_outbound_reached", "mission_id": capped.mission_id}

    assert evaluator.calls == []
    assert len(notifications) == 2
    assert all(n.event == "closed" for n in notifications)


def test_debounce_batches_burst_messages_into_single_evaluation(tmp_path):
    store = MissionStore(tmp_path)
    evaluator = _StubEvaluator(EvaluationDecision(action="ask_owner", question="Confirm color?"))
    engine = MissionEngine(store=store, evaluator=evaluator, debounce_seconds=0.12)
    try:
        mission = store.create_mission(
            "admin",
            target_chat_id="contact-burst",
            target_label="Burst Contact",
            objective="Check options",
            done_criteria="Options confirmed",
        )
        engine.handle_inbound({"chat_id": "contact-burst", "text": "Hi!", "message_id": "b1"})
        time.sleep(0.03)
        engine.handle_inbound({"chat_id": "contact-burst", "text": "We have black", "message_id": "b2"})
        time.sleep(0.03)
        engine.handle_inbound({"chat_id": "contact-burst", "text": "and blue too", "message_id": "b3"})

        assert evaluator.called_event.wait(timeout=2.0) is True
        # Allow state write to finish.
        time.sleep(0.05)
        assert len(evaluator.calls) == 1
        assert evaluator.calls[0][1] == ["Hi!", "We have black", "and blue too"]
        loaded = store.get_mission("admin", mission.mission_id)
        assert loaded is not None
        assert loaded.status == "waiting_owner"
        assert loaded.pending_question == "Confirm color?"
    finally:
        engine.stop()


# --- HTTP Webhook Route Tests ---


def test_webhook_route_fails_closed_when_disabled():
    server = ChannelToolsMcpServer(
        host="127.0.0.1", port=0, tools=_DummyTools(), profile_tokens=TOKENS
    )
    server.start()
    try:
        resp = httpx.post(
            f"http://127.0.0.1:{server.port}{MISSIONS_WEBHOOK_PATH}",
            json={"chat_id": "c1", "text": "hello"},
            timeout=5.0,
        )
        assert resp.status_code == 503
        assert resp.json()["error"] == "missions_webhook_disabled"
    finally:
        server.stop()


def test_webhook_route_auth_and_end_to_end_dispatch(tmp_path):
    store = MissionStore(tmp_path)
    evaluator = _StubEvaluator(
        EvaluationDecision(action="close", close_reason="goal_met", summary="In stock at 399.")
    )
    engine = MissionEngine(store=store, evaluator=evaluator, debounce_seconds=0.0)
    mission = store.create_mission(
        "admin",
        target_chat_id="chat-http-1",
        target_label="HTTP Contact",
        objective="Check stock",
        done_criteria="Stock confirmed",
    )
    server = ChannelToolsMcpServer(
        host="127.0.0.1",
        port=0,
        tools=_DummyTools(),
        profile_tokens=TOKENS,
        mission_engine=engine,
        mission_webhook_secret=WEBHOOK_SECRET,
    )
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}{MISSIONS_WEBHOOK_PATH}"

        # Missing secret -> 401
        r_missing = httpx.post(url, json={"chat_id": "chat-http-1", "text": "hi"}, timeout=5.0)
        assert r_missing.status_code == 401

        # Wrong secret -> 401
        r_wrong = httpx.post(
            url,
            headers={MISSION_WEBHOOK_SECRET_HEADER: "wrong-secret"},
            json={"chat_id": "chat-http-1", "text": "hi"},
            timeout=5.0,
        )
        assert r_wrong.status_code == 401

        # Invalid JSON -> 400
        r_bad = httpx.post(
            url,
            headers={MISSION_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET, "Content-Type": "application/json"},
            content="{bad json",
            timeout=5.0,
        )
        assert r_bad.status_code == 400

        # Valid secret -> 200 and mission transitions to closed
        r_ok = httpx.post(
            url,
            headers={MISSION_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
            json={"chat_id": "chat-http-1", "text": "Yes, in stock at 399.", "message_id": "http-m1"},
            timeout=5.0,
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"status": "accepted", "mission_id": mission.mission_id}

        closed = store.get_mission("admin", mission.mission_id)
        assert closed is not None
        assert closed.status == "closed"
        assert closed.close_reason == "goal_met"
    finally:
        server.stop()


def test_settings_parses_optional_mission_env_vars():
    default_settings = Settings.from_env(_base_env())
    assert default_settings.missions_webhook_secret == ""
    assert default_settings.missions_debounce_seconds == 12.0
    assert default_settings.missions_default_profile == "admin"

    env = _base_env()
    env["HARPY_MISSIONS_WEBHOOK_SECRET"] = WEBHOOK_SECRET
    env["HARPY_MISSIONS_OUTBOUND_URL"] = "https://addon.internal/send"
    env["HARPY_MISSIONS_OUTBOUND_AUTH_HEADER"] = "X-Api-Key"
    env["HARPY_MISSIONS_OUTBOUND_AUTH_VALUE"] = "token-123"
    env["HARPY_MISSIONS_DEBOUNCE_SECONDS"] = "30"
    env["HARPY_MISSIONS_DEFAULT_PROFILE"] = "partner"
    configured = Settings.from_env(env)
    assert configured.missions_webhook_secret == WEBHOOK_SECRET
    assert configured.missions_outbound_url == "https://addon.internal/send"
    assert configured.missions_outbound_auth_header == "X-Api-Key"
    assert configured.missions_outbound_auth_value == "token-123"
    assert configured.missions_debounce_seconds == 30.0
    assert configured.missions_default_profile == "partner"

    bad_env = _base_env()
    bad_env["HARPY_MISSIONS_DEFAULT_PROFILE"] = "nonexistent"
    with pytest.raises(ConfigError):
        Settings.from_env(bad_env)
