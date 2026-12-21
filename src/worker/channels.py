"""Cross-channel tools: ``ask_channel`` and ``dispatch_to_channel``.

Every Hermes turn in a registered forum topic is bound to an opaque
``tool_context_token`` (placed in the request context). The worker keeps the
mapping server-side: token -> authenticated sender identity (``owner_user_id``),
profile, chat and topic. The model cannot choose or forge another user's
identity; the token is revoked as soon as the turn ends and expires after
``TOOL_CONTEXT_TTL_SECONDS``.

Authorization rules:

- The call must authenticate as the Hermes profile the token is bound to (the
  MCP bearer key identifies the profile).
- The source must be a registered topic (not ``unassigned``) whose ``tools``
  list contains the requested tool; when the source declares ``owner_user_id``
  the sender must match it.
- The destination is resolved in the same profile's ``topics.json`` by
  ``role`` or ``name`` (case-insensitive, unambiguous), cannot be the source
  topic, must have ``can_notify: true`` and must declare ``owner_user_id``
  equal to the sender's ``owner_user_id``.
- ``ask_channel`` runs a silent Hermes turn in the destination topic session
  and returns the answer (nothing is posted to Telegram).
- ``dispatch_to_channel`` runs the turn and posts the result in the destination
  topic with ``sendMessage(message_thread_id=...)``.
- Nested turns never receive a tool context token and cannot start another
  channel call (single-flight guard), preventing recursive dispatch loops.

Logs carry only tool names, profiles, reason codes, exception types and HTTP
status codes: never prompts, tokens, chat/user ids or message text.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from worker.hermes import HermesRunCancelled
from worker.logging_setup import error_status_code
from worker.profiles import PROFILE_NAMES, session_key_for
from worker.sessions import SessionRegistry
from worker.topics import (
    DEFAULT_ROLE,
    TopicConfig,
    TopicConfigError,
    TopicRegistry,
    build_context_with_topic,
)
from worker.turns import chat_with_recovery
from worker.workspaces import (
    DEFAULT_WORKSPACES_ROOT,
    build_prompt_with_context,
    ensure_workspace,
    format_workspace_context,
)

logger = logging.getLogger("worker.channels")

ASK_CHANNEL = "ask_channel"
DISPATCH_TO_CHANNEL = "dispatch_to_channel"
TOOL_NAMES: tuple[str, ...] = (ASK_CHANNEL, DISPATCH_TO_CHANNEL)
TOOL_CONTEXT_TOKEN_ARG = "tool_context_token"

DEFAULT_TOOL_CONTEXT_TTL_SECONDS = 900.0
MAX_CANAL_CHARS = 128
MAX_INPUT_CHARS = 4000
MAX_RESULT_CHARS = 8000
_TRUNCATION_SUFFIX = "\n...[truncated]"


class ChannelToolError(Exception):
    """Safe, model-facing tool failure (reason code + message, never raw internals)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class ToolContext:
    """Turn context bound to a ``tool_context_token`` while Hermes is working."""

    token: str
    profile: str
    chat_id: int
    message_thread_id: int
    owner_user_id: str
    role: str


