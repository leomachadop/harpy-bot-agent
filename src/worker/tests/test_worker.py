from __future__ import annotations

import logging
import os
import time

from worker.control import StopAllBarrier
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter
from worker.tests.conftest import make_sqs_message
from worker.worker import Worker


class FakeSqsLoop:
    def __init__(self, responses=None, *, error_times: int = 0):
        self.responses = list(responses or [])
        self.error_times = error_times
        self.receive_calls: list[dict] = []
        self.deleted: list[str] = []
        self.on_receive = None

    def receive_message(self, **kwargs):
        self.receive_calls.append(kwargs)
        if self.on_receive is not None:
            self.on_receive(len(self.receive_calls))
        if self.error_times > 0:
            self.error_times -= 1
            raise RuntimeError("throttled")
        if self.responses:
            return self.responses.pop(0)
        return {"Messages": []}

    def delete_message(self, *, QueueUrl, ReceiptHandle):
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(self, *, QueueUrl, ReceiptHandle, VisibilityTimeout):
        pass


class FakeTelegram:
    def __init__(self):
        self.messages = []
        self.closed = False

    def send_chat_action(self, chat_id, action="typing", *, message_thread_id=None):
        pass

    def send_message(self, chat_id, text, *, message_thread_id=None, topic_label=None):
        self.messages.append((chat_id, text))
        return 1

    def close(self):
        self.closed = True


class FakeClient:
    def __init__(self, reply="reply"):
        self.reply = reply
        self.closed = False

    def chat(self, *, text, session_id, session_key):
        return self.reply

    def close(self):
        self.closed = True


class FakeRouter(ProfileRouter):
    def __init__(self):
        super().__init__(
            {name: FakeClient() for name in ("admin", "guest", "casa", "partner")}
        )
        self.closed = False

    def close(self):
        self.closed = True
        for client in self._clients.values():
            client.close()


def _worker(settings, sqs, telegram=None):
    telegram = telegram or FakeTelegram()
    router = FakeRouter()
    return Worker(settings, sqs=sqs, telegram=telegram, router=router), telegram, router


def test_poll_once_uses_long_polling_contract(settings):
    sqs = FakeSqsLoop([{"Messages": [make_sqs_message(receipt_handle="rh-1")]}])
    worker, telegram, _router = _worker(settings, sqs)

    processed = worker.poll_once()

    assert processed == 1
    assert sqs.receive_calls == [
        {
            "QueueUrl": settings.sqs_queue_url,
            "MaxNumberOfMessages": 1,
            "WaitTimeSeconds": 20,
            "MessageSystemAttributeNames": ["ApproximateReceiveCount", "SentTimestamp"],
        }
    ]
    assert telegram.messages == [(123456789, "reply")]
    assert sqs.deleted == ["rh-1"]


def test_poll_once_with_no_messages_refreshes_heartbeat(settings, tmp_path):
    sqs = FakeSqsLoop([{"Messages": []}])
    worker, _telegram, _router = _worker(settings, sqs)
    heartbeat = tmp_path / "worker.heartbeat"

    assert worker.poll_once() == 0
    assert heartbeat.exists()


def test_poll_once_processes_batch_serially(settings):
    sqs = FakeSqsLoop(
        [
            {
                "Messages": [
                    make_sqs_message(receipt_handle="rh-1", message_id="m-1"),
                    make_sqs_message(receipt_handle="rh-2", message_id="m-2"),
                ]
            }
        ]
    )
    worker, telegram, _router = _worker(settings, sqs)

    assert worker.poll_once() == 2
    assert sqs.deleted == ["rh-1", "rh-2"]
    assert len(telegram.messages) == 2


def test_run_recovers_from_poll_errors_and_stops(settings, tmp_path):
    tuned = settings.__class__(
        **{**settings.__dict__, "poll_error_backoff_seconds": 0.0}
    )
    sqs = FakeSqsLoop(error_times=1)
    worker, _telegram, _router = _worker(tuned, sqs)
    sqs.on_receive = lambda calls: worker.stop() if calls >= 2 else None

    worker.run(install_signal_handlers=False)

    assert len(sqs.receive_calls) == 2
    # The poll error path still refreshes the liveness heartbeat.
    assert (tmp_path / "worker.heartbeat").exists()


