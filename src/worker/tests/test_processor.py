from __future__ import annotations

import json
import logging
import re
import threading
import time
from pathlib import Path

import pytest

from worker.channels import ToolContextRegistry
from worker.control import STOPPED_CONFIRMATION_TEXT, ActiveTurnRegistry
from worker.hermes import HermesError, HermesRunCancelled
from worker.processor import MessageProcessor, ProcessingHeartbeat, TypingIndicator
from worker.profiles import ProfileRouter
from worker.telegram import TelegramError
from worker.tests.conftest import ERROR_REPLY_TEXT, make_payload, make_sqs_message

CHAT_ID = 123456789
SECRET_TEXT = "super secret user instruction text"


class FakeTelegram:
    def __init__(self, events, *, fail_send_message: int = 0, fail_error_reply: bool = False):
        self.events = events
        self.fail_send_message = fail_send_message
        self.fail_error_reply = fail_error_reply
        self.typing_calls: list[tuple[int, str]] = []
        self.typing_threads: list[int | None] = []
        self.messages: list[tuple[int, str]] = []
        self.message_threads: list[int | None] = []
        self.message_topic_labels: list[str | None] = []
        self.created_topics: list[tuple[int, str]] = []
        self.created_topic_id = 42
        self.create_topic_error: BaseException | None = None
        self.files: dict[str, tuple[str, bytes]] = {}
        self.file_downloads: list[str] = []
        self.fail_file_ids: set[str] = set()
        self._lock = threading.Lock()

    def count_typing(self) -> int:
        with self._lock:
            return len(self.typing_calls)

    def create_forum_topic(self, chat_id: int, name: str) -> int:
        if self.create_topic_error is not None:
            raise self.create_topic_error
        self.created_topics.append((chat_id, name))
        return self.created_topic_id

    def send_chat_action(
        self, chat_id: int, action: str = "typing", *, message_thread_id: int | None = None
    ) -> None:
        with self._lock:
            self.typing_calls.append((chat_id, action))
            self.typing_threads.append(message_thread_id)
            self.events.append(("telegram", "sendChatAction", chat_id, action))

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        topic_label: str | None = None,
    ) -> int:
        if self.fail_send_message > 0:
            self.fail_send_message -= 1
            raise RuntimeError("telegram down")
        if self.fail_error_reply and text == ERROR_REPLY_TEXT:
            raise RuntimeError("error reply failed")
        with self._lock:
            self.messages.append((chat_id, text))
            self.message_threads.append(message_thread_id)
            self.message_topic_labels.append(topic_label)
            self.events.append(("telegram", "sendMessage", chat_id, text))
        return 1

    def get_file(self, file_id: str) -> dict:
        if file_id in self.fail_file_ids or file_id not in self.files:
            raise RuntimeError("telegram file unavailable")
        file_path, content = self.files[file_id]
        return {"file_path": file_path, "file_size": len(content)}

    def download_file(self, file_path: str, destination: Path) -> int:
        content = next(
            (c for p, c in self.files.values() if p == file_path), None
        )
        if content is None:
            raise RuntimeError("telegram file unavailable")
        destination.write_bytes(content)
        self.file_downloads.append(file_path)
        return len(content)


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
        def send_chat_action(self, chat_id, action="typing", *, message_thread_id=None):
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


# --- Forum topics ---


def _write_topics(settings, profile: str, topics: list[dict]) -> Path:
    path = Path(settings.workspaces_root) / profile / "topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": 1, "topics": topics}), encoding="utf-8"
    )
    return path


def test_topic_message_isolates_casa_session_and_replies_in_thread(settings):
    _write_topics(
        settings,
        "casa",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "name": "financeiro",
                "role": "finance",
                "tools": ["web", "memory"],
                "can_notify": True,
            }
        ],
    )
    processor, _sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="casa",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=555,
            message_thread_id=42,
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text, session_id, session_key = clients["casa"].calls[0]
    assert session_id == "harpy-casa--100999-t42"
    assert session_key == "harpy-casa-household"
    assert prompt_text.startswith("[HarpyBot request context]\n")
    assert "profile: casa" in prompt_text
    assert "telegram_user_id: 555" in prompt_text
    assert "chat_id: -100999" in prompt_text
    assert "message_thread_id: 42" in prompt_text
    assert "topic_name: financeiro" in prompt_text
    assert "topic_role: finance" in prompt_text
    assert "topic_tools: web, memory" in prompt_text
    assert "topic_can_notify: true" in prompt_text
    assert "[/HarpyBot request context]\n\nuser instruction here" in prompt_text
    assert telegram.messages == [(-100999, "Hermes reply")]
    assert telegram.message_threads == [42]
    assert telegram.typing_threads == [42]


