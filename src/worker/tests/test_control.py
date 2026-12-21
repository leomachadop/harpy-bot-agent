from __future__ import annotations

import json
import logging
import threading
import time

import pytest

from worker.control import (
    ALREADY_STOPPING_TEXT,
    CANCEL_REQUEST_FILENAME,
    NOTHING_RUNNING_TEXT,
    PC_CANCEL_CONFIRMED_TEXT,
    PC_CANCEL_FAILED_TEXT,
    PC_OFF_ACCEPTED_TEXT,
    PC_OFF_FAILED_TEXT,
    SHUTDOWN_REQUEST_FILENAME,
    STOP_FAILED_TEXT,
    ActiveTurnRegistry,
    ControlListener,
    ControlPayloadError,
    StopAllBarrier,
    extract_sent_timestamp_ms,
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
        (json.dumps(_payload(command="restart")), "unknown_action"),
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
    assert "control_payload_invalid reason=unknown_action action=discard" in caplog.text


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


# --- Action payloads (stop_all / pc_off / pc_cancel) ---

REQUEST_ID = "12345678-1234-4123-8123-123456789abc"
OTHER_REQUEST_ID = "87654321-4321-4321-8321-cba987654321"


def _action_payload(action="stop_all", **overrides):
    payload = {
        "v": 1,
        "action": action,
        "request_id": REQUEST_ID,
        "requested_at": 1_700_000_000,
        "profile": "admin",
        "chat_id": CHAT_ID,
        "chat_type": "supergroup",
        "from_id": 111,
        "message_id": 200,
        "message_thread_id": THREAD_ID,
    }
    if action == "pc_off":
        payload["ttl_seconds"] = 60
    payload.update(overrides)
    return payload


def _action_message(payload=None, *, body=None, receipt_handle="rh-action-1"):
    if body is None:
        body = json.dumps(_action_payload() if payload is None else payload)
    return {"MessageId": "act-1", "ReceiptHandle": receipt_handle, "Body": body}


def test_parse_action_payloads_validate_request_id_and_ttl():
    stop = parse_control_payload(json.dumps(_action_payload("stop_all")))
    assert stop.action == "stop_all"
    assert stop.request_id == REQUEST_ID
    assert stop.ttl_seconds is None
    assert stop.requested_at == 1_700_000_000.0

    pc_off = parse_control_payload(json.dumps(_action_payload("pc_off")))
    assert pc_off.action == "pc_off"
    assert pc_off.ttl_seconds == 60

    pc_cancel = parse_control_payload(json.dumps(_action_payload("pc_cancel")))
    assert pc_cancel.action == "pc_cancel"
    assert pc_cancel.ttl_seconds is None

    canonical = parse_control_payload(
        json.dumps(_action_payload("pc_cancel", request_id=REQUEST_ID.upper()))
    )
    assert canonical.request_id == REQUEST_ID


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_action_payload("reboot"), "unknown_action"),
        ({"v": 1}, "unknown_action"),
        (_action_payload("stop_all", request_id=None), "invalid_request_id"),
        (_action_payload("stop_all", request_id="not-a-uuid"), "invalid_request_id"),
        (_action_payload("stop_all", request_id=123), "invalid_request_id"),
        (_action_payload("stop_all", requested_at=None), "invalid_requested_at"),
        (_action_payload("pc_off", ttl_seconds=None), "invalid_ttl_seconds"),
        (_action_payload("pc_off", ttl_seconds=0), "invalid_ttl_seconds"),
        (_action_payload("pc_off", ttl_seconds=-1), "invalid_ttl_seconds"),
        (_action_payload("pc_off", ttl_seconds="60"), "invalid_ttl_seconds"),
        (_action_payload("pc_off", ttl_seconds=True), "invalid_ttl_seconds"),
        (_action_payload("pc_off", ttl_seconds=99999), "invalid_ttl_seconds"),
    ],
)
def test_parse_action_payload_rejects_invalid_bodies(payload, reason):
    with pytest.raises(ControlPayloadError) as excinfo:
        parse_control_payload(json.dumps(payload))
    assert excinfo.value.reason == reason


def test_barrier_and_sent_timestamp_helpers():
    barrier = StopAllBarrier()
    assert barrier.latest() is None
    assert barrier.should_discard(1_700_000_000_000) is False

    barrier.record(1_700_000_100.0)
    assert barrier.should_discard(1_700_000_100_000) is True
    assert barrier.should_discard(1_700_000_099_999) is True
    assert barrier.should_discard(1_700_000_100_001) is False
    assert barrier.should_discard(None) is False
    barrier.record(1_699_999_000.0)
    assert barrier.latest() == 1_700_000_100.0

    assert extract_sent_timestamp_ms({"Attributes": {"SentTimestamp": "1700000100000"}}) == 1_700_000_100_000
    assert extract_sent_timestamp_ms({"Attributes": {"SentTimestamp": 1700000100000}}) == 1_700_000_100_000
    assert extract_sent_timestamp_ms({"MessageAttributes": {"SentTimestamp": {"StringValue": "1700000100000"}}}) == 1_700_000_100_000
    assert extract_sent_timestamp_ms({"Attributes": {"SentTimestamp": "bad"}}) is None
    assert extract_sent_timestamp_ms({}) is None
    assert extract_sent_timestamp_ms(None) is None


