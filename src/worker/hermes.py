"""HTTP client for the Hermes Agent OpenAI-compatible API server.

Each profile is served by the multiplexed Hermes gateway under
``/p/<profile>/...`` and authenticated with its own ``API_SERVER_KEY``.
Turns use the asynchronous runs API (``POST /v1/runs``, ``GET /v1/runs/{id}``)
so an out-of-band ``/stop`` can interrupt a running turn through
``POST /v1/runs/{id}/stop`` while the worker keeps polling the run status.
Session continuity (body ``session_id`` and ``X-Hermes-Session-Key``) makes
Hermes load and persist the transcript in its own ``state.db``; the worker
only sends the new user message.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Callable
from urllib.parse import quote

import httpx

from worker.approvals import ApprovalRequest, extract_approval_requests

logger = logging.getLogger("worker.hermes")

DEFAULT_MODEL_ALIAS = "hermes-agent"
DEFAULT_RUN_POLL_INTERVAL_SECONDS = 0.25
DEFAULT_STOP_TIMEOUT_SECONDS = 5.0
DEFAULT_QUEUED_PAUSE_TIMEOUT_SECONDS = 15.0

_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SLASH_COMMAND_RE = re.compile(r"^/[^\s/]+(?:\s|$)")
_TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
_ACTIVE_RUN_STATUSES = frozenset({"running", "waiting_for_approval", "queued"})


class HermesError(Exception):
    """Hermes request failure (never carries prompts, keys or response bodies).

    ``error_code`` is the OpenAI-style ``error.code`` token from a JSON error
    envelope (for example ``unknown_execution`` on a paused session), when the
    response carried one; it is always a short safe identifier, never raw text.
    """

    def __init__(
        self,
        message: str,
        status_code: int | None = None,
        error_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class HermesRunCancelled(Exception):
    """The Hermes run was stopped (hard interrupt) before producing a reply."""


class HermesRunHandle:
    """Handle for a Hermes run started on ``/v1/runs``."""

    def __init__(self, client: "HermesClient", run_id: str) -> None:
        self._client = client
        self.run_id = run_id

    def request_stop(self) -> bool:
        try:
            self._client.stop_run(self.run_id)
        except HermesError as exc:
            logger.warning(
                "hermes_run_stop_failed status_code=%s error_type=%s",
                exc.status_code,
                type(exc).__name__,
            )
            return False
        return True


class HermesClient:
    """Client bound to one Hermes profile prefix (e.g. ``http://hermes:8642/p/admin``)."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_alias: str = DEFAULT_MODEL_ALIAS,
        timeout_seconds: float = 300.0,
        connect_timeout_seconds: float = 10.0,
        poll_interval_seconds: float = DEFAULT_RUN_POLL_INTERVAL_SECONDS,
        stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS,
        queued_pause_timeout_seconds: float = DEFAULT_QUEUED_PAUSE_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._runs_url = f"{self._base_url}/v1/runs"
        self._model_alias = model_alias
        self._timeout_seconds = timeout_seconds
        self._poll_interval_seconds = max(0.0, poll_interval_seconds)
        self._stop_timeout_seconds = max(0.001, stop_timeout_seconds)
        self._queued_pause_timeout_seconds = max(0.0, queued_pause_timeout_seconds)
        self._client = httpx.Client(
            timeout=httpx.Timeout(
                timeout_seconds, connect=min(connect_timeout_seconds, timeout_seconds)
            ),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            transport=transport,
        )

    def close(self) -> None:
        self._client.close()

    def chat(
        self,
        *,
        text: str,
        session_id: str,
        session_key: str,
        context: str | None = None,
        on_run_started: Callable[[HermesRunHandle], None] | None = None,
        previous_run_id: str | None = None,
        on_approval: Callable[[ApprovalRequest], None] | None = None,
        on_approval_expired: Callable[[ApprovalRequest], None] | None = None,
    ) -> str:
        """Start one Hermes run, wait for its terminal status and return the reply.

        ``context`` is an optional request-context block (for example the
        resolved per-user workspace path) prepended to the user message.
        ``on_run_started`` receives the run handle immediately after admission
        so an out-of-band stop can cancel the run while this call polls.
        """
        content = f"{context}\n\n{text}" if context else text
        run_id = self._start_run(
            text=content, session_id=session_id, session_key=session_key
        )
        handle = HermesRunHandle(self, run_id)
        if on_run_started is not None:
            on_run_started(handle)
        return self._wait_for_run(
            run_id,
            previous_run_id=previous_run_id,
            on_approval=on_approval,
            on_approval_expired=on_approval_expired,
        )

    def get_run_status(self, run_id: str) -> dict[str, Any] | None:
        """Poll ``GET /v1/runs/{run_id}`` once; returns ``None`` on 404 or transport error."""
        encoded = quote(run_id, safe="")
        endpoint = f"{self._runs_url}/{encoded}"
        try:
            response = self._client.get(
                endpoint,
                timeout=min(self._stop_timeout_seconds, self._timeout_seconds),
            )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def respond_approval(
        self,
        *,
        run_id: str,
        request_id: str,
        execution_generation: int | None,
        choice: str,
    ) -> bool:
        """Resolve a pending Hermes command approval via ``POST /v1/runs/{id}/approval``."""
        encoded = quote(run_id, safe="")
        endpoint = f"{self._runs_url}/{encoded}/approval"
        body: dict[str, Any] = {"request_id": request_id, "choice": choice}
        if execution_generation is not None:
            body["execution_generation"] = execution_generation
        try:
            response = self._client.post(
                endpoint,
                json=body,
                timeout=min(self._stop_timeout_seconds, self._timeout_seconds),
            )
        except httpx.TimeoutException:
            raise HermesError("hermes request timed out") from None
        except httpx.HTTPError as exc:
            raise HermesError(f"hermes request failed: {type(exc).__name__}") from None
        if response.status_code in (200, 202):
            return True
        if response.status_code in (404, 409):
            return False
        raise HermesError(
            f"hermes returned HTTP {response.status_code}",
            status_code=response.status_code,
            error_code=extract_error_code(response),
        )

    def stop_run(self, run_id: str) -> None:
        """Ask Hermes to hard-interrupt a run (idempotent for finished runs)."""
        encoded = quote(run_id, safe="")
        endpoint = f"{self._runs_url}/{encoded}/stop"
        try:
            response = self._client.post(
                endpoint,
                timeout=min(self._stop_timeout_seconds, self._timeout_seconds),
            )
        except httpx.TimeoutException:
            raise HermesError("hermes request timed out") from None
        except httpx.HTTPError as exc:
            raise HermesError(f"hermes request failed: {type(exc).__name__}") from None
        if response.status_code in (200, 202, 404, 409):
            return
        raise HermesError(
            f"hermes returned HTTP {response.status_code}",
            status_code=response.status_code,
            error_code=extract_error_code(response),
        )

    def _start_run(self, *, text: str, session_id: str, session_key: str) -> str:
        payload = {
            "model": self._model_alias,
            "input": text,
            "session_id": session_id,
        }
        headers = {"X-Hermes-Session-Key": session_key}
        try:
            response = self._client.post(self._runs_url, json=payload, headers=headers)
        except httpx.TimeoutException:
            raise HermesError("hermes request timed out") from None
        except httpx.HTTPError as exc:
            raise HermesError(f"hermes request failed: {type(exc).__name__}") from None

        if response.status_code not in (200, 202):
            raise HermesError(
                f"hermes returned HTTP {response.status_code}",
                status_code=response.status_code,
                error_code=extract_error_code(response),
            )
        data = _json_object(response, "hermes returned invalid JSON")
        run_id = data.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise HermesError(
                "hermes returned an invalid run response",
                status_code=response.status_code,
            )
        return run_id

    def _wait_for_run(
        self,
        run_id: str,
        *,
        previous_run_id: str | None = None,
        on_approval: Callable[[ApprovalRequest], None] | None = None,
        on_approval_expired: Callable[[ApprovalRequest], None] | None = None,
    ) -> str:
        encoded = quote(run_id, safe="")
        endpoint = f"{self._runs_url}/{encoded}"
        now = time.monotonic()
        deadline = now + self._timeout_seconds
        last_poll_at = now
        queued_since: float | None = None
        prev_run_checked = False
        prev_run_active = False
        last_prev_check = 0.0
        notified_approvals: dict[str, ApprovalRequest] = {}
        expired_approvals: set[str] = set()

        while True:
            try:
                response = self._client.get(endpoint)
            except httpx.TimeoutException:
                raise HermesError("hermes request timed out") from None
            except httpx.HTTPError as exc:
                raise HermesError(f"hermes request failed: {type(exc).__name__}") from None

            if response.status_code != 200:
                raise HermesError(
                    f"hermes returned HTTP {response.status_code}",
                    status_code=response.status_code,
                    error_code=extract_error_code(response),
                )
            data = _json_object(response, "hermes returned invalid JSON")
            status = data.get("status")
            if not isinstance(status, str):
                raise HermesError("hermes returned an invalid run response")

            now = time.monotonic()
            elapsed_since_last = max(0.0, now - last_poll_at)
            last_poll_at = now

            if status in ("cancelled", "interrupted"):
                raise HermesRunCancelled("hermes run stopped")
            if status == "failed":
                raise HermesError(
                    "hermes run failed",
                    error_code=_failed_run_error_code(data),
                )
            if status == "unknown":
                raise HermesError(
                    "hermes run in unknown execution state",
                    error_code="unknown_execution",
                )
            if status == "completed":
                output = data.get("output")
                if not isinstance(output, str) or not output.strip():
                    raise HermesError("hermes returned an empty response")
                return output.strip()

            if status == "waiting_for_approval":
                queued_since = None
                # Do not count human approval wait time against the run timeout.
                deadline += elapsed_since_last
                prompts = extract_approval_requests(run_id, data, now_monotonic=now)
                for req in prompts:
                    if req.prompt_id not in notified_approvals:
                        notified_approvals[req.prompt_id] = req
                        if on_approval is not None:
                            on_approval(req)
                        else:
                            self._deny_approval_best_effort(req)
                            expired_approvals.add(req.prompt_id)
                    tracked = notified_approvals[req.prompt_id]
                    if (
                        req.prompt_id not in expired_approvals
                        and now >= tracked.deadline_monotonic
                    ):
                        expired_approvals.add(req.prompt_id)
                        self._deny_approval_best_effort(tracked)
                        if on_approval_expired is not None:
                            on_approval_expired(tracked)
            elif status == "queued":
                if queued_since is None:
                    queued_since = now
                if (
                    previous_run_id
                    and previous_run_id != run_id
                    and (
                        not prev_run_checked
                        or (
                            prev_run_active
                            and self._queued_pause_timeout_seconds > 0
                            and (now - last_prev_check) >= self._queued_pause_timeout_seconds
                        )
                    )
                ):
                    prev_run_checked = True
                    last_prev_check = now
                    prev_data = self.get_run_status(previous_run_id)
                    prev_status = prev_data.get("status") if isinstance(prev_data, dict) else None
                    if prev_status == "unknown":
                        self._stop_best_effort(run_id)
                        raise HermesError(
                            "hermes session paused behind unknown run",
                            error_code="unknown_execution",
                        )
                    prev_run_active = prev_status in _ACTIVE_RUN_STATUSES
                if (
                    not prev_run_active
                    and self._queued_pause_timeout_seconds > 0
                    and (now - queued_since) >= self._queued_pause_timeout_seconds
                ):
                    self._stop_best_effort(run_id)
                    raise HermesError(
                        "hermes session paused while queued",
                        error_code="unknown_execution",
                    )
            else:
                queued_since = None

            if (
                status not in _TERMINAL_RUN_STATUSES
                and status != "waiting_for_approval"
                and now >= deadline
            ):
                self._stop_best_effort(run_id)
                if status == "queued" and not prev_run_active:
                    raise HermesError(
                        "hermes run timed out while queued",
                        error_code="unknown_execution",
                    )
                raise HermesError("hermes request timed out")
            if self._poll_interval_seconds > 0:
                time.sleep(self._poll_interval_seconds)

    def _deny_approval_best_effort(self, req: ApprovalRequest) -> None:
        try:
            self.respond_approval(
                run_id=req.run_id,
                request_id=req.prompt_id,
                execution_generation=req.execution_generation,
                choice="deny",
            )
        except HermesError as exc:
            logger.warning(
                "hermes_approval_auto_deny_failed status_code=%s error_type=%s",
                exc.status_code,
                type(exc).__name__,
            )

    def _stop_best_effort(self, run_id: str) -> None:
        try:
            self.stop_run(run_id)
        except HermesError as exc:
            logger.warning(
                "hermes_run_stop_failed status_code=%s error_type=%s",
                exc.status_code,
                type(exc).__name__,
            )

    def fork_session(self, *, source_session_id: str, new_session_id: str) -> None:
        """Fork a Hermes session transcript into a fresh session id.

        Used to continue a conversation after Hermes paused the source session
        (``unknown_execution``) while keeping its transcript history.
        """
        encoded = quote(source_session_id, safe="")
        endpoint = f"{self._base_url}/api/sessions/{encoded}/fork"
        try:
            response = self._client.post(
                endpoint, json={"session_id": new_session_id}
            )
        except httpx.TimeoutException:
            raise HermesError("hermes request timed out") from None
        except httpx.HTTPError as exc:
            raise HermesError(f"hermes request failed: {type(exc).__name__}") from None

        if response.status_code not in (200, 201):
            raise HermesError(
                f"hermes returned HTTP {response.status_code}",
                status_code=response.status_code,
                error_code=extract_error_code(response),
            )


def _json_object(response: httpx.Response, error_message: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        raise HermesError(error_message, status_code=response.status_code) from None
    if not isinstance(data, dict):
        raise HermesError(error_message, status_code=response.status_code)
    return data


def extract_error_code(response: httpx.Response) -> str | None:
    """Return the safe ``error.code`` token from an OpenAI-style error envelope."""
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    error = data.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if isinstance(code, str) and _ERROR_CODE_RE.fullmatch(code):
        return code
    return None


def is_hermes_command(text: str) -> bool:
    """Return True when the raw message is a Hermes slash control command.

    Mirrors Hermes' command detection (leading whitespace allowed, a single
    leading ``/`` followed by a command token; paths like ``/usr/bin`` are not
    commands) so the worker can forward the raw text without the injected
    request-context block.
    """
    if not isinstance(text, str):
        return False
    return _SLASH_COMMAND_RE.match(text.lstrip()) is not None


def extract_reply_text(data: Any) -> str:
    """Extract ``choices[0].message.content`` from an OpenAI-compatible response."""
    if not isinstance(data, dict):
        return ""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    if not isinstance(first, dict):
        return ""
    message = first.get("message")
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                part_type = part.get("type")
                if part_type in (None, "text", "output_text"):
                    parts.append(part["text"])
        return "".join(parts).strip()
    return ""


def _failed_run_error_code(data: dict[str, Any]) -> str | None:
    """Return a safe error code for a polled run that ended as ``failed``.

    A paused session (``unknown_execution``) is admitted as a run and only
    surfaces later as HTTP 200 with ``status: failed``; the poll response has no
    HTTP error status, so the worker used to see ``status_code=None`` and skip
    paused-session recovery. Only the known ``unknown_execution`` token is
    returned; the raw error text is never propagated or logged.
    """
    error = data.get("error")
    candidates: list[str] = []
    if isinstance(error, str):
        candidates.append(error)
    elif isinstance(error, dict):
        for key in ("code", "message", "reason"):
            value = error.get(key)
            if isinstance(value, str):
                candidates.append(value)
    code = data.get("error_code")
    if isinstance(code, str):
        candidates.append(code)
    if any("unknown_execution" in item for item in candidates):
        return "unknown_execution"
    return None
