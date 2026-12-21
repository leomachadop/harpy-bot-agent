from __future__ import annotations

import json
import logging
import re
from pathlib import Path

import httpx
import pytest

import worker.mcp_server as mcp_server
from worker.channels import (
    ASK_CHANNEL,
    DISPATCH_TO_CHANNEL,
    ChannelToolError,
    ChannelTools,
    ToolContextRegistry,
)
from worker.mcp_server import (
    DEFAULT_PROTOCOL_VERSION,
    MCP_PATH,
    MCP_SERVER_NAME,
    ChannelToolsMcpServer,
)
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter
from worker.sessions import SessionRegistry
from worker.telegram import TelegramError
from worker.tests.conftest import make_payload, make_sqs_message
from worker.topics import TopicRegistry

ADMIN_TOKEN = "admin-key-0123456789abcdef"
GUEST_TOKEN = "guest-key-0123456789abcdef"
TOKENS = {"admin": ADMIN_TOKEN, "guest": GUEST_TOKEN, "casa": "casa-key-0123456789abcdef", "partner": "partner-key-0123456789abcdef"}


class FakeTools:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict, str]] = []
        self.error: BaseException | None = None

    def call(self, name: str, arguments, *, profile: str) -> str:
        self.calls.append((name, dict(arguments), profile))
        if self.error is not None:
            raise self.error
        return "tool-result"


@pytest.fixture
def mcp():
    tools = FakeTools()
    server = ChannelToolsMcpServer(
        host="127.0.0.1", port=0, tools=tools, profile_tokens=TOKENS
    )
    server.start()
    try:
        yield server, tools
    finally:
        server.stop()


def _url(server: ChannelToolsMcpServer) -> str:
    return f"http://127.0.0.1:{server.port}{MCP_PATH}"


def _headers(token: str = ADMIN_TOKEN) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _post(server: ChannelToolsMcpServer, payload, *, token: str = ADMIN_TOKEN) -> httpx.Response:
    content = payload if isinstance(payload, (bytes, str)) else json.dumps(payload)
    return httpx.post(_url(server), content=content, headers=_headers(token), timeout=5.0)


def _rpc(method: str, params=None, *, request_id=1) -> dict:
    message = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def test_initialize_negotiates_legacy_handshake_version(mcp):
    server, _tools = mcp

    response = _post(
        server,
        _rpc(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "hermes-agent", "version": "1.0.7"},
            },
        ),
    )

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == 1
    result = body["result"]
    assert result["protocolVersion"] == "2025-11-25"
    assert result["capabilities"] == {"tools": {"listChanged": False}}
    assert result["serverInfo"] == {"name": MCP_SERVER_NAME, "version": "1.0.0"}


@pytest.mark.parametrize("requested", ["1999-01-01", None, 42])
def test_initialize_falls_back_to_default_protocol_version(mcp, requested):
    server, _tools = mcp
    params = {"protocolVersion": requested} if requested is not None else {}

    body = _post(server, _rpc("initialize", params)).json()

    assert body["result"]["protocolVersion"] == DEFAULT_PROTOCOL_VERSION


def test_notifications_get_202_without_body(mcp):
    server, _tools = mcp

    response = _post(server, {"jsonrpc": "2.0", "method": "notifications/initialized"})

    assert response.status_code == 202
    assert response.content == b""


def test_ping_returns_empty_result(mcp):
    server, _tools = mcp

    assert _post(server, _rpc("ping")).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_tools_list_advertises_channel_tools(mcp):
    server, _tools = mcp

    body = _post(server, _rpc("tools/list")).json()

    tools = body["result"]["tools"]
    assert [tool["name"] for tool in tools] == [ASK_CHANNEL, DISPATCH_TO_CHANNEL]
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        assert "tool_context_token" in tool["inputSchema"]["required"]
        assert tool["inputSchema"]["additionalProperties"] is False


def test_tools_call_dispatches_with_profile_from_bearer_token(mcp):
    server, tools = mcp

    body = _post(
        server,
        _rpc(
            "tools/call",
            {
                "name": ASK_CHANNEL,
                "arguments": {"canal": "whatsapp", "pergunta": "oi", "tool_context_token": "tok"},
            },
        ),
    ).json()

    assert body["result"] == {
        "content": [{"type": "text", "text": "tool-result"}],
        "isError": False,
    }
    assert tools.calls == [(ASK_CHANNEL, {"canal": "whatsapp", "pergunta": "oi", "tool_context_token": "tok"}, "admin")]

    _post(
        server,
        _rpc("tools/call", {"name": ASK_CHANNEL, "arguments": {}}, request_id="abc"),
        token=GUEST_TOKEN,
    )
    assert tools.calls[-1] == (ASK_CHANNEL, {}, "guest")