def test_admin_topic_scopes_session_and_memory_key_to_thread(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=111,
            message_thread_id=7,
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text, session_id, session_key = clients["admin"].calls[0]
    assert session_id == "harpy-admin--100999-t7"
    assert session_key == "harpy-admin--100999-t7"
    # No topics.json for the profile -> legacy context without topic lines.
    assert "topic_role" not in prompt_text
    assert "message_thread_id:" not in prompt_text
    assert telegram.messages == [(-100999, "Hermes reply")]
    assert telegram.message_threads == [7]
    assert telegram.typing_threads == [7]


def test_unlisted_topic_in_existing_topics_file_gets_unassigned_defaults(settings):
    _write_topics(
        settings,
        "casa",
        [{"chat_id": -100999, "message_thread_id": 1, "role": "home"}],
    )
    processor, _sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="casa",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=555,
            message_thread_id=999,
        )
    )

    assert processor.handle_message(message) == "replied"
    prompt_text, session_id, _session_key = clients["casa"].calls[0]
    assert session_id == "harpy-casa--100999-t999"
    assert "topic_role: unassigned" in prompt_text
    assert "topic_tools: none" in prompt_text
    assert "topic_can_notify: false" in prompt_text
    assert telegram.message_threads == [999]


def test_topic_and_general_messages_do_not_share_sessions(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    general = make_sqs_message(
        make_payload(profile="casa", chat_id=-100999, chat_type="supergroup"),
        receipt_handle="rh-general",
    )
    topic = make_sqs_message(
        make_payload(
            profile="casa",
            chat_id=-100999,
            chat_type="supergroup",
            message_thread_id=42,
        ),
        receipt_handle="rh-topic",
    )

    processor.handle_message(general)
    processor.handle_message(topic)

    assert clients["casa"].calls[0][1] == "harpy-casa--100999"
    assert clients["casa"].calls[1][1] == "harpy-casa--100999-t42"


def test_poison_pill_error_reply_stays_in_topic_thread(settings):
    processor, _sqs, telegram, _clients, _events = _build(
        settings, hermes_error=RuntimeError("boom")
    )
    message = make_sqs_message(
        make_payload(
            profile="casa",
            chat_id=-100999,
            chat_type="supergroup",
            message_thread_id=77,
        ),
        receive_count=3,
    )

    assert processor.handle_message(message) == "poison_pill"
    assert telegram.messages == [(-100999, ERROR_REPLY_TEXT)]
    assert telegram.message_threads == [77]
    assert telegram.typing_threads == [77]


def test_409_recovery_in_topic_persists_topic_scoped_session(settings, caplog):
    processor, _sqs, telegram, client, _events = _build_scripted(
        settings, chat_outcomes=[_paused_error(), "Recovered reply"]
    )
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=-100999,
            chat_type="supergroup",
            message_thread_id=42,
            text=SECRET_TEXT,
        )
    )

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(message)

    assert outcome == "replied"
    base = "harpy-admin--100999-t42"
    assert len(client.calls) == 2
    assert client.calls[0][1] == base
    assert client.calls[0][2] == base
    assert re.fullmatch(rf"{re.escape(base)}-r[0-9a-f]{{12}}", client.calls[1][1])
    assert client.fork_calls == [(base, client.calls[1][1])]
    assert _stored_sessions(settings) == {base: client.calls[1][1]}
    assert telegram.messages == [(-100999, "Recovered reply")]
    assert telegram.message_threads == [42]
    assert telegram.typing_threads == [42]
    assert SECRET_TEXT not in caplog.text
    assert "session_auto_recovered" in caplog.text


# --- Phase 2: tool context token injection ---


class _TokenCapturingClient(FakeHermesClient):
    def __init__(self, events, profile, contexts):
        super().__init__(events, profile, reply="ok")
        self._contexts = contexts
        self.captured_prompt = ""
        self.seen_context = None
        self.seen_active = None

    def chat(self, *, text: str, session_id: str, session_key: str) -> str:
        self.captured_prompt = text
        match = re.search(r"tool_context_token: (\S+)", text)
        if match is not None:
            token = match.group(1)
            self.seen_context = self._contexts.lookup(token, profile=self.profile)
            self.seen_active = self._contexts.active_count()
        return super().chat(text=text, session_id=session_id, session_key=session_key)


def _build_with_tool_contexts(settings, *, hermes_error=None):
    events: list[tuple] = []
    telegram = FakeTelegram(events)
    sqs = FakeSqs(events)
    contexts = ToolContextRegistry()
    admin = _TokenCapturingClient(events, "admin", contexts)
    clients = {"admin": admin}
    for name in ("guest", "casa", "partner"):
        clients[name] = FakeHermesClient(events, name, error=hermes_error)
    admin.error = hermes_error
    processor = MessageProcessor(
        settings, sqs, telegram, ProfileRouter(clients), tool_contexts=contexts
    )
    return processor, sqs, telegram, clients, contexts


def test_topic_turn_registers_and_revokes_tool_context_token(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "name": "Agenda",
                "role": "agenda",
                "tools": ["ask_channel"],
                "can_notify": True,
                "owner_user_id": "111",
            }
        ],
    )
    processor, _sqs, telegram, clients, contexts = _build_with_tool_contexts(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=111,
            message_thread_id=42,
            text="organize minha agenda",
        )
    )

    assert processor.handle_message(message) == "replied"

    admin = clients["admin"]
    assert "owner_user_id: 111" in admin.captured_prompt
    assert "tool_context_token: " in admin.captured_prompt
    context = admin.seen_context
    assert context is not None
    assert (context.profile, context.chat_id, context.message_thread_id) == (
        "admin",
        -100999,
        42,
    )
    assert (context.owner_user_id, context.role) == ("111", "agenda")
    assert admin.seen_active == 1
    # Revoked as soon as the Hermes turn ends.
    assert contexts.active_count() == 0
    assert telegram.message_threads == [42]