class ToolContextRegistry:
    """In-memory, thread-safe registry of active Hermes turn contexts."""

    def __init__(
        self,
        ttl_seconds: float = DEFAULT_TOOL_CONTEXT_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl = max(1.0, float(ttl_seconds))
        self._clock = clock
        self._lock = threading.Lock()
        self._contexts: dict[str, tuple[ToolContext, float]] = {}

    def register(
        self,
        *,
        profile: str,
        chat_id: int,
        message_thread_id: int,
        owner_user_id: str,
        topic: TopicConfig,
    ) -> str:
        token = secrets.token_urlsafe(24)
        context = ToolContext(
            token=token,
            profile=profile,
            chat_id=int(chat_id),
            message_thread_id=int(message_thread_id),
            owner_user_id=str(owner_user_id),
            role=topic.role,
        )
        now = self._clock()
        with self._lock:
            self._purge_locked(now)
            self._contexts[token] = (context, now + self._ttl)
        return token

    def lookup(self, token: str, *, profile: str) -> ToolContext | None:
        """Return the active context for ``token`` bound to ``profile``, else ``None``."""
        if not isinstance(token, str) or not token:
            return None
        now = self._clock()
        with self._lock:
            self._purge_locked(now)
            entry = self._contexts.get(token)
        if entry is None:
            return None
        context, expires_at = entry
        if now >= expires_at or context.profile != profile:
            return None
        return context

    def revoke(self, token: str) -> None:
        with self._lock:
            self._contexts.pop(token, None)

    def active_count(self) -> int:
        now = self._clock()
        with self._lock:
            self._purge_locked(now)
            return len(self._contexts)

    def _purge_locked(self, now: float) -> None:
        expired = [
            token for token, (_context, expires_at) in self._contexts.items() if now >= expires_at
        ]
        for token in expired:
            del self._contexts[token]


def tool_schemas() -> list[dict[str, Any]]:
    """MCP tool definitions advertised to Hermes."""
    token_property = {
        "type": "string",
        "description": (
            "The tool_context_token value from the current [HarpyBot request context] block. "
            "Always required and must be passed unchanged."
        ),
    }
    return [
        {
            "name": ASK_CHANNEL,
            "description": (
                "Silently ask another Telegram channel (a forum topic registered in this profile's "
                "topics.json) and return its agent's answer to you. Nothing is posted in the "
                "destination channel. 'canal' is the destination channel's role or name. The "
                "destination must have can_notify enabled and be owned by the current owner_user_id. "
                "Only usable from a registered channel whose tools include ask_channel."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "canal": {
                        "type": "string",
                        "description": "Destination channel role or name.",
                    },
                    "pergunta": {
                        "type": "string",
                        "description": "Question to ask the destination channel.",
                    },
                    TOOL_CONTEXT_TOKEN_ARG: token_property,
                },
                "required": ["canal", "pergunta", TOOL_CONTEXT_TOKEN_ARG],
                "additionalProperties": False,
            },
        },
        {
            "name": DISPATCH_TO_CHANNEL,
            "description": (
                "Run an action with the agent of another Telegram channel (a forum topic "
                "registered in this profile's topics.json) as the current owner_user_id and post "
                "its result in that destination topic. 'canal' is the destination channel's role or "
                "name. The destination must have can_notify enabled and be owned by the current "
                "owner_user_id. Only usable from a registered channel whose tools include "
                "dispatch_to_channel."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "canal": {
                        "type": "string",
                        "description": "Destination channel role or name.",
                    },
                    "acao": {
                        "type": "string",
                        "description": "Action for the destination channel to execute.",
                    },
                    TOOL_CONTEXT_TOKEN_ARG: token_property,
                },
                "required": ["canal", "acao", TOOL_CONTEXT_TOKEN_ARG],
                "additionalProperties": False,
            },
        },
    ]


