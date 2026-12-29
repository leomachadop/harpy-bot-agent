"""Hermes command approval relay for Telegram inline buttons.

When Hermes pauses a run in ``status == "waiting_for_approval"`` with pending
approval controls, the worker relays the request to the originating Telegram
chat/topic with inline buttons (approve once, optional approve for session,
and deny — never ``always``).

Because the main SQS worker loop processes messages serially, an approval
callback arriving on ``harpy-bot-queue`` while a turn is blocked in
``_wait_for_run`` would otherwise deadlock until timeout.
``ApprovalCallbackPoller`` runs a short-lived SQS side-poll only while at
least one approval is pending for the active turn, resolving matching
``ha:...`` callbacks immediately and deferring unrelated messages without
burning their receive count.
"""

from __future__ import annotations

import html
import logging
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from worker.payload import IncomingMessage, PayloadError, parse_payload

logger = logging.getLogger("worker.approvals")

APPROVAL_CALLBACK_PREFIX = "ha:"
DEFAULT_APPROVAL_TTL_SECONDS = 120.0
MIN_APPROVAL_TTL_SECONDS = 5.0
MAX_APPROVAL_TTL_SECONDS = 600.0
MAX_COMMAND_DISPLAY_CHARS = 500
MAX_REASON_DISPLAY_CHARS = 250

_SAFE_CHOICES = ("once", "session", "deny")


@dataclass(frozen=True)
class ApprovalRequest:
    """Normalized pending Hermes command approval prompt."""

    run_id: str
    prompt_id: str
    execution_generation: int | None
    command: str
    description: str = ""
    why: str = ""
    boundary: str = ""
    choices: tuple[str, ...] = ("once", "deny")
    remaining_s: float = DEFAULT_APPROVAL_TTL_SECONDS
    deadline_monotonic: float = 0.0


@dataclass
class _PendingApproval:
    token: str
    request: ApprovalRequest
    client: Any
    profile: str
    chat_id: int
    message_thread_id: int | None
    owner_user_id: int
    telegram_message_id: int | None = None
    resolved: bool = False


def _is_pt(language: str | None) -> bool:
    return (language or "pt-BR").strip().lower().startswith("pt")


def _sanitize_text(raw: str, max_chars: int) -> str:
    """Strip control characters (keeping newlines/tabs) and truncate cleanly."""
    cleaned = "".join(
        ch for ch in raw if ch in ("\n", "\t") or ord(ch) >= 32
    ).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max_chars - 1].rstrip() + "…"


def _parse_remaining_seconds(
    prompt: dict[str, Any], *, now_wall: float
) -> float:
    raw_rem = prompt.get("remaining_s")
    if isinstance(raw_rem, (int, float)) and not isinstance(raw_rem, bool):
        val = float(raw_rem)
        if val > 0:
            return max(MIN_APPROVAL_TTL_SECONDS, min(MAX_APPROVAL_TTL_SECONDS, val))

    raw_deadline = prompt.get("deadline_at")
    if isinstance(raw_deadline, (int, float)) and not isinstance(raw_deadline, bool):
        val = float(raw_deadline) - now_wall
        if val > 0:
            return max(MIN_APPROVAL_TTL_SECONDS, min(MAX_APPROVAL_TTL_SECONDS, val))
    elif isinstance(raw_deadline, str) and raw_deadline.strip():
        try:
            iso = raw_deadline.strip()
            if iso.endswith("Z"):
                iso = iso[:-1] + "+00:00"
            dt = datetime.fromisoformat(iso)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            val = dt.timestamp() - now_wall
            if val > 0:
                return max(
                    MIN_APPROVAL_TTL_SECONDS, min(MAX_APPROVAL_TTL_SECONDS, val)
                )
        except ValueError:
            pass
    return DEFAULT_APPROVAL_TTL_SECONDS


