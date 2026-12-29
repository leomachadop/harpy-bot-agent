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

import inspect
import logging
from typing import Any, Callable

from worker.hermes import HermesError
from worker.logging_setup import error_status_code
from worker.sessions import SessionRegistry

_default_logger = logging.getLogger("worker.processor")


def is_paused_session_error(exc: BaseException) -> bool:
    """True for Hermes' ``unknown_execution`` paused-session error.

    Hermes reports it either as HTTP 409 on admission or, when the run is
    admitted and fails/pauses while claiming the session, as a polled run with
    ``status: failed``/``unknown``/stuck ``queued`` and no HTTP error status.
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
    on_approval: Callable[[Any], None] | None = None,
    on_approval_expired: Callable[[Any], None] | None = None,
) -> str:
    """Send the turn; transparently recover a paused session once and retry."""
    log = log or _default_logger
    previous_run_id = (
        sessions.last_run_id(session_id)
        if hasattr(sessions, "last_run_id")
        else None
    )
    started_run_id: list[str] = []

    def _wrap_started(target_session_id: str) -> Callable[[Any], None]:
        def _started(handle: Any) -> None:
            run_id = getattr(handle, "run_id", None)
            if isinstance(run_id, str) and run_id:
                started_run_id.append(run_id)
                if hasattr(sessions, "record_run"):
                    sessions.record_run(target_session_id, run_id)
            if on_run_started is not None:
                on_run_started(handle)

        return _started

    try:
        reply = _call_chat(
            client,
            text=text,
            session_id=session_id,
            session_key=session_key,
            on_run_started=_wrap_started(session_id),
            previous_run_id=previous_run_id,
            on_approval=on_approval,
            on_approval_expired=on_approval_expired,
        )
    except HermesError as exc:
        if not is_paused_session_error(exc):
            raise
    else:
        if hasattr(sessions, "clear_run"):
            sessions.clear_run(session_id, started_run_id[-1] if started_run_id else None)
        return reply

    if hasattr(sessions, "clear_run"):
        sessions.clear_run(session_id)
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
        on_approval=on_approval,
        on_approval_expired=on_approval_expired,
    )


def _chat_accepts(client: Any, param: str) -> bool:
    try:
        sig = inspect.signature(client.chat)
    except (TypeError, ValueError):
        return False
    for name, p in sig.parameters.items():
        if p.kind is inspect.Parameter.VAR_KEYWORD or name == param:
            return True
    return False


def _call_chat(
    client: Any,
    *,
    text: str,
    session_id: str,
    session_key: str,
    on_run_started: Callable[[Any], None] | None = None,
    previous_run_id: str | None = None,
    on_approval: Callable[[Any], None] | None = None,
    on_approval_expired: Callable[[Any], None] | None = None,
) -> str:
    kwargs: dict[str, Any] = {
        "text": text,
        "session_id": session_id,
        "session_key": session_key,
    }
    if on_run_started is not None and _chat_accepts(client, "on_run_started"):
        kwargs["on_run_started"] = on_run_started
    if previous_run_id is not None and _chat_accepts(client, "previous_run_id"):
        kwargs["previous_run_id"] = previous_run_id
    if on_approval is not None and _chat_accepts(client, "on_approval"):
        kwargs["on_approval"] = on_approval
    if on_approval_expired is not None and _chat_accepts(client, "on_approval_expired"):
        kwargs["on_approval_expired"] = on_approval_expired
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
    on_approval: Callable[[Any], None] | None = None,
    on_approval_expired: Callable[[Any], None] | None = None,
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
    recovery_run_id: list[str] = []

    def _recovery_started(handle: Any) -> None:
        run_id = getattr(handle, "run_id", None)
        if isinstance(run_id, str) and run_id:
            recovery_run_id.append(run_id)
            if hasattr(sessions, "record_run"):
                sessions.record_run(new_session_id, run_id)
        if on_run_started is not None:
            on_run_started(handle)

    try:
        reply = _call_chat(
            client,
            text=text,
            session_id=new_session_id,
            session_key=session_key,
            on_run_started=_recovery_started,
            on_approval=on_approval,
            on_approval_expired=on_approval_expired,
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
    if hasattr(sessions, "clear_run"):
        sessions.clear_run(
            new_session_id, recovery_run_id[-1] if recovery_run_id else None
        )
    log.warning("session_auto_recovered profile=%s method=%s", profile, method)
    return reply