# --- stop_all ---


def test_listener_stop_all_interrupts_all_turns_records_barrier_and_calls_cleanup(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    first = registry.register(profile="admin", chat_id=1, message_thread_id=None)
    second = registry.register(profile="casa", chat_id=2, message_thread_id=7)
    first_handle = FakeHandle()
    second_handle = FakeHandle()
    registry.attach_run(first, first_handle)
    registry.attach_run(second, second_handle)
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    barrier = StopAllBarrier()
    cleaned: list[bool] = []
    listener = _listener(
        sqs,
        telegram,
        registry,
        stop_all_barrier=barrier,
        on_stop_all=lambda: cleaned.append(True),
    )

    listener._handle_message(_action_message(_action_payload("stop_all")))

    assert first_handle.stop_calls == 1
    assert second_handle.stop_calls == 1
    assert first.cancel_event.is_set()
    assert second.cancel_event.is_set()
    assert barrier.latest() == 1_700_000_000.0
    assert cleaned == [True]
    assert telegram.messages == []
    assert sqs.deleted == ["rh-action-1"]
    assert "control_command outcome=stop_requested scope=all action=stop_all profile=admin" in caplog.text


def test_listener_stop_all_replies_when_nothing_is_running():
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry)

    listener._handle_message(_action_message(_action_payload("stop_all")))

    assert telegram.messages == [(CHAT_ID, NOTHING_RUNNING_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-action-1"]


def test_listener_stop_all_callback_failure_is_logged_safely(caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()

    def explode():
        raise RuntimeError("secret cleanup detail")

    listener = _listener(
        FakeControlSqs(), FakeControlTelegram(), registry, on_stop_all=explode
    )

    listener._handle_message(_action_message(_action_payload("stop_all")))

    assert "control_stop_all_callback_failed error_type=RuntimeError" in caplog.text
    assert "secret cleanup detail" not in caplog.text


@pytest.mark.parametrize("action", ["stop_all", "pc_off", "pc_cancel"])
def test_listener_rejects_non_admin_for_all_control_actions(action, tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    turn = registry.register(profile="admin", chat_id=CHAT_ID, message_thread_id=THREAD_ID)
    handle = FakeHandle()
    registry.attach_run(turn, handle)
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    barrier = StopAllBarrier()
    listener = _listener(
        sqs,
        telegram,
        registry,
        power_dir=tmp_path,
        stop_all_barrier=barrier,
    )

    listener._handle_message(
        _action_message(_action_payload(action, profile="guest"), receipt_handle="rh-guest")
    )

    assert handle.stop_calls == 0
    assert barrier.latest() is None
    assert telegram.messages == []
    assert sqs.deleted == ["rh-guest"]
    assert list(tmp_path.iterdir()) == []
    assert f"control_command_rejected reason=not_admin action={action} profile=guest" in caplog.text


def test_listener_unknown_queued_action_is_logged_and_ignored(caplog, tmp_path):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=tmp_path)

    listener._handle_message(
        _action_message(_action_payload("reboot"), receipt_handle="rh-unknown")
    )

    assert sqs.deleted == ["rh-unknown"]
    assert telegram.messages == []
    assert list(tmp_path.iterdir()) == []
    assert "control_payload_invalid reason=unknown_action action=discard" in caplog.text


# --- pc_off / pc_cancel host files ---


def test_listener_pc_off_writes_shutdown_request_atomically_and_replies(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=tmp_path)

    listener._handle_message(_action_message(_action_payload("pc_off")))

    request_path = tmp_path / SHUTDOWN_REQUEST_FILENAME
    assert json.loads(request_path.read_text(encoding="utf-8")) == {
        "request_id": REQUEST_ID,
        "requested_at": 1_700_000_000,
        "ttl_seconds": 60,
    }
    assert sorted(path.name for path in tmp_path.iterdir()) == [SHUTDOWN_REQUEST_FILENAME]
    assert telegram.messages == [(CHAT_ID, PC_OFF_ACCEPTED_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-action-1"]
    assert f"power_command action=pc_off outcome=written request_id={REQUEST_ID}" in caplog.text


def test_listener_pc_off_missing_directory_logs_and_replies_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    missing = tmp_path / "missing"
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=missing)

    listener._handle_message(_action_message(_action_payload("pc_off")))

    assert not missing.exists()
    assert telegram.messages == [(CHAT_ID, PC_OFF_FAILED_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-action-1"]
    assert "power_command action=pc_off outcome=failed reason=power_dir_missing" in caplog.text


def test_listener_pc_off_power_dir_is_file_logs_and_replies_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=blocker)

    listener._handle_message(_action_message(_action_payload("pc_off")))

    assert telegram.messages == [(CHAT_ID, PC_OFF_FAILED_TEXT, THREAD_ID)]
    assert "reason=power_dir_not_directory" in caplog.text


def test_listener_pc_off_write_failure_cleans_temp_and_replies_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    # A directory with the target name makes os.replace fail with OSError.
    (tmp_path / SHUTDOWN_REQUEST_FILENAME).mkdir()
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=tmp_path)

    listener._handle_message(_action_message(_action_payload("pc_off")))

    assert telegram.messages == [(CHAT_ID, PC_OFF_FAILED_TEXT, THREAD_ID)]
    assert "power_command action=pc_off outcome=failed reason=write_failed" in caplog.text
    assert [path.name for path in tmp_path.iterdir()] == [SHUTDOWN_REQUEST_FILENAME]


def test_listener_pc_off_is_discarded_when_stale(tmp_path):
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(
        sqs, telegram, registry, power_dir=tmp_path, clock=FakeClock(now=1_700_000_500.0)
    )

    listener._handle_message(_action_message(_action_payload("pc_off")))

    assert list(tmp_path.iterdir()) == []
    assert telegram.messages == []
    assert sqs.deleted == ["rh-action-1"]


def test_listener_pc_cancel_removes_shutdown_request_and_writes_cancel_request(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    (tmp_path / SHUTDOWN_REQUEST_FILENAME).write_text(
        json.dumps(
            {"request_id": REQUEST_ID, "requested_at": 1_700_000_000, "ttl_seconds": 60}
        ),
        encoding="utf-8",
    )
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    cancel_requested_at = 1_700_000_012
    listener = _listener(
        sqs, telegram, registry, power_dir=tmp_path, clock=lambda: 1_700_000_012.0
    )

    listener._handle_message(_action_message(_action_payload("pc_cancel")))

    assert not (tmp_path / SHUTDOWN_REQUEST_FILENAME).exists()
    cancel_path = tmp_path / CANCEL_REQUEST_FILENAME
    assert json.loads(cancel_path.read_text(encoding="utf-8")) == {
        "request_id": REQUEST_ID,
        "cancelled_at": cancel_requested_at,
    }
    assert sorted(path.name for path in tmp_path.iterdir()) == [CANCEL_REQUEST_FILENAME]
    assert telegram.messages == [(CHAT_ID, PC_CANCEL_CONFIRMED_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-action-1"]
    assert f"power_command action=pc_cancel outcome=written request_id={REQUEST_ID}" in caplog.text


def test_listener_pc_cancel_without_shutdown_request_still_writes_cancel_request(tmp_path):
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=tmp_path)

    listener._handle_message(_action_message(_action_payload("pc_cancel")))

    cancel_path = tmp_path / CANCEL_REQUEST_FILENAME
    assert json.loads(cancel_path.read_text(encoding="utf-8")) == {
        "request_id": REQUEST_ID,
        "cancelled_at": 1_700_000_010,
    }
    assert telegram.messages == [(CHAT_ID, PC_CANCEL_CONFIRMED_TEXT, THREAD_ID)]


def test_listener_pc_cancel_removes_existing_shutdown_request(tmp_path):
    (tmp_path / SHUTDOWN_REQUEST_FILENAME).write_text(
        json.dumps(
            {"request_id": OTHER_REQUEST_ID, "requested_at": 1_700_000_000, "ttl_seconds": 60}
        ),
        encoding="utf-8",
    )
    registry = ActiveTurnRegistry()
    listener = _listener(
        FakeControlSqs(), FakeControlTelegram(), registry, power_dir=tmp_path
    )

    listener._handle_message(_action_message(_action_payload("pc_cancel")))

    assert not (tmp_path / SHUTDOWN_REQUEST_FILENAME).exists()
    assert (tmp_path / CANCEL_REQUEST_FILENAME).exists()


def test_listener_pc_cancel_missing_directory_logs_and_replies_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG, logger="worker.control")
    missing = tmp_path / "missing"
    registry = ActiveTurnRegistry()
    sqs = FakeControlSqs()
    telegram = FakeControlTelegram()
    listener = _listener(sqs, telegram, registry, power_dir=missing)

    listener._handle_message(_action_message(_action_payload("pc_cancel")))

    assert telegram.messages == [(CHAT_ID, PC_CANCEL_FAILED_TEXT, THREAD_ID)]
    assert sqs.deleted == ["rh-action-1"]
    assert "power_command action=pc_cancel outcome=failed reason=power_dir_missing" in caplog.text
