"""Profile routing and Hermes session/memory identity rules.

Profiles (``admin``, ``guest``, ``casa``, ``partner``) are isolated Hermes Agent
profiles served by a single multiplexed Hermes gateway under
``/p/<profile>/...``.

- Session transcript (``X-Hermes-Session-Id``) is always per chat:
  ``harpy-<profile>-<chat_id>``.
- Long-term memory scope (``X-Hermes-Session-Key``) is per chat for ``admin``,
  ``guest`` and ``partner``, and a single shared household scope for ``casa`` so
  every group chat shares the same household memory.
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


def session_id_for(profile: str, chat_id: int) -> str:
    """Hermes transcript session id (``X-Hermes-Session-Id``), isolated per chat."""
    if profile not in PROFILE_NAMES:
        raise UnknownProfileError(profile)
    return f"harpy-{profile}-{int(chat_id)}"


def session_key_for(profile: str, chat_id: int) -> str:
    """Hermes long-term memory scope (``X-Hermes-Session-Key``)."""
    if profile not in PROFILE_NAMES:
        raise UnknownProfileError(profile)
    if profile == "casa":
        return CASA_MEMORY_KEY
    return f"harpy-{profile}-{int(chat_id)}"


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
