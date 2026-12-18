"""HTTP client for the Hermes Agent OpenAI-compatible API server.

Each profile is served by the multiplexed Hermes gateway under
``/p/<profile>/v1/chat/completions`` and authenticated with its own
``API_SERVER_KEY``. Session continuity (``X-Hermes-Session-Id``) makes Hermes
load and persist the transcript in its own ``state.db``; the worker only sends
the new user message.
"""

from __future__ import annotations

from typing import Any

import httpx

DEFAULT_MODEL_ALIAS = "hermes-agent"


class HermesError(Exception):
    """Hermes request failure (never carries prompts, keys or response bodies)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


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
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._endpoint = f"{base_url.rstrip('/')}/v1/chat/completions"
        self._model_alias = model_alias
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
    ) -> str:
        """Send one user turn and return the assistant's final text reply.

        ``context`` is an optional request-context block (for example the
        resolved per-user workspace path) prepended to the user message.
        """
        content = f"{context}\n\n{text}" if context else text
        payload = {
            "model": self._model_alias,
            "messages": [{"role": "user", "content": content}],
            "stream": False,
        }
        headers = {
            "X-Hermes-Session-Id": session_id,
            "X-Hermes-Session-Key": session_key,
        }
        try:
            response = self._client.post(self._endpoint, json=payload, headers=headers)
        except httpx.TimeoutException:
            raise HermesError("hermes request timed out") from None
        except httpx.HTTPError as exc:
            raise HermesError(f"hermes request failed: {type(exc).__name__}") from None

        if response.status_code != 200:
            raise HermesError(
                f"hermes returned HTTP {response.status_code}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError:
            raise HermesError(
                "hermes returned invalid JSON", status_code=response.status_code
            ) from None

        reply = extract_reply_text(data)
        if not reply:
            raise HermesError("hermes returned an empty response")
        return reply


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
