"""Profile routing and Hermes session/memory identity rules.

Profiles (``admin``, ``guest``, ``casa``, ``partner``) are isolated Hermes Agent
profiles served by a single multiplexed Hermes gateway under
``/p/<profile>/...``.

- Session transcript (``X-Hermes-Session-Id``) is always per chat:
  ``harpy-<profile>-<chat_id>``, and per forum topic when the message carries a
  ``message_thread_id``: ``harpy-<profile>-<chat_id>-t<thread_id>``.
- Long-term memory scope (``X-Hermes-Session-Key``) is per chat (and per topic
  when present) for ``admin``, ``guest`` and ``partner``, and a single shared
  household scope for ``casa`` so every group chat shares the same household
  memory.
"""

from __future__ import annotations

from typing import Any, Mapping

PROFILE_NAMES: tuple[str, ...] = ("admin", "guest", "casa", "partner")
CASA_MEMORY_KEY = "harpy-casa-household"


class UnknownProfileError(Exception):
    """Raised when a profile has no configured Hermes route."""


def profile_base_url(base_url: str, profile: str) -> str:
    """Return the Hermes URL prefix for ``profile`` (multiplex ``/p/<profile>``)."""
    if profile not in PROFILE_NAMES:
        raise UnknownProfileError(profile)
    return f"{base_url.rstrip('/')}/p/{profile}"


def _base_identity(profile: str, chat_id: int, message_thread_id: int | None) -> str:
    if profile not in PROFILE_NAMES:
        raise UnknownProfileError(profile)
    base = f"harpy-{profile}-{int(chat_id)}"
    if message_thread_id is None:
        return base
    if (
        isinstance(message_thread_id, bool)
        or not isinstance(message_thread_id, int)
        or message_thread_id <= 0
    ):
        raise ValueError("message_thread_id must be a positive integer or None")
    return f"{base}-t{message_thread_id}"


def session_id_for(
    profile: str, chat_id: int, message_thread_id: int | None = None
) -> str:
    """Hermes transcript session id (``X-Hermes-Session-Id``), isolated per chat/topic."""
    return _base_identity(profile, chat_id, message_thread_id)


def session_key_for(
    profile: str, chat_id: int, message_thread_id: int | None = None
) -> str:
    """Hermes long-term memory scope (``X-Hermes-Session-Key``)."""
    identity = _base_identity(profile, chat_id, message_thread_id)
    if profile == "casa":
        return CASA_MEMORY_KEY
    return identity


class ProfileRouter:
    """Resolves a payload profile name to its Hermes client."""

    def __init__(self, clients: Mapping[str, Any]) -> None:
        missing = [name for name in PROFILE_NAMES if name not in clients]
        if missing:
            raise ValueError("missing Hermes clients for profiles: " + ", ".join(missing))
        self._clients = {name: clients[name] for name in PROFILE_NAMES}

    def client_for(self, profile: str) -> Any:
        try:
            return self._clients[profile]
        except KeyError:
            raise UnknownProfileError(profile) from None
