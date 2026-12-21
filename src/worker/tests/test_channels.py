from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path

import pytest

from worker.channels import (
    ASK_CHANNEL,
    DISPATCH_TO_CHANNEL,
    TOOL_NAMES,
    ChannelToolError,
    ChannelTools,
    ToolContextRegistry,
    tool_schemas,
)
from worker.control import ActiveTurnRegistry
from worker.hermes import HermesError, HermesRunCancelled
from worker.profiles import ProfileRouter
from worker.sessions import SessionRegistry
from worker.topics import TopicConfig, TopicRegistry, unassigned_topic

FORUM_CHAT = -100999
OWNER = "111"
OTHER_OWNER = "222"
QUESTION = "Qual foi a última mensagem importante?"
ACTION = "Envie o resumo do dia"


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeHermesClient:
    def __init__(self, profile: str, *, replies=None, on_chat=None):
        self.profile = profile
        self.replies = list(replies or [f"{profile} answer"])
        self.on_chat = on_chat
        self.calls: list[tuple[str, str, str]] = []
        self.fork_calls: list[tuple[str, str]] = []

    def chat(self, *, text: str, session_id: str, session_key: str) -> str:
        self.calls.append((text, session_id, session_key))
        if self.on_chat is not None:
            self.on_chat(text)
        outcome = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def fork_session(self, *, source_session_id: str, new_session_id: str) -> None:
        self.fork_calls.append((source_session_id, new_session_id))


class FakeTelegram:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.messages: list[tuple[int, str, int | None]] = []
        self.topic_labels: list[str | None] = []

    def send_message(
        self, chat_id: int, text: str, *, message_thread_id=None, topic_label=None
    ) -> int:
        if self.fail:
            raise RuntimeError("telegram down")
        self.messages.append((chat_id, text, message_thread_id))
        self.topic_labels.append(topic_label)
        return 1


def _topic(thread_id: int, role: str, *, name: str = "", tools=(), can_notify=True, owner=OWNER):
    entry = {
        "chat_id": FORUM_CHAT,
        "message_thread_id": thread_id,
        "name": name or role.title(),
        "role": role,
        "tools": list(tools),
        "can_notify": can_notify,
    }
    if owner is not None:
        entry["owner_user_id"] = owner
    return entry


def _write_topics(settings, profile: str, topics: list[dict]) -> None:
    path = Path(settings.workspaces_root) / profile / "topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "topics": topics}), encoding="utf-8")


def _default_admin_topics() -> list[dict]:
    return [
        _topic(42, "agenda", name="Agenda", tools=(ASK_CHANNEL, DISPATCH_TO_CHANNEL)),
        _topic(43, "whatsapp", name="WhatsApp", tools=(ASK_CHANNEL,)),
        _topic(44, "quiet", name="Quiet", tools=(), can_notify=False),
        _topic(45, "other", name="Other", tools=(), owner=OTHER_OWNER),
        _topic(46, "orphan", name="Orphan", tools=(), owner=None),
    ]


def _build(
    settings,
    *,
    topics=None,
    profile: str = "admin",
    clients=None,
    active_turns=None,
):
    if topics is not None:
        _write_topics(settings, profile, topics)
    topics_registry = TopicRegistry(settings.workspaces_root)
    sessions = SessionRegistry(settings.session_state_path)
    contexts = ToolContextRegistry(ttl_seconds=900.0)
    clients = clients or {
        name: FakeHermesClient(name) for name in ("admin", "guest", "casa", "partner")
    }
    router = ProfileRouter(clients)
    telegram = FakeTelegram()
    tools = ChannelTools(
        settings,
        router=router,
        telegram=telegram,
        sessions=sessions,
        topics=topics_registry,
        tool_contexts=contexts,
        active_turns=active_turns,
    )
    return tools, topics_registry, sessions, contexts, clients, telegram


def _register(contexts, topics_registry, *, profile="admin", thread_id=42, owner=OWNER) -> str:
    topic = topics_registry.resolve(profile, FORUM_CHAT, thread_id)
    assert topic is not None
    return contexts.register(
        profile=profile,
        chat_id=FORUM_CHAT,
        message_thread_id=thread_id,
        owner_user_id=owner,
        topic=topic,
    )


# --- ToolContextRegistry ---