def test_tools_call_channel_error_becomes_is_error_result(mcp, caplog):
    server, tools = mcp
    tools.error = ChannelToolError("channel_notify_disabled", "Channel 'quiet' has can_notify disabled.")

    with caplog.at_level(logging.INFO, logger="worker.mcp"):
        body = _post(
            server,
            _rpc(
                "tools/call",
                {
                    "name": ASK_CHANNEL,
                    "arguments": {"canal": "quiet", "pergunta": "secret-question", "tool_context_token": "tok"},
                },
            ),
        ).json()

    assert body["result"] == {
        "content": [{"type": "text", "text": "Channel 'quiet' has can_notify disabled."}],
        "isError": True,
    }
    assert "mcp_tool_call tool=ask_channel profile=admin outcome=denied reason=channel_notify_disabled" in caplog.text
    assert ADMIN_TOKEN not in caplog.text
    assert "secret-question" not in caplog.text


def test_tools_call_unexpected_error_is_sanitized(mcp, caplog):
    server, tools = mcp
    tools.error = RuntimeError("internal-secret-detail")

    with caplog.at_level(logging.WARNING, logger="worker.mcp"):
        response = _post(
            server,
            _rpc("tools/call", {"name": ASK_CHANNEL, "arguments": {"x": "y"}}),
        )

    body = response.json()
    assert body["result"]["isError"] is True
    assert "internal-secret-detail" not in body["result"]["content"][0]["text"]
    assert "internal-secret-detail" not in caplog.text
    assert "mcp_tool_call_failed tool=ask_channel profile=admin error_type=RuntimeError" in caplog.text


def test_tools_call_validation_errors(mcp):
    server, tools = mcp

    unknown_tool = _post(
        server, _rpc("tools/call", {"name": "delete_all", "arguments": {}})
    ).json()
    assert unknown_tool["error"]["code"] == -32602

    bad_arguments = _post(
        server, _rpc("tools/call", {"name": ASK_CHANNEL, "arguments": ["x"]})
    ).json()
    assert bad_arguments["error"]["code"] == -32602

    bad_name = _post(server, _rpc("tools/call", {"name": 5, "arguments": {}})).json()
    assert bad_name["error"]["code"] == -32602

    assert tools.calls == []


def test_unknown_method_returns_method_not_found(mcp):
    server, _tools = mcp

    body = _post(server, _rpc("resources/list")).json()

    assert body["error"]["code"] == -32601


@pytest.mark.parametrize(
    ("raw", "expected_code"),
    [
        (b"{not-json", -32700),
        (b"[1, 2]", -32600),
        (b'"text"', -32600),
        (b'{"jsonrpc": "1.0", "id": 1, "method": "ping"}', -32600),
        (b'{"jsonrpc": "2.0", "id": 1}', -32600),
    ],
)
def test_malformed_jsonrpc_requests_return_errors(mcp, raw, expected_code):
    server, _tools = mcp

    response = _post(server, raw)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == expected_code


def test_invalid_params_type_returns_invalid_params(mcp):
    server, _tools = mcp

    body = _post(server, {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}).json()

    assert body["error"]["code"] == -32602


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong-token"},
        {"Authorization": "Basic YWRtaW46YWRtaW4="},
        {"Authorization": "Bearer"},
        {"Authorization": ""},
        {"Authorization": ADMIN_TOKEN},
    ],
)
def test_missing_or_invalid_bearer_token_is_rejected(mcp, headers):
    server, tools = mcp
    response = httpx.post(
        _url(server),
        content=json.dumps(_rpc("tools/list")),
        headers={"Content-Type": "application/json", **headers},
        timeout=5.0,
    )

    assert response.status_code == 401
    assert tools.calls == []


def test_wrong_path_is_not_found(mcp):
    server, _tools = mcp
    response = httpx.post(
        f"http://127.0.0.1:{server.port}/other",
        content=json.dumps(_rpc("ping")),
        headers=_headers(),
        timeout=5.0,
    )
    assert response.status_code == 404


def test_get_and_delete_are_not_allowed(mcp):
    server, _tools = mcp
    url = _url(server)

    get_response = httpx.get(url, headers=_headers(), timeout=5.0)
    delete_response = httpx.delete(url, headers=_headers(), timeout=5.0)

    assert get_response.status_code == 405
    assert get_response.headers.get("allow") == "POST"
    assert delete_response.status_code == 405


def test_oversized_request_is_rejected(mcp, monkeypatch):
    server, _tools = mcp
    monkeypatch.setattr(mcp_server, "MAX_REQUEST_BYTES", 64)

    response = _post(server, _rpc("ping", {"pad": "x" * 200}))

    assert response.status_code == 413


def test_stop_is_idempotent_and_start_twice_is_a_noop():
    tools = FakeTools()
    server = ChannelToolsMcpServer(host="127.0.0.1", port=0, tools=tools, profile_tokens=TOKENS)
    server.start()
    server.start()
    port = server.port
    assert port > 0
    server.stop()
    server.stop()
    assert server._httpd is None


# --- End-to-end with the real ChannelTools + MessageProcessor ---


class _RecordingTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str, int | None]] = []

    def send_chat_action(self, chat_id, action="typing", *, message_thread_id=None) -> None:
        pass

    def send_message(self, chat_id, text, *, message_thread_id=None, topic_label=None) -> int:
        self.messages.append((chat_id, text, message_thread_id))
        return 1

    def create_forum_topic(self, chat_id, name) -> int:
        raise TelegramError("not used")