def test_stop_event_ends_loop_before_first_poll(settings):
    sqs = FakeSqsLoop()
    worker, _telegram, _router = _worker(settings, sqs)

    worker.stop()
    worker.run(install_signal_handlers=False)

    assert sqs.receive_calls == []


def test_signal_handler_requests_stop(settings):
    worker, _telegram, _router = _worker(settings, FakeSqsLoop())

    worker._handle_signal(15, None)

    assert worker._stop_event.is_set()


def test_close_closes_clients(settings):
    worker, telegram, router = _worker(settings, FakeSqsLoop())

    worker.close()

    assert telegram.closed is True
    assert router.closed is True
    for client in router._clients.values():
        assert client.closed is True


def test_heartbeat_write_failure_is_logged_once(settings, tmp_path, caplog):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    broken = settings.__class__(
        **{**settings.__dict__, "heartbeat_path": str(blocker / "heartbeat")}
    )
    worker, _telegram, _router = _worker(broken, FakeSqsLoop())

    with caplog.at_level(logging.WARNING):
        worker.touch_heartbeat()
        worker.touch_heartbeat()

    assert caplog.text.count("heartbeat_write_failed") == 1


def test_worker_uses_processor_with_heartbeat_on_beat(settings, tmp_path):
    sqs = FakeSqsLoop()
    worker, _telegram, _router = _worker(settings, sqs)

    assert isinstance(worker.processor, MessageProcessor)
    worker.processor._on_beat is not None
    worker.processor._on_beat()
    assert (tmp_path / "worker.heartbeat").exists()


def test_run_processes_messages_then_stops(settings):
    sqs = FakeSqsLoop(
        [{"Messages": [make_sqs_message(receipt_handle="rh-run")]}, {"Messages": []}]
    )
    worker, telegram, _router = _worker(settings, sqs)
    sqs.on_receive = lambda calls: worker.stop() if calls >= 2 else None

    worker.run(install_signal_handlers=False)

    assert sqs.deleted == ["rh-run"]
    assert len(telegram.messages) == 1
    assert time.time() - os.path.getmtime(worker.settings.heartbeat_path) < 5


class FakeToolsServer:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.started = 0
        self.stopped = 0

    def start(self):
        if self.fail:
            raise OSError("address already in use")
        self.started += 1

    def stop(self):
        self.stopped += 1


def test_run_starts_and_stops_tools_server(settings):
    sqs = FakeSqsLoop()
    tools = FakeToolsServer()
    worker = Worker(
        settings, sqs=sqs, telegram=FakeTelegram(), router=FakeRouter(), tools_server=tools
    )
    sqs.on_receive = lambda calls: worker.stop() if calls >= 1 else None

    worker.run(install_signal_handlers=False)

    assert tools.started == 1
    assert tools.stopped == 1
    assert worker.tools_server is None


def test_tools_server_bind_failure_is_logged_and_loop_continues(settings, caplog):
    sqs = FakeSqsLoop()
    tools = FakeToolsServer(fail=True)
    worker = Worker(
        settings, sqs=sqs, telegram=FakeTelegram(), router=FakeRouter(), tools_server=tools
    )
    sqs.on_receive = lambda calls: worker.stop() if calls >= 1 else None

    with caplog.at_level(logging.WARNING, logger="worker.loop"):
        worker.run(install_signal_handlers=False)

    assert "tools_server_failed" in caplog.text
    assert "error_type=OSError" in caplog.text
    assert tools.stopped == 0
    assert len(sqs.receive_calls) == 1


def test_close_stops_tools_server(settings):
    tools = FakeToolsServer()
    worker = Worker(
        settings, sqs=FakeSqsLoop(), telegram=FakeTelegram(), router=FakeRouter(), tools_server=tools
    )

    worker.close()
    worker.close()

    assert tools.stopped == 1


def test_provided_processor_gets_heartbeat_callback(settings, tmp_path):
    processor = MessageProcessor(settings, FakeSqsLoop(), FakeTelegram(), FakeRouter())
    assert processor._on_beat is None

    Worker(
        settings,
        sqs=FakeSqsLoop(),
        telegram=FakeTelegram(),
        router=FakeRouter(),
        processor=processor,
    )

    assert processor._on_beat is not None
    processor._on_beat()
    assert (tmp_path / "worker.heartbeat").exists()


