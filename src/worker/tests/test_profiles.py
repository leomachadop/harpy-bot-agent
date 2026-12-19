from __future__ import annotations

import pytest

from worker.profiles import (
    CASA_MEMORY_KEY,
    PROFILE_NAMES,
    ProfileRouter,
    UnknownProfileError,
    profile_base_url,
    session_id_for,
    session_key_for,
)


def test_profile_names_match_payload_contract():
    assert PROFILE_NAMES == ("admin", "guest", "casa", "partner")


@pytest.mark.parametrize("profile", ["admin", "guest", "casa", "partner"])
def test_profile_base_url_uses_multiplex_prefix(profile):
    assert profile_base_url("http://hermes:8642/", profile) == f"http://hermes:8642/p/{profile}"
    assert profile_base_url("http://hermes:8642", profile) == f"http://hermes:8642/p/{profile}"


def test_profile_base_url_rejects_unknown_profile():
    with pytest.raises(UnknownProfileError):
        profile_base_url("http://hermes:8642", "root")


def test_session_id_is_per_profile_and_chat():
    assert session_id_for("admin", 111) == "harpy-admin-111"
    assert session_id_for("guest", 111) == "harpy-guest-111"
    assert session_id_for("casa", -100999) == "harpy-casa--100999"
    assert session_id_for("partner", 111) == "harpy-partner-111"
    assert session_id_for("admin", 111) != session_id_for("admin", 222)
    assert session_id_for("partner", 111) != session_id_for("admin", 111)


def test_session_key_per_chat_for_admin_guest_and_partner():
    assert session_key_for("admin", 111) == "harpy-admin-111"
    assert session_key_for("guest", 222) == "harpy-guest-222"
    assert session_key_for("partner", 333) == "harpy-partner-333"
    assert session_key_for("guest", 222) != session_key_for("guest", 333)
    assert session_key_for("partner", 333) != session_key_for("partner", 444)
    assert session_key_for("partner", 333) != session_key_for("admin", 333)


def test_casa_shares_household_memory_across_group_chats():
    assert session_key_for("casa", -100111) == CASA_MEMORY_KEY
    assert session_key_for("casa", -100222) == CASA_MEMORY_KEY
    # Transcripts stay isolated per chat even though memory is shared.
    assert session_id_for("casa", -100111) != session_id_for("casa", -100222)


def test_session_key_unknown_profile():
    with pytest.raises(UnknownProfileError):
        session_key_for("root", 1)
    with pytest.raises(UnknownProfileError):
        session_id_for("root", 1)


def test_topic_session_id_is_scoped_by_profile_chat_and_thread():
    assert session_id_for("admin", -100999, 42) == "harpy-admin--100999-t42"
    assert session_id_for("casa", -100999, 42) == "harpy-casa--100999-t42"
    assert session_id_for("admin", -100999, 42) != session_id_for("admin", -100999, 43)
    assert session_id_for("admin", -100999, 42) != session_id_for("admin", -100999)
    assert session_id_for("admin", -100999, 42) != session_id_for("partner", -100999, 42)


def test_topic_session_key_is_scoped_for_admin_guest_and_partner():
    assert session_key_for("admin", -100999, 42) == "harpy-admin--100999-t42"
    assert session_key_for("guest", -100999, 42) == "harpy-guest--100999-t42"
    assert session_key_for("partner", -100999, 42) == "harpy-partner--100999-t42"
    assert session_key_for("partner", -100999, 42) != session_key_for("partner", -100999, 43)
    assert session_key_for("partner", -100999, 42) != session_key_for("partner", -100999)


def test_casa_keeps_shared_household_memory_for_topic_messages():
    assert session_key_for("casa", -100999, 42) == CASA_MEMORY_KEY
    assert session_id_for("casa", -100999, 42) == "harpy-casa--100999-t42"


@pytest.mark.parametrize("thread_id", [0, -1, True, "42", 1.5])
def test_invalid_message_thread_id_raises_value_error(thread_id):
    with pytest.raises(ValueError):
        session_id_for("admin", 111, thread_id)
    with pytest.raises(ValueError):
        session_key_for("admin", 111, thread_id)
    with pytest.raises(ValueError):
        session_key_for("casa", 111, thread_id)


def test_topic_session_unknown_profile():
    with pytest.raises(UnknownProfileError):
        session_id_for("root", 1, 42)
    with pytest.raises(UnknownProfileError):
        session_key_for("root", 1, 42)


def test_router_returns_client_per_profile():
    clients = {name: object() for name in PROFILE_NAMES}
    router = ProfileRouter(clients)

    for name in PROFILE_NAMES:
        assert router.client_for(name) is clients[name]

    with pytest.raises(UnknownProfileError):
        router.client_for("root")


def test_router_requires_every_profile():
    with pytest.raises(ValueError, match="casa"):
        ProfileRouter({"admin": object(), "guest": object()})
