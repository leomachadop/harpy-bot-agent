"""Shared Hermes turn execution with transparent paused-session recovery.

Used by the main message pipeline and by cross-channel tool runs so both
follow the same HTTP 409 ``unknown_execution`` recovery contract: fork the
transcript onto a fresh session id (falling back to a fresh session id when
the fork fails), persist the override in ``SessionRegistry`` and retry the
original turn once with the same session key.

Logs contain only profile names, method labels, exception types and status
codes; never prompts, session ids or tokens.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from worker.hermes import HermesError
from worker.logging_setup import error_status_code
from worker.sessions import SessionRegistry

_default_logger = logging.getLogger("worker.processor")


def is_paused_session_error(exc: BaseException) -> bool:
    """True for Hermes' ``unknown_execution`` paused-session error.

    Hermes reports it either as HTTP 409 on admission or, when the run is
    admitted and fails while claiming the paused session, as a polled run with
    ``status: failed`` and no HTTP error status (``status_code is None``).
    """
    return (
        isinstance(exc, HermesError)
        and exc.error_code == "unknown_execution"
        and exc.status_code in (None, 409)
    )


def chat_with_recovery(
    *,
    client: Any,
    sessions: SessionRegistry,
    profile: str,
    chat_id: int,
    message_thread_id: int | None,
    text: str,
    session_id: str,
    session_key: str,
    log: logging.Logger | None = None,
    on_run_started: Callable[[Any], None] | None = None,
) -> str:
    """Send the turn; transparently recover a paused session once and retry."""
    log = log or _default_logger
    try:
        return _call_chat(
            client,
            text=text,
            session_id=session_id,
            session_key=session_key,
            on_run_started=on_run_started,
        )
    except HermesError as exc:
        if not is_paused_session_error(exc):
            raise
    return _recover_paused_session(
        client=client,
        sessions=sessions,
        profile=profile,
        chat_id=chat_id,
        message_thread_id=message_thread_id,
        source_session_id=session_id,
        session_key=session_key,
        text=text,
        log=log,
        on_run_started=on_run_started,
    )


def _call_chat(
    client: Any,
    *,
    text: str,
    session_id: str,
    session_key: str,
    on_run_started: Callable[[Any], None] | None = None,
) -> str:
    kwargs: dict[str, Any] = {
        "text": text,
        "session_id": session_id,
        "session_key": session_key,
    }
    if on_run_started is not None:
        kwargs["on_run_started"] = on_run_started
    return client.chat(**kwargs)


def _recover_paused_session(
    *,
    client: Any,
    sessions: SessionRegistry,
    profile: str,
    chat_id: int,
    message_thread_id: int | None,
    source_session_id: str,
    session_key: str,
    text: str,
    log: logging.Logger,
    on_run_started: Callable[[Any], None] | None = None,
) -> str:
    """Continue a paused session on a new id and retry the original turn once.

    Hermes pauses a session after a restart mid-turn (``unknown_execution``)
    and its OpenAI-compatible API does not execute gateway slash commands, so a
    ``/discard`` turn cannot resolve it. Forking the transcript onto a fresh
    session id keeps the conversation history; if the fork fails, a fresh
    session id (same memory key) is used instead. The new id is persisted
    before the retry so later messages and worker restarts stay on the
    recovered session.
    """
    new_session_id = sessions.new_recovery_id(profile, chat_id, message_thread_id)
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
            log.warning(
                "session_recovery_fork_failed profile=%s error_type=%s status_code=%s",
                profile,
                type(exc).__name__,
                error_status_code(exc),
            )
    sessions.activate(profile, chat_id, new_session_id, message_thread_id)
    try:
        reply = _call_chat(
            client,
            text=text,
            session_id=new_session_id,
            session_key=session_key,
            on_run_started=on_run_started,
        )
    except Exception as exc:  # noqa: BLE001 - normal retry/poison policy applies
        log.warning(
            "session_recovery_failed profile=%s method=%s error_type=%s status_code=%s",
            profile,
            method,
            type(exc).__name__,
            error_status_code(exc),
        )
        raise
    log.warning("session_auto_recovered profile=%s method=%s", profile, method)
    return reply