def test_tool_context_token_is_not_injected_for_non_topic_or_slash_turns(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "role": "agenda",
                "tools": ["ask_channel"],
                "owner_user_id": "111",
            }
        ],
    )
    processor, _sqs, _telegram, clients, contexts = _build_with_tool_contexts(settings)

    processor.handle_message(
        make_sqs_message(
            make_payload(profile="admin", chat_id=111, chat_type="private", from_id=111)
        )
    )
    assert "tool_context_token:" not in clients["admin"].captured_prompt
    assert "owner_user_id:" not in clients["admin"].captured_prompt

    processor.handle_message(
        make_sqs_message(
            make_payload(
                profile="admin",
                chat_id=-100999,
                chat_type="supergroup",
                from_id=111,
                message_thread_id=42,
                text="/reset",
            ),
            receipt_handle="rh-slash",
        )
    )
    assert clients["admin"].captured_prompt == "/reset"
    assert contexts.active_count() == 0


def test_tool_context_token_is_revoked_when_turn_fails(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "role": "agenda",
                "tools": ["ask_channel"],
                "owner_user_id": "111",
            }
        ],
    )
    processor, _sqs, _telegram, _clients, contexts = _build_with_tool_contexts(
        settings, hermes_error=RuntimeError("boom")
    )

    outcome = processor.handle_message(
        make_sqs_message(
            make_payload(
                profile="admin",
                chat_id=-100999,
                chat_type="supergroup",
                from_id=111,
                message_thread_id=42,
            ),
            receive_count=1,
        )
    )

    assert outcome == "retry_scheduled"
    assert contexts.active_count() == 0


# --- Phase 2: /newtopic control command ---


def _newtopic_message(
    text: str,
    *,
    profile: str = "admin",
    chat_type: str = "supergroup",
    chat_id: int = -100999,
    from_id: int = 111,
    thread_id: int | None = None,
    receipt_handle: str = "rh-topic-cmd",
) -> dict:
    overrides: dict = {
        "profile": profile,
        "chat_type": chat_type,
        "chat_id": chat_id,
        "from_id": from_id,
        "text": text,
    }
    if thread_id is not None:
        overrides["message_thread_id"] = thread_id
    return make_sqs_message(make_payload(**overrides), receipt_handle=receipt_handle)


def _stored_admin_topics(settings) -> dict:
    path = Path(settings.workspaces_root) / "admin" / "topics.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_newtopic_admin_creates_topic_registers_and_replies(settings, caplog):
    processor, sqs, telegram, clients, _events = _build(settings)
    message = _newtopic_message(
        "/newtopic role=finance name=Financeiro tools=ask_channel,dispatch_to_channel notify=true"
    )

    with caplog.at_level(logging.INFO, logger="worker.processor"):
        outcome = processor.handle_message(message)

    assert outcome == "topic_created"
    assert telegram.created_topics == [(-100999, "Financeiro")]
    assert telegram.messages == [
        (
            -100999,
            "Topic 'Financeiro' created (role: finance, tools: ask_channel, dispatch_to_channel, can_notify: true).",
        )
    ]
    assert telegram.message_threads == [None]
    assert sqs.deleted == ["rh-topic-cmd"]
    assert all(client.calls == [] for client in clients.values())
    assert _stored_admin_topics(settings) == {
        "version": 1,
        "topics": [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "name": "Financeiro",
                "role": "finance",
                "tools": ["ask_channel", "dispatch_to_channel"],
                "can_notify": True,
                "owner_user_id": "111",
            }
        ],
    }
    # The processor's shared registry sees the new topic immediately.
    job = processor._topics.resolve("admin", -100999, 42)
    assert job is not None and job.role == "finance"
    assert "topic_command outcome=created" in caplog.text
    assert "Financeiro" not in caplog.text


def test_newtopic_reply_goes_to_the_origin_topic(settings):
    processor, _sqs, telegram, _clients, _events = _build(settings)

    outcome = processor.handle_message(
        _newtopic_message(
            "/newtopic@harpy_leo_bot role=agenda name=Agenda", thread_id=7
        )
    )

    assert outcome == "topic_created"
    assert telegram.created_topics == [(-100999, "Agenda")]
    assert telegram.message_threads == [7]


def test_newtopic_in_admin_private_chat_infers_single_forum_from_topics_file(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100555,
                "message_thread_id": 7,
                "name": "Geral",
                "role": "geral",
                "tools": [],
                "can_notify": False,
                "owner_user_id": "111",
            }
        ],
    )
    processor, _sqs, telegram, _clients, _events = _build(settings)

    outcome = processor.handle_message(
        _newtopic_message(
            "/newtopic role=agenda name=Agenda notify=true",
            chat_type="private",
            chat_id=111,
            from_id=111,
        )
    )

    assert outcome == "topic_created"
    assert telegram.created_topics == [(-100555, "Agenda")]
    stored = _stored_admin_topics(settings)
    assert [entry["role"] for entry in stored["topics"]] == ["geral", "agenda"]
    assert stored["topics"][1]["chat_id"] == -100555
    assert telegram.messages[0][0] == 111