def test_tool_context_registry_binds_profile_owner_and_expiry():
    clock = FakeClock()
    registry = ToolContextRegistry(ttl_seconds=10, clock=clock)
    topic = TopicConfig(
        chat_id=FORUM_CHAT, message_thread_id=42, role="agenda", tools=(ASK_CHANNEL,)
    )
    token_a = registry.register(
        profile="admin",
        chat_id=FORUM_CHAT,
        message_thread_id=42,
        owner_user_id=OWNER,
        topic=topic,
    )
    token_b = registry.register(
        profile="admin",
        chat_id=FORUM_CHAT,
        message_thread_id=42,
        owner_user_id=OWNER,
        topic=topic,
    )

    assert token_a != token_b
    context = registry.lookup(token_a, profile="admin")
    assert context is not None
    assert (context.owner_user_id, context.role, context.message_thread_id) == (
        OWNER,
        "agenda",
        42,
    )
    assert registry.lookup(token_a, profile="casa") is None
    assert registry.lookup("wrong-token", profile="admin") is None
    assert registry.lookup("", profile="admin") is None

    clock.advance(10)
    assert registry.lookup(token_a, profile="admin") is None
    assert registry.lookup(token_b, profile="admin") is None
    assert registry.active_count() == 0


def test_tool_context_registry_revoke_removes_token():
    registry = ToolContextRegistry()
    topic = TopicConfig(chat_id=FORUM_CHAT, message_thread_id=42, role="agenda")
    token = registry.register(
        profile="admin",
        chat_id=FORUM_CHAT,
        message_thread_id=42,
        owner_user_id=OWNER,
        topic=topic,
    )

    registry.revoke(token)
    registry.revoke(token)

    assert registry.lookup(token, profile="admin") is None
    assert registry.active_count() == 0


# --- Tool schemas ---


def test_tool_schemas_advertise_both_channel_tools_with_required_token():
    schemas = tool_schemas()

    assert [schema["name"] for schema in schemas] == list(TOOL_NAMES)
    by_name = {schema["name"]: schema for schema in schemas}
    assert by_name[ASK_CHANNEL]["inputSchema"]["required"] == [
        "canal",
        "pergunta",
        "tool_context_token",
    ]
    assert by_name[DISPATCH_TO_CHANNEL]["inputSchema"]["required"] == [
        "canal",
        "acao",
        "tool_context_token",
    ]
    for schema in schemas:
        assert schema["inputSchema"]["additionalProperties"] is False


# --- ask_channel ---


def test_ask_channel_runs_silent_turn_in_destination_and_returns_answer(settings):
    clients = {"admin": FakeHermesClient("admin", replies=["Resumo do WhatsApp"])}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)

    result = tools.call(
        ASK_CHANNEL,
        {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
        profile="admin",
    )

    assert result == "Resumo do WhatsApp"
    prompt_text, session_id, session_key = clients["admin"].calls[0]
    assert session_id == f"harpy-admin-{FORUM_CHAT}-t43"
    assert session_key == f"harpy-admin-{FORUM_CHAT}-t43"
    assert prompt_text.startswith("[HarpyBot request context]\n")
    assert "profile: admin" in prompt_text
    assert f"telegram_user_id: {OWNER}" in prompt_text
    assert f"workspace: {Path(settings.workspaces_root) / OWNER}" in prompt_text
    assert f"chat_id: {FORUM_CHAT}" in prompt_text
    assert "message_thread_id: 43" in prompt_text
    assert "topic_role: whatsapp" in prompt_text
    assert f"topic_owner_user_id: {OWNER}" in prompt_text
    assert f"owner_user_id: {OWNER}" in prompt_text
    assert "channel_request: ask_channel" in prompt_text
    assert "source_channel_role: agenda" in prompt_text
    assert prompt_text.endswith(f"[/HarpyBot request context]\n\n{QUESTION}")
    assert telegram.messages == []
    assert (Path(settings.workspaces_root) / OWNER).is_dir()


def test_dispatch_to_channel_runs_turn_and_posts_result_in_destination_topic(settings):
    clients = {"admin": FakeHermesClient("admin", replies=["Resultado da ação"])}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, _sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)

    result = tools.call(
        DISPATCH_TO_CHANNEL,
        {"canal": "WhatsApp", "acao": ACTION, "tool_context_token": token},
        profile="admin",
    )

    prompt_text, session_id, session_key = clients["admin"].calls[0]
    assert session_id == f"harpy-admin-{FORUM_CHAT}-t43"
    assert session_key == f"harpy-admin-{FORUM_CHAT}-t43"
    assert "channel_request: dispatch_to_channel" in prompt_text
    assert prompt_text.endswith(ACTION)
    assert telegram.messages == [(FORUM_CHAT, "Resultado da ação", 43)]
    assert telegram.topic_labels == ["WhatsApp"]
    assert "posted" in result
    assert "whatsapp" in result


