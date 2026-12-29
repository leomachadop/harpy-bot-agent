"""Out-of-band control commands and host power control files.

The webhook Lambda routes admin-only control actions to the dedicated SQS
control queue so the worker can react while a long Hermes turn blocks the main
poll loop. Supported payloads (``v: 1``):

- ``{"action": "stop_all", "request_id": "<uuid>", "requested_at": <epoch>, ...}``
  interrupts every active Hermes run and invalidates pending queued work.
- ``{"action": "pc_off", "request_id": "<uuid>", "requested_at": <epoch>,
  "ttl_seconds": 60, ...}`` atomically writes ``shutdown-request.json`` into
  ``HARPY_POWER_DIR`` for the host power watcher (no LLM).
- ``{"action": "pc_cancel", "request_id": "<uuid>", "requested_at": <epoch>, ...}``
  atomically writes ``cancel-request.json`` and removes a matching
  ``shutdown-request.json``.
- Legacy ``{"command": "stop", "scope": "topic|all", ...}`` payloads remain
  accepted for the ``admin`` profile only during rollout.

Chat context fields (``chat_id``, ``message_thread_id``, ...) are used only to
reply in Telegram when the worker has something the Lambda acknowledgement does
not cover: for ``pc_off``/``pc_cancel`` the Lambda already sends the immediate
confirmation, so the worker stays silent on success and only reports real
failures (missing/unwritable power dir, write failure) or stop outcomes.
Unknown actions are logged and ignored. Only the ``admin`` profile may trigger
any control action (validated here and in the Lambda).

The ``ActiveTurnRegistry`` is shared with the message processor (main turns)
and the cross-channel tools (nested turns), so a stop for a topic or stop_all
also cancels nested channel turns. The processor confirms a stopped main turn
in Telegram once the Hermes run settles; the listener only replies when there
is nothing to stop, a stop is already in progress or the request failed.

Privacy: logs carry only outcome labels, reason codes, profile names,
exception types, HTTP status codes, request ids and exception type names; never
chat ids, message text, prompts or tokens.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from worker.config import DEFAULT_HARPY_POWER_DIR
from worker.logging_setup import error_status_code
from worker.payload import CHAT_TYPES, PROFILES

logger = logging.getLogger("worker.control")

CONTROL_PAYLOAD_VERSION = 1
STOP_COMMAND = "stop"
STOP_SCOPES = frozenset({"topic", "all"})

ACTION_STOP_ALL = "stop_all"
ACTION_PC_OFF = "pc_off"
ACTION_PC_CANCEL = "pc_cancel"
LEGACY_STOP_ACTION = "stop"
CONTROL_ACTIONS = frozenset({ACTION_STOP_ALL, ACTION_PC_OFF, ACTION_PC_CANCEL})
ADMIN_ONLY_ACTIONS = frozenset(
    {ACTION_STOP_ALL, ACTION_PC_OFF, ACTION_PC_CANCEL, LEGACY_STOP_ACTION}
)
MAX_TTL_SECONDS = 3600

SHUTDOWN_REQUEST_FILENAME = "shutdown-request.json"
CANCEL_REQUEST_FILENAME = "cancel-request.json"

NOTHING_RUNNING_TEXT = "Nothing is running right now."
ALREADY_STOPPING_TEXT = "A stop request is already in progress."
STOP_FAILED_TEXT = "Could not stop the running task right now. Please try again."
STOPPED_CONFIRMATION_TEXT = "Execution stopped."
PC_OFF_FAILED_TEXT = "Could not record the power-off request on the host. Please try again."
PC_CANCEL_FAILED_TEXT = (
    "Could not record the power-off cancellation on the host. Please try again."
)


class ControlPayloadError(Exception):
    """Invalid SQS control payload (short reason code only, never the body)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class PowerCommandFileError(Exception):
    """Host power directory missing/unusable (reason code only)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StopAllBarrier:
    """Watermark of the latest stop_all used to invalidate pending queued tasks.

    Messages already queued in ``harpy-bot-queue`` before a stop_all request are
    discarded (deleted without processing) when received; messages sent after
    the stop_all request keep normal processing.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requested_at: float | None = None

    def record(self, requested_at: float) -> None:
        with self._lock:
            if self._requested_at is None or requested_at > self._requested_at:
                self._requested_at = requested_at

    def latest(self) -> float | None:
        with self._lock:
            return self._requested_at

    def should_discard(self, sent_timestamp_ms: float | int | None) -> bool:
        with self._lock:
            watermark = self._requested_at
        if watermark is None or sent_timestamp_ms is None:
            return False
        return float(sent_timestamp_ms) <= watermark * 1000.0


