"""Tests for contact notices with approval-gated reply drafts."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import httpx
import pytest

from worker.channels import ChannelToolError, ToolContextRegistry
from worker.config import ConfigError, Settings
from worker.mcp_server import (
    CONTACT_NOTICES_WEBHOOK_PATH,
    CONTACT_NOTICE_WEBHOOK_SECRET_HEADER,
    ChannelToolsMcpServer,
)
from worker.mission_delivery import MissionDeliveryClient
from worker.payload import CallbackQueryContext, IncomingMessage, ReplyContext
from worker.processor import MessageProcessor, format_reply_context
from worker.reply_drafts import (
    MAX_COPY_TEXT_CHARS,
    MAX_DRAFT_TEXT_CHARS,
    MAX_NOTICE_TEXT_CHARS,
    PROPOSE_REPLY_DRAFT,
    REPLY_DRAFT_CALLBACK_PREFIX,
    ReplyDraftsService,
    ReplyDraftsStore,
    render_reply_draft_bubble,
)
from worker.topics import TopicRegistry


REPO_ROOT = Path(__file__).resolve().parents[3]
WEBHOOK_SECRET = "contact-notice-test-secret-xyz"
ADMIN_TOKEN = "a" * 32


class FakeTelegram:
    def __init__(self) -> None:
        self._next_id = 100
        self.formatted: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.edited_markups: list[dict[str, Any]] = []
        self.sent_plain: list[dict[str, Any]] = []

    def send_formatted_message(
        self,
        chat_id: int,
        html_text: str,
        *,
        plain_fallback: str,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        self._next_id += 1
        mid = self._next_id
        self.formatted.append(
            {
                "message_id": mid,
                "chat_id": chat_id,
                "html_text": html_text,
                "plain_fallback": plain_fallback,
                "message_thread_id": message_thread_id,
                "reply_markup": reply_markup,
            }
        )
        return mid

    def send_message(
        self, chat_id: int, text: str, *, message_thread_id: int | None = None, **kwargs: Any
    ) -> int:
        self.sent_plain.append(
            {"chat_id": chat_id, "text": text, "message_thread_id": message_thread_id}
        )
        return 1

    def send_chat_action(
        self, chat_id: int, action: str, *, message_thread_id: int | None = None
    ) -> None:
        return None

    def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, *, show_alert: bool = False
    ) -> None:
        self.answers.append(
            {
                "callback_query_id": callback_query_id,
                "text": text,
                "show_alert": show_alert,
            }
        )

    def edit_message_reply_markup(
        self, chat_id: int, message_id: int, *, reply_markup: dict[str, Any] | None = None
    ) -> None:
        self.edited_markups.append(
            {
                "chat_id": chat_id,
                "message_id": message_id,
                "reply_markup": reply_markup,
            }
        )


class FakeSQS:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_message(self, **kwargs: Any) -> None:
        self.deleted.append(str(kwargs.get("ReceiptHandle") or ""))

    def change_message_visibility(self, **kwargs: Any) -> None:
        return None


class FakeHermesClient:
    def __init__(self, reply: str = "ok") -> None:
        self.prompts: list[str] = []
        self._reply = reply

    def chat(self, *, text: str, session_id: str, session_key: str, **kwargs: Any) -> str:
        self.prompts.append(text)
        return self._reply


class FakeRouter:
    def __init__(self, client: FakeHermesClient) -> None:
        self._client = client

    def client_for(self, profile: str) -> FakeHermesClient:
        return self._client


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _write_topics(
    workspaces_root: Path,
    *,
    profile: str = "admin",
    chat_id: int = -1001234,
    thread_id: int = 42,
    can_notify: bool = True,
    owner_user_id: str = "1001",
) -> TopicRegistry:
    reg = TopicRegistry(workspaces_root)
    path = reg.path_for(profile)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "version": 1,
        "topics": [
            {
                "chat_id": chat_id,
                "message_thread_id": thread_id,
                "name": "Contacts",
                "role": "contacts",
                "tools": ["ask_channel", "dispatch_to_channel"],
                "can_notify": can_notify,
                "owner_user_id": owner_user_id,
            }
        ],
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return reg


def _make_delivery(
    sent_log: list[dict[str, Any]], *, status_code: int = 200, configured: bool = True
) -> MissionDeliveryClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        sent_log.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(status_code, json={"ok": status_code == 200})

    return MissionDeliveryClient(
        outbound_url="http://addon:8080/send" if configured else "",
        transport=httpx.MockTransport(_handler),
    )


def _cb_incoming(
    *,
    data: str,
    user_id: str = "1001",
    chat_id: int = -1001234,
    thread_id: int = 42,
    message_id: int = 102,
    profile: str = "admin",
) -> IncomingMessage:
    return IncomingMessage(
        profile=profile,
        chat_id=chat_id,
        chat_type="supergroup",
        from_id=int(user_id),
        message_id=message_id,
        text="",
        raw_update={},
        telegram_user_id=user_id,
        message_thread_id=thread_id,
        callback_query=CallbackQueryContext(
            callback_query_id="cbq-1",
            data=data,
            message_id=message_id,
        ),
    )


def _text_incoming(
    text: str,
    *,
    user_id: str = "1001",
    chat_id: int = -1001234,
    thread_id: int = 42,
    profile: str = "admin",
    reply_to: ReplyContext | None = None,
) -> IncomingMessage:
    return IncomingMessage(
        profile=profile,
        chat_id=chat_id,
        chat_type="supergroup",
        from_id=int(user_id),
        message_id=500,
        text=text,
        raw_update={},
        telegram_user_id=user_id,
        message_thread_id=thread_id,
        reply_to=reply_to,
    )


def _http_post(
    url: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> tuple[int, dict[str, Any]]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


def _build_env(tmp_path: Path, *, language: str = "pt-BR", ttl: float = 3600.0):
    clock = FakeClock()
    topics = _write_topics(tmp_path)
    tg = FakeTelegram()
    sent_log: list[dict[str, Any]] = []
    delivery = _make_delivery(sent_log)
    tool_contexts = ToolContextRegistry()
    store = ReplyDraftsStore(tmp_path, clock=clock)
    svc = ReplyDraftsService(
        store=store,
        telegram=tg,
        topics=topics,
        delivery=delivery,
        tool_contexts=tool_contexts,
        default_profile="admin",
        language=language,
        ttl_seconds=ttl,
        clock=clock,
    )
    return clock, topics, tg, sent_log, delivery, tool_contexts, store, svc


def _submit_sample_notice(svc: ReplyDraftsService, **overrides: Any) -> dict[str, Any]:
    payload = {
        "profile": "admin",
        "telegram_chat_id": -1001234,
        "telegram_thread_id": 42,
        "contact_label": "Alice Contact",
        "channel": "messaging",
        "target_chat_id": "contact-1@example",
        "notice_text": "Alice Contact · 14:10\nAre we still on for tomorrow?",
        "received_text": "Are we still on for tomorrow?",
        "idempotency_key": "batch-001",
    }
    payload.update(overrides)
    status, body = svc.handle_webhook(payload)
    assert status == 200
    return body


def test_webhook_auth_disabled_and_validation(tmp_path: Path) -> None:
    _, _, _, _, _, _, _, svc = _build_env(tmp_path)

    # Disabled server fails closed with 503
    srv_disabled = ChannelToolsMcpServer(
        host="127.0.0.1",
        port=0,
        tools=None,
        profile_tokens={"admin": ADMIN_TOKEN},
    )
    srv_disabled.start()
    try:
        code, body = _http_post(
            f"http://127.0.0.1:{srv_disabled.port}{CONTACT_NOTICES_WEBHOOK_PATH}",
            {"notice_text": "hi"},
            {CONTACT_NOTICE_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert code == 503
        assert body["error"] == "contact_notices_webhook_disabled"
    finally:
        srv_disabled.stop()

    # Enabled server enforces secret header
    srv = ChannelToolsMcpServer(
        host="127.0.0.1",
        port=0,
        tools=None,
        profile_tokens={"admin": ADMIN_TOKEN},
        reply_drafts=svc,
        contact_notices_webhook_secret=WEBHOOK_SECRET,
    )
    srv.start()
    try:
        url = f"http://127.0.0.1:{srv.port}{CONTACT_NOTICES_WEBHOOK_PATH}"
        code, _ = _http_post(url, {"notice_text": "hi"})
        assert code == 401
        code, _ = _http_post(
            url,
            {"notice_text": "hi"},
            {CONTACT_NOTICE_WEBHOOK_SECRET_HEADER: "wrong-secret"},
        )
        assert code == 401

        # Unregistered topic fails closed (403)
        code, body = _http_post(
            url,
            {
                "profile": "admin",
                "telegram_chat_id": -1001234,
                "telegram_thread_id": 999,
                "contact_label": "Alice",
                "channel": "messaging",
                "target_chat_id": "c1",
                "notice_text": "Hello",
            },
            {CONTACT_NOTICE_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert code == 403
        assert body["reason"] == "unregistered_topic"

        # Valid notice + idempotency retry
        valid_payload = {
            "profile": "admin",
            "telegram_chat_id": -1001234,
            "telegram_thread_id": 42,
            "contact_label": "Alice",
            "channel": "messaging",
            "target_chat_id": "c1",
            "notice_text": "Alice: hello there",
            "idempotency_key": "idem-1",
        }
        code1, body1 = _http_post(
            url,
            valid_payload,
            {CONTACT_NOTICE_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert code1 == 200
        assert body1["status"] == "ok"
        assert body1["notice_id"].startswith("cn_")

        code2, body2 = _http_post(
            url,
            valid_payload,
            {CONTACT_NOTICE_WEBHOOK_SECRET_HEADER: WEBHOOK_SECRET},
        )
        assert code2 == 200
        assert body2["status"] == "duplicate"
        assert body2["notice_id"] == body1["notice_id"]
        assert body2["telegram_message_id"] == body1["telegram_message_id"]
    finally:
        srv.stop()


def test_webhook_rejects_topic_with_can_notify_false(tmp_path: Path) -> None:
    topics = _write_topics(tmp_path, can_notify=False)
    tg = FakeTelegram()
    svc = ReplyDraftsService(
        store=ReplyDraftsStore(tmp_path),
        telegram=tg,
        topics=topics,
        delivery=None,
    )
    status, body = svc.handle_webhook(
        {
            "profile": "admin",
            "telegram_chat_id": -1001234,
            "telegram_thread_id": 42,
            "contact_label": "Alice",
            "channel": "messaging",
            "target_chat_id": "c1",
            "notice_text": "Hello",
        }
    )
    assert status == 403
    assert body["reason"] == "topic_cannot_notify"
    assert tg.formatted == []


def test_mcp_tool_advertised_and_propose_bubble_with_copy_button(tmp_path: Path) -> None:
    _, topics, tg, _, _, tool_contexts, _, svc = _build_env(tmp_path, language="pt-BR")

    srv = ChannelToolsMcpServer(
        host="127.0.0.1",
        port=0,
        tools=None,
        profile_tokens={"admin": ADMIN_TOKEN},
        reply_drafts=svc,
        contact_notices_webhook_secret=WEBHOOK_SECRET,
    )
    names = [s["name"] for s in srv.advertised_tool_schemas()]
    assert PROPOSE_REPLY_DRAFT in names

    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    token = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )

    # 1. Draft within 256 chars includes CopyTextButton ("Copiar")
    exact_256 = "a" * MAX_COPY_TEXT_CHARS
    res_raw = svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": exact_256,
        },
        profile="admin",
    )
    res = json.loads(res_raw)
    assert res["status"] == "pending_approval"

    bubble = tg.formatted[-1]
    assert "<b>Alice Contact</b> — rascunho aguardando sua aprovação" in bubble["html_text"]
    assert "<blockquote>Are we still on for tomorrow?</blockquote>" in bubble["html_text"]
    assert f"<blockquote>{exact_256}</blockquote>" in bubble["html_text"]
    # No internal IDs shown in bubble
    assert "cn_" not in bubble["html_text"]
    assert "rd_" not in bubble["html_text"]

    rows = bubble["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in rows[0]] == ["Enviar", "Editar", "Cancelar"]
    assert all(b["callback_data"].startswith(REPLY_DRAFT_CALLBACK_PREFIX) for b in rows[0])
    assert len(rows) == 2
    assert rows[1] == [{"text": "Copiar", "copy_text": {"text": exact_256}}]

    # 2. Draft over 256 chars omits CopyTextButton and supersedes prior draft
    over_256 = "b" * (MAX_COPY_TEXT_CHARS + 1)
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": over_256,
        },
        profile="admin",
    )
    bubble2 = tg.formatted[-1]
    rows2 = bubble2["reply_markup"]["inline_keyboard"]
    assert len(rows2) == 1
    assert [b["text"] for b in rows2[0]] == ["Enviar", "Editar", "Cancelar"]
    # Previous bubble had its buttons cleared
    assert any(e["message_id"] == bubble["message_id"] for e in tg.edited_markups)

    # Clicking old bubble's Send button is rejected as stale
    old_send_tok = rows[0][0]["callback_data"]
    outcome = svc.handle_callback(
        _cb_incoming(data=old_send_tok, message_id=bubble["message_id"])
    )
    assert outcome == "stale_draft"


def test_propose_tool_fails_closed_on_bad_context_or_topic(tmp_path: Path) -> None:
    _, topics, _, _, _, tool_contexts, _, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)

    with pytest.raises(ChannelToolError) as exc:
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {
                "tool_context_token": "bogus-token",
                "notice_id": notice["notice_id"],
                "draft_text": "Hi!",
            },
            profile="admin",
        )
    assert exc.value.reason == "invalid_context_token"

    # Wrong topic
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    wrong_topic_tok = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=99,
        owner_user_id="1001",
        topic=topic,
    )
    with pytest.raises(ChannelToolError) as exc2:
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {
                "tool_context_token": wrong_topic_tok,
                "notice_id": notice["notice_id"],
                "draft_text": "Hi!",
            },
            profile="admin",
        )
    assert exc2.value.reason == "topic_mismatch"


def test_send_button_authorization_delivery_and_idempotency(tmp_path: Path) -> None:
    _, topics, tg, sent_log, _, tool_contexts, _, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    token = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": "Yes, 10am works for me!",
        },
        profile="admin",
    )
    bubble = tg.formatted[-1]
    send_tok = bubble["reply_markup"]["inline_keyboard"][0][0]["callback_data"]

    # Non-owner is blocked
    assert (
        svc.handle_callback(
            _cb_incoming(data=send_tok, user_id="9999", message_id=bubble["message_id"])
        )
        == "unauthorized"
    )
    assert sent_log == []

    # Owner sends verbatim without any signature
    assert (
        svc.handle_callback(
            _cb_incoming(data=send_tok, user_id="1001", message_id=bubble["message_id"])
        )
        == "sent"
    )
    assert len(sent_log) == 1
    assert sent_log[0]["channel"] == "messaging"
    assert sent_log[0]["chat_id"] == "contact-1@example"
    assert sent_log[0]["text"] == "Yes, 10am works for me!"

    # Second click is idempotent (no double send)
    assert (
        svc.handle_callback(
            _cb_incoming(data=send_tok, user_id="1001", message_id=bubble["message_id"])
        )
        == "stale_draft"
    )
    assert len(sent_log) == 1


def test_cancel_and_edit_buttons_and_cancel_edit(tmp_path: Path) -> None:
    _, topics, tg, sent_log, _, tool_contexts, _, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    token = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )

    # Cancel flow
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": "Draft to cancel",
        },
        profile="admin",
    )
    b1 = tg.formatted[-1]
    cancel_tok = b1["reply_markup"]["inline_keyboard"][0][2]["callback_data"]
    assert svc.handle_callback(_cb_incoming(data=cancel_tok, message_id=b1["message_id"])) == "cancelled"
    assert sent_log == []

    # Edit flow: prompt -> cancel edit -> prompt again -> send edited text directly
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": "Initial draft",
        },
        profile="admin",
    )
    b2 = tg.formatted[-1]
    edit_tok = b2["reply_markup"]["inline_keyboard"][0][1]["callback_data"]
    assert svc.handle_callback(_cb_incoming(data=edit_tok, message_id=b2["message_id"])) == "edit_prompted"

    # Aborting edit keeps draft pending
    assert svc.try_handle_pending_edit(_text_incoming("cancelar")) is True
    assert sent_log == []

    # Click Edit again and provide replacement text -> sent verbatim
    assert svc.handle_callback(_cb_incoming(data=edit_tok, message_id=b2["message_id"])) == "edit_prompted"
    assert svc.try_handle_pending_edit(_text_incoming("Let's meet at 11am instead.")) is True
    assert len(sent_log) == 1
    assert sent_log[0]["text"] == "Let's meet at 11am instead."
    # Buttons cleared on draft bubble
    assert any(e["message_id"] == b2["message_id"] for e in tg.edited_markups)


def test_ttl_expiration_and_owner_answered_invalidation(tmp_path: Path) -> None:
    clock, topics, tg, sent_log, _, tool_contexts, _, svc = _build_env(tmp_path, ttl=60.0)
    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    token = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )

    # Draft 1 expires after TTL
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": "Will expire",
        },
        profile="admin",
    )
    b1 = tg.formatted[-1]
    send_tok1 = b1["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    clock.advance(61.0)
    assert svc.handle_callback(_cb_incoming(data=send_tok1, message_id=b1["message_id"])) == "expired"
    assert sent_log == []

    # Draft 2 invalidated when add-on reports owner_answered
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": token,
            "notice_id": notice["notice_id"],
            "draft_text": "Will be invalidated",
        },
        profile="admin",
    )
    b2 = tg.formatted[-1]
    send_tok2 = b2["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    status, body = svc.handle_webhook(
        {
            "event": "owner_answered",
            "profile": "admin",
            "channel": "messaging",
            "target_chat_id": "contact-1@example",
        }
    )
    assert status == 200
    assert body["invalidated_drafts"] == 1
    assert any(e["message_id"] == b2["message_id"] for e in tg.edited_markups)
    assert svc.handle_callback(_cb_incoming(data=send_tok2, message_id=b2["message_id"])) == "stale_draft"
    assert sent_log == []


def test_processor_injects_reply_context_for_notice_and_draft_and_routes_callbacks(
    tmp_path: Path,
) -> None:
    _, topics, tg, sent_log, _, tool_contexts, _, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)
    hermes = FakeHermesClient("Draft proposed")
    sqs = FakeSQS()
    settings = Settings(
        aws_region="sa-east-1",
        aws_access_key_id="k",
        aws_secret_access_key="s",
        sqs_queue_url="https://sqs.example/q",
        telegram_bot_token="123:abc",
        hermes_api_keys={"admin": ADMIN_TOKEN, "guest": ADMIN_TOKEN, "casa": ADMIN_TOKEN, "partner": ADMIN_TOKEN},
        workspaces_root=str(tmp_path),
        session_state_path=str(tmp_path / "sessions.json"),
    )
    proc = MessageProcessor(
        settings,
        sqs,
        tg,
        FakeRouter(hermes),
        topic_registry=topics,
        tool_contexts=tool_contexts,
        reply_drafts=svc,
    )

    # 1. Owner replies to contact notice -> prompt includes notice id & label
    sqs_msg = {
        "MessageId": "m-1",
        "ReceiptHandle": "rh-1",
        "Body": json.dumps(
            {
                "v": 1,
                "profile": "admin",
                "chat_type": "supergroup",
                "from_id": 1001,
                "chat_id": -1001234,
                "message_id": 601,
                "message_thread_id": 42,
                "text": "Please draft a reply",
                "raw_update": {},
                "reply_to": {
                    "message_id": notice["telegram_message_id"],
                    "from_is_bot": True,
                    "source": "quote",
                    "text": "Alice Contact · 14:10\nAre we still on for tomorrow?",
                },
            }
        ),
    }
    assert proc.handle_message(sqs_msg) == "replied"
    assert f"replied_contact_notice_id: {notice['notice_id']}" in hermes.prompts[-1]
    assert "replied_contact_label: Alice Contact" in hermes.prompts[-1]

    # 2. Propose a draft, then reply to the draft bubble with revision instructions
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    tok = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": tok,
            "notice_id": notice["notice_id"],
            "draft_text": "Sure, see you tomorrow!",
        },
        profile="admin",
    )
    draft_bubble = tg.formatted[-1]
    sqs_msg2 = {
        "MessageId": "m-2",
        "ReceiptHandle": "rh-2",
        "Body": json.dumps(
            {
                "v": 1,
                "profile": "admin",
                "chat_type": "supergroup",
                "from_id": 1001,
                "chat_id": -1001234,
                "message_id": 602,
                "message_thread_id": 42,
                "text": "Make it shorter",
                "raw_update": {},
                "reply_to": {
                    "message_id": draft_bubble["message_id"],
                    "from_is_bot": True,
                    "source": "quote",
                    "text": draft_bubble["plain_fallback"],
                },
            }
        ),
    }
    assert proc.handle_message(sqs_msg2) == "replied"
    assert f"replied_contact_notice_id: {notice['notice_id']}" in hermes.prompts[-1]
    assert "replied_reply_draft_id: rd_" in hermes.prompts[-1]

    # 3. Clicking Send routes through MessageProcessor without calling Hermes
    before_calls = len(hermes.prompts)
    send_tok = draft_bubble["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    sqs_cb = {
        "MessageId": "m-3",
        "ReceiptHandle": "rh-3",
        "Body": json.dumps(
            {
                "v": 1,
                "profile": "admin",
                "chat_type": "supergroup",
                "from_id": 1001,
                "chat_id": -1001234,
                "message_id": draft_bubble["message_id"],
                "message_thread_id": 42,
                "text": "",
                "raw_update": {},
                "callback_query": {
                    "callback_query_id": "cbq-send",
                    "data": send_tok,
                    "message_id": draft_bubble["message_id"],
                },
            }
        ),
    }
    assert proc.handle_message(sqs_cb) == "callback_handled"
    assert len(hermes.prompts) == before_calls
    assert len(sent_log) == 1
    assert sent_log[0]["text"] == "Sure, see you tomorrow!"


def test_config_and_compose_wire_reply_draft_env_vars() -> None:
    base_env = {
        "AWS_ACCESS_KEY_ID": "key",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "SQS_QUEUE_URL": "https://sqs.sa-east-1.amazonaws.com/123/q",
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "HERMES_ADMIN_API_KEY": ADMIN_TOKEN,
        "HERMES_GUEST_API_KEY": ADMIN_TOKEN,
        "HERMES_CASA_API_KEY": ADMIN_TOKEN,
        "HERMES_PARTNER_API_KEY": ADMIN_TOKEN,
        "HARPY_CONTACT_NOTICES_WEBHOOK_SECRET": WEBHOOK_SECRET,
        "HARPY_REPLY_DRAFTS_TTL_SECONDS": "7200",
    }
    settings = Settings.from_env(base_env)
    assert settings.contact_notices_webhook_secret == WEBHOOK_SECRET
    assert settings.reply_drafts_ttl_seconds == 7200.0

    bad_env = dict(base_env, HARPY_REPLY_DRAFTS_TTL_SECONDS="0")
    with pytest.raises(ConfigError):
        Settings.from_env(bad_env)

    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for var in ("HARPY_CONTACT_NOTICES_WEBHOOK_SECRET", "HARPY_REPLY_DRAFTS_TTL_SECONDS"):
        assert var in compose_text
        assert var in env_example


def test_english_localization_includes_copy_button(tmp_path: Path) -> None:
    _, topics, tg, _, _, tool_contexts, _, svc = _build_env(tmp_path, language="en")
    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    tok = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": tok,
            "notice_id": notice["notice_id"],
            "draft_text": "On my way!",
        },
        profile="admin",
    )
    bubble = tg.formatted[-1]
    assert "reply draft awaiting your approval" in bubble["html_text"]
    rows = bubble["reply_markup"]["inline_keyboard"]
    assert [b["text"] for b in rows[0]] == ["Send", "Edit", "Cancel"]
    assert rows[1] == [{"text": "Copy", "copy_text": {"text": "On my way!"}}]


def test_format_reply_context_renders_notice_and_draft_fields() -> None:
    rendered = format_reply_context(
        ReplyContext(message_id=55, from_is_bot=True, source="quote", text="hello"),
        contact_notice_id="cn_abc123",
        contact_label="Alice",
        reply_draft_id="rd_def456",
    )
    assert "replied_contact_notice_id: cn_abc123" in rendered
    assert "replied_contact_label: Alice" in rendered
    assert "replied_reply_draft_id: rd_def456" in rendered


def test_send_delivery_failure_keeps_draft_pending(tmp_path: Path) -> None:
    _, topics, tg, _, _, tool_contexts, _, svc = _build_env(tmp_path)
    sent_log: list[dict[str, Any]] = []
    svc._delivery = _make_delivery(sent_log, status_code=502)
    notice = _submit_sample_notice(svc)
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    tok = tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )
    svc.call_tool(
        PROPOSE_REPLY_DRAFT,
        {
            "tool_context_token": tok,
            "notice_id": notice["notice_id"],
            "draft_text": "Retry me",
        },
        profile="admin",
    )
    bubble = tg.formatted[-1]
    send_tok = bubble["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    assert svc.handle_callback(_cb_incoming(data=send_tok, message_id=bubble["message_id"])) == "delivery_failed"
    # Buttons were NOT cleared and draft is still pending; retry succeeds when delivery recovers
    assert not any(e["message_id"] == bubble["message_id"] for e in tg.edited_markups)
    svc._delivery = _make_delivery(sent_log, status_code=200)
    assert svc.handle_callback(_cb_incoming(data=send_tok, message_id=bubble["message_id"])) == "sent"
    assert sent_log[-1]["text"] == "Retry me"


def _register_token(topics: TopicRegistry, tool_contexts: ToolContextRegistry) -> str:
    topic = topics.resolve("admin", -1001234, 42)
    assert topic is not None
    return tool_contexts.register(
        profile="admin",
        chat_id=-1001234,
        message_thread_id=42,
        owner_user_id="1001",
        topic=topic,
    )


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


PT_FOOTER = (
    "Use os botões abaixo ou responda esta mensagem dizendo o que mudar "
    "para receber um novo rascunho."
)
EN_FOOTER = (
    "Use the buttons below or reply to this message with what to change to get a new draft."
)


def test_bubble_renders_full_draft_and_shortens_only_received_excerpt() -> None:
    assert MAX_DRAFT_TEXT_CHARS == 2500
    draft = "d" * MAX_DRAFT_TEXT_CHARS
    received = "r" * MAX_NOTICE_TEXT_CHARS
    for language in ("pt-BR", "en"):
        html_text, plain_text = render_reply_draft_bubble(
            contact_label="Alice Contact",
            received_text=received,
            draft_text=draft,
            language=language,
        )
        assert f"<blockquote>{draft}</blockquote>" in html_text
        assert draft in plain_text
        assert _utf16(html_text) <= 4096
        assert _utf16(plain_text) <= 4096
        # Received excerpt was shortened (ellipsis) but the draft was not.
        assert "…" in html_text

    # Drafts above 1500 chars (the old excerpt limit) are shown in full.
    long_draft = "x" * 2000
    html_text, plain_text = render_reply_draft_bubble(
        contact_label="Alice Contact",
        received_text="short",
        draft_text=long_draft,
    )
    assert f"<blockquote>{long_draft}</blockquote>" in html_text
    assert long_draft in plain_text
    assert "<blockquote>short</blockquote>" in html_text


def test_bubble_footer_points_to_buttons_or_revision_reply() -> None:
    html_pt, plain_pt = render_reply_draft_bubble(
        contact_label="Alice Contact", received_text="oi", draft_text="olá", language="pt-BR"
    )
    html_en, plain_en = render_reply_draft_bubble(
        contact_label="Alice Contact", received_text="hi", draft_text="hello", language="en"
    )
    assert html_pt.endswith(PT_FOOTER) and plain_pt.endswith(PT_FOOTER)
    assert html_en.endswith(EN_FOOTER) and plain_en.endswith(EN_FOOTER)
    for text in (html_pt, plain_pt, html_en, plain_en):
        assert "para enviar, editar ou cancelar" not in text
        assert "to send, edit, or cancel" not in text


def test_propose_rejects_draft_over_limit_or_not_fully_displayable(tmp_path: Path) -> None:
    _, topics, tg, _, _, tool_contexts, store, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)
    tok = _register_token(topics, tool_contexts)
    before = len(tg.formatted)

    with pytest.raises(ChannelToolError) as exc:
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {
                "tool_context_token": tok,
                "notice_id": notice["notice_id"],
                "draft_text": "a" * (MAX_DRAFT_TEXT_CHARS + 1),
            },
            profile="admin",
        )
    assert exc.value.reason == "draft_too_long"

    # Within the char cap, but HTML escaping makes the full draft exceed 4096 units.
    with pytest.raises(ChannelToolError) as exc2:
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {
                "tool_context_token": tok,
                "notice_id": notice["notice_id"],
                "draft_text": "&" * MAX_DRAFT_TEXT_CHARS,
            },
            profile="admin",
        )
    assert exc2.value.reason == "draft_too_long"
    assert len(tg.formatted) == before

    # A 2500-char plain draft is accepted and shown in full.
    full = "b" * MAX_DRAFT_TEXT_CHARS
    res = json.loads(
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {"tool_context_token": tok, "notice_id": notice["notice_id"], "draft_text": full},
            profile="admin",
        )
    )
    assert res["status"] == "pending_approval"
    assert f"<blockquote>{full}</blockquote>" in tg.formatted[-1]["html_text"]


def test_propose_bubble_post_failure_marks_draft_failed(tmp_path: Path) -> None:
    _, topics, tg, _, _, tool_contexts, store, svc = _build_env(tmp_path)
    notice = _submit_sample_notice(svc)
    tok = _register_token(topics, tool_contexts)

    def failing_send(*args: Any, **kwargs: Any) -> None:
        return None

    tg.send_formatted_message = failing_send  # type: ignore[method-assign]
    with pytest.raises(ChannelToolError) as exc:
        svc.call_tool(
            PROPOSE_REPLY_DRAFT,
            {
                "tool_context_token": tok,
                "notice_id": notice["notice_id"],
                "draft_text": "Oi, tudo bem?",
            },
            profile="admin",
        )
    assert exc.value.reason == "draft_bubble_delivery_failed"

    doc = json.loads(store.path_for("admin").read_text(encoding="utf-8"))
    drafts = [d for d in doc["drafts"].values() if d["notice_id"] == notice["notice_id"]]
    assert len(drafts) == 1
    assert drafts[0]["status"] == "failed"
    assert drafts[0]["draft_message_id"] is None
