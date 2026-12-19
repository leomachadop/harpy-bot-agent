from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

import pytest

from worker.hermes import HermesError
from worker.processor import MessageProcessor, ProcessingHeartbeat, TypingIndicator
from worker.profiles import ProfileRouter
from worker.tests.conftest import ERROR_REPLY_TEXT, make_payload, make_sqs_message

CHAT_ID = 123456789
SECRET_TEXT = "super secret user instruction text"


class FakeTelegram:
    def __init__(self, events, *, fail_send_message: int = 0, fail_error_reply: bool = False):
        self.events = events
        self.fail_send_message = fail_send_message
        self.fail_error_reply = fail_error_reply
        self.typing_calls: list[tuple[int, str]] = []
        self.messages: list[tuple[int, str]] = []
        self._lock = threading.Lock()

    def count_typing(self) -> int:
        with self._lock:
            return len(self.typing_calls)

    def send_chat_action(self, chat_id: int, action: str = "typing") -> None:
        with self._lock:
            self.typing_calls.append((chat_id, action))
            self.events.append(("telegram", "sendChatAction", chat_id, action))

    def send_message(self, chat_id: int, text: str) -> int:
        if self.fail_send_message > 0:
            self.fail_send_message -= 1
            raise RuntimeError("telegram down")
        if self.fail_error_reply and text == ERROR_REPLY_TEXT:
            raise RuntimeError("error reply failed")
        with self._lock:
            self.messages.append((chat_id, text))
            self.events.append(("telegram", "sendMessage", chat_id, text))
        return 1


class FakeSqs:
    def __init__(self, events, *, fail_visibility: bool = False, fail_delete: bool = False):
        self.events = events
        self.fail_visibility = fail_visibility
        self.fail_delete = fail_delete
        self.deleted: list[str] = []
        self.visibility_calls: list[tuple[str, int]] = []
        self.visibility_extended = threading.Event()

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        if self.fail_delete:
            self.events.append(("sqs", "delete_failed", ReceiptHandle))
            raise RuntimeError("delete failed")
        self.deleted.append(ReceiptHandle)
        self.events.append(("sqs", "delete", ReceiptHandle))

    def change_message_visibility(
        self, *, QueueUrl: str, ReceiptHandle: str, VisibilityTimeout: int
    ) -> None:
        self.visibility_calls.append((ReceiptHandle, VisibilityTimeout))
        self.events.append(("sqs", "visibility", ReceiptHandle, VisibilityTimeout))
        if self.fail_visibility:
            raise RuntimeError("visibility failed")
        self.visibility_extended.set()


class FakeHermesClient:
    def __init__(self, events, profile: str, *, reply: str = "Hermes reply", error=None, on_chat=None):
        self.events = events
        self.profile = profile
        self.reply = reply
        self.error = error
        self.on_chat = on_chat
        self.calls: list[tuple[str, str, str]] = []

    def chat(self, *, text: str, session_id: str, session_key: str) -> str:
        self.calls.append((text, session_id, session_key))
        self.events.append(("hermes", self.profile, "chat", session_id, session_key))
        if self.on_chat is not None:
            self.on_chat()
        if self.error is not None:
            raise self.error
        return self.reply


class ScriptedHermesClient:
    """Hermes fake with scripted chat/fork outcomes for recovery tests."""

    def __init__(self, events, profile: str, *, chat_outcomes, fork_outcomes=None):
        self.events = events
        self.profile = profile
        self.chat_outcomes = list(chat_outcomes)
        self.fork_outcomes = list(fork_outcomes or [])
        self.calls: list[tuple[str, str, str]] = []
        self.fork_calls: list[tuple[str, str]] = []

    def chat(self, *, text: str, session_id: str, session_key: str) -> str:
        self.calls.append((text, session_id, session_key))
        self.events.append(("hermes", self.profile, "chat", session_id, session_key))
        outcome = self.chat_outcomes.pop(0) if self.chat_outcomes else "Hermes reply"
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def fork_session(self, *, source_session_id: str, new_session_id: str) -> None:
        self.fork_calls.append((source_session_id, new_session_id))
        self.events.append(
            ("hermes", self.profile, "fork", source_session_id, new_session_id)
        )
        if self.fork_outcomes:
            outcome = self.fork_outcomes.pop(0)
            if isinstance(outcome, BaseException):
                raise outcome