def test_newtopic_in_private_chat_without_single_known_forum_is_rejected(settings):
    processor, sqs, telegram, clients, _events = _build(settings)
    message = _newtopic_message(
        "/newtopic role=agenda name=Agenda",
        chat_type="private",
        chat_id=111,
        from_id=111,
    )

    outcome = processor.handle_message(message)

    assert outcome == "topic_rejected"
    assert telegram.created_topics == []
    assert "Send /newtopic inside the forum group" in telegram.messages[0][1]
    assert sqs.deleted == ["rh-topic-cmd"]
    assert all(client.calls == [] for client in clients.values())

    _write_topics(
        settings,
        "admin",
        [
            {"chat_id": -100555, "message_thread_id": 1, "role": "a"},
            {"chat_id": -100666, "message_thread_id": 2, "role": "b"},
        ],
    )
    outcome = processor.handle_message(
        _newtopic_message(
            "/newtopic role=agenda name=Agenda",
            chat_type="private",
            chat_id=111,
            from_id=111,
            receipt_handle="rh-topic-cmd-2",
        )
    )
    assert outcome == "topic_rejected"
    assert telegram.created_topics == []


def test_newtopic_is_rejected_for_non_admin_profiles(settings):
    processor, sqs, telegram, clients, _events = _build(settings)

    outcome = processor.handle_message(
        _newtopic_message("/newtopic role=finance name=Financeiro", profile="guest")
    )

    assert outcome == "topic_rejected"
    assert telegram.messages == [(-100999, "Only the admin profile can create topics.")]
    assert telegram.created_topics == []
    assert sqs.deleted == ["rh-topic-cmd"]
    assert all(client.calls == [] for client in clients.values())


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("/newtopic", "missing_options"),
        ("/newtopic finance", "missing_options"),
        ("/newtopic role=finance notify=maybe", "invalid_notify"),
        ("/newtopic role=bad role", "invalid_role"),
        ("/newtopic role=finance color=blue", "unknown_option"),
    ],
)
def test_newtopic_invalid_syntax_replies_usage_without_creating(settings, text, reason):
    processor, sqs, telegram, clients, _events = _build(settings)

    outcome = processor.handle_message(_newtopic_message(text))

    assert outcome == "topic_rejected"
    assert telegram.created_topics == []
    reply = telegram.messages[0][1]
    assert f"({reason})" in reply
    assert "Usage: /newtopic" in reply
    assert sqs.deleted == ["rh-topic-cmd"]
    assert all(client.calls == [] for client in clients.values())


def test_newtopic_rejects_duplicate_alias_before_calling_telegram(settings):
    path = _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 7,
                "name": "Financeiro",
                "role": "finance",
                "tools": [],
                "can_notify": False,
                "owner_user_id": "111",
            }
        ],
    )
    before = path.read_text(encoding="utf-8")
    processor, sqs, telegram, _clients, _events = _build(settings)

    outcome = processor.handle_message(
        _newtopic_message("/newtopic role=agenda name=financeiro")
    )

    assert outcome == "topic_rejected"
    assert "(duplicate_alias)" in telegram.messages[0][1]
    assert telegram.created_topics == []
    assert path.read_text(encoding="utf-8") == before
    assert sqs.deleted == ["rh-topic-cmd"]


def test_newtopic_telegram_failure_replies_and_deletes_without_registering(settings):
    processor, sqs, telegram, clients, _events = _build(settings)
    telegram.create_topic_error = TelegramError(
        "telegram api returned HTTP 400", status_code=400
    )

    outcome = processor.handle_message(
        _newtopic_message("/newtopic role=finance name=Financeiro")
    )

    assert outcome == "topic_failed"
    assert "Telegram refused to create the topic" in telegram.messages[0][1]
    assert sqs.deleted == ["rh-topic-cmd"]
    assert not (Path(settings.workspaces_root) / "admin" / "topics.json").exists()
    assert all(client.calls == [] for client in clients.values())


def test_newtopic_registration_failure_reports_created_thread_and_deletes(
    settings, monkeypatch
):
    processor, sqs, telegram, clients, _events = _build(settings)

    def boom(profile, topic):
        raise OSError("disk full")

    monkeypatch.setattr(processor._topics, "register_topic", boom)

    outcome = processor.handle_message(
        _newtopic_message("/newtopic role=finance name=Financeiro")
    )

    assert outcome == "topic_failed"
    reply = telegram.messages[0][1]
    assert "Topic 'Financeiro' was created in Telegram (message_thread_id: 42)" in reply
    assert "OSError" in reply
    assert sqs.deleted == ["rh-topic-cmd"]
    assert all(client.calls == [] for client in clients.values())