class _FakeSqs:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    def delete_message(self, *, QueueUrl, ReceiptHandle) -> None:
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, *, QueueUrl, ReceiptHandle, VisibilityTimeout) -> None:
        pass


class _FakeHermes:
    def __init__(self, reply: str = "Hermes reply", on_chat=None) -> None:
        self.reply = reply
        self.on_chat = on_chat
        self.calls: list[tuple[str, str, str]] = []

    def chat(self, *, text: str, session_id: str, session_key: str) -> str:
        self.calls.append((text, session_id, session_key))
        if self.on_chat is not None:
            self.on_chat(text)
        return self.reply


def _write_topics(settings, profile: str, topics: list[dict]) -> None:
    path = Path(settings.workspaces_root) / profile / "topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "topics": topics}), encoding="utf-8")


def test_full_wiring_context_token_from_prompt_authorizes_mcp_call(settings):
    forum_chat = -100999
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": forum_chat,
                "message_thread_id": 42,
                "name": "Agenda",
                "role": "agenda",
                "tools": [ASK_CHANNEL, DISPATCH_TO_CHANNEL],
                "can_notify": True,
                "owner_user_id": "111",
            },
            {
                "chat_id": forum_chat,
                "message_thread_id": 43,
                "name": "WhatsApp",
                "role": "whatsapp",
                "tools": [ASK_CHANNEL],
                "can_notify": True,
                "owner_user_id": "111",
            },
        ],
    )
    sessions = SessionRegistry(settings.session_state_path)
    topics = TopicRegistry(settings.workspaces_root)
    contexts = ToolContextRegistry()
    telegram = _RecordingTelegram()
    sqs = _FakeSqs()
    result_holder: dict = {}

    admin_client = _FakeHermes("Agenda respondeu")
    whatsapp_client = _FakeHermes("WhatsApp respondeu")
    # The destination channel uses the same profile (admin) with the
    # destination topic's session; route by session id inside the fake.
    clients = {
        "admin": _FakeHermes(),
        "guest": _FakeHermes(),
        "casa": _FakeHermes(),
        "partner": _FakeHermes(),
    }

    class _ProfileClient:
        def __init__(self, wrapped: _FakeHermes) -> None:
            self.wrapped = wrapped
            self.calls = wrapped.calls

        def chat(self, *, text, session_id, session_key):
            if session_id.endswith("-t43"):
                return whatsapp_client.chat(text=text, session_id=session_id, session_key=session_key)
            return admin_client.chat(text=text, session_id=session_id, session_key=session_key)

    routed = {name: _ProfileClient(client) for name, client in clients.items()}
    router = ProfileRouter(routed)
    channel_tools = ChannelTools(
        settings,
        router=router,
        telegram=telegram,
        sessions=sessions,
        topics=topics,
        tool_contexts=contexts,
    )
    server = ChannelToolsMcpServer(
        host="127.0.0.1", port=0, tools=channel_tools, profile_tokens=TOKENS
    )

    def admin_on_chat(prompt_text: str) -> None:
        match = re.search(r"tool_context_token: (\S+)", prompt_text)
        assert match is not None
        response = httpx.post(
            _url(server),
            headers=_headers(ADMIN_TOKEN),
            json=_rpc(
                "tools/call",
                {
                    "name": ASK_CHANNEL,
                    "arguments": {
                        "canal": "whatsapp",
                        "pergunta": "Tudo certo?",
                        "tool_context_token": match.group(1),
                    },
                },
            ),
            timeout=5.0,
        )
        result_holder["body"] = response.json()

    admin_client.on_chat = admin_on_chat
    server.start()
    try:
        processor = MessageProcessor(
            settings,
            sqs,
            telegram,
            router,
            session_registry=sessions,
            topic_registry=topics,
            tool_contexts=contexts,
        )
        message = make_sqs_message(
            make_payload(
                profile="admin",
                chat_id=forum_chat,
                chat_type="supergroup",
                from_id=111,
                message_thread_id=42,
                text="Pergunte ao whatsapp",
            ),
            receipt_handle="rh-e2e",
        )
        outcome = processor.handle_message(message)
    finally:
        server.stop()

    assert outcome == "replied"
    result = result_holder["body"]["result"]
    assert result["isError"] is False
    assert result["content"][0]["text"] == "WhatsApp respondeu"
    destination_prompt, destination_session, destination_key = whatsapp_client.calls[0]
    assert destination_session == f"harpy-admin-{forum_chat}-t43"
    assert destination_key == f"harpy-admin-{forum_chat}-t43"
    assert "channel_request: ask_channel" in destination_prompt
    assert "source_channel_role: agenda" in destination_prompt
    assert telegram.messages == [(forum_chat, "Agenda respondeu", 42)]
    assert sqs.deleted == ["rh-e2e"]
    # The token is revoked once the turn ends.
    assert contexts.active_count() == 0
