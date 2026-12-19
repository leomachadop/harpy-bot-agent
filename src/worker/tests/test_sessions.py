from __future__ import annotations

import json
import logging
import re

from worker.sessions import SessionRegistry


def test_registry_returns_base_session_id_by_default(tmp_path):
    registry = SessionRegistry(tmp_path / "sessions.json")

    assert registry.current("admin", 111) == "harpy-admin-111"
    assert registry.current("casa", -100999) == "harpy-casa--100999"
    assert not (tmp_path / "sessions.json").exists()


def test_new_recovery_id_is_prefixed_safe_and_unique(tmp_path):
    registry = SessionRegistry(tmp_path / "sessions.json")

    first = registry.new_recovery_id("admin", 111)
    second = registry.new_recovery_id("admin", 111)

    assert re.fullmatch(r"harpy-admin-111-r[0-9a-f]{12}", first)
    assert re.fullmatch(r"harpy-admin-111-r[0-9a-f]{12}", second)
    assert first != second
    assert len(first) <= 256


def test_activate_persists_and_reloads_mapping(tmp_path):
    path = tmp_path / "state" / "hermes-sessions.json"
    registry = SessionRegistry(path)
    new_id = registry.new_recovery_id("admin", 111)

    registry.activate("admin", 111, new_id)

    assert registry.current("admin", 111) == new_id
    assert registry.current("admin", 222) == "harpy-admin-222"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"harpy-admin-111": new_id}

    reloaded = SessionRegistry(path)
    assert reloaded.current("admin", 111) == new_id
    assert reloaded.current("guest", 111) == "harpy-guest-111"


def test_corrupt_state_file_is_ignored_safely(tmp_path, caplog):
    path = tmp_path / "sessions.json"
    path.write_text("{not valid json", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger="worker.sessions"):
        registry = SessionRegistry(path)

    assert registry.current("admin", 111) == "harpy-admin-111"
    assert "session_state_invalid" in caplog.text


def test_invalid_state_entries_are_ignored(tmp_path):
    path = tmp_path / "sessions.json"
    path.write_text(
        json.dumps(
            {
                "harpy-admin-111": "harpy-admin-111-r0123456789ab",
                "harpy-admin-222": "unrelated-session",
                "harpy-admin-333": "harpy-admin-333-r../../escape",
                "harpy-admin-444": 42,
                "../bad": "harpy-admin-111-r0123456789ab",
            }
        ),
        encoding="utf-8",
    )

    registry = SessionRegistry(path)

    assert registry.current("admin", 111) == "harpy-admin-111-r0123456789ab"
    assert registry.current("admin", 222) == "harpy-admin-222"
    assert registry.current("admin", 333) == "harpy-admin-333"
    assert registry.current("admin", 444) == "harpy-admin-444"


def test_persistence_failure_degrades_to_in_memory_mapping(tmp_path, caplog):
    # A state path whose parent is a regular file makes both reads and writes
    # fail with an OSError; recovery must still work in memory.
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    registry = SessionRegistry(blocker / "sessions.json")

    with caplog.at_level(logging.WARNING, logger="worker.sessions"):
        new_id = registry.new_recovery_id("admin", 111)
        registry.activate("admin", 111, new_id)

    assert registry.current("admin", 111) == new_id
    assert "session_state_unavailable" in caplog.text


def test_memory_only_registry_without_state_path_is_silent(caplog):
    registry = SessionRegistry(None)

    with caplog.at_level(logging.WARNING, logger="worker.sessions"):
        new_id = registry.new_recovery_id("admin", 111)
        registry.activate("admin", 111, new_id)

    assert registry.current("admin", 111) == new_id
    assert caplog.text == ""


def test_topic_registry_returns_topic_scoped_session_id(tmp_path):
    registry = SessionRegistry(tmp_path / "sessions.json")

    assert registry.current("admin", -100999, 42) == "harpy-admin--100999-t42"
    assert registry.current("casa", -100999, 42) == "harpy-casa--100999-t42"
    assert registry.current("admin", -100999) == "harpy-admin--100999"


def test_topic_recovery_and_activation_are_isolated_from_chat_and_other_topics(tmp_path):
    path = tmp_path / "state" / "hermes-sessions.json"
    registry = SessionRegistry(path)
    new_id = registry.new_recovery_id("admin", -100999, 42)

    assert re.fullmatch(r"harpy-admin--100999-t42-r[0-9a-f]{12}", new_id)

    registry.activate("admin", -100999, new_id, 42)

    assert registry.current("admin", -100999, 42) == new_id
    assert registry.current("admin", -100999, 43) == "harpy-admin--100999-t43"
    assert registry.current("admin", -100999) == "harpy-admin--100999"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "harpy-admin--100999-t42": new_id
    }
    assert SessionRegistry(path).current("admin", -100999, 42) == new_id