def extract_approval_requests(
    run_id: str,
    data: dict[str, Any],
    *,
    now_monotonic: float | None = None,
    now_wall: float | None = None,
) -> list[ApprovalRequest]:
    """Extract normalized approval prompts from a ``GET /v1/runs/{id}`` payload."""
    now_m = time.monotonic() if now_monotonic is None else now_monotonic
    now_w = time.time() if now_wall is None else now_wall

    raw_gen = data.get("execution_generation")
    execution_generation = (
        raw_gen
        if isinstance(raw_gen, int) and not isinstance(raw_gen, bool)
        else None
    )

    raw_items: list[dict[str, Any]] = []
    controls = data.get("pending_controls")
    if isinstance(controls, list):
        for item in controls:
            if isinstance(item, dict):
                kind = item.get("kind")
                if kind is None or kind == "approval":
                    raw_items.append(item)
    if not raw_items and isinstance(data.get("approval"), dict):
        raw_items.append(data["approval"])

    requests: list[ApprovalRequest] = []
    for item in raw_items:
        prompt_id = item.get("prompt_id") or item.get("request_id") or item.get("id")
        if not isinstance(prompt_id, str) or not prompt_id.strip():
            continue
        prompt_id = prompt_id.strip()

        item_gen = item.get("execution_generation")
        gen = (
            item_gen
            if isinstance(item_gen, int) and not isinstance(item_gen, bool)
            else execution_generation
        )

        command = item.get("command")
        command_str = command if isinstance(command, str) else ""
        description = item.get("description")
        description_str = description if isinstance(description, str) else ""
        why = item.get("why")
        why_str = why if isinstance(why, str) else ""
        boundary = item.get("boundary")
        boundary_str = boundary if isinstance(boundary, str) else ""

        raw_choices = item.get("choices")
        if isinstance(raw_choices, list) and raw_choices:
            choices = tuple(
                str(c).strip().lower()
                for c in raw_choices
                if isinstance(c, str) and c.strip()
            )
        else:
            choices = ("once", "deny")

        remaining_s = _parse_remaining_seconds(item, now_wall=now_w)
        requests.append(
            ApprovalRequest(
                run_id=run_id,
                prompt_id=prompt_id,
                execution_generation=gen,
                command=command_str,
                description=description_str,
                why=why_str,
                boundary=boundary_str,
                choices=choices,
                remaining_s=remaining_s,
                deadline_monotonic=now_m + remaining_s,
            )
        )
    return requests


def allowed_telegram_choices(choices: tuple[str, ...]) -> tuple[str, ...]:
    """Return the safe subset of choices to expose as Telegram inline buttons.

    Always offers ``once`` (when present or as default) and ``deny``, optionally
    ``session`` when Hermes offers it, and never exposes ``always``.
    """
    offered = {c.lower() for c in choices}
    result: list[str] = []
    if "once" in offered or not offered:
        result.append("once")
    if "session" in offered:
        result.append("session")
    result.append("deny")
    return tuple(result)


def format_approval_message(
    request: ApprovalRequest,
    *,
    token: str,
    language: str = "pt-BR",
) -> tuple[str, str, dict[str, Any]]:
    """Render HTML text, plain fallback, and inline keyboard for an approval prompt.

    Never includes internal identifiers (``run_id``, ``prompt_id``,
    ``session_id``, or ``admission_id``).
    """
    pt = _is_pt(language)
    cmd = _sanitize_text(request.command, MAX_COMMAND_DISPLAY_CHARS)
    reason_raw = request.why or request.description
    reason = _sanitize_text(reason_raw, MAX_REASON_DISPLAY_CHARS) if reason_raw else ""
    secs = max(1, int(round(request.remaining_s)))

    if pt:
        title_html = "⚠️ <b>Aprovação de comando</b>"
        title_plain = "Aprovação de comando"
        reason_label = "Motivo"
        cmd_label = "Comando"
        empty_cmd = "(comando não informado)"
        expiry_line = f"⏱️ Expira em ~{secs}s (se expirar, será negado)."
        button_labels = {
            "once": "✅ Aprovar uma vez",
            "session": "🔁 Aprovar nesta sessão",
            "deny": "❌ Negar",
        }
    else:
        title_html = "⚠️ <b>Command approval required</b>"
        title_plain = "Command approval required"
        reason_label = "Reason"
        cmd_label = "Command"
        empty_cmd = "(command not provided)"
        expiry_line = f"⏱️ Expires in ~{secs}s (denied automatically on timeout)."
        button_labels = {
            "once": "✅ Approve once",
            "session": "🔁 Approve for session",
            "deny": "❌ Deny",
        }

    html_lines = [title_html]
    plain_lines = [title_plain]
    if reason:
        html_lines.append(f"<b>{reason_label}:</b> {html.escape(reason)}")
        plain_lines.append(f"{reason_label}: {reason}")
    shown_cmd = cmd or empty_cmd
    html_lines.append(f"<b>{cmd_label}:</b>\n<pre><code>{html.escape(shown_cmd)}</code></pre>")
    plain_lines.append(f"{cmd_label}:\n{shown_cmd}")
    html_lines.append(expiry_line)
    plain_lines.append(expiry_line)

    choices = allowed_telegram_choices(request.choices)
    buttons = [
        {
            "text": button_labels[choice],
            "callback_data": f"{APPROVAL_CALLBACK_PREFIX}{token}:{choice}",
        }
        for choice in choices
    ]
    if len(buttons) == 3:
        keyboard = [buttons[:2], [buttons[2]]]
    else:
        keyboard = [buttons]

    return "\n".join(html_lines), "\n".join(plain_lines), {"inline_keyboard": keyboard}