class FakeControlListener:
    def __init__(self, *, fail_start: bool = False, fail_stop: bool = False):
        self.fail_start = fail_start
        self.fail_stop = fail_stop
        self.started = 0
        self.stopped = 0
        self.stop_calls = 0

    def start(self):
        if self.fail_start:
            raise RuntimeError("listener start failed")
        self.started += 1

    def stop(self):
        self.stop_calls += 1
        if self.fail_stop:
            raise RuntimeError("listener stop failed")
        self.stopped += 1


def test_run_starts_and_stops_control_listener(settings):
    sqs = FakeSqsLoop()
    listener = FakeControlListener()
    worker = Worker(
        settings,
        sqs=sqs,
        telegram=FakeTelegram(),
        router=FakeRouter(),
        control_listener=listener,
    )
    sqs.on_receive = lambda calls: worker.stop() if calls >= 1 else None

    worker.run(install_signal_handlers=False)

    assert listener.started == 1
    assert listener.stopped == 1
    assert worker.control_listener is None


def test_control_listener_start_failure_is_logged_and_loop_continues(settings, caplog):
    sqs = FakeSqsLoop()
    listener = FakeControlListener(fail_start=True)
    worker = Worker(
        settings,
        sqs=sqs,
        telegram=FakeTelegram(),
        router=FakeRouter(),
        control_listener=listener,
    )
    sqs.on_receive = lambda calls: worker.stop() if calls >= 1 else None

    with caplog.at_level(logging.WARNING, logger="worker.loop"):
        worker.run(install_signal_handlers=False)

    assert "control_listener_failed" in caplog.text
    assert "error_type=RuntimeError" in caplog.text
    assert listener.stopped == 0
    assert len(sqs.receive_calls) == 1


def test_close_stops_control_listener(settings, caplog):
    listener = FakeControlListener(fail_stop=True)
    worker = Worker(
        settings,
        sqs=FakeSqsLoop(),
        telegram=FakeTelegram(),
        router=FakeRouter(),
        control_listener=listener,
    )

    with caplog.at_level(logging.WARNING, logger="worker.loop"):
        worker.close()
        worker.close()

    assert listener.stop_calls == 1
    assert "control_listener_stop_failed" in caplog.text
    assert worker.control_listener is None


def test_poll_once_discards_messages_queued_before_stop_all(settings, caplog):
    stale = make_sqs_message(receipt_handle="rh-stale", message_id="m-stale")
    stale["Attributes"]["SentTimestamp"] = str(1_699_999_000_000)
    fresh = make_sqs_message(receipt_handle="rh-fresh", message_id="m-fresh")
    fresh["Attributes"]["SentTimestamp"] = str(1_700_000_001_000)
    sqs = FakeSqsLoop([{"Messages": [stale, fresh]}])
    barrier = StopAllBarrier()
    barrier.record(1_700_000_000.0)
    telegram = FakeTelegram()
    worker = Worker(
        settings,
        sqs=sqs,
        telegram=telegram,
        router=FakeRouter(),
        stop_all_barrier=barrier,
    )

    with caplog.at_level(logging.INFO, logger="worker.loop"):
        processed = worker.poll_once()

    assert processed == 1
    assert sqs.deleted == ["rh-stale", "rh-fresh"]
    assert telegram.messages == [(123456789, "reply")]
    assert "message_discarded reason=stop_all" in caplog.text


def test_poll_once_without_barrier_processes_messages_normally(settings):
    sqs = FakeSqsLoop([{"Messages": [make_sqs_message(receipt_handle="rh-1")]}])
    worker, telegram, _router = _worker(settings, sqs)

    assert worker.poll_once() == 1
    assert telegram.messages == [(123456789, "reply")]


def test_processor_discards_message_invalidated_by_stop_all(settings, caplog):
    stale = make_sqs_message(receipt_handle="rh-stale", message_id="m-stale")
    stale["Attributes"]["SentTimestamp"] = str(1_699_999_000_000)
    sqs = FakeSqsLoop()
    telegram = FakeTelegram()
    barrier = StopAllBarrier()
    barrier.record(1_700_000_000.0)
    processor = MessageProcessor(
        settings,
        sqs,
        telegram,
        FakeRouter(),
        stop_all_barrier=barrier,
    )

    with caplog.at_level(logging.INFO, logger="worker.processor"):
        outcome = processor.handle_message(stale)

    assert outcome == "discarded_stop_all"
    assert sqs.deleted == ["rh-stale"]
    assert telegram.messages == []
    assert "message_discarded reason=stop_all profile=admin" in caplog.text