def test_casa_destination_keeps_shared_household_memory_key(settings):
    topics = [
        _topic(10, "sala", name="Sala", tools=(ASK_CHANNEL, DISPATCH_TO_CHANNEL)),
        _topic(11, "cozinha", name="Cozinha", tools=(ASK_CHANNEL,)),
    ]
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=topics, profile="casa"
    )
    token = _register(contexts, topics_registry, profile="casa", thread_id=10)

    answer = tools.call(
        ASK_CHANNEL,
        {"canal": "cozinha", "pergunta": QUESTION, "tool_context_token": token},
        profile="casa",
    )

    assert answer == "casa answer"
    _prompt, session_id, session_key = clients["casa"].calls[0]
    assert session_id == f"harpy-casa-{FORUM_CHAT}-t11"
    assert session_key == "harpy-casa-household"


def test_ask_channel_truncates_long_answers(settings):
    clients = {"admin": FakeHermesClient("admin", replies=["x" * 9000])}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)

    result = tools.call(
        ASK_CHANNEL,
        {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
        profile="admin",
    )

    assert len(result) == 8000
    assert result.endswith("...[truncated]")


# --- Authorization matrix ---


def _assert_denied(tools, context, *, tool=ASK_CHANNEL, profile="admin", reason):
    field = "pergunta" if tool == ASK_CHANNEL else "acao"
    arguments = {"canal": "whatsapp", field: QUESTION}
    arguments.update(context)
    with pytest.raises(ChannelToolError) as excinfo:
        tools.call(tool, arguments, profile=profile)
    assert excinfo.value.reason == reason
    return excinfo.value


@pytest.mark.parametrize("tool", [ASK_CHANNEL, DISPATCH_TO_CHANNEL])
def test_arguments_and_context_are_validated(settings, tool):
    tools, topics_registry, _sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics()
    )
    token = _register(contexts, topics_registry)

    _assert_denied(tools, {}, tool=tool, reason="invalid_arguments")
    _assert_denied(
        tools, {"tool_context_token": "unknown"}, tool=tool, reason="no_active_context"
    )
    _assert_denied(
        tools, {"tool_context_token": token}, profile="casa", tool=tool, reason="no_active_context"
    )
    field = "pergunta" if tool == ASK_CHANNEL else "acao"
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "whatsapp", field: "   "},
        tool=tool,
        reason="invalid_arguments",
    )
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "whatsapp", field: "x" * 4001},
        tool=tool,
        reason="invalid_arguments",
    )
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": 42, field: QUESTION},
        tool=tool,
        reason="invalid_arguments",
    )
    assert all(client.calls == [] for client in clients.values())
    assert telegram.messages == []


def test_non_mapping_arguments_and_unknown_tool_are_rejected(settings):
    tools, _topics, _sessions, _contexts, _clients, _telegram = _build(
        settings, topics=_default_admin_topics()
    )

    with pytest.raises(ChannelToolError) as excinfo:
        tools.call(ASK_CHANNEL, ["not", "a", "mapping"], profile="admin")
    assert excinfo.value.reason == "invalid_arguments"

    with pytest.raises(ChannelToolError) as excinfo:
        tools.call("delete_everything", {}, profile="admin")
    assert excinfo.value.reason == "unknown_tool"

    with pytest.raises(ChannelToolError) as excinfo:
        tools.call(ASK_CHANNEL, {}, profile="root")
    assert excinfo.value.reason == "unknown_profile"


def test_revoked_token_is_rejected(settings):
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=_default_admin_topics()
    )
    token = _register(contexts, topics_registry)
    contexts.revoke(token)

    error = _assert_denied(
        tools, {"tool_context_token": token}, reason="no_active_context"
    )

    assert token not in error.message
    assert all(client.calls == [] for client in clients.values())