class ChannelTools:
    """Executes ``ask_channel`` and ``dispatch_to_channel`` for authenticated turns."""

    def __init__(
        self,
        settings: Any,
        *,
        router: Any,
        telegram: Any,
        sessions: SessionRegistry,
        topics: TopicRegistry,
        tool_contexts: ToolContextRegistry,
        active_turns: Any | None = None,
    ) -> None:
        self._settings = settings
        self._router = router
        self._telegram = telegram
        self._sessions = sessions
        self._topics = topics
        self._contexts = tool_contexts
        self._active_turns = active_turns
        self._workspaces_root = getattr(settings, "workspaces_root", DEFAULT_WORKSPACES_ROOT)
        self._nested_lock = threading.Lock()

    def call(self, tool_name: str, arguments: Any, *, profile: str) -> str:
        """Run a channel tool for the authenticated Hermes ``profile``."""
        if tool_name not in TOOL_NAMES:
            raise ChannelToolError("unknown_tool", "Unknown tool.")
        if profile not in PROFILE_NAMES:
            raise ChannelToolError("unknown_profile", "Unknown profile.")
        if not isinstance(arguments, Mapping):
            raise ChannelToolError("invalid_arguments", "Arguments must be an object.")

        token = arguments.get(TOOL_CONTEXT_TOKEN_ARG)
        canal = arguments.get("canal")
        value_field = "pergunta" if tool_name == ASK_CHANNEL else "acao"
        instruction = arguments.get(value_field)
        if not isinstance(token, str) or not token.strip():
            raise ChannelToolError(
                "invalid_arguments",
                "Missing tool_context_token: pass the tool_context_token value from your "
                "[HarpyBot request context] block.",
            )
        if not isinstance(canal, str) or not canal.strip() or len(canal.strip()) > MAX_CANAL_CHARS:
            raise ChannelToolError(
                "invalid_arguments",
                "Invalid 'canal': pass the destination channel role or name.",
            )
        if (
            not isinstance(instruction, str)
            or not instruction.strip()
            or len(instruction) > MAX_INPUT_CHARS
        ):
            raise ChannelToolError(
                "invalid_arguments",
                f"Invalid '{value_field}': pass a non-empty text up to {MAX_INPUT_CHARS} characters.",
            )

        context = self._contexts.lookup(token, profile=profile)
        if context is None:
            raise ChannelToolError(
                "no_active_context",
                "This tool call is not bound to an active HarpyBot turn. Only call it during the "
                "turn that provided the tool_context_token, passing that token unchanged.",
            )

        source_topic = self._topics.resolve(
            context.profile, context.chat_id, context.message_thread_id
        )
        if source_topic is None or source_topic.role == DEFAULT_ROLE:
            raise ChannelToolError(
                "source_not_registered",
                "Cross-channel tools are only available in a forum topic registered in topics.json.",
            )
        if tool_name not in source_topic.tools:
            raise ChannelToolError(
                "tool_not_allowed",
                f"This channel is not allowed to use {tool_name} (check its tools list in topics.json).",
            )
        if (
            source_topic.owner_user_id is not None
            and source_topic.owner_user_id != context.owner_user_id
        ):
            raise ChannelToolError(
                "source_owner_mismatch",
                "Only the owner of this channel can use cross-channel tools from it.",
            )

        destination = self._resolve_destination(context, canal.strip(), source_topic)

        if tool_name == ASK_CHANNEL:
            answer = self._run_channel_turn(
                tool_name=tool_name,
                context=context,
                destination=destination,
                source_role=source_topic.role,
                instruction=instruction.strip(),
            )
            logger.info("channel_tool tool=%s profile=%s outcome=ok", tool_name, context.profile)
            return _truncate(answer, MAX_RESULT_CHARS)

        result_text = self._run_channel_turn(
            tool_name=tool_name,
            context=context,
            destination=destination,
            source_role=source_topic.role,
            instruction=instruction.strip(),
        )
        try:
            self._telegram.send_message(
                destination.chat_id,
                result_text,
                message_thread_id=destination.message_thread_id,
                topic_label=destination.name or destination.role,
            )
        except Exception as exc:  # noqa: BLE001 - surface a safe tool error
            logger.warning(
                "channel_tool_failed tool=%s stage=telegram_send error_type=%s status_code=%s",
                tool_name,
                type(exc).__name__,
                error_status_code(exc),
            )
            raise ChannelToolError(
                "dispatch_delivery_failed",
                "The action was executed in the destination channel, but posting the result in "
                "its topic failed.",
            ) from None
        logger.info("channel_tool tool=%s profile=%s outcome=ok", tool_name, context.profile)
        return (
            f"Action executed in channel '{destination.role}' and its result was posted in "
            "that channel's topic."
        )

    def _resolve_destination(
        self, context: ToolContext, alias: str, source_topic: TopicConfig
    ) -> TopicConfig:
        try:
            destination = self._topics.find_channel(context.profile, alias)
        except TopicConfigError:
            raise ChannelToolError(
                "channel_ambiguous",
                f"More than one channel matches '{alias}'; make the channel names and roles unique.",
            ) from None
        if destination is None:
            raise ChannelToolError(
                "channel_not_found",
                f"No channel named '{alias}' is registered for this profile.",
            )
        if (destination.chat_id, destination.message_thread_id) == (
            source_topic.chat_id,
            source_topic.message_thread_id,
        ):
            raise ChannelToolError("same_channel", "A channel cannot target itself.")
        if destination.owner_user_id is None:
            raise ChannelToolError(
                "channel_owner_missing",
                f"Channel '{alias}' has no owner_user_id registered and cannot be targeted.",
            )
        if destination.owner_user_id != context.owner_user_id:
            raise ChannelToolError(
                "channel_owner_mismatch",
                f"Channel '{alias}' belongs to another owner.",
            )
        if not destination.can_notify:
            raise ChannelToolError(
                "channel_notify_disabled",
                f"Channel '{alias}' has can_notify disabled.",
            )
        return destination

    def _run_channel_turn(
        self,
        *,
        tool_name: str,
        context: ToolContext,
        destination: TopicConfig,
        source_role: str,
        instruction: str,
    ) -> str:
        if not self._nested_lock.acquire(blocking=False):
            raise ChannelToolError(
                "nested_call_in_progress",
                "Another cross-channel call is already running; wait for it to finish.",
            )
        try:
            profile = context.profile
            client = self._router.client_for(profile)
            session_id = self._sessions.current(
                profile, destination.chat_id, destination.message_thread_id
            )
            session_key = session_key_for(
                profile, destination.chat_id, destination.message_thread_id
            )
            workspace = ensure_workspace(
                profile, context.owner_user_id, workspaces_root=self._workspaces_root
            )
            context_block = build_context_with_topic(
                format_workspace_context(workspace),
                destination,
                extra_lines=(
                    f"owner_user_id: {context.owner_user_id}",
                    f"channel_request: {tool_name}",
                    f"source_channel_role: {source_role}",
                ),
            )
            prompt_text = build_prompt_with_context(instruction, context_block)
            turn = None
            if self._active_turns is not None:
                turn = self._active_turns.register(
                    profile=profile,
                    chat_id=context.chat_id,
                    message_thread_id=context.message_thread_id,
                )
            try:
                on_run_started = None
                if turn is not None:
                    active_turns = self._active_turns

                    def on_run_started(handle: Any, _turn: Any = turn) -> None:
                        active_turns.attach_run(_turn, handle)

                    if turn.cancel_event.is_set():
                        raise HermesRunCancelled("channel turn stopped before start")
                try:
                    return chat_with_recovery(
                        client=client,
                        sessions=self._sessions,
                        profile=profile,
                        chat_id=destination.chat_id,
                        message_thread_id=destination.message_thread_id,
                        text=prompt_text,
                        session_id=session_id,
                        session_key=session_key,
                        log=logger,
                        on_run_started=on_run_started,
                    )
                except HermesRunCancelled:
                    logger.info(
                        "channel_tool_stopped tool=%s profile=%s",
                        tool_name,
                        context.profile,
                    )
                    raise ChannelToolError(
                        "channel_call_cancelled", "The request was stopped."
                    ) from None
                except Exception as exc:  # noqa: BLE001 - map to a safe tool error
                    logger.warning(
                        "channel_tool_failed tool=%s stage=hermes error_type=%s status_code=%s",
                        tool_name,
                        type(exc).__name__,
                        error_status_code(exc),
                    )
                    raise ChannelToolError(
                        "channel_call_failed",
                        "The destination channel agent could not complete the request right now.",
                    ) from None
            finally:
                if turn is not None:
                    self._active_turns.unregister(turn)
        finally:
            self._nested_lock.release()


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    keep = max(0, limit - len(_TRUNCATION_SUFFIX))
    return text[:keep] + _TRUNCATION_SUFFIX