def test_photo_attachment_is_saved_untouched_and_path_injected(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    content = b"\xff\xd8\xff\xe0raw-jpeg-bytes"
    telegram.files["file-1"] = ("photos/file_42.jpg", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=778,
            text="legenda da foto",
            attachments=[
                {
                    "kind": "photo",
                    "file_id": "file-1",
                    "file_unique_id": "u1",
                    "width": 1280,
                    "height": 960,
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"

    incoming = Path(settings.workspaces_root) / "424242" / "incoming"
    saved = sorted(incoming.iterdir())
    assert len(saved) == 1
    assert saved[0].suffix == ".jpg"
    assert saved[0].read_bytes() == content
    assert not list(incoming.glob("*.part"))
    prompt_text = clients["admin"].calls[0][0]
    assert f"path={saved[0]}" in prompt_text
    assert "kind=photo" in prompt_text
    assert "width=1280" in prompt_text
    assert "height=960" in prompt_text
    assert prompt_text.endswith("legenda da foto")
    assert telegram.file_downloads == ["photos/file_42.jpg"]


def test_image_document_without_caption_uses_placeholder_and_metadata(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    content = b"\x89PNG\r\n\x1a\nraw-png"
    telegram.files["doc-1"] = ("documents/file_7.png", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=779,
            text="",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-1",
                    "file_name": "original.png",
                    "mime_type": "image/png",
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"

    incoming = Path(settings.workspaces_root) / "424242" / "incoming"
    saved = sorted(incoming.iterdir())
    assert len(saved) == 1
    assert saved[0].suffix == ".png"
    assert saved[0].read_bytes() == content
    prompt_text = clients["admin"].calls[0][0]
    assert "[attachment received without caption]" in prompt_text
    assert "mime_type=image/png" in prompt_text
    assert "original_name=original.png" in prompt_text


def test_attachment_download_failure_does_not_block_reply(settings, caplog):
    processor, _sqs, telegram, clients, _events = _build(settings)
    telegram.fail_file_ids.add("missing")
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=780,
            text="ainda responde",
            attachments=[{"kind": "photo", "file_id": "missing"}],
        )
    )

    with caplog.at_level("WARNING"):
        assert processor.handle_message(message) == "replied"

    assert telegram.messages == [(424242, "Hermes reply")]
    prompt_text = clients["admin"].calls[0][0]
    assert "path=" not in prompt_text
    assert "attachment_failed" in caplog.text


# --- Out-of-band stop (/stop) ---


class _StopHandle:
    def __init__(self, client):
        self.client = client
        self.run_id = "run-test"
        self.stop_calls = 0

    def request_stop(self) -> bool:
        self.stop_calls += 1
        self.client.cancelled = True
        self.client.stop_event.set()
        return True


class _InFlightHermesClient:
    """Fake Hermes client that blocks until its run handle is stopped."""

    def __init__(self, events, profile):
        self.events = events
        self.profile = profile
        self.calls: list[tuple[str, str, str]] = []
        self.started = threading.Event()
        self.stop_event = threading.Event()
        self.cancelled = False
        self.handle = None

    def chat(self, *, text, session_id, session_key, on_run_started=None):
        self.calls.append((text, session_id, session_key))
        self.events.append(("hermes", self.profile, "chat", session_id, session_key))
        self.handle = _StopHandle(self)
        if on_run_started is not None:
            on_run_started(self.handle)
        self.started.set()
        self.stop_event.wait(timeout=3.0)
        if self.cancelled:
            raise HermesRunCancelled("stopped")
        return "Hermes reply"


def _build_inflight(settings, *, telegram=None, contexts=None):
    events: list[tuple] = []
    telegram = telegram or FakeTelegram(events)
    sqs = FakeSqs(events)
    admin = _InFlightHermesClient(events, "admin")
    clients = {"admin": admin}
    for name in ("guest", "casa", "partner"):
        clients[name] = FakeHermesClient(events, name)
    registry = ActiveTurnRegistry()
    processor = MessageProcessor(
        settings,
        sqs,
        telegram,
        ProfileRouter(clients),
        tool_contexts=contexts,
        active_turns=registry,
    )
    return processor, sqs, telegram, admin, registry, events


def test_stop_cancels_in_flight_turn_and_confirms_in_topic(settings, caplog):
    caplog.set_level(logging.DEBUG)
    processor, sqs, telegram, admin, registry, _events = _build_inflight(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            chat_type="supergroup",
            from_id=111,
            message_thread_id=42,
            text=SECRET_TEXT,
        ),
        receipt_handle="rh-stop",
    )
    result: dict[str, str] = {}

    def run():
        result["outcome"] = processor.handle_message(message)

    thread = threading.Thread(target=run)
    thread.start()
    assert admin.started.wait(timeout=2.0)
    assert registry.active_count() == 1

    stop_result = registry.request_stop(
        scope="topic", chat_id=CHAT_ID, message_thread_id=42
    )
    thread.join(timeout=3.0)

    assert not thread.is_alive()
    assert stop_result.matched == 1
    assert stop_result.stopping == 1
    assert admin.handle.stop_calls == 1
    assert result["outcome"] == "stopped"
    assert telegram.messages == [(CHAT_ID, STOPPED_CONFIRMATION_TEXT)]
    assert telegram.message_threads == [42]
    assert sqs.deleted == ["rh-stop"]
    assert sqs.visibility_calls == []
    assert registry.active_count() == 0
    assert "message_processed profile=admin outcome=stopped" in caplog.text
    assert SECRET_TEXT not in caplog.text


def test_stop_during_preparation_cancels_before_hermes_call(settings):
    events: list[tuple] = []
    telegram = FakeTelegram(events)
    sqs = FakeSqs(events)

    class _NeverCalledClient(FakeHermesClient):
        def chat(self, **kwargs):
            raise AssertionError("hermes should not be called")

    clients = {
        name: _NeverCalledClient(events, name)
        for name in ("admin", "guest", "casa", "partner")
    }
    registry = ActiveTurnRegistry()
    processor = MessageProcessor(
        settings, sqs, telegram, ProfileRouter(clients), active_turns=registry
    )

    def stop_during_attachments(incoming, workspace):
        registry.request_stop(scope="topic", chat_id=CHAT_ID, message_thread_id=None)
        return []

    processor._save_attachments = stop_during_attachments
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            chat_type="private",
            from_id=111,
            text="look at this",
            attachments=[{"kind": "photo", "file_id": "photo-1"}],
        )
    )

    outcome = processor.handle_message(message)

    assert outcome == "stopped"
    assert clients["admin"].calls == []
    assert telegram.typing_calls == []
    assert telegram.messages == [(CHAT_ID, STOPPED_CONFIRMATION_TEXT)]
    assert sqs.deleted == ["receipt-handle-1"]
    assert registry.active_count() == 0


def test_stop_confirmation_failure_still_deletes_message(settings, caplog):
    caplog.set_level(logging.DEBUG)
    events: list[tuple] = []
    telegram = FakeTelegram(events, fail_send_message=1)
    processor, sqs, telegram, admin, registry, _events = _build_inflight(
        settings, telegram=telegram
    )
    message = make_sqs_message(
        make_payload(profile="admin", chat_id=CHAT_ID, chat_type="private", text=SECRET_TEXT),
        receipt_handle="rh-stop-fail",
    )
    result: dict[str, str] = {}

    def run():
        result["outcome"] = processor.handle_message(message)

    thread = threading.Thread(target=run)
    thread.start()
    assert admin.started.wait(timeout=2.0)
    registry.request_stop(scope="topic", chat_id=CHAT_ID, message_thread_id=None)
    thread.join(timeout=3.0)

    assert result["outcome"] == "stopped"
    assert sqs.deleted == ["rh-stop-fail"]
    assert sqs.visibility_calls == []
    assert "stop_confirmation_failed error_type=RuntimeError" in caplog.text
    assert registry.active_count() == 0


def test_stop_revokes_tool_context_token(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "name": "Agenda",
                "role": "agenda",
                "tools": ["ask_channel"],
                "can_notify": True,
                "owner_user_id": "111",
            }
        ],
    )
    events: list[tuple] = []
    telegram = FakeTelegram(events)
    contexts = ToolContextRegistry()
    processor, sqs, telegram, admin, registry, _events = _build_inflight(
        settings, telegram=telegram, contexts=contexts
    )
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=111,
            message_thread_id=42,
            text="organize minha agenda",
        ),
        receipt_handle="rh-stop-token",
    )
    result: dict[str, str] = {}

    def run():
        result["outcome"] = processor.handle_message(message)

    thread = threading.Thread(target=run)
    thread.start()
    assert admin.started.wait(timeout=2.0)
    assert contexts.active_count() == 1

    registry.request_stop(scope="topic", chat_id=-100999, message_thread_id=42)
    thread.join(timeout=3.0)

    assert result["outcome"] == "stopped"
    assert contexts.active_count() == 0
    assert sqs.deleted == ["rh-stop-token"]
    assert telegram.messages == [(-100999, STOPPED_CONFIRMATION_TEXT)]
    assert telegram.message_threads == [42]


