"""Message processing pipeline for a single SQS message.

Order of operations on success:
    validate payload -> typing indicator -> Hermes chat -> Telegram reply -> SQS delete

Failure policy:
    * Invalid payloads (schema mismatch) are discarded immediately without a
      Telegram reply, because the payload (including ``chat_id``) is untrusted.
    * A Hermes HTTP 409 ``unknown_execution`` (a session paused after a
      restart mid-turn) is recovered transparently: the conversation continues
      on a forked session id (fresh id fallback) and the original turn is
      retried once.
    * Processing failures are retried with a short visibility delay until
      ``max_message_attempts`` consecutive failures (tracked through SQS
      ``ApproximateReceiveCount`` plus a local fallback counter). On the final
      failure a friendly error reply is sent and the message is deleted.

Privacy: logs never contain message text, chat/user ids, tokens or API keys;
only profile names, attempt counts, exception types and HTTP status codes.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from worker.hermes import HermesError, is_hermes_command
from worker.logging_setup import error_status_code
from worker.payload import IncomingMessage, PayloadError, parse_payload
from worker.profiles import session_key_for
from worker.sessions import DEFAULT_SESSION_STATE_PATH, SessionRegistry
from worker.workspaces import (
    DEFAULT_WORKSPACES_ROOT,
    build_prompt_with_context,
    ensure_workspace,
    format_workspace_context,
)

logger = logging.getLogger("worker.processor")


def _status_code(exc: BaseException) -> Any:
    return error_status_code(exc)


def _is_paused_session_error(exc: BaseException) -> bool:
    """True only for Hermes' HTTP 409 ``unknown_execution`` paused-session error."""
    return (
        isinstance(exc, HermesError)
        and exc.status_code == 409
        and exc.error_code == "unknown_execution"
    )


class TypingIndicator:
    """Sends ``sendChatAction: typing`` and refreshes it while Hermes works."""

    def __init__(self, telegram: Any, chat_id: int, interval_seconds: float) -> None:
        self._telegram = telegram
        self._chat_id = chat_id
        self._interval = max(0.0, interval_seconds)
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "TypingIndicator":
        self._send()
        if self._interval > 0:
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._run, name="telegram-typing", daemon=True
            )
            self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> bool:
        if self._thread is not None and self._stop is not None:
            self._stop.set()
            self._thread.join(timeout=5.0)
        return False

    def _send(self) -> None:
        try:
            self._telegram.send_chat_action(self._chat_id, "typing")
        except Exception as exc:  # noqa: BLE001 - typing is best effort
            logger.debug("typing_action_failed error_type=%s", type(exc).__name__)

    def _run(self) -> None:
        assert self._stop is not None
        while not self._stop.wait(self._interval):
            self._send()


class ProcessingHeartbeat:
    """Extends the SQS message visibility while a message is being processed.

    ``harpy-bot-queue`` has a 60s visibility timeout, shorter than a Hermes
    turn can take. Every beat also invokes ``on_beat`` so the worker heartbeat
    used by the Docker healthcheck stays fresh during long processing.
    """

    def __init__(
        self,
        sqs: Any,
        *,
        queue_url: str,
        receipt_handle: str,
        interval_seconds: float,
        visibility_seconds: int,
        on_beat: Callable[[], None] | None = None,
    ) -> None:
        self._sqs = sqs
        self._queue_url = queue_url
        self._receipt_handle = receipt_handle
        self._interval = interval_seconds
        self._visibility = visibility_seconds
        self._on_beat = on_beat
        self._stop: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "ProcessingHeartbeat":
        if self._interval <= 0 or not self._receipt_handle:
            return self
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="sqs-visibility-heartbeat", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> bool:
        if self._thread is not None and self._stop is not None:
            self._stop.set()
            self._thread.join(timeout=5.0)
        return False

    def _run(self) -> None:
        assert self._stop is not None
        while not self._stop.wait(self._interval):
            if self._on_beat is not None:
                self._on_beat()
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=self._receipt_handle,
                    VisibilityTimeout=self._visibility,
                )
            except Exception as exc:  # noqa: BLE001 - best effort; SQS will redeliver eventually
                logger.warning(
                    "visibility_extend_failed error_type=%s status_code=%s",
                    type(exc).__name__,
                    _status_code(exc),
                )


