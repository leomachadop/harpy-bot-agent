"""Tests for Fix 2: Hermes command approvals relayed to Telegram."""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import httpx

from worker.approvals import (
    ApprovalBroker,
    ApprovalCallbackPoller,
    ApprovalRequest,
    allowed_telegram_choices,
    extract_approval_requests,
    format_approval_message,
)
from worker.hermes import HermesClient
from worker.payload import CallbackQueryContext, IncomingMessage
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter


class _FakeTelegram:
    def __init__(self) -> None:
        self.formatted: list[dict[str, Any]] = []
        self.messages: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.cleared: list[tuple[int, int]] = []
        self._next_msg_id = 500

    def send_chat_action(self, chat_id: int, action: str, *, message_thread_id: int | None = None) -> None:
        pass

    def send_message(self, chat_id: int, text: str, **kwargs: Any) -> None:
        self.messages.append({"chat_id": chat_id, "text": text, **kwargs})

    def send_formatted_message(
        self,
        chat_id: int,
        html_text: str,
        *,
        plain_fallback: str = "",
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        self._next_msg_id += 1
        self.formatted.append(
            {
                "message_id": self._next_msg_id,
                "chat_id": chat_id,
                "html": html_text,
                "plain": plain_fallback,
                "message_thread_id": message_thread_id,
                "reply_markup": reply_markup,
            }
        )
        return self._next_msg_id

    def answer_callback_query(self, cb_id: str, text: str, *, show_alert: bool = False) -> None:
        self.answers.append({"cb_id": cb_id, "text": text, "show_alert": show_alert})

    def edit_message_reply_markup(self, chat_id: int, message_id: int, *, reply_markup: Any = None) -> None:
        self.cleared.append((chat_id, message_id))


class _FakeSQS:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.queued: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.visibility_changes: list[tuple[str, int]] = []

    def push(self, msg: dict[str, Any]) -> None:
        with self._lock:
            self.queued.append(msg)

    def receive_message(self, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            if not self.queued:
                return {"Messages": []}
            batch = list(self.queued)
            self.queued.clear()
            return {"Messages": batch}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        with self._lock:
            self.deleted.append(ReceiptHandle)

    def change_message_visibility(
        self, *, QueueUrl: str, ReceiptHandle: str, VisibilityTimeout: int
    ) -> None:
        with self._lock:
            self.visibility_changes.append((ReceiptHandle, VisibilityTimeout))


def _cb_incoming(
    *,
    data: str,
    user_id: int = 1001,
    chat_id: int = -100999,
    thread_id: int | None = 42,
    cb_id: str = "cb-1",
    message_id: int = 501,
) -> IncomingMessage:
    return IncomingMessage(
        profile="admin",
        chat_id=chat_id,
        chat_type="supergroup",
        from_id=user_id,
        telegram_user_id=user_id,
        message_id=message_id,
        text="",
        raw_update={},
        message_thread_id=thread_id,
        callback_query=CallbackQueryContext(
            callback_query_id=cb_id,
            data=data,
            message_id=message_id,
        ),
    )


def test_extract_approval_requests_and_safe_choices():
    payload = {
        "run_id": "run_abc123",
        "status": "waiting_for_approval",
        "execution_generation": 3,
        "pending_controls": [
            {
                "kind": "approval",
                "prompt_id": "prm_999",
                "boundary": "terminal",
                "choices": ["once", "deny", "session", "always"],
                "command": "sqlite3 /data/wa.db 'select 1'",
                "description": "Read WhatsApp history",
                "why": "Needs approval to access sqlite",
                "remaining_s": 90,
            }
        ],
    }
    reqs = extract_approval_requests("run_abc123", payload, now_monotonic=100.0)
    assert len(reqs) == 1
    req = reqs[0]
    assert req.prompt_id == "prm_999"
    assert req.execution_generation == 3
    assert req.remaining_s == 90.0
    assert req.deadline_monotonic == 190.0
    assert allowed_telegram_choices(req.choices) == ("once", "session", "deny")
    assert "always" not in allowed_telegram_choices(req.choices)


def test_format_approval_message_pt_br_escapes_truncates_and_hides_ids():
    long_cmd = "echo <script>alert(1)</script> & " + ("x" * 700)
    req = ApprovalRequest(
        run_id="run_secret_id_123",
        prompt_id="prompt_secret_id_456",
        execution_generation=2,
        command=long_cmd,
        why="Command touches <sensitive> & external DB",
        choices=("once", "session", "always", "deny"),
        remaining_s=45.0,
    )
    html_text, plain_text, markup = format_approval_message(
        req, token="tok123", language="pt-BR"
    )
    assert "Aprovação de comando" in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "…" in html_text
    assert "run_secret_id_123" not in html_text
    assert "prompt_secret_id_456" not in html_text
    assert "run_secret_id_123" not in plain_text
    assert "prompt_secret_id_456" not in plain_text

    flat_buttons = [btn for row in markup["inline_keyboard"] for btn in row]
    cb_datas = [btn["callback_data"] for btn in flat_buttons]
    assert cb_datas == ["ha:tok123:once", "ha:tok123:session", "ha:tok123:deny"]
    assert all("always" not in d for d in cb_datas)


def test_broker_owner_only_and_choice_resolution():
    resolved_calls: list[dict[str, Any]] = []

    class _Client:
        def respond_approval(self, **kwargs: Any) -> bool:
            resolved_calls.append(kwargs)
            return True

    broker = ApprovalBroker()
    tg = _FakeTelegram()
    req = ApprovalRequest(
        run_id="run_1",
        prompt_id="prm_1",
        execution_generation=7,
        command="ls -la",
        choices=("once", "deny"),
        remaining_s=60.0,
    )
    token = broker.notify(
        req,
        client=_Client(),
        profile="admin",
        chat_id=-100999,
        message_thread_id=42,
        owner_user_id=1001,
        telegram=tg,
        language="pt-BR",
    )

    # Non-owner cannot approve
    res_unauth = broker.handle_callback(
        _cb_incoming(data=f"ha:{token}:once", user_id=2002),
        telegram=tg,
        language="pt-BR",
    )
    assert res_unauth == "unauthorized"
    assert resolved_calls == []
    assert tg.answers[-1]["show_alert"] is True
    assert broker.has_pending("run_1") is True

    # Crafted 'always' choice is rejected
    res_bad = broker.handle_callback(
        _cb_incoming(data=f"ha:{token}:always", user_id=1001),
        telegram=tg,
        language="pt-BR",
    )
    assert res_bad == "invalid"
    assert resolved_calls == []

    # Owner approves once
    res_ok = broker.handle_callback(
        _cb_incoming(data=f"ha:{token}:once", user_id=1001),
        telegram=tg,
        language="pt-BR",
    )
    assert res_ok == "resolved"
    assert resolved_calls == [
        {
            "run_id": "run_1",
            "request_id": "prm_1",
            "execution_generation": 7,
            "choice": "once",
        }
    ]
    assert broker.has_pending("run_1") is False
    assert tg.cleared == [(-100999, 501)]

    # Duplicate click returns expired cleanly
    res_dup = broker.handle_callback(
        _cb_incoming(data=f"ha:{token}:once", user_id=1001),
        telegram=tg,
        language="pt-BR",
    )
    assert res_dup == "expired"


def test_end_to_end_approval_wait_does_not_timeout_and_side_poller_defers_other_messages(tmp_path):
    """While a turn waits for approval, side-poller handles ha:... and defers unrelated SQS messages."""
    state = {"approved": False, "approval_body": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            return httpx.Response(202, json={"run_id": "run_e2e_1"})
        if request.method == "POST" and request.url.path.endswith("/v1/runs/run_e2e_1/approval"):
            state["approval_body"] = json.loads(request.content.decode("utf-8"))
            state["approved"] = True
            return httpx.Response(200, json={"run_id": "run_e2e_1", "resolved": 1})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_e2e_1"):
            if not state["approved"]:
                return httpx.Response(
                    200,
                    json={
                        "run_id": "run_e2e_1",
                        "status": "waiting_for_approval",
                        "execution_generation": 4,
                        "pending_controls": [
                            {
                                "kind": "approval",
                                "prompt_id": "prm_e2e",
                                "command": "sqlite3 /data/wa.db 'select count(*) from messages'",
                                "why": "Inspect message count",
                                "choices": ["once", "deny"],
                                "remaining_s": 30,
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={"run_id": "run_e2e_1", "status": "completed", "output": "Done!"},
            )
        return httpx.Response(404)

    # Deliberately short timeout (0.05s) — approval wait (~0.15s) must NOT cause a timeout!
    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        timeout_seconds=0.05,
        poll_interval_seconds=0.01,
        transport=httpx.MockTransport(handler),
    )
    sqs = _FakeSQS()
    tg = _FakeTelegram()

    class _Settings:
        sqs_queue_url = "https://sqs.example/queue"
        sqs_visibility_heartbeat_seconds = 60.0
        sqs_processing_visibility_seconds = 360
        sqs_retry_delay_seconds = 15
        max_message_attempts = 3
        typing_interval_seconds = 0.0
        workspaces_root = str(tmp_path / "workspaces")
        session_state_path = str(tmp_path / "sessions.json")
        missions_notification_language = "pt-BR"

    router = ProfileRouter(
        {"admin": client, "guest": client, "casa": client, "partner": client}
    )
    processor = MessageProcessor(_Settings(), sqs, tg, router)

    # Push an unrelated user message + the approval callback once the card is sent.
    def _simulate_user_click() -> None:
        deadline = time.monotonic() + 2.0
        while not tg.formatted and time.monotonic() < deadline:
            time.sleep(0.01)
        assert tg.formatted, "approval card was never sent"
        time.sleep(0.12)  # longer than client timeout_seconds=0.05!
        cb_data = tg.formatted[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
        sqs.push(
            {
                "MessageId": "m-other",
                "ReceiptHandle": "rh-other",
                "Body": json.dumps(
                    {
                        "v": 1,
                        "profile": "admin",
                        "chat_id": -100999,
                        "chat_type": "supergroup",
                        "from_id": 1001,
                        "telegram_user_id": 1001,
                        "message_id": 11,
                        "text": "another message", "raw_update": {},
                    }
                ),
            }
        )
        sqs.push(
            {
                "MessageId": "m-cb",
                "ReceiptHandle": "rh-cb",
                "Body": json.dumps(
                    {
                        "v": 1,
                        "profile": "admin",
                        "chat_id": -100999,
                        "chat_type": "supergroup",
                        "from_id": 1001,
                        "telegram_user_id": 1001,
                        "message_id": 501,
                        "message_thread_id": 42,
                        "text": "", "raw_update": {},
                        "callback_query": {
                            "callback_query_id": "cb-e2e",
                            "data": cb_data,
                            "message_id": 501,
                        },
                    }
                ),
            }
        )

    clicker = threading.Thread(target=_simulate_user_click, daemon=True)
    clicker.start()
    outcome = processor.handle_message(
        {
            "MessageId": "m-turn",
            "ReceiptHandle": "rh-turn",
            "Body": json.dumps(
                {
                    "v": 1,
                    "profile": "admin",
                    "chat_id": -100999,
                    "chat_type": "supergroup",
                    "from_id": 1001,
                    "telegram_user_id": 1001,
                    "message_id": 10,
                    "message_thread_id": 42,
                    "text": "check whatsapp", "raw_update": {},
                }
            ),
        }
    )
    clicker.join(timeout=2.0)
    client.close()

    assert outcome == "replied"
    assert state["approval_body"] == {
        "request_id": "prm_e2e",
        "execution_generation": 4,
        "choice": "once",
    }
    assert tg.messages[-1]["text"] == "Done!"
    assert "rh-cb" in sqs.deleted
    assert "rh-other" not in sqs.deleted
    assert ("rh-other", 0) in sqs.visibility_changes


def test_approval_deadline_auto_denies_and_turn_continues():
    denied_bodies: list[dict[str, Any]] = []
    expired_events: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            return httpx.Response(202, json={"run_id": "run_exp"})
        if request.method == "POST" and request.url.path.endswith("/v1/runs/run_exp/approval"):
            denied_bodies.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"resolved": 1})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_exp"):
            if not denied_bodies:
                return httpx.Response(
                    200,
                    json={
                        "run_id": "run_exp",
                        "status": "waiting_for_approval",
                        "execution_generation": 2,
                        "pending_controls": [
                            {
                                "kind": "approval",
                                "prompt_id": "prm_exp",
                                "command": "rm -rf /tmp/x",
                                "choices": ["once", "deny"],
                                "remaining_s": 5,
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "run_id": "run_exp",
                    "status": "completed",
                    "output": "Command was denied, continuing safely.",
                },
            )
        return httpx.Response(404)

    # Monkeypatch deadline via on_approval mutating monotonic or short deadline_at:
    # Use a custom monotonic clock via unittest.mock.patch.
    from unittest.mock import patch

    clock = [1000.0]

    def fake_monotonic() -> float:
        clock[0] += 3.0
        return clock[0]

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        timeout_seconds=10.0,
        poll_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    with patch("worker.hermes.time.monotonic", side_effect=fake_monotonic):
        reply = client.chat(
            text="do thing",
            session_id="s1",
            session_key="k1",
            on_approval=lambda req: None,
            on_approval_expired=lambda req: expired_events.append(req.prompt_id),
        )
    client.close()

    assert reply == "Command was denied, continuing safely."
    assert denied_bodies == [
        {"request_id": "prm_exp", "execution_generation": 2, "choice": "deny"}
    ]
    assert expired_events == ["prm_exp"]


def test_non_interactive_approval_auto_denies_immediately():
    denied: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            return httpx.Response(202, json={"run_id": "run_bg"})
        if request.method == "POST" and request.url.path.endswith("/v1/runs/run_bg/approval"):
            denied.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"resolved": 1})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_bg"):
            if not denied:
                return httpx.Response(
                    200,
                    json={
                        "run_id": "run_bg",
                        "status": "waiting_for_approval",
                        "execution_generation": 1,
                        "pending_controls": [
                            {"kind": "approval", "prompt_id": "prm_bg", "command": "id"}
                        ],
                    },
                )
            return httpx.Response(200, json={"status": "completed", "output": "ok"})
        return httpx.Response(404)

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        poll_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    assert client.chat(text="bg", session_id="s", session_key="k") == "ok"
    client.close()
    assert denied == [{"request_id": "prm_bg", "execution_generation": 1, "choice": "deny"}]
