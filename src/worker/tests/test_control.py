from __future__ import annotations

import json
import logging
import threading
import time

import pytest

from worker.control import (
    ALREADY_STOPPING_TEXT,
    NOTHING_RUNNING_TEXT,
    STOP_FAILED_TEXT,
    ActiveTurnRegistry,
    ControlListener,
    ControlPayloadError,
    parse_control_payload,
)

CHAT_ID = -100999
THREAD_ID = 42


def _payload(**overrides):
    payload = {
        "v": 1,
        "command": "stop",
        "scope": "topic",
        "profile": "admin",
        "chat_id": CHAT_ID,
        "chat_type": "supergroup",
        "from_id": 111,
        "message_id": 200,
        "message_thread_id": THREAD_ID,
        "requested_at": 1_700_000_000,
    }
    payload.update(overrides)
    return payload


def _control_message(payload=None, *, body=None, receipt_handle="rh-control-1"):
    if body is None:
        body = json.dumps(_payload() if payload is None else payload)
    return {"MessageId": "ctrl-1", "ReceiptHandle": receipt_handle, "Body": body}


class FakeHandle:
    def __init__(self, *, accepted: bool = True, error: BaseException | None = None):
        self.accepted = accepted
        self.error = error
        self.stop_calls = 0

    def request_stop(self) -> bool:
        self.stop_calls += 1
        if self.error is not None:
            raise self.error
        return self.accepted


class FakeControlSqs:
    def __init__(self, batches=None, *, receive_error_times: int = 0, delete_error: bool = False):
        self.batches = list(batches or [])
        self.receive_error_times = receive_error_times
        self.delete_error = delete_error
        self.receive_calls: list[dict] = []
        self.deleted: list[str] = []
        self.running = True
        self.processed = threading.Event()

    def receive_message(self, **kwargs):
        self.receive_calls.append(kwargs)
        if self.receive_error_times > 0:
            self.receive_error_times -= 1
            raise RuntimeError("throttled")
        if self.batches:
            batch = self.batches.pop(0)
            return {"Messages": batch}
        if not self.running:
            return {"Messages": []}
        time.sleep(0.005)
        return {"Messages": []}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        if self.delete_error:
            raise RuntimeError("delete failed")
        self.deleted.append(ReceiptHandle)

    def stop(self) -> None:
        self.running = False


class FakeControlTelegram:
    def __init__(self, *, error: BaseException | None = None):
        self.error = error
        self.messages: list[tuple[int, str, int | None]] = []

    def send_message(self, chat_id: int, text: str, *, message_thread_id=None) -> int:
        if self.error is not None:
            raise self.error
        self.messages.append((chat_id, text, message_thread_id))
        return 1


class FakeClock:
    def __init__(self, now: float = 1_700_000_010.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


def _listener(sqs, telegram, registry, **overrides):
    clock = overrides.pop("clock", FakeClock())
    kwargs = {
        "sqs": sqs,
        "queue_url": "https://sqs.test/control",
        "telegram": telegram,
        "registry": registry,
        "wait_time_seconds": 0,
        "backoff_seconds": 0.0,
        "clock": clock,
    }
    kwargs.update(overrides)
    return ControlListener(**kwargs)


# --- Payload parsing ---


def test_parse_control_payload_accepts_topic_and_all_scope():
    command = parse_control_payload(json.dumps(_payload()))
    assert command.scope == "topic"
    assert command.profile == "admin"
    assert command.chat_id == CHAT_ID
    assert command.message_thread_id == THREAD_ID
    assert command.requested_at == 1_700_000_000.0

    all_scope = parse_control_payload(
        json.dumps(_payload(scope="all", message_thread_id=None, requested_at=None))
    )
    assert all_scope.scope == "all"
    assert all_scope.message_thread_id is None
    assert all_scope.requested_at is None

    from_bytes = parse_control_payload(json.dumps(_payload()).encode("utf-8"))
    assert from_bytes.chat_id == CHAT_ID


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (None, "empty_body"),
        ("   ", "empty_body"),
        ("not json", "invalid_json"),
        (b"\xff\xfe", "invalid_json"),
        (json.dumps(["not", "object"]), "payload_not_object"),
        (json.dumps(_payload(v=2)), "unsupported_version"),
        (json.dumps(_payload(v=True)), "unsupported_version"),
        (json.dumps(_payload(command="restart")), "unknown_command"),
        (json.dumps(_payload(scope="global")), "invalid_scope"),
        (json.dumps(_payload(profile="root")), "unknown_profile"),
        (json.dumps(_payload(chat_type="channel")), "invalid_chat_type"),
        (json.dumps(_payload(chat_id="1")), "invalid_chat_id"),
        (json.dumps(_payload(from_id=True)), "invalid_from_id"),
        (json.dumps(_payload(message_id=None)), "invalid_message_id"),
        (json.dumps(_payload(message_thread_id=0)), "invalid_message_thread_id"),
        (json.dumps(_payload(message_thread_id=-1)), "invalid_message_thread_id"),
        (json.dumps(_payload(message_thread_id="42")), "invalid_message_thread_id"),
        (json.dumps(_payload(message_thread_id=True)), "invalid_message_thread_id"),
        (json.dumps(_payload(requested_at="now")), "invalid_requested_at"),
        (json.dumps(_payload(requested_at=True)), "invalid_requested_at"),
        (json.dumps(_payload(requested_at=float("nan"))), "invalid_requested_at"),
        (json.dumps(_payload(requested_at=float("inf"))), "invalid_requested_at"),
    ],
)
def test_parse_control_payload_rejects_invalid_bodies(body, reason):
    with pytest.raises(ControlPayloadError) as excinfo:
        parse_control_payload(body)
    assert excinfo.value.reason == reason