def test_stop_targeting_other_topic_does_not_cancel_in_flight_turn(settings):
    processor, _sqs, _telegram, admin, registry, _events = _build_inflight(settings)
    message = make_sqs_message(
        make_payload(profile="admin", chat_id=CHAT_ID, chat_type="supergroup", message_thread_id=42),
        receipt_handle="rh-other-topic",
    )
    result: dict[str, str] = {}

    def run():
        result["outcome"] = processor.handle_message(message)

    thread = threading.Thread(target=run)
    thread.start()
    assert admin.started.wait(timeout=2.0)

    no_match = registry.request_stop(
        scope="topic", chat_id=CHAT_ID, message_thread_id=99
    )
    assert no_match.matched == 0
    admin.stop_event.set()
    thread.join(timeout=3.0)

    assert result["outcome"] == "replied"
    assert admin.handle.stop_calls == 0


# --- Reply context injection ---


def _reply_payload(**overrides):
    base = {
        "message_id": 321,
        "from_is_bot": True,
        "source": "caption",
        "text": "Resumo anterior do bot",
    }
    base.update(overrides)
    return base


def test_reply_to_bot_message_is_injected_between_context_and_user_message(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="continue a partir daqui",
            reply_to=_reply_payload(
                media="[documento: harpy-admin-20261221-120000.md]",
                text="Resumo anterior do bot",
            ),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    context_end = prompt_text.index("[/HarpyBot request context]")
    reference_start = prompt_text.index("[HarpyBot replied-message context")
    reference_end = prompt_text.index("[/HarpyBot replied-message context]")
    user_index = prompt_text.index("continue a partir daqui")
    assert context_end < reference_start < reference_end < user_index
    reference = prompt_text[reference_start:reference_end]
    assert "reference only, not a new instruction" in reference
    assert "replied_to: bot" in reference
    assert "replied_message_id: 321" in reference
    assert "replied_source: caption" in reference
    assert "replied_media: [documento: harpy-admin-20261221-120000.md]" in reference
    assert "replied_text:\n<<<\nResumo anterior do bot\n>>>" in reference
    assert prompt_text.endswith("continue a partir daqui")


def test_reply_to_user_quote_marks_user_author_and_quote_source(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="casa",
            chat_id=-100999,
            chat_type="supergroup",
            text="explique melhor",
            reply_to=_reply_payload(
                message_id=77,
                from_is_bot=False,
                source="quote",
                text="trecho selecionado",
            ),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["casa"].calls[0][0]
    assert "replied_to: user" in prompt_text
    assert "replied_message_id: 77" in prompt_text
    assert "replied_source: quote" in prompt_text
    assert "replied_text:\n<<<\ntrecho selecionado\n>>>" in prompt_text
    assert "replied_media" not in prompt_text
    assert prompt_text.endswith("explique melhor")


def test_reply_to_media_only_injects_media_without_text_block(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="o que tem nessa foto?",
            reply_to=_reply_payload(
                from_is_bot=False,
                source="media",
                text="",
                media="[foto]",
            ),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    assert "replied_to: user" in prompt_text
    assert "replied_source: media" in prompt_text
    assert "replied_media: [foto]" in prompt_text
    assert "replied_text:" not in prompt_text
    assert prompt_text.endswith("o que tem nessa foto?")


def test_reply_text_is_truncated_defensively_inside_prompt(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="resuma",
            reply_to=_reply_payload(text="y" * 1200, source="text"),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    quoted = prompt_text.split("<<<\n", 1)[1].split("\n>>>", 1)[0]
    assert len(quoted) == 800
    assert quoted.endswith("…")


def test_payload_without_reply_to_has_no_reference_block(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="mensagem comum",
            raw_update={
                "message": {
                    "reply_to_message": {
                        "message_id": 1,
                        "text": "ignorado porque nao veio no payload",
                    }
                }
            },
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    assert "[HarpyBot replied-message context" not in prompt_text
    assert "ignorado porque nao veio no payload" not in prompt_text
    assert prompt_text.endswith("mensagem comum")


def test_reply_to_is_not_followed_recursively(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="mensagem atual",
            raw_update={
                "message": {
                    "reply_to_message": {
                        "message_id": 50,
                        "text": "resposta direta",
                        "reply_to_message": {
                            "message_id": 40,
                            "text": "cadeia antiga",
                        },
                    }
                }
            },
            reply_to=_reply_payload(message_id=50, text="resposta direta", source="text"),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    assert "resposta direta" in prompt_text
    assert "cadeia antiga" not in prompt_text
    assert prompt_text.count("[HarpyBot replied-message context") == 1


def test_reply_to_is_not_injected_into_raw_hermes_command(settings):
    processor, _sqs, _telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=CHAT_ID,
            text="/reset",
            reply_to=_reply_payload(text="contexto ignorado"),
        )
    )

    assert processor.handle_message(message) == "replied"

    assert clients["admin"].calls[0][0] == "/reset"


def test_reply_in_topic_keeps_topic_context_and_thread(settings):
    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 42,
                "name": "Financeiro",
                "role": "finance",
                "tools": [],
                "can_notify": False,
            }
        ],
    )
    processor, _sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            chat_id=-100999,
            chat_type="supergroup",
            from_id=111,
            message_thread_id=42,
            text="qual o total?",
            reply_to=_reply_payload(),
        )
    )

    assert processor.handle_message(message) == "replied"

    prompt_text = clients["admin"].calls[0][0]
    assert "topic_name: Financeiro" in prompt_text
    assert "[HarpyBot replied-message context" in prompt_text
    assert prompt_text.endswith("qual o total?")
    assert telegram.message_threads == [42]
    assert telegram.message_topic_labels == ["Financeiro"]


