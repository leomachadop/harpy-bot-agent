"""SQS long-polling loop and worker lifecycle."""

from __future__ import annotations

import logging
import signal
import threading
import time
from pathlib import Path
from typing import Any

from worker.control import StopAllBarrier, extract_sent_timestamp_ms
from worker.logging_setup import error_status_code
from worker.mascot import MascotStateStore
from worker.processor import MessageProcessor

logger = logging.getLogger("worker.loop")

SQS_RECEIVE_ATTRIBUTES = ["ApproximateReceiveCount", "SentTimestamp"]


class Worker:
    """Polls ``harpy-bot-queue`` with long polling and dispatches messages."""

    def __init__(
        self,
        settings: Any,
        *,
        sqs: Any,
        telegram: Any,
        router: Any,
        processor: MessageProcessor | None = None,
        tools_server: Any | None = None,
        control_listener: Any | None = None,
        stop_all_barrier: StopAllBarrier | None = None,
        mission_scheduler: Any | None = None,
        mascot: MascotStateStore | None = None,
    ) -> None:
        self.settings = settings
        self.sqs = sqs
        self.telegram = telegram
        self.router = router
        self.tools_server = tools_server
        self.control_listener = control_listener
        self.mission_scheduler = mission_scheduler
        if stop_all_barrier is not None:
            self.stop_all_barrier = stop_all_barrier
        else:
            self.stop_all_barrier = getattr(control_listener, "stop_all_barrier", None)
        self._stop_event = threading.Event()
        self._heartbeat_failed = False
        self.mascot = mascot or getattr(processor, "mascot", None) or MascotStateStore(
            getattr(settings, "mascot_state_path", "")
        )
        self.processor = processor or MessageProcessor(
            settings,
            sqs,
            telegram,
            router,
            on_beat=self.touch_heartbeat,
            mascot=self.mascot,
        )
        if (
            processor is not None
            and getattr(processor, "_on_beat", None) is None
            and hasattr(processor, "_on_beat")
        ):
            processor._on_beat = self.touch_heartbeat

    def stop(self) -> None:
        self._stop_event.set()

    def close(self) -> None:
        self._stop_mission_scheduler()
        self._stop_control_listener()
        self._stop_tools_server()
        for resource in (self.telegram, self.router):
            close = getattr(resource, "close", None)
            if callable(close):
                close()

    def _start_control_listener(self) -> None:
        if self.control_listener is None:
            return
        try:
            self.control_listener.start()
        except Exception as exc:  # noqa: BLE001 - best effort; the main loop keeps working
            logger.warning("control_listener_failed error_type=%s", type(exc).__name__)
            self.control_listener = None

    def _stop_control_listener(self) -> None:
        listener, self.control_listener = self.control_listener, None
        if listener is None:
            return
        try:
            listener.stop()
        except Exception as exc:  # noqa: BLE001 - best effort on shutdown
            logger.warning("control_listener_stop_failed error_type=%s", type(exc).__name__)

    def _start_tools_server(self) -> None:
        if self.tools_server is None:
            return
        try:
            self.tools_server.start()
            logger.info("tools_server_started")
        except OSError as exc:
            logger.warning("tools_server_failed error_type=%s", type(exc).__name__)
            self.tools_server = None

    def _stop_tools_server(self) -> None:
        server, self.tools_server = self.tools_server, None
        if server is None:
            return
        try:
            server.stop()
        except Exception as exc:  # noqa: BLE001 - best effort on shutdown
            logger.warning("tools_server_stop_failed error_type=%s", type(exc).__name__)

    def _start_mission_scheduler(self) -> None:
        if self.mission_scheduler is None:
            return
        try:
            self.mission_scheduler.start()
            logger.info("mission_scheduler_started")
        except Exception as exc:  # noqa: BLE001 - best effort; main loop keeps working
            logger.warning("mission_scheduler_failed error_type=%s", type(exc).__name__)
            self.mission_scheduler = None

    def _stop_mission_scheduler(self) -> None:
        scheduler, self.mission_scheduler = self.mission_scheduler, None
        if scheduler is None:
            return
        try:
            scheduler.stop()
        except Exception as exc:  # noqa: BLE001 - best effort on shutdown
            logger.warning("mission_scheduler_stop_failed error_type=%s", type(exc).__name__)

    def touch_heartbeat(self) -> None:
        """Refresh the heartbeat file checked by the Docker healthcheck."""
        try:
            path = Path(self.settings.heartbeat_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{int(time.time())}\n", encoding="utf-8")
        except OSError as exc:
            if not self._heartbeat_failed:
                self._heartbeat_failed = True
                logger.warning("heartbeat_write_failed error_type=%s", type(exc).__name__)

    def poll_once(self) -> int:
        """Run one long-poll receive and process any returned messages."""
        response = self.sqs.receive_message(
            QueueUrl=self.settings.sqs_queue_url,
            MaxNumberOfMessages=self.settings.sqs_max_messages,
            WaitTimeSeconds=self.settings.sqs_wait_time_seconds,
            MessageSystemAttributeNames=list(SQS_RECEIVE_ATTRIBUTES),
        )
        self.touch_heartbeat()
        messages = response.get("Messages") or []
        processed = 0
        for message in messages:
            if self._should_discard_message(message):
                self._discard_stale_message(message)
                self.touch_heartbeat()
                continue
            self.processor.handle_message(message)
            processed += 1
            self.touch_heartbeat()
        return processed

    def _should_discard_message(self, message: dict[str, Any]) -> bool:
        barrier = getattr(self, "stop_all_barrier", None)
        if barrier is None:
            return False
        return barrier.should_discard(extract_sent_timestamp_ms(message))

    def _discard_stale_message(self, message: dict[str, Any]) -> None:
        receipt_handle = str(message.get("ReceiptHandle") or "")
        sqs_message_id = str(message.get("MessageId") or "")
        try:
            self.sqs.delete_message(
                QueueUrl=self.settings.sqs_queue_url, ReceiptHandle=receipt_handle
            )
            logger.info("message_discarded reason=stop_all")
        except Exception as exc:  # noqa: BLE001 - at-least-once: stale message may redeliver
            logger.warning(
                "delete_failed context=stop_all error_type=%s status_code=%s",
                type(exc).__name__,
                error_status_code(exc),
            )
        clear_pending = getattr(self.processor, "clear_pending_failures", None)
        if callable(clear_pending):
            clear_pending(sqs_message_id or None)

    def run(self, *, install_signal_handlers: bool = True) -> None:
        """Poll until stopped (SIGTERM/SIGINT or ``stop()``)."""
        if install_signal_handlers:
            for sig in (signal.SIGTERM, signal.SIGINT):
                try:
                    signal.signal(sig, self._handle_signal)
                except (ValueError, OSError):
                    pass
        self.touch_heartbeat()
        self.mascot.apply_event("worker_started")
        self._start_tools_server()
        self._start_control_listener()
        self._start_mission_scheduler()
        logger.info("worker_started region=%s", self.settings.aws_region)
        try:
            while not self._stop_event.is_set():
                try:
                    self.poll_once()
                except Exception as exc:  # noqa: BLE001 - keep polling after transient AWS errors
                    if self._stop_event.is_set():
                        break
                    # Liveness: the loop is still running, even if SQS is unreachable.
                    self.touch_heartbeat()
                    logger.warning(
                        "poll_failed error_type=%s status_code=%s",
                        type(exc).__name__,
                        error_status_code(exc),
                    )
                    self._stop_event.wait(self.settings.poll_error_backoff_seconds)
        finally:
            self.mascot.apply_event("worker_stopped")
            self._stop_mission_scheduler()
            self._stop_control_listener()
            self._stop_tools_server()
            logger.info("worker_stopped")

    def _handle_signal(self, signum: int, _frame: Any) -> None:
        logger.info("shutdown_requested signal=%s", signum)
        self._stop_event.set()