def test_source_must_be_a_registered_topic_that_allows_the_tool(settings):
    tools, topics_registry, _sessions, contexts, _clients, _telegram = _build(
        settings, topics=_default_admin_topics()
    )

    unassigned_token = contexts.register(
        profile="admin",
        chat_id=FORUM_CHAT,
        message_thread_id=99,
        owner_user_id=OWNER,
        topic=unassigned_topic(FORUM_CHAT, 99),
    )
    _assert_denied(
        tools, {"tool_context_token": unassigned_token}, reason="source_not_registered"
    )

    whatsapp_token = _register(contexts, topics_registry, thread_id=43)
    _assert_denied(
        tools,
        {"tool_context_token": whatsapp_token},
        tool=DISPATCH_TO_CHANNEL,
        reason="tool_not_allowed",
    )


def test_source_topic_owner_must_match_sender(settings):
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=_default_admin_topics()
    )
    token = _register(contexts, topics_registry, owner=OTHER_OWNER)

    _assert_denied(tools, {"tool_context_token": token}, reason="source_owner_mismatch")
    assert all(client.calls == [] for client in clients.values())


def test_destination_authorization_rules(settings):
    tools, topics_registry, _sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics()
    )
    token = _register(contexts, topics_registry)
    field = "pergunta"

    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "missing", field: QUESTION},
        reason="channel_not_found",
    )
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "agenda", field: QUESTION},
        reason="same_channel",
    )
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "orphan", field: QUESTION},
        reason="channel_owner_missing",
    )
    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "other", field: QUESTION},
        reason="channel_owner_mismatch",
    )
    for tool in (ASK_CHANNEL, DISPATCH_TO_CHANNEL):
        _assert_denied(
            tools,
            {"tool_context_token": token, "canal": "quiet", field: QUESTION},
            tool=tool,
            reason="channel_notify_disabled",
        )
    assert all(client.calls == [] for client in clients.values())
    assert telegram.messages == []


def test_ambiguous_destination_alias_is_rejected(settings):
    topics = _default_admin_topics() + [
        _topic(47, "dup", name="Dup", tools=()),
        _topic(48, "Dup", name="Other Dup", tools=()),
    ]
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=topics
    )
    token = _register(contexts, topics_registry)

    _assert_denied(
        tools,
        {"tool_context_token": token, "canal": "dup", "pergunta": QUESTION},
        reason="channel_ambiguous",
    )
    assert all(client.calls == [] for client in clients.values())


# --- Failure and safety paths ---


def test_destination_hermes_failure_is_reported_safely(settings, caplog):
    clients = {
        "admin": FakeHermesClient(
            "admin", replies=[HermesError("hermes returned HTTP 500", status_code=500)]
        )
    }
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, _sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)

    with caplog.at_level(logging.WARNING, logger="worker.channels"):
        error = _assert_denied(
            tools, {"tool_context_token": token}, reason="channel_call_failed"
        )

    assert "hermes returned HTTP 500" not in error.message
    assert telegram.messages == []
    assert "channel_tool_failed tool=ask_channel stage=hermes" in caplog.text
    assert "error_type=HermesError" in caplog.text
    assert "status_code=500" in caplog.text


def test_dispatch_delivery_failure_reports_action_was_executed(settings):
    clients = {"admin": FakeHermesClient("admin", replies=["done"])}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, _sessions, contexts, clients, telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    telegram.fail = True
    token = _register(contexts, topics_registry)

    error = _assert_denied(
        tools,
        {"tool_context_token": token, "acao": ACTION, "canal": "whatsapp"},
        tool=DISPATCH_TO_CHANNEL,
        reason="dispatch_delivery_failed",
    )

    assert "executed" in error.message
    assert len(clients["admin"].calls) == 1