def _paused_error() -> HermesError:
    return HermesError(
        "hermes returned HTTP 409", status_code=409, error_code="unknown_execution"
    )


def _build_scripted(settings, *, chat_outcomes, fork_outcomes=None):
    events: list[tuple] = []
    telegram = FakeTelegram(events)
    sqs = FakeSqs(events)
    admin = ScriptedHermesClient(
        events, "admin", chat_outcomes=chat_outcomes, fork_outcomes=fork_outcomes
    )
    clients = {
        name: admin if name == "admin" else FakeHermesClient(events, name)
        for name in ("admin", "guest", "casa", "partner")
    }
    processor = MessageProcessor(settings, sqs, telegram, ProfileRouter(clients))
    return processor, sqs, telegram, admin, events


def _stored_sessions(settings) -> dict:
    path = Path(settings.session_state_path)
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def _build(settings, *, hermes_error=None, on_chat=None, reply="Hermes reply", sqs=None, telegram=None):
    events: list[tuple] = []
    telegram = telegram or FakeTelegram(events)
    sqs = sqs or FakeSqs(events)
    clients = {
        name: FakeHermesClient(events, name, reply=reply, error=hermes_error, on_chat=on_chat)
        for name in ("admin", "guest", "casa", "partner")
    }
    router = ProfileRouter(clients)
    processor = MessageProcessor(settings, sqs, telegram, router)
    return processor, sqs, telegram, clients, events


def test_success_flow_order_and_routing(settings):
    processor, sqs, telegram, clients, events = _build(settings)
    message = make_sqs_message(make_payload(profile="admin", chat_id=CHAT_ID, text=SECRET_TEXT))

    outcome = processor.handle_message(message)

    assert outcome == "replied"
    assert [event[0:2] for event in events] == [
        ("telegram", "sendChatAction"),
        ("hermes", "admin"),
        ("telegram", "sendMessage"),
        ("sqs", "delete"),
    ]
    assert len(clients["admin"].calls) == 1
    prompt_text, session_id, session_key = clients["admin"].calls[0]
    assert prompt_text.endswith(SECRET_TEXT)
    assert f"profile: admin" in prompt_text
    assert f"workspace: {settings.workspaces_root}" in prompt_text
    assert session_id == f"harpy-admin-{CHAT_ID}"
    assert session_key == f"harpy-admin-{CHAT_ID}"
    assert clients["guest"].calls == []
    assert clients["casa"].calls == []
    assert clients["partner"].calls == []
    assert telegram.messages == [(CHAT_ID, "Hermes reply")]
    assert telegram.typing_calls == [(CHAT_ID, "typing")]
    assert sqs.deleted == ["receipt-handle-1"]
    assert sqs.visibility_calls == []


