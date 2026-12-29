"""Tests for the best-effort mascot state publisher."""

from __future__ import annotations

import json
from pathlib import Path

from worker.mascot import EVENT_STATES, MascotStateStore, state_for_event


def test_event_mapping_covers_the_harpy_lifecycle() -> None:
    assert state_for_event("pc_off") == "sleep"
    assert state_for_event("power_on_requested") == "wake"
    assert state_for_event("message_received") == "listen"
    assert state_for_event("model_started") == "think"
    assert state_for_event("reply_sending") == "speak"
    assert state_for_event("aerie_workflow") == "finance"
    assert state_for_event("caixinha_complete") == "celebrate"
    assert state_for_event("turn_failed") == "error"
    assert state_for_event("something_new") == "idle"
    assert set(EVENT_STATES.values()) <= {
        "sleep",
        "wake",
        "idle",
        "listen",
        "think",
        "speak",
        "finance",
        "celebrate",
        "error",
    }


def test_publish_writes_atomic_json_without_private_fields(tmp_path: Path) -> None:
    path = tmp_path / "state" / "mascot-state.json"
    store = MascotStateStore(path)

    snapshot = store.apply_event("message_received", profile="partner")

    assert snapshot["state"] == "listen"
    assert snapshot["profile"] == "partner"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk == snapshot
    assert set(on_disk) == {"state", "profile", "event", "updated_at"}
    assert not list(path.parent.glob("*.tmp"))


def test_invalid_state_and_profile_fall_back_safely(tmp_path: Path) -> None:
    store = MascotStateStore(tmp_path / "mascot-state.json")
    store.publish("think", profile="casa")

    snapshot = store.publish("dancing", profile="stranger")

    assert snapshot["state"] == "idle"
    assert snapshot["profile"] == "casa"  # previous valid profile is kept


def test_unwritable_path_never_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    store = MascotStateStore(blocker / "mascot-state.json")

    snapshot = store.apply_event("pc_off", profile="admin")

    assert snapshot["state"] == "sleep"
    assert store.current["state"] == "sleep"


def test_disabled_store_keeps_state_in_memory() -> None:
    store = MascotStateStore("")
    assert store.apply_event("worker_started")["state"] == "wake"
    assert store.current["event"] == "worker_started"