def extract_sent_timestamp_ms(message: Any) -> int | None:
    """Read SQS ``SentTimestamp`` (epoch ms) from a received message."""
    if not isinstance(message, dict):
        return None
    for key in ("Attributes", "MessageAttributes"):
        attributes = message.get(key)
        if not isinstance(attributes, dict):
            continue
        raw = attributes.get("SentTimestamp")
        if isinstance(raw, dict):
            raw = raw.get("StringValue")
        if isinstance(raw, bool):
            continue
        if isinstance(raw, (int, float)):
            return int(raw)
        if isinstance(raw, str):
            try:
                return int(float(raw))
            except ValueError:
                continue
    return None


@dataclass(frozen=True)
class ControlStopCommand:
    """Validated control command from the out-of-band control queue."""

    action: str
    profile: str
    chat_id: int
    chat_type: str
    from_id: int
    message_id: int
    message_thread_id: int | None = None
    requested_at: float | None = None
    request_id: str | None = None
    ttl_seconds: int | None = None
    scope: str = "all"


ControlCommand = ControlStopCommand


def parse_control_payload(body: str | bytes | None) -> ControlStopCommand:
    """Parse and validate a control queue message body."""
    if isinstance(body, (bytes, bytearray)):
        try:
            body = body.decode("utf-8")
        except UnicodeDecodeError:
            raise ControlPayloadError("invalid_json") from None
    if not isinstance(body, str) or not body.strip():
        raise ControlPayloadError("empty_body")
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        raise ControlPayloadError("invalid_json") from None
    if not isinstance(data, dict):
        raise ControlPayloadError("payload_not_object")

    version = data.get("v")
    if isinstance(version, bool) or not isinstance(version, int) or version != CONTROL_PAYLOAD_VERSION:
        raise ControlPayloadError("unsupported_version")

    action = _parse_action(data)
    scope = "all"
    if action == LEGACY_STOP_ACTION:
        scope = data.get("scope")
        if not isinstance(scope, str) or scope not in STOP_SCOPES:
            raise ControlPayloadError("invalid_scope")

    profile = data.get("profile")
    if not isinstance(profile, str) or profile not in PROFILES:
        raise ControlPayloadError("unknown_profile")

    chat_type = data.get("chat_type")
    if not isinstance(chat_type, str) or chat_type not in CHAT_TYPES:
        raise ControlPayloadError("invalid_chat_type")

    chat_id = _require_int(data.get("chat_id"), "invalid_chat_id")
    from_id = _require_int(data.get("from_id"), "invalid_from_id")
    message_id = _require_int(data.get("message_id"), "invalid_message_id")
    message_thread_id = _parse_optional_thread_id(data.get("message_thread_id"))
    requested_at = _parse_optional_timestamp(data.get("requested_at"))

    request_id: str | None = None
    ttl_seconds: int | None = None
    if action in CONTROL_ACTIONS:
        request_id = _parse_request_id(data.get("request_id"))
        if requested_at is None:
            raise ControlPayloadError("invalid_requested_at")
        if action == ACTION_PC_OFF:
            ttl_seconds = _parse_ttl_seconds(data.get("ttl_seconds"))

    return ControlStopCommand(
        action=action,
        profile=profile,
        chat_id=chat_id,
        chat_type=chat_type,
        from_id=from_id,
        message_id=message_id,
        message_thread_id=message_thread_id,
        requested_at=requested_at,
        request_id=request_id,
        ttl_seconds=ttl_seconds,
        scope=scope,
    )


def _parse_action(data: dict[str, Any]) -> str:
    if "action" in data:
        action = data.get("action")
        if not isinstance(action, str) or action not in CONTROL_ACTIONS:
            raise ControlPayloadError("unknown_action")
        return action
    if data.get("command") == STOP_COMMAND:
        return LEGACY_STOP_ACTION
    raise ControlPayloadError("unknown_action")


def _parse_request_id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ControlPayloadError("invalid_request_id")
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError):
        raise ControlPayloadError("invalid_request_id") from None