def test_nested_turn_cannot_call_channel_tools_again(settings):
    outcomes: list[ChannelToolError] = []
    holder: dict = {}

    def nested_call(_text: str) -> None:
        token = holder["token"]
        try:
            holder["tools"].call(
                ASK_CHANNEL,
                {"canal": "whatsapp", "pergunta": "again", "tool_context_token": token},
                profile="admin",
            )
        except ChannelToolError as exc:
            outcomes.append(exc)

    clients = {"admin": FakeHermesClient("admin", replies=["outer answer"], on_chat=nested_call)}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, _sessions, contexts, clients, _telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)
    holder.update({"token": token, "tools": tools})

    result = tools.call(
        ASK_CHANNEL,
        {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
        profile="admin",
    )

    assert result == "outer answer"
    assert [error.reason for error in outcomes] == ["nested_call_in_progress"]
    assert len(clients["admin"].calls) == 1


def test_nested_turn_recovers_paused_session_on_destination_topic(settings, caplog):
    paused = HermesError(
        "hermes returned HTTP 409", status_code=409, error_code="unknown_execution"
    )
    clients = {"admin": FakeHermesClient("admin", replies=[paused, "Recovered"])}
    clients.update(
        {name: FakeHermesClient(name) for name in ("guest", "casa", "partner")}
    )
    tools, topics_registry, sessions, contexts, clients, _telegram = _build(
        settings, topics=_default_admin_topics(), clients=clients
    )
    token = _register(contexts, topics_registry)

    with caplog.at_level(logging.WARNING):
        result = tools.call(
            ASK_CHANNEL,
            {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
            profile="admin",
        )

    assert result == "Recovered"
    base = f"harpy-admin-{FORUM_CHAT}-t43"
    new_session_id = clients["admin"].calls[1][1]
    assert re.fullmatch(rf"{re.escape(base)}-r[0-9a-f]{{12}}", new_session_id)
    assert clients["admin"].fork_calls == [(base, new_session_id)]
    assert sessions.current("admin", FORUM_CHAT, 43) == new_session_id
    assert "session_auto_recovered" in caplog.text


def test_channel_tool_logs_never_contain_token_text_or_ids(settings, caplog):
    tools, topics_registry, _sessions, contexts, _clients, _telegram = _build(
        settings, topics=_default_admin_topics()
    )
    token = _register(contexts, topics_registry)

    with caplog.at_level(logging.DEBUG, logger="worker.channels"):
        tools.call(
            ASK_CHANNEL,
            {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
            profile="admin",
        )
        with pytest.raises(ChannelToolError):
            tools.call(
                ASK_CHANNEL,
                {"canal": "quiet", "pergunta": QUESTION, "tool_context_token": token},
                profile="admin",
            )

    assert token not in caplog.text
    assert QUESTION not in caplog.text
    assert str(FORUM_CHAT) not in caplog.text
    assert "channel_tool" in caplog.text


# --- Out-of-band stop for nested channel turns ---


class _ChannelStopHandle:
    def __init__(self, client):
        self.client = client
        self.run_id = "run-nested"
        self.stop_calls = 0

    def request_stop(self) -> bool:
        self.stop_calls += 1
        self.client.stop_event.set()
        return True


class _InFlightChannelClient(FakeHermesClient):
    def __init__(self, profile: str):
        super().__init__(profile)
        self.started = threading.Event()
        self.stop_event = threading.Event()
        self.handle = None

    def chat(self, *, text: str, session_id: str, session_key: str, on_run_started=None) -> str:
        self.calls.append((text, session_id, session_key))
        self.handle = _ChannelStopHandle(self)
        if on_run_started is not None:
            on_run_started(self.handle)
        self.started.set()
        if self.stop_event.wait(timeout=3.0):
            raise HermesRunCancelled("stopped")
        return f"{self.profile} answer"


def test_stop_cancels_nested_channel_turn_with_parent_topic(settings, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.channels")
    registry = ActiveTurnRegistry()
    admin = _InFlightChannelClient("admin")
    clients = {
        "admin": admin,
        "guest": FakeHermesClient("guest"),
        "casa": FakeHermesClient("casa"),
        "partner": FakeHermesClient("partner"),
    }
    tools, topics_registry, _sessions, contexts, _clients, _telegram = _build(
        settings,
        topics=_default_admin_topics(),
        clients=clients,
        active_turns=registry,
    )
    token = _register(contexts, topics_registry)
    result: dict[str, object] = {}

    def run():
        try:
            tools.call(
                ASK_CHANNEL,
                {"canal": "whatsapp", "pergunta": QUESTION, "tool_context_token": token},
                profile="admin",
            )
        except BaseException as exc:  # noqa: BLE001 - captured for assertions
            result["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    assert admin.started.wait(timeout=2.0)
    assert registry.active_count() == 1

    stop_result = registry.request_stop(
        scope="topic", chat_id=FORUM_CHAT, message_thread_id=42
    )
    thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert stop_result.matched == 1
    assert stop_result.stopping == 1
    assert admin.handle.stop_calls == 1
    assert isinstance(result["error"], ChannelToolError)
    assert result["error"].reason == "channel_call_cancelled"
    assert registry.active_count() == 0
    assert "channel_tool_stopped" in caplog.text