def test_partner_profile_routes_to_partner_client(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(make_payload(profile="partner", chat_id=777, from_id=777))

    assert processor.handle_message(message) == "replied"
    assert len(clients["partner"].calls) == 1
    prompt_text, session_id, session_key = clients["partner"].calls[0]
    assert "profile: partner" in prompt_text
    assert session_id == "harpy-partner-777"
    assert session_key == "harpy-partner-777"
    assert all(clients[name].calls == [] for name in ("admin", "guest", "casa"))


def test_workspace_directory_is_created_and_injected(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(profile="admin", from_id=424242, chat_id=424242)
    )

    assert processor.handle_message(message) == "replied"
    workspace = Path(settings.workspaces_root) / "424242"
    assert workspace.is_dir()
    prompt_text = clients["admin"].calls[0][0]
    assert f"workspace: {workspace}" in prompt_text
    assert "telegram_user_id: 424242" in prompt_text


def test_casa_creates_shared_workspace_and_injects_both_paths(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(profile="casa", from_id=555, chat_id=-100555)
    )

    assert processor.handle_message(message) == "replied"
    assert (Path(settings.workspaces_root) / "555").is_dir()
    assert (Path(settings.workspaces_root) / "shared" / "casa").is_dir()
    prompt_text = clients["casa"].calls[0][0]
    assert f"workspace: {Path(settings.workspaces_root) / '555'}" in prompt_text
    assert (
        f"shared_workspace: {Path(settings.workspaces_root) / 'shared' / 'casa'}"
        in prompt_text
    )


def test_path_traversal_telegram_user_id_is_discarded(settings):
    processor, sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(profile="admin", telegram_user_id="../escape")
    )

    outcome = processor.handle_message(message)

    assert outcome == "discarded_invalid"
    assert sqs.deleted == ["receipt-handle-1"]
    assert all(client.calls == [] for client in clients.values())
    assert not (Path(settings.workspaces_root).parent / "escape").exists()