def _parse_ttl_seconds(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ControlPayloadError("invalid_ttl_seconds")
    if value <= 0 or value > MAX_TTL_SECONDS:
        raise ControlPayloadError("invalid_ttl_seconds")
    return value


def _require_int(value: Any, reason: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ControlPayloadError(reason)
    return value


def _parse_optional_thread_id(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ControlPayloadError("invalid_message_thread_id")
    return value


def _parse_optional_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ControlPayloadError("invalid_requested_at")
    if value != value or value in (float("inf"), float("-inf")):
        raise ControlPayloadError("invalid_requested_at")
    return float(value)


def ensure_power_dir(directory: Path) -> None:
    if not directory.exists():
        raise PowerCommandFileError("power_dir_missing")
    if not directory.is_dir():
        raise PowerCommandFileError("power_dir_not_directory")


def write_json_atomic(directory: Path, filename: str, payload: dict[str, Any]) -> None:
    """Write ``payload`` as JSON using a temp file in the same directory + os.replace."""
    target = directory / filename
    temp_path: Path | None = None
    try:
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{filename}.", suffix=".tmp", dir=str(directory)
        )
        temp_path = Path(temp_name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, target)
        temp_path = None
    except Exception:
        if temp_path is not None:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


@dataclass(frozen=True)
class StopRequestResult:
    """Outcome counts of a stop request against the active turns."""

    matched: int = 0
    stopping: int = 0
    already_stopping: int = 0
    failed: int = 0


class ActiveTurn:
    """One active Hermes run registered for stop requests."""

    def __init__(
        self,
        *,
        profile: str,
        chat_id: int,
        message_thread_id: int | None,
        keys: frozenset[tuple[int, int | None]] | None = None,
    ) -> None:
        self.profile = profile
        self.chat_id = chat_id
        self.message_thread_id = message_thread_id
        self.keys = keys or frozenset({(chat_id, message_thread_id)})
        self.cancel_event = threading.Event()
        self._lock = threading.Lock()
        self._run_handle: Any | None = None
        self._stop_requested = False
        self._stop_declared = False

    def attach_run(self, handle: Any) -> bool:
        """Attach the Hermes run handle; return True if a pending stop must be sent now."""
        with self._lock:
            self._run_handle = handle
            if self._stop_requested and not self._stop_declared:
                self._stop_declared = True
                return True
            return False

    def reset_pending_stop(self) -> None:
        """Undo a failed pending stop so the current turn can continue normally."""
        with self._lock:
            if not self._stop_declared:
                return
            self._stop_requested = False
            self._stop_declared = False
            self.cancel_event.clear()

    def request_stop(self) -> str:
        """Request a stop for this turn; return a status label."""
        with self._lock:
            if self._stop_requested:
                return "already_stopping"
            self._stop_requested = True
            self.cancel_event.set()
            if self._run_handle is None:
                return "stopping"
            self._stop_declared = True
            handle = self._run_handle
        if not _request_handle_stop(handle, self.profile):
            self.reset_pending_stop()
            return "failed"
        return "stopping"


def _request_handle_stop(handle: Any, profile: str) -> bool:
    request = getattr(handle, "request_stop", None)
    if not callable(request):
        logger.warning("control_stop_failed profile=%s reason=no_handle", profile)
        return False
    try:
        accepted = bool(request())
    except Exception as exc:  # noqa: BLE001 - stop failures are safe, logged without details
        logger.warning(
            "control_stop_failed profile=%s error_type=%s status_code=%s",
            profile,
            type(exc).__name__,
            error_status_code(exc),
        )
        return False
    if not accepted:
        logger.warning("control_stop_failed profile=%s reason=hermes_stop_rejected", profile)
    return accepted


class ActiveTurnRegistry:
    """Thread-safe registry of active turns that can be stopped out of band."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turns: list[ActiveTurn] = []

    def register(
        self,
        *,
        profile: str,
        chat_id: int,
        message_thread_id: int | None,
        keys: Iterable[tuple[int, int | None]] | None = None,
    ) -> ActiveTurn:
        turn = ActiveTurn(
            profile=profile,
            chat_id=chat_id,
            message_thread_id=message_thread_id,
            keys=frozenset(keys) if keys is not None else None,
        )
        with self._lock:
            self._turns.append(turn)
        return turn

    def unregister(self, turn: ActiveTurn) -> None:
        with self._lock:
            try:
                self._turns.remove(turn)
            except ValueError:
                pass

    def attach_run(self, turn: ActiveTurn, handle: Any) -> None:
        """Attach a Hermes run handle, honouring a stop requested before start."""
        if not turn.attach_run(handle):
            return
        if not _request_handle_stop(handle, turn.profile):
            turn.reset_pending_stop()

    def request_stop(
        self,
        *,
        scope: str,
        chat_id: int | None = None,
        message_thread_id: int | None = None,
    ) -> StopRequestResult:
        with self._lock:
            turns = list(self._turns)
        if scope == "all":
            targets = turns
        else:
            key = (chat_id, message_thread_id)
            targets = [turn for turn in turns if key in turn.keys]
        counts = {"stopping": 0, "already_stopping": 0, "failed": 0}
        for turn in targets:
            counts[turn.request_stop()] += 1
        return StopRequestResult(matched=len(targets), **counts)

    def active_count(self) -> int:
        with self._lock:
            return len(self._turns)


class ControlListener:
    """Daemon thread long-polling the out-of-band SQS control queue."""

    def __init__(
        self,
        *,
        sqs: Any,
        queue_url: str,
        telegram: Any,
        registry: ActiveTurnRegistry,
        wait_time_seconds: int = 20,
        max_messages: int = 10,
        backoff_seconds: float = 5.0,
        stop_max_age_seconds: float = 60.0,
        clock: Callable[[], float] = time.time,
        power_dir: str | Path = DEFAULT_HARPY_POWER_DIR,
        stop_all_barrier: StopAllBarrier | None = None,
        on_stop_all: Callable[[], None] | None = None,
        on_power_event: Callable[[str], None] | None = None,
    ) -> None:
        self._sqs = sqs
        self._queue_url = queue_url
        self._telegram = telegram
        self._registry = registry
        self._wait_time_seconds = max(0, int(wait_time_seconds))
        self._max_messages = max(1, int(max_messages))
        self._backoff_seconds = max(0.0, float(backoff_seconds))
        self._stop_max_age_seconds = max(0.0, float(stop_max_age_seconds))
        self._clock = clock
        self._power_dir = Path(power_dir)
        self.stop_all_barrier = stop_all_barrier or StopAllBarrier()
        self._on_stop_all = on_stop_all
        self._on_power_event = on_power_event
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="harpy-control-listener", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)

    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def _run(self) -> None:
        logger.info("control_listener_started")
        while not self._stop_event.is_set():
            try:
                response = self._sqs.receive_message(
                    QueueUrl=self._queue_url,
                    MaxNumberOfMessages=self._max_messages,
                    WaitTimeSeconds=self._wait_time_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - keep polling after transient AWS errors
                if self._stop_event.is_set():
                    break
                logger.warning(
                    "control_poll_failed error_type=%s status_code=%s",
                    type(exc).__name__,
                    error_status_code(exc),
                )
                self._stop_event.wait(self._backoff_seconds)
                continue
            for message in response.get("Messages") or []:
                self._handle_message(message)
        logger.info("control_listener_stopped")

    def _handle_message(self, message: dict[str, Any]) -> None:
        receipt_handle = str(message.get("ReceiptHandle") or "")
        try:
            command = parse_control_payload(message.get("Body"))
        except ControlPayloadError as exc:
            logger.warning("control_payload_invalid reason=%s action=discard", exc.reason)
            self._delete(receipt_handle)
            return
        if command.action in ADMIN_ONLY_ACTIONS and command.profile != "admin":
            logger.warning(
                "control_command_rejected reason=not_admin action=%s profile=%s",
                command.action,
                command.profile,
            )
            self._delete(receipt_handle)
            return
        if command.requested_at is not None and self._stop_max_age_seconds > 0:
            age = self._clock() - command.requested_at
            if age > self._stop_max_age_seconds:
                logger.info("control_command_stale action=discard profile=%s", command.profile)
                self._delete(receipt_handle)
                return

        if command.action == ACTION_STOP_ALL or (
            command.action == LEGACY_STOP_ACTION and command.scope == "all"
        ):
            self._handle_stop_all(command, receipt_handle)
        elif command.action == LEGACY_STOP_ACTION:
            self._handle_legacy_topic_stop(command, receipt_handle)
        elif command.action == ACTION_PC_OFF:
            self._handle_pc_off(command, receipt_handle)
        elif command.action == ACTION_PC_CANCEL:
            self._handle_pc_cancel(command, receipt_handle)
        else:
            logger.warning("control_command_unknown action=discard")
            self._delete(receipt_handle)

    def _handle_stop_all(self, command: ControlStopCommand, receipt_handle: str) -> None:
        watermark = command.requested_at if command.requested_at is not None else self._clock()
        self.stop_all_barrier.record(watermark)
        result = self._registry.request_stop(scope="all")
        if self._on_stop_all is not None:
            try:
                self._on_stop_all()
            except Exception as exc:  # noqa: BLE001 - best effort cleanup callback
                logger.warning(
                    "control_stop_all_callback_failed error_type=%s", type(exc).__name__
                )
        reply_text = _reply_text_for(result)
        if reply_text is not None:
            self._reply(command, reply_text)
        logger.info(
            "control_command outcome=%s scope=all action=stop_all profile=%s",
            _outcome_for(result),
            command.profile,
        )
        self._delete(receipt_handle)

    def _handle_legacy_topic_stop(
        self, command: ControlStopCommand, receipt_handle: str
    ) -> None:
        result = self._registry.request_stop(
            scope="topic",
            chat_id=command.chat_id,
            message_thread_id=command.message_thread_id,
        )
        reply_text = _reply_text_for(result)
        if reply_text is not None:
            self._reply(command, reply_text)
        logger.info(
            "control_command outcome=%s scope=topic profile=%s",
            _outcome_for(result),
            command.profile,
        )
        self._delete(receipt_handle)

    def _handle_pc_off(self, command: ControlStopCommand, receipt_handle: str) -> None:
        request_id = command.request_id or ""
        payload = {
            "request_id": request_id,
            "requested_at": int(command.requested_at or self._clock()),
            "ttl_seconds": command.ttl_seconds,
        }
        try:
            ensure_power_dir(self._power_dir)
            write_json_atomic(self._power_dir, SHUTDOWN_REQUEST_FILENAME, payload)
        except PowerCommandFileError as exc:
            logger.error("power_command action=pc_off outcome=failed reason=%s", exc.reason)
            self._reply(command, PC_OFF_FAILED_TEXT)
            self._delete(receipt_handle)
            return
        except OSError as exc:
            logger.error(
                "power_command action=pc_off outcome=failed reason=write_failed error_type=%s",
                type(exc).__name__,
            )
            self._reply(command, PC_OFF_FAILED_TEXT)
            self._delete(receipt_handle)
            return
        # No success reply: the Lambda already sent the single confirmation; the
        # worker only reports real failures to write the host handoff file.
        logger.info("power_command action=pc_off outcome=written request_id=%s", request_id)
        if self._on_power_event is not None:
            self._on_power_event("pc_off")
        self._delete(receipt_handle)

    def _handle_pc_cancel(self, command: ControlStopCommand, receipt_handle: str) -> None:
        request_id = command.request_id or ""
        try:
            ensure_power_dir(self._power_dir)
            write_json_atomic(
                self._power_dir,
                CANCEL_REQUEST_FILENAME,
                {"request_id": request_id, "cancelled_at": int(self._clock())},
            )
            self._remove_shutdown_request()
        except PowerCommandFileError as exc:
            logger.error("power_command action=pc_cancel outcome=failed reason=%s", exc.reason)
            self._reply(command, PC_CANCEL_FAILED_TEXT)
            self._delete(receipt_handle)
            return
        except OSError as exc:
            logger.error(
                "power_command action=pc_cancel outcome=failed reason=write_failed error_type=%s",
                type(exc).__name__,
            )
            self._reply(command, PC_CANCEL_FAILED_TEXT)
            self._delete(receipt_handle)
            return
        # No success reply: the Lambda already confirmed the cancellation; the
        # worker only reports real failures to write the host handoff file.
        logger.info("power_command action=pc_cancel outcome=written request_id=%s", request_id)
        if self._on_power_event is not None:
            self._on_power_event("boot_complete")
        self._delete(receipt_handle)

    def _remove_shutdown_request(self) -> None:
        path = self._power_dir / SHUTDOWN_REQUEST_FILENAME
        if not path.exists():
            return
        path.unlink(missing_ok=True)

    def _reply(self, command: ControlStopCommand, text: str) -> None:
        try:
            self._telegram.send_message(
                command.chat_id, text, message_thread_id=command.message_thread_id
            )
        except Exception as exc:  # noqa: BLE001 - best effort; the control message is still deleted
            logger.warning(
                "control_reply_failed error_type=%s status_code=%s",
                type(exc).__name__,
                error_status_code(exc),
            )

    def _delete(self, receipt_handle: str) -> None:
        try:
            self._sqs.delete_message(
                QueueUrl=self._queue_url, ReceiptHandle=receipt_handle
            )
        except Exception as exc:  # noqa: BLE001 - message may be redelivered (at-least-once)
            logger.warning(
                "delete_failed context=control_command error_type=%s status_code=%s",
                type(exc).__name__,
                error_status_code(exc),
            )


def _reply_text_for(result: StopRequestResult) -> str | None:
    if result.matched == 0:
        return NOTHING_RUNNING_TEXT
    if result.stopping == 0 and result.failed > 0:
        return STOP_FAILED_TEXT
    if result.stopping == 0 and result.already_stopping > 0:
        return ALREADY_STOPPING_TEXT
    return None


def _outcome_for(result: StopRequestResult) -> str:
    if result.matched == 0:
        return "nothing_running"
    if result.stopping == 0 and result.failed > 0:
        return "stop_failed"
    if result.stopping == 0 and result.already_stopping > 0:
        return "already_stopping"
    return "stop_requested"