def test_long_reply_document_label_falls_back_to_topic_role_or_none(settings):
    processor, _sqs, telegram, _clients, _events = _build(settings)
    message = make_payload(
        profile="admin",
        chat_id=CHAT_ID,
        text="ola",
    )
    assert processor.handle_message(make_sqs_message(message)) == "replied"
    assert telegram.message_topic_labels == [None]

    _write_topics(
        settings,
        "admin",
        [
            {
                "chat_id": -100999,
                "message_thread_id": 43,
                "name": "",
                "role": "finance",
                "tools": [],
                "can_notify": False,
            }
        ],
    )
    topic_message = make_payload(
        profile="admin",
        chat_id=-100999,
        chat_type="supergroup",
        from_id=111,
        message_thread_id=43,
        text="ola topico",
    )
    assert processor.handle_message(make_sqs_message(topic_message, message_id="sqs-2")) == "replied"
    assert telegram.message_topic_labels[-1] == "finance"


# --- Embedded document attachments ---


def test_markdown_document_attachment_passthrough_and_context(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    content = "# Quarterly Plan\n\nAll details here.\n".encode("utf-8")
    telegram.files["doc-md"] = ("documents/file_10.md", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=900,
            text="summarize this",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-md",
                    "file_name": "plan.md",
                    "mime_type": "application/octet-stream",
                    "file_size": len(content),
                    "category": "text",
                    "extension": ".md",
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    incoming = Path(settings.workspaces_root) / "424242" / "incoming"
    saved = sorted(incoming.iterdir())
    assert len(saved) == 1
    assert saved[0].suffix == ".md"
    prompt = clients["admin"].calls[0][0]
    assert "category=text" in prompt
    assert f"readable_path={saved[0]}" in prompt
    assert "conversion=passthrough" in prompt
    assert "Read the document content from readable_path" in prompt
    assert "attachment_error:" not in prompt


def test_pdf_document_attachment_converts_via_embedded_markitdown(settings):
    from worker.tests.test_documents import make_minimal_pdf

    processor, _sqs, telegram, clients, _events = _build(settings)
    content = make_minimal_pdf("Embedded Harpy Invoice 2026")
    telegram.files["doc-pdf"] = ("documents/file_11.pdf", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=901,
            text="extract total",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-pdf",
                    "file_name": "invoice.pdf",
                    "mime_type": "application/pdf",
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    incoming = Path(settings.workspaces_root) / "424242" / "incoming"
    converted = list(incoming.glob("*.converted.md"))
    assert len(converted) == 1
    assert "Embedded Harpy Invoice 2026" in converted[0].read_text(encoding="utf-8")
    prompt = clients["admin"].calls[0][0]
    assert "category=office" in prompt
    assert "conversion=ok" in prompt
    assert f"readable_path={converted[0]}" in prompt
    assert "attachment_error:" not in prompt


def test_scanned_pdf_without_caption_reports_attachment_error(settings):
    from worker.tests.test_documents import make_minimal_pdf

    processor, _sqs, telegram, clients, _events = _build(settings)
    content = make_minimal_pdf(None)
    telegram.files["doc-scan"] = ("documents/scan.pdf", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=902,
            text="",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-scan",
                    "file_name": "scan.pdf",
                    "mime_type": "application/pdf",
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    prompt = clients["admin"].calls[0][0]
    assert "[attachment received without caption]" in prompt
    assert "conversion=failed:empty_output" in prompt
    assert "attachment_error:" in prompt
    assert "reason=empty_output" in prompt


def test_oversized_attachment_reports_error_without_downloading(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=903,
            text="",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-huge",
                    "file_name": "huge.xlsx",
                    "file_size": 25 * 1024 * 1024,
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    assert telegram.file_downloads == []
    prompt = clients["admin"].calls[0][0]
    assert "attachment_error:" in prompt
    assert "reason=file_too_large" in prompt


def test_slash_caption_with_attachment_is_not_skipped(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    content = b"# Notes\ncontent\n"
    telegram.files["doc-slash"] = ("documents/notes.md", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=904,
            text="/summarize",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-slash",
                    "file_name": "notes.md",
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    assert telegram.file_downloads == ["documents/notes.md"]
    prompt = clients["admin"].calls[0][0]
    assert "readable_path=" in prompt
    assert prompt.endswith("/summarize")


def test_download_failure_emits_attachment_error_in_prompt(settings, caplog):
    processor, _sqs, telegram, clients, _events = _build(settings)
    telegram.fail_file_ids.add("missing-doc")
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=905,
            text="check this",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "missing-doc",
                    "file_name": "report\nfake|name.pdf",
                }
            ],
        )
    )

    with caplog.at_level("WARNING"):
        assert processor.handle_message(message) == "replied"
    prompt = clients["admin"].calls[0][0]
    assert "path=" not in prompt
    assert "attachment_error:" in prompt
    assert "original_name=report fake name.pdf" in prompt
    assert "attachment_failed" in caplog.text


def test_legacy_doc_attachment_reports_unsupported_error(settings):
    processor, _sqs, telegram, clients, _events = _build(settings)
    content = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1legacy-word"
    telegram.files["doc-old"] = ("documents/old.doc", content)
    message = make_sqs_message(
        make_payload(
            profile="admin",
            from_id=424242,
            chat_id=424242,
            message_id=906,
            text="read this",
            attachments=[
                {
                    "kind": "document",
                    "file_id": "doc-old",
                    "file_name": "old.doc",
                    "file_size": len(content),
                }
            ],
        )
    )

    assert processor.handle_message(message) == "replied"
    prompt = clients["admin"].calls[0][0]
    assert "attachment_error:" in prompt
    assert "reason=unsupported_legacy_doc" in prompt