def receive_count(message: dict[str, Any]) -> int:
    """Read SQS ``ApproximateReceiveCount`` (defaults to 1 when absent)."""
    attributes = message.get("Attributes")
    if not isinstance(attributes, dict):
        return 1
    raw = attributes.get("ApproximateReceiveCount")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 1
    return max(value, 1)


class MessageProcessor:
    """Processes one SQS message at a time."""

    def __init__(
        self,
        settings: Any,
        sqs: Any,
        telegram: Any,
        router: Any,
        *,
        on_beat: Callable[[], None] | None = None,
        session_registry: SessionRegistry | None = None,
    ) -> None:
        self.settings = settings
        self.sqs = sqs
        self.telegram = telegram
        self.router = router
        self._on_beat = on_beat
        self._sessions = session_registry or SessionRegistry(
            getattr(settings, "session_state_path", DEFAULT_SESSION_STATE_PATH)
        )
        self._failures: dict[str, int] = {}
        self._activity_warned = False

    def handle_message(self, sqs_message: dict[str, Any]) -> str:
        """Process one SQS message and return the outcome label."""
        sqs_message_id = str(sqs_message.get("MessageId") or "")
        receipt_handle = str(sqs_message.get("ReceiptHandle") or "")

        try:
            incoming = parse_payload(sqs_message.get("Body"))
        except PayloadError as exc:
            logger.warning("invalid_payload reason=%s action=discard", exc.reason)
            self._delete(receipt_handle, context="invalid_payload")
            self._failures.pop(sqs_message_id, None)
            return "discarded_invalid"

        attempt = max(receive_count(sqs_message), self._failures.get(sqs_message_id, 0) + 1)
        profile = incoming.profile
        self._touch_activity()

        try:
            client = self.router.client_for(profile)
            session_id = self._sessions.current(profile, incoming.chat_id)
            session_key = session_key_for(profile, incoming.chat_id)
            workspace = ensure_workspace(
                profile,
                incoming.telegram_user_id,
                workspaces_root=getattr(
                    self.settings, "workspaces_root", DEFAULT_WORKSPACES_ROOT
                ),
            )
            if is_hermes_command(incoming.text):
                # Hermes slash control commands must reach the API untouched so
                # any build that dispatches them recognizes the leading slash.
                prompt_text = incoming.text
            else:
                prompt_text = build_prompt_with_context(
                    incoming.text, format_workspace_context(workspace)
                )
            with ProcessingHeartbeat(
                self.sqs,
                queue_url=self.settings.sqs_queue_url,
                receipt_handle=receipt_handle,
                interval_seconds=self.settings.sqs_visibility_heartbeat_seconds,
                visibility_seconds=self.settings.sqs_processing_visibility_seconds,
                on_beat=self._on_beat,
            ):
                with TypingIndicator(
                    self.telegram, incoming.chat_id, self.settings.typing_interval_seconds
                ):
                    reply_text = self._chat_with_recovery(
                        client=client,
                        profile=profile,
                        chat_id=incoming.chat_id,
                        text=prompt_text,
                        session_id=session_id,
                        session_key=session_key,
                    )
                self._touch_activity()
                self.telegram.send_message(incoming.chat_id, reply_text)
        except Exception as exc:  # noqa: BLE001 - every failure follows the retry/poison policy
            return self._handle_failure(
                incoming=incoming,
                sqs_message_id=sqs_message_id,
                receipt_handle=receipt_handle,
                attempt=attempt,
                exc=exc,
            )

        self._delete(receipt_handle, context="replied")
        self._failures.pop(sqs_message_id, None)
        logger.info("message_processed profile=%s", profile)
        return "replied"

    def _chat_with_recovery(
        self,
        *,
        client: Any,
        profile: str,
        chat_id: int,
        text: str,
        session_id: str,
        session_key: str,
    ) -> str:
        """Send the turn; transparently recover a paused session once and retry."""
        try:
            return client.chat(
                text=text, session_id=session_id, session_key=session_key
            )
        except HermesError as exc:
            if not _is_paused_session_error(exc):
                raise
        return self._recover_paused_session(
            client=client,
            profile=profile,
            chat_id=chat_id,
            source_session_id=session_id,
            session_key=session_key,
            text=text,
        )

    def _recover_paused_session(
        self,
        *,
        client: Any,
        profile: str,
        chat_id: int,
        source_session_id: str,
        session_key: str,
        text: str,
    ) -> str:
        """Continue a paused session on a new id and retry the original turn once.

        Hermes pauses a session after a restart mid-turn (``unknown_execution``)
        and its OpenAI-compatible API does not execute gateway slash commands,
        so a ``/discard`` turn cannot resolve it. Forking the transcript onto a
        fresh session id keeps the conversation history; if the fork fails, a
        fresh session id (same memory key) is used instead. The new id is
        persisted before the retry so later messages and worker restarts stay on
        the recovered session.
        """
        new_session_id = self._sessions.new_recovery_id(profile, chat_id)
        method = "reset"
        fork = getattr(client, "fork_session", None)
        if callable(fork):
            try:
                fork(
                    source_session_id=source_session_id,
                    new_session_id=new_session_id,
                )
                method = "fork"
            except Exception as exc:  # noqa: BLE001 - fall back to a fresh session
                logger.warning(
                    "session_recovery_fork_failed profile=%s error_type=%s status_code=%s",
                    profile,
                    type(exc).__name__,
                    _status_code(exc),
                )
        self._sessions.activate(profile, chat_id, new_session_id)
        try:
            reply = client.chat(
                text=text, session_id=new_session_id, session_key=session_key
            )
        except Exception as exc:  # noqa: BLE001 - normal retry/poison policy applies
            logger.warning(
                "session_recovery_failed profile=%s method=%s error_type=%s status_code=%s",
                profile,
                method,
                type(exc).__name__,
                _status_code(exc),
            )
            raise
        logger.warning("session_auto_recovered profile=%s method=%s", profile, method)
        return reply

    def _handle_failure(
        self,
        *,
        incoming: IncomingMessage,
        sqs_message_id: str,
        receipt_handle: str,
        attempt: int,
        exc: BaseException,
    ) -> str:
        failures = self._failures.get(sqs_message_id, 0) + 1
        self._failures[sqs_message_id] = failures
        attempt = max(attempt, failures)
        max_attempts = self.settings.max_message_attempts
        logger.warning(
            "message_failed profile=%s attempt=%d max_attempts=%d error_type=%s status_code=%s",
            incoming.profile,
            attempt,
            max_attempts,
            type(exc).__name__,
            _status_code(exc),
        )
        self._touch_activity()

        if attempt >= max_attempts:
            try:
                self.telegram.send_message(incoming.chat_id, self.settings.error_reply_text)
            except Exception as reply_exc:  # noqa: BLE001 - still delete to stop the loop
                logger.warning(
                    "error_reply_failed error_type=%s status_code=%s",
                    type(reply_exc).__name__,
                    _status_code(reply_exc),
                )
            self._delete(receipt_handle, context="poison_pill")
            self._failures.pop(sqs_message_id, None)
            logger.warning("poison_pill profile=%s", incoming.profile)
            return "poison_pill"

        try:
            self.sqs.change_message_visibility(
                QueueUrl=self.settings.sqs_queue_url,
                ReceiptHandle=receipt_handle,
                VisibilityTimeout=self.settings.sqs_retry_delay_seconds,
            )
        except Exception as vis_exc:  # noqa: BLE001 - SQS visibility timeout redelivers anyway
            logger.warning(
                "retry_visibility_failed error_type=%s status_code=%s",
                type(vis_exc).__name__,
                _status_code(vis_exc),
            )
        return "retry_scheduled"

    def _delete(self, receipt_handle: str, *, context: str) -> None:
        try:
            self.sqs.delete_message(
                QueueUrl=self.settings.sqs_queue_url, ReceiptHandle=receipt_handle
            )
        except Exception as exc:  # noqa: BLE001 - message may be redelivered (at-least-once)
            logger.warning(
                "delete_failed context=%s error_type=%s status_code=%s",
                context,
                type(exc).__name__,
                _status_code(exc),
            )

    def _touch_activity(self) -> None:
        """Best-effort activity marker for a future host idle watchdog."""
        path_value = getattr(self.settings, "activity_file_path", "")
        if not path_value:
            return
        try:
            path = Path(path_value)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(datetime.now(timezone.utc).isoformat() + "\n", encoding="utf-8")
        except OSError as exc:
            if not self._activity_warned:
                self._activity_warned = True
                logger.warning("activity_file_unavailable error_type=%s", type(exc).__name__)
