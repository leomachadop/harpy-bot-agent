"""Generic outbound HTTP delivery client for conversation missions.

Configured at runtime via environment variables so the worker remains
completely provider-agnostic. Only the worker invokes this client; the LLM
never receives any outbound messaging tool.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger("worker.mission_delivery")

DEFAULT_DELIVERY_TIMEOUT_SECONDS = 15.0


class MissionDeliveryError(Exception):
    """Raised when an outbound delivery request fails (never carries secrets or text)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class MissionDeliveryClient:
    """Posts normalized outbound mission messages to a runtime-configured HTTP URL."""

    def __init__(
        self,
        *,
        outbound_url: str,
        auth_header: str = "",
        auth_value: str = "",
        timeout_seconds: float = DEFAULT_DELIVERY_TIMEOUT_SECONDS,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._outbound_url = outbound_url.strip()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        header_name = auth_header.strip()
        header_val = auth_value.strip()
        if header_name and header_val:
            headers[header_name] = header_val
        self._client = httpx.Client(
            timeout=httpx.Timeout(timeout_seconds, connect=min(10.0, timeout_seconds)),
            headers=headers,
            transport=transport,
        )

    @property
    def is_configured(self) -> bool:
        return bool(self._outbound_url)

    def close(self) -> None:
        self._client.close()

    def send_message(
        self,
        *,
        channel: str,
        chat_id: str,
        text: str,
        mission_id: str,
    ) -> None:
        """Deliver a single normalized outbound message via HTTP POST."""
        if not self._outbound_url:
            raise MissionDeliveryError("outbound delivery URL is not configured")
        payload = {
            "channel": channel,
            "chat_id": chat_id,
            "text": text,
            "mission_id": mission_id,
        }
        try:
            response = self._client.post(self._outbound_url, json=payload)
        except httpx.TimeoutException:
            raise MissionDeliveryError("outbound delivery timed out") from None
        except httpx.HTTPError as exc:
            raise MissionDeliveryError(
                f"outbound delivery failed: {type(exc).__name__}"
            ) from None
        if 200 <= response.status_code < 300:
            logger.info(
                "mission_outbound_delivered mission_id=%s status_code=%s",
                mission_id,
                response.status_code,
            )
            return
        raise MissionDeliveryError(
            f"outbound delivery returned HTTP {response.status_code}",
            status_code=response.status_code,
        )