def test_casa_uses_shared_memory_key_and_per_chat_session(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    group_a = make_sqs_message(
        make_payload(profile="casa", chat_id=-100111, chat_type="supergroup"), receipt_handle="rh-a"
    )
    group_b = make_sqs_message(
        make_payload(profile="casa", chat_id=-100222, chat_type="group"), receipt_handle="rh-b"
    )

    processor.handle_message(group_a)
    processor.handle_message(group_b)

    assert clients["casa"].calls == [
        (
            clients["casa"].calls[0][0],
            "harpy-casa--100111",
            "harpy-casa-household",
        ),
        (
            clients["casa"].calls[1][0],
            "harpy-casa--100222",
            "harpy-casa-household",
        ),
    ]
    assert clients["casa"].calls[0][0].endswith("user instruction here")
    assert clients["casa"].calls[1][0].endswith("user instruction here")


def test_guest_profile_routes_to_guest_client(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(make_payload(profile="guest", chat_id=555))

    assert processor.handle_message(message) == "replied"
    assert len(clients["guest"].calls) == 1
    prompt_text, session_id, session_key = clients["guest"].calls[0]
    assert prompt_text.endswith("user instruction here")
    assert session_id == "harpy-guest-555"
    assert session_key == "harpy-guest-555"
    assert clients["admin"].calls == []


def test_typing_is_refreshed_while_hermes_works_and_stops_afterwards(settings):
    settings = settings.__class__(**{**settings.__dict__, "typing_interval_seconds": 0.01})
    holder: dict = {}

    def on_chat() -> None:
        deadline = time.monotonic() + 3.0
        while holder["telegram"].count_typing() < 2 and time.monotonic() < deadline:
            time.sleep(0.005)

    processor, _sqs, telegram, _clients, _events = _build(settings, on_chat=on_chat)
    holder["telegram"] = telegram

    assert processor.handle_message(make_sqs_message()) == "replied"
    count_after = telegram.count_typing()
    assert count_after >= 2
    time.sleep(0.05)
    assert telegram.count_typing() == count_after


def test_first_failure_schedules_retry_without_reply_or_delete(settings):
    processor, sqs, telegram, _clients, _events = _build(settings, hermes_error=RuntimeError("boom"))
    message = make_sqs_message(receive_count=1)

    outcome = processor.handle_message(message)

    assert outcome == "retry_scheduled"
    assert sqs.visibility_calls == [("receipt-handle-1", settings.sqs_retry_delay_seconds)]
    assert sqs.deleted == []
    assert telegram.messages == []


def test_third_consecutive_failure_sends_friendly_reply_and_deletes(settings):
    processor, sqs, telegram, _clients, events = _build(settings, hermes_error=RuntimeError("boom"))

    outcomes = [
        processor.handle_message(make_sqs_message(receive_count=count))
        for count in (1, 2, 3)
    ]

    assert outcomes == ["retry_scheduled", "retry_scheduled", "poison_pill"]
    assert sqs.deleted == ["receipt-handle-1"]
    assert len(sqs.visibility_calls) == 2
    assert telegram.messages == [(CHAT_ID, ERROR_REPLY_TEXT)]
    # Error reply is delivered before the message is deleted.
    reply_index = events.index(("telegram", "sendMessage", CHAT_ID, ERROR_REPLY_TEXT))
    delete_index = events.index(("sqs", "delete", "receipt-handle-1"))
    assert reply_index < delete_index


def test_poison_pill_without_sqs_attributes_uses_local_failure_counter(settings):
    processor, sqs, telegram, _clients, _events = _build(settings, hermes_error=RuntimeError("boom"))

    outcomes = [
        processor.handle_message(make_sqs_message(receive_count=None))
        for _ in range(3)
    ]

    assert outcomes == ["retry_scheduled", "retry_scheduled", "poison_pill"]
    assert telegram.messages == [(CHAT_ID, ERROR_REPLY_TEXT)]
    assert sqs.deleted == ["receipt-handle-1"]


def test_locally_counted_failures_are_not_lifted_by_stale_attribute(settings):
    processor, _sqs, telegram, _clients, _events = _build(settings, hermes_error=RuntimeError("boom"))

    processor.handle_message(make_sqs_message(receive_count=1))
    processor.handle_message(make_sqs_message(receive_count=1))
    outcome = processor.handle_message(make_sqs_message(receive_count=1))

    assert outcome == "poison_pill"
    assert telegram.messages == [(CHAT_ID, ERROR_REPLY_TEXT)]


def test_success_resets_local_failure_counter(settings):
    events: list[tuple] = []
    telegram = FakeTelegram(events)
    sqs = FakeSqs(events)
    state = {"fail": True}

    class FlakyHermes:
        def __init__(self, name):
            self.name = name

        def chat(self, *, text, session_id, session_key):
            if state["fail"]:
                raise RuntimeError("temporary")
            return "ok"

    router = ProfileRouter(
        {name: FlakyHermes(name) for name in ("admin", "guest", "casa", "partner")}
    )
    processor = MessageProcessor(settings, sqs, telegram, router)

    assert processor.handle_message(make_sqs_message(receive_count=1)) == "retry_scheduled"
    assert processor.handle_message(make_sqs_message(receive_count=2)) == "retry_scheduled"
    state["fail"] = False
    assert processor.handle_message(make_sqs_message(receive_count=3)) == "replied"
    state["fail"] = True

    # Counter was cleared on success: a fresh single failure must not be treated as poison.
    assert processor.handle_message(make_sqs_message(receive_count=1)) == "retry_scheduled"
    assert telegram.messages == [(CHAT_ID, "ok")]


def test_poison_pill_still_deletes_when_error_reply_fails(settings):
    events: list[tuple] = []
    telegram = FakeTelegram(events, fail_error_reply=True)
    processor, sqs, _telegram, _clients, _events = _build(
        settings, hermes_error=RuntimeError("boom"), telegram=telegram
    )

    outcome = processor.handle_message(make_sqs_message(receive_count=3))

    assert outcome == "poison_pill"
    assert sqs.deleted == ["receipt-handle-1"]


def test_telegram_failure_counts_as_processing_failure(settings):
    events: list[tuple] = []
    telegram = FakeTelegram(events, fail_send_message=1)
    processor, sqs, _telegram, _clients, _events = _build(settings, telegram=telegram)

    first = processor.handle_message(make_sqs_message(receive_count=1))
    second = processor.handle_message(make_sqs_message(receive_count=2))

    assert first == "retry_scheduled"
    assert second == "replied"
    assert sqs.deleted == ["receipt-handle-1"]


def test_invalid_payload_is_discarded_without_reply_or_hermes_call(settings):
    processor, sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(body='{"v": 2, "text": "private"}')

    outcome = processor.handle_message(message)

    assert outcome == "discarded_invalid"
    assert sqs.deleted == ["receipt-handle-1"]
    assert telegram.messages == []
    assert telegram.typing_calls == []
    assert all(client.calls == [] for client in clients.values())


def test_delete_failure_after_reply_still_reports_replied(settings, caplog):
    events: list[tuple] = []
    sqs = FakeSqs(events, fail_delete=True)
    processor, _sqs, telegram, _clients, _events = _build(settings, sqs=sqs)

    with caplog.at_level(logging.WARNING):
        outcome = processor.handle_message(make_sqs_message())

    assert outcome == "replied"
    assert telegram.messages == [(CHAT_ID, "Hermes reply")]
    assert "delete_failed" in caplog.text


def test_retry_visibility_failure_is_logged_and_retry_still_scheduled(settings, caplog):
    events: list[tuple] = []
    sqs = FakeSqs(events, fail_visibility=True)
    processor, _sqs, _telegram, _clients, _events = _build(
        settings, hermes_error=RuntimeError("boom"), sqs=sqs
    )

    with caplog.at_level(logging.WARNING):
        outcome = processor.handle_message(make_sqs_message(receive_count=1))

    assert outcome == "retry_scheduled"
    assert "retry_visibility_failed" in caplog.text


def test_processing_heartbeat_extends_visibility_during_long_turn(settings):
    tuned = settings.__class__(
        **{
            **settings.__dict__,
            "sqs_visibility_heartbeat_seconds": 0.01,
            "sqs_processing_visibility_seconds": 120,
        }
    )
    beats: list[int] = []
    holder: dict = {}

    def on_chat() -> None:
        holder["sqs"].visibility_extended.wait(timeout=3.0)

    processor, sqs, _telegram, _clients, _events = _build(tuned, on_chat=on_chat)
    holder["sqs"] = sqs
    processor._on_beat = lambda: beats.append(1)

    outcome = processor.handle_message(make_sqs_message(receipt_handle="rh-long"))

    assert outcome == "replied"
    assert ("rh-long", 120) in sqs.visibility_calls
    assert len(beats) >= 1
    calls_after = len(sqs.visibility_calls)
    time.sleep(0.05)
    assert len(sqs.visibility_calls) == calls_after


def test_processing_heartbeat_context_is_noop_when_disabled(settings):
    events: list[tuple] = []
    sqs = FakeSqs(events)
    with ProcessingHeartbeat(
        sqs,
        queue_url="q",
        receipt_handle="rh",
        interval_seconds=0,
        visibility_seconds=120,
    ):
        time.sleep(0.02)
    assert sqs.visibility_calls == []


def test_typing_indicator_swallows_typing_errors(settings):
    class BrokenTelegram:
        def send_chat_action(self, chat_id, action="typing"):
            raise RuntimeError("typing failed")

    with TypingIndicator(BrokenTelegram(), 1, 0):
        pass


def test_activity_file_is_touched(settings, tmp_path):
    processor, _sqs, _telegram, _clients, _events = _build(settings)
    activity_file = tmp_path / "activity.heartbeat"
    assert not activity_file.exists()

    processor.handle_message(make_sqs_message())

    assert activity_file.exists()
    assert activity_file.read_text(encoding="utf-8").strip()


def test_logs_never_contain_message_text_chat_id_or_secrets(settings, caplog):
    processor, _sqs, _telegram, _clients, _events = _build(
        settings, hermes_error=RuntimeError("boom: " + SECRET_TEXT)
    )

    with caplog.at_level(logging.DEBUG, logger="worker.processor"):
        processor.handle_message(
            make_sqs_message(make_payload(chat_id=CHAT_ID, text=SECRET_TEXT), receive_count=3)
        )
        processor.handle_message(make_sqs_message(make_payload(text=SECRET_TEXT), receive_count=1))

    assert SECRET_TEXT not in caplog.text
    assert str(CHAT_ID) not in caplog.text
    assert "TELEGRAM-SECRET-TOKEN" not in caplog.text
    for key in ("admin-key-0123456789abcdef", "guest-key-0123456789abcdef", "casa-key-0123456789abcdef"):
        assert key not in caplog.text
    assert "poison_pill" in caplog.text
    assert "message_failed" in caplog.text


@pytest.mark.parametrize("receive_count", ["not-a-number", "0", None])
def test_receive_count_falls_back_to_one(settings, receive_count):
    processor, sqs, _telegram, _clients, _events = _build(settings, hermes_error=RuntimeError("boom"))
    message = make_sqs_message(receive_count=receive_count)

    assert processor.handle_message(message) == "retry_scheduled"
    assert sqs.deleted == []


def test_409_unknown_execution_forks_session_and_retries_once(settings, caplog):
    processor, sqs, telegram, client, _events = _build_scripted(
        settings, chat_outcomes=[_paused_error(), "Recovered reply"]
    )
    message = make_sqs_message(
        make_payload(profile="admin", chat_id=CHAT_ID, text=SECRET_TEXT)
    )

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(message)

    assert outcome == "replied"
    assert telegram.messages == [(CHAT_ID, "Recovered reply")]
    assert sqs.deleted == ["receipt-handle-1"]
    base = f"harpy-admin-{CHAT_ID}"
    assert len(client.calls) == 2
    first_text, first_session, first_key = client.calls[0]
    second_text, second_session, second_key = client.calls[1]
    assert first_text == second_text
    assert first_text.endswith(SECRET_TEXT)
    assert first_session == base
    assert first_key == second_key == base
    assert re.fullmatch(rf"{re.escape(base)}-r[0-9a-f]{{12}}", second_session)
    assert client.fork_calls == [(base, second_session)]
    assert "session_auto_recovered" in caplog.text
    assert "method=fork" in caplog.text
    assert SECRET_TEXT not in caplog.text
    assert str(CHAT_ID) not in caplog.text
    assert _stored_sessions(settings) == {base: second_session}

    # Later messages stay on the recovered session.
    client.chat_outcomes.append("Next reply")
    assert (
        processor.handle_message(
            make_sqs_message(
                make_payload(profile="admin", chat_id=CHAT_ID, text="follow up"),
                message_id="sqs-msg-2",
                receipt_handle="receipt-handle-2",
            )
        )
        == "replied"
    )
    assert client.calls[2][1] == second_session
    assert telegram.messages[-1] == (CHAT_ID, "Next reply")


def test_409_recovery_falls_back_to_fresh_session_when_fork_fails(settings, caplog):
    processor, sqs, telegram, client, _events = _build_scripted(
        settings,
        chat_outcomes=[_paused_error(), "Recovered reply"],
        fork_outcomes=[HermesError("hermes returned HTTP 404", status_code=404)],
    )

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(make_sqs_message())

    assert outcome == "replied"
    assert telegram.messages == [(CHAT_ID, "Recovered reply")]
    assert sqs.deleted == ["receipt-handle-1"]
    base = f"harpy-admin-{CHAT_ID}"
    assert len(client.fork_calls) == 1
    new_session = client.calls[1][1]
    assert re.fullmatch(rf"{re.escape(base)}-r[0-9a-f]{{12}}", new_session)
    assert client.fork_calls[0] == (base, new_session)
    assert "session_recovery_fork_failed" in caplog.text
    assert "session_auto_recovered" in caplog.text
    assert "method=reset" in caplog.text
    assert _stored_sessions(settings) == {base: new_session}


def test_409_recovery_retry_failure_uses_normal_failure_policy(settings, caplog):
    processor, sqs, telegram, client, _events = _build_scripted(
        settings,
        chat_outcomes=[
            _paused_error(),
            HermesError("hermes returned HTTP 500", status_code=500),
        ],
    )

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(make_sqs_message(receive_count=1))

    assert outcome == "retry_scheduled"
    assert sqs.deleted == []
    assert sqs.visibility_calls == [
        ("receipt-handle-1", settings.sqs_retry_delay_seconds)
    ]
    assert telegram.messages == []
    assert "session_recovery_failed" in caplog.text
    assert "session_auto_recovered" not in caplog.text
    assert "message_failed" in caplog.text
    base = f"harpy-admin-{CHAT_ID}"
    new_session = client.calls[1][1]
    assert _stored_sessions(settings) == {base: new_session}

    # Next SQS attempt resumes on the recovered session without rotating again.
    client.chat_outcomes.append("Recovered later")
    outcome = processor.handle_message(
        make_sqs_message(receive_count=2, receipt_handle="receipt-handle-2")
    )
    assert outcome == "replied"
    assert client.calls[2][1] == new_session
    assert client.calls[2][2] == base
    assert telegram.messages == [(CHAT_ID, "Recovered later")]


@pytest.mark.parametrize(
    "error",
    [
        HermesError("hermes returned HTTP 409", status_code=409),
        HermesError(
            "hermes returned HTTP 409", status_code=409, error_code="session_active_turn"
        ),
        HermesError(
            "hermes returned HTTP 409", status_code=409, error_code="admission_conflict"
        ),
        HermesError(
            "hermes returned HTTP 500", status_code=500, error_code="unknown_execution"
        ),
        HermesError("hermes returned HTTP 503", status_code=503),
        HermesError("hermes request timed out"),
    ],
)
def test_unrelated_errors_never_trigger_session_recovery(settings, caplog, error):
    processor, sqs, telegram, client, _events = _build_scripted(
        settings, chat_outcomes=[error]
    )

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(make_sqs_message(receive_count=1))

    assert outcome == "retry_scheduled"
    assert len(client.calls) == 1
    assert client.fork_calls == []
    assert telegram.messages == []
    assert sqs.deleted == []
    assert "session_auto_recovered" not in caplog.text
    assert _stored_sessions(settings) == {}


@pytest.mark.parametrize(
    "text",
    ["/reset", "/discard", "/new", "/help", "  /reset now", "/discard@harpy_bot"],
)
def test_hermes_control_commands_are_forwarded_without_context_prefix(settings, text):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(profile="admin", chat_id=CHAT_ID, text=text)
    )

    assert processor.handle_message(message) == "replied"

    prompt_text, session_id, session_key = clients["admin"].calls[0]
    assert prompt_text == text
    assert "[HarpyBot request context]" not in prompt_text
    assert session_id == f"harpy-admin-{CHAT_ID}"
    assert session_key == f"harpy-admin-{CHAT_ID}"
    assert (Path(settings.workspaces_root) / str(CHAT_ID)).is_dir()


@pytest.mark.parametrize("text", ["hello", "please /reset", "/usr/local/bin/tool"])
def test_regular_messages_keep_the_context_prefix(settings, text):
    processor, _sqs, _telegram, clients, _events = _build(settings)

    assert (
        processor.handle_message(make_sqs_message(make_payload(text=text))) == "replied"
    )

    prompt_text = clients["admin"].calls[0][0]
    assert prompt_text.startswith("[HarpyBot request context]")
    assert prompt_text.endswith(text)


def test_slash_command_retry_after_409_stays_raw(settings):
    processor, _sqs, telegram, client, _events = _build_scripted(
        settings, chat_outcomes=[_paused_error(), "reset done"]
    )

    assert (
        processor.handle_message(
            make_sqs_message(
                make_payload(profile="admin", chat_id=CHAT_ID, text="/reset")
            )
        )
        == "replied"
    )

    assert client.calls[0][0] == "/reset"
    assert client.calls[1][0] == "/reset"
    assert telegram.messages == [(CHAT_ID, "reset done")]