class ApprovalBroker:
    """Thread-safe coordinator between Hermes approval prompts and Telegram buttons."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_token: dict[str, _PendingApproval] = {}
        self._by_prompt: dict[tuple[str, str], str] = {}

    @staticmethod
    def is_approval_callback(data: str | None) -> bool:
        return isinstance(data, str) and data.startswith(APPROVAL_CALLBACK_PREFIX)

    def has_pending(self, run_id: str | None = None) -> bool:
        with self._lock:
            for item in self._by_token.values():
                if item.resolved:
                    continue
                if run_id is None or item.request.run_id == run_id:
                    return True
            return False

    def notify(
        self,
        request: ApprovalRequest,
        *,
        client: Any,
        profile: str,
        chat_id: int,
        message_thread_id: int | None,
        owner_user_id: int,
        telegram: Any,
        language: str = "pt-BR",
    ) -> str:
        """Register an approval prompt and send the Telegram inline-button card."""
        key = (request.run_id, request.prompt_id)
        with self._lock:
            existing = self._by_prompt.get(key)
            if existing is not None:
                return existing
            token = secrets.token_hex(6)
            entry = _PendingApproval(
                token=token,
                request=request,
                client=client,
                profile=profile,
                chat_id=chat_id,
                message_thread_id=message_thread_id,
                owner_user_id=owner_user_id,
            )
            self._by_token[token] = entry
            self._by_prompt[key] = token

        html_text, plain_text, reply_markup = format_approval_message(
            request, token=token, language=language
        )
        msg_id: int | None = None
        try:
            if hasattr(telegram, "send_formatted_message"):
                msg_id = telegram.send_formatted_message(
                    chat_id,
                    html_text,
                    plain_fallback=plain_text,
                    message_thread_id=message_thread_id,
                    reply_markup=reply_markup,
                )
            else:
                telegram.send_message(
                    chat_id,
                    plain_text,
                    message_thread_id=message_thread_id,
                )
        except Exception as exc:  # noqa: BLE001 - best effort; deadline will deny
            logger.warning(
                "approval_telegram_send_failed profile=%s error_type=%s",
                profile,
                type(exc).__name__,
            )
        if msg_id is not None:
            with self._lock:
                if token in self._by_token:
                    self._by_token[token].telegram_message_id = msg_id
        logger.info("approval_prompt_sent profile=%s", profile)
        return token

    def handle_callback(
        self,
        incoming: IncomingMessage,
        *,
        telegram: Any,
        language: str = "pt-BR",
    ) -> str:
        """Process an incoming ``ha:<token>:<choice>`` Telegram callback query."""
        cb = incoming.callback_query
        if cb is None or not self.is_approval_callback(cb.data):
            return "ignored"

        pt = _is_pt(language)
        parts = cb.data[len(APPROVAL_CALLBACK_PREFIX) :].split(":", 1)
        if len(parts) != 2:
            self._answer(
                telegram,
                cb.callback_query_id,
                "Aprovação inválida." if pt else "Invalid approval.",
            )
            return "invalid"
        token, choice = parts[0], parts[1].strip().lower()
        if choice not in _SAFE_CHOICES:
            self._answer(
                telegram,
                cb.callback_query_id,
                "Opção não permitida." if pt else "Choice not allowed.",
            )
            return "invalid"

        with self._lock:
            entry = self._by_token.get(token)
            if entry is None or entry.resolved:
                expired = True
                unauthorized = False
                invalid_choice = False
            else:
                expired = False
                if (
                    incoming.telegram_user_id != entry.owner_user_id
                    or incoming.chat_id != entry.chat_id
                ):
                    unauthorized = True
                    invalid_choice = False
                else:
                    unauthorized = False
                    allowed = allowed_telegram_choices(entry.request.choices)
                    if choice not in allowed:
                        invalid_choice = True
                    else:
                        invalid_choice = False
                        entry.resolved = True

        if expired:
            self._answer(
                telegram,
                cb.callback_query_id,
                "Esta aprovação já expirou." if pt else "This approval already expired.",
            )
            self._clear_buttons(telegram, incoming.chat_id, cb.message_id)
            return "expired"

        if unauthorized:
            self._answer(
                telegram,
                cb.callback_query_id,
                (
                    "Apenas quem enviou a mensagem pode aprovar."
                    if pt
                    else "Only the sender can approve this command."
                ),
                show_alert=True,
            )
            return "unauthorized"

        if invalid_choice:
            self._answer(
                telegram,
                cb.callback_query_id,
                "Opção indisponível." if pt else "Choice unavailable.",
            )
            return "invalid"

        assert entry is not None
        try:
            resolved = entry.client.respond_approval(
                run_id=entry.request.run_id,
                request_id=entry.request.prompt_id,
                execution_generation=entry.request.execution_generation,
                choice=choice,
            )
        except Exception as exc:  # noqa: BLE001 - report error cleanly
            logger.warning(
                "approval_resolve_failed profile=%s error_type=%s",
                entry.profile,
                type(exc).__name__,
            )
            resolved = False

        self._clear_buttons(
            telegram,
            entry.chat_id,
            entry.telegram_message_id or cb.message_id,
        )
        if not resolved:
            self._answer(
                telegram,
                cb.callback_query_id,
                "Esta aprovação já expirou." if pt else "This approval already expired.",
            )
            return "expired"

        confirm_map = (
            {
                "once": "Aprovado uma vez.",
                "session": "Aprovado para esta sessão.",
                "deny": "Comando negado.",
            }
            if pt
            else {
                "once": "Approved once.",
                "session": "Approved for this session.",
                "deny": "Command denied.",
            }
        )
        self._answer(telegram, cb.callback_query_id, confirm_map[choice])
        logger.info("approval_resolved profile=%s choice=%s", entry.profile, choice)
        return "resolved"

    def expire(self, run_id: str, prompt_id: str, *, telegram: Any) -> None:
        """Mark an approval prompt expired and clear its Telegram buttons."""
        with self._lock:
            token = self._by_prompt.get((run_id, prompt_id))
            entry = self._by_token.get(token) if token else None
            if entry is None or entry.resolved:
                return
            entry.resolved = True
            chat_id = entry.chat_id
            msg_id = entry.telegram_message_id
            profile = entry.profile
        self._clear_buttons(telegram, chat_id, msg_id)
        logger.info("approval_expired profile=%s", profile)

    def clear_run(self, run_id: str, *, telegram: Any) -> None:
        """Remove all approval entries for a finished or cancelled run."""
        to_clear: list[tuple[int, int | None]] = []
        with self._lock:
            tokens = [
                tok
                for tok, entry in self._by_token.items()
                if entry.request.run_id == run_id
            ]
            for tok in tokens:
                entry = self._by_token.pop(tok, None)
                if entry is not None:
                    self._by_prompt.pop(
                        (entry.request.run_id, entry.request.prompt_id), None
                    )
                    if not entry.resolved and entry.telegram_message_id:
                        to_clear.append((entry.chat_id, entry.telegram_message_id))
        for chat_id, msg_id in to_clear:
            self._clear_buttons(telegram, chat_id, msg_id)

    @staticmethod
    def _answer(
        telegram: Any, cb_id: str, text: str, *, show_alert: bool = False
    ) -> None:
        if hasattr(telegram, "answer_callback_query"):
            try:
                telegram.answer_callback_query(cb_id, text, show_alert=show_alert)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "approval_callback_answer_failed error_type=%s",
                    type(exc).__name__,
                )

    @staticmethod
    def _clear_buttons(telegram: Any, chat_id: int, message_id: int | None) -> None:
        if not message_id or not hasattr(telegram, "edit_message_reply_markup"):
            return
        try:
            telegram.edit_message_reply_markup(chat_id, message_id, reply_markup=None)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "approval_clear_buttons_failed error_type=%s", type(exc).__name__
            )


class ApprovalCallbackPoller:
    """Short-lived SQS side-poller active only while a turn awaits approval.

    Unrelated SQS messages received during the approval wait are kept invisible
    until the poller stops and then released back with ``VisibilityTimeout=0``
    so the side-poller does not re-receive them in a loop and inflate their
    ``ApproximateReceiveCount``.
    """

    def __init__(
        self,
        *,
        sqs: Any,
        queue_url: str,
        broker: ApprovalBroker,
        telegram: Any,
        language: str = "pt-BR",
        wait_time_seconds: int = 1,
        defer_visibility_seconds: int = 30,
    ) -> None:
        self._sqs = sqs
        self._queue_url = queue_url
        self._broker = broker
        self._telegram = telegram
        self._language = language
        self._wait_time_seconds = max(0, int(wait_time_seconds))
        self._defer_visibility_seconds = max(5, int(defer_visibility_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._deferred_handles: list[str] = []

    def ensure_started(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._run,
                name="harpy-approval-callbacks",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5.0)
        self._release_deferred()

    def poll_once(self) -> int:
        """Receive available SQS messages and handle matching approval callbacks."""
        if not self._broker.has_pending():
            return 0
        response = self._sqs.receive_message(
            QueueUrl=self._queue_url,
            MaxNumberOfMessages=10,
            WaitTimeSeconds=self._wait_time_seconds,
            VisibilityTimeout=self._defer_visibility_seconds,
        )
        messages = response.get("Messages") or []
        handled = 0
        for message in messages:
            receipt = str(message.get("ReceiptHandle") or "")
            if self._try_handle_approval_message(message, receipt):
                handled += 1
            elif receipt:
                with self._lock:
                    self._deferred_handles.append(receipt)
        return handled

    def _try_handle_approval_message(
        self, message: dict[str, Any], receipt_handle: str
    ) -> bool:
        try:
            incoming = parse_payload(message.get("Body"))
        except PayloadError:
            return False
        cb = incoming.callback_query
        if cb is None or not self._broker.is_approval_callback(cb.data):
            return False
        try:
            self._broker.handle_callback(
                incoming, telegram=self._telegram, language=self._language
            )
        except Exception as exc:  # noqa: BLE001 - never crash side-poller
            logger.warning(
                "approval_callback_failed error_type=%s", type(exc).__name__
            )
        if receipt_handle:
            try:
                self._sqs.delete_message(
                    QueueUrl=self._queue_url, ReceiptHandle=receipt_handle
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "approval_callback_delete_failed error_type=%s",
                    type(exc).__name__,
                )
        return True

    def _release_deferred(self) -> None:
        with self._lock:
            handles = list(self._deferred_handles)
            self._deferred_handles.clear()
        for receipt in handles:
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=receipt,
                    VisibilityTimeout=0,
                )
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "approval_defer_release_failed error_type=%s",
                    type(exc).__name__,
                )

    def _run(self) -> None:
        try:
            while not self._stop.is_set() and self._broker.has_pending():
                try:
                    self.poll_once()
                except Exception as exc:  # noqa: BLE001 - keep polling while pending
                    logger.warning(
                        "approval_poll_failed error_type=%s", type(exc).__name__
                    )
                    self._stop.wait(1.0)
        finally:
            self._release_deferred()