# --- Active turn registry ---


def test_registry_stops_matching_topic_and_leaves_other_topics():
    registry = ActiveTurnRegistry()
    topic_turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    other_turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=99)
    other_chat = registry.register(profile="casa", chat_id=-100111, message_thread_id=None)
    topic_handle = FakeHandle()
    other_handle = FakeHandle()
    other_chat_handle = FakeHandle()
    registry.attach_run(topic_turn, topic_handle)
    registry.attach_run(other_turn, other_handle)
    registry.attach_run(other_chat, other_chat_handle)
    assert registry.active_count() == 3

    result = registry.request_stop(
        scope="topic", chat_id=CHAT_ID, message_thread_id=THREAD_ID
    )

    assert result.matched == 1
    assert result.stopping == 1
    assert topic_handle.stop_calls == 1
    assert other_handle.stop_calls == 0
    assert other_chat_handle.stop_calls == 0
    assert topic_turn.cancel_event.is_set()
    assert not other_turn.cancel_event.is_set()

    registry.unregister(topic_turn)
    assert registry.active_count() == 2


def test_registry_stops_all_active_turns_and_reports_already_stopping():
    registry = ActiveTurnRegistry()
    first = registry.register(profile="admin", chat_id=1, message_thread_id=None)
    second = registry.register(profile="casa", chat_id=2, message_thread_id=7)
    first_handle = FakeHandle()
    second_handle = FakeHandle()
    registry.attach_run(first, first_handle)
    registry.attach_run(second, second_handle)

    first_result = registry.request_stop(scope="all")
    second_result = registry.request_stop(scope="all")

    assert (first_result.matched, first_result.stopping, first_result.already_stopping) == (
        2,
        2,
        0,
    )
    assert first_handle.stop_calls == 1
    assert second_handle.stop_calls == 1
    assert (second_result.matched, second_result.stopping, second_result.already_stopping) == (
        2,
        0,
        2,
    )


def test_registry_pending_stop_is_sent_when_run_starts():
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=1, message_thread_id=42)

    pending = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)
    assert pending.stopping == 1
    assert turn.cancel_event.is_set()

    handle = FakeHandle()
    registry.attach_run(turn, handle)
    assert handle.stop_calls == 1

    duplicate = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)
    assert duplicate.already_stopping == 1
    assert handle.stop_calls == 1


def test_registry_attach_stop_failure_resets_pending_state():
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=1, message_thread_id=42)
    registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)

    failed = FakeHandle(accepted=False)
    registry.attach_run(turn, failed)
    assert failed.stop_calls == 1
    assert not turn.cancel_event.is_set()

    failed.accepted = True
    retry = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)
    assert retry.stopping == 1
    assert failed.stop_calls == 2
    assert turn.cancel_event.is_set()


def test_registry_failed_stop_can_be_retried():
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=1, message_thread_id=42)
    failing = FakeHandle(accepted=False)
    registry.attach_run(turn, failing)

    first = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)
    assert first.failed == 1
    assert not turn.cancel_event.is_set()

    failing.accepted = True
    second = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)
    assert second.stopping == 1
    assert failing.stop_calls == 2
    assert turn.cancel_event.is_set()


def test_registry_handle_exception_is_logged_safely(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=1, message_thread_id=42)
    registry.attach_run(turn, FakeHandle(error=RuntimeError("secret detail")))

    result = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)

    assert result.failed == 1
    assert "control_stop_failed profile=admin error_type=RuntimeError" in caplog.text
    assert "secret detail" not in caplog.text


def test_registry_handle_without_request_stop_is_rejected(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=1, message_thread_id=42)
    registry.attach_run(turn, object())

    result = registry.request_stop(scope="topic", chat_id=1, message_thread_id=42)

    assert result.failed == 1
    assert "reason=no_handle" in caplog.text


def test_nested_turn_registered_with_parent_key_is_stopped_together():
    registry = ActiveTurnRegistry()
    parent = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    nested = registry.register(
        profile="admin",
        chat_id=CHAT_ID,
        message_thread_id=THREAD_ID,
        keys={(CHAT_ID, THREAD_ID)},
    )
    parent_handle = FakeHandle()
    nested_handle = FakeHandle()
    registry.attach_run(parent, parent_handle)
    registry.attach_run(nested, nested_handle)

    result = registry.request_stop(
        scope="topic", chat_id=CHAT_ID, message_thread_id=THREAD_ID
    )

    assert result.matched == 2
    assert result.stopping == 2
    assert parent_handle.stop_calls == 1
    assert nested_handle.stop_calls == 1


# --- Control listener ---


def test_listener_stop_request_with_handle_does_not_reply(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    handle = FakeHandle()
    registry.attach_run(turn, handle)
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message())

    assert handle.stop_calls == 1
    assert telegram.messages == []
    assert sqs.deleted == ["rh-control-1"]
    assert "control_command outcome=stop_requested scope=topic profile=admin" in caplog.text


def test_listener_replies_when_nothing_is_running(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message())

    assert telegram.messages == [
        (CHAT_ID, NOTHING_RUNNING_TEXT, THREAD_ID)
    ]
    assert sqs.deleted == ["rh-control-1"]
    assert "control_command outcome=nothing_running" in caplog.text


def test_listener_replies_already_stopping_on_duplicate_request():
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    handle = FakeHandle()
    registry.attach_run(turn, handle)
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message())
    listener._handle_message(_control_message(receipt_handle="rh-control-2"))

    assert handle.stop_calls == 1
    assert telegram.messages == [(CHAT_ID, ALREADY_STOPPING_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-control-1", "rh-control-2"]


def test_listener_replies_failure_when_stop_rejected(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    registry.attach_run(turn, FakeHandle(accepted=False))
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message())

    assert telegram.messages == [(CHAT_ID, STOP_FAILED_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-control-1"]
    assert "control_command outcome=stop_failed" in caplog.text


def test_listener_stale_command_is_discarded_without_reply(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(
        sqs, telegram, registry, clock=FakeClock(now=1_700_000_500.0), stop_max_age_seconds=60
    )

    listener._handle_message(_control_message())

    assert telegram.messages == []
    assert sqs.deleted == ["rh-control-1"]
    assert "control_command_stale" in caplog.text


def test_listener_invalid_payload_is_discarded_without_reply(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message(body=json.dumps({"v": 1})))

    assert telegram.messages == []
    assert sqs.deleted == ["rh-control-1"]
    assert "control_payload_invalid reason=unknown_command action=discard" in caplog.text


def test_listener_reply_failure_and_delete_failure_are_logged_safely(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs(delete_error=True)
    telegram = FakeControlTelegram(error=RuntimeError("secret telegram detail"))
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_control_message())

    assert "control_reply_failed error_type=RuntimeError" in caplog.text
    assert "delete_failed context=control_command error_type=RuntimeError" in caplog.text
    assert "secret telegram detail" not in caplog.text


def test_listener_poll_error_backs_off_and_keeps_running(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    handle = FakeHandle()
    registry.attach_run(turn, handle)
    sqs = FakeControlSqs(
        [[_control_message()], [_control_message(receipt_handle="rh-2")]],
        receive_error_times=1,
    )
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener.start()
    try:
        deadline = time.time() + 2.0
        while time.time() < deadline and len(sqs.deleted) < 2:
            time.sleep(0.01)
    finally:
        listener.stop()

    assert len(sqs.deleted) == 2
    assert handle.stop_calls == 1
    assert "control_poll_failed error_type=RuntimeError" in caplog.text
    assert not listener.is_running()


def test_listener_start_stop_lifecycle(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs([[{"MessageId": "m", "ReceiptHandle": "rh", "Body": json.dumps(_payload())}]])
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener.start()
    listener.start()
    try:
        deadline = time.time() + 2.0
        while time.time() < deadline and not sqs.deleted:
            time.sleep(0.01)
    finally:
        listener.stop()
        listener.stop()

    assert sqs.deleted == ["rh"]
    assert not listener.is_running()
    assert sqs.receive_calls[0]["QueueUrl"] == "https://sqs.test/control"
    assert sqs.receive_calls[0]["WaitTimeSeconds"] == 0
    assert "control_listener_started" in caplog.text
    assert "control_listener_stopped" in caplog.text
