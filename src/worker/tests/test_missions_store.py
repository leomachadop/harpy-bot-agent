from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from worker.missions import (
    MAX_HISTORY_ENTRIES,
    MAX_PROCESSED_MESSAGE_IDS,
    MissionStore,
    MissionStoreError,
    QuietHours,
)


def _fixed_now() -> datetime:
    return datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def test_create_list_get_and_find_active_mission(tmp_path):
    store = MissionStore(tmp_path, now_fn=_fixed_now)
    assert store.list_missions("admin") == []
    assert store.find_active_by_chat("admin", "chat-100") is None

    created = store.create_mission(
        "admin",
        target_chat_id="chat-100",
        target_label="Store Alpha",
        objective="Check availability of item SKU-42 in size 41",
        allowed_facts=["Postal code: 01001-000", "Size: 41"],
        done_criteria="Store confirms stock and price or says out of stock",
        origin_chat_id=-100123456,
        origin_thread_id=77,
        deadline_at="2026-06-20T18:00:00Z",
        max_outbound_messages=5,
        quiet_hours=QuietHours(start_hour=22, end_hour=8, timezone="UTC"),
    )

    assert created.mission_id.startswith("m-")
    assert created.status == "active"
    assert created.mode == "approve"
    assert created.created_at == "2026-06-15T12:00:00Z"
    assert created.allowed_facts == ("Postal code: 01001-000", "Size: 41")
    assert created.quiet_hours == QuietHours(22, 8, "UTC")

    fetched = store.get_mission("admin", created.mission_id)
    assert fetched == created
    found = store.find_active_by_chat("admin", "chat-100")
    assert found == created
    assert len(store.list_missions("admin")) == 1


def test_duplicate_active_mission_for_same_chat_rejected(tmp_path):
    store = MissionStore(tmp_path, now_fn=_fixed_now)
    first = store.create_mission(
        "admin",
        target_chat_id="chat-200",
        target_label="Contact Beta",
        objective="Ask about delivery window",
        done_criteria="Delivery window confirmed",
    )
    with pytest.raises(MissionStoreError) as exc_info:
        store.create_mission(
            "admin",
            target_chat_id="chat-200",
            target_label="Contact Beta",
            objective="Second mission",
            done_criteria="Done",
        )
    assert exc_info.value.reason == "active_mission_exists"

    # Closing the first mission allows creating a new one for the same chat.
    store.update_mission("admin", first.mission_id, lambda m: replace(m, status="closed"))
    assert store.find_active_by_chat("admin", "chat-200") is None
    second = store.create_mission(
        "admin",
        target_chat_id="chat-200",
        target_label="Contact Beta",
        objective="Follow-up mission",
        done_criteria="Done",
    )
    assert second.mission_id != first.mission_id
    assert len(store.list_missions("admin", include_closed=False)) == 1
    assert len(store.list_missions("admin", include_closed=True)) == 2


def test_append_history_and_dedup_bounds(tmp_path):
    store = MissionStore(tmp_path, now_fn=_fixed_now)
    mission = store.create_mission(
        "admin",
        target_chat_id="chat-300",
        target_label="Contact Gamma",
        objective="Check status",
        done_criteria="Status received",
    )

    added, mission = store.record_processed_message_id(
        "admin", mission.mission_id, "msg-1"
    )
    assert added is True
    added_again, mission = store.record_processed_message_id(
        "admin", mission.mission_id, "msg-1"
    )
    assert added_again is False

    mission = store.append_history(
        "admin",
        mission.mission_id,
        role="contact",
        text="Hello there",
        message_id="msg-1",
    )
    assert len(mission.history) == 1
    assert mission.last_contact_at == "2026-06-15T12:00:00Z"

    # Exceeding MAX_HISTORY_ENTRIES and MAX_PROCESSED_MESSAGE_IDS truncates oldest.
    many_ids = tuple(f"id-{i}" for i in range(MAX_PROCESSED_MESSAGE_IDS + 25))
    updated = store.update_mission(
        "admin",
        mission.mission_id,
        lambda m: replace(m, processed_message_ids=many_ids),
    )
    assert len(updated.processed_message_ids) == MAX_PROCESSED_MESSAGE_IDS
    assert updated.processed_message_ids[-1] == f"id-{MAX_PROCESSED_MESSAGE_IDS + 24}"

    for idx in range(MAX_HISTORY_ENTRIES + 5):
        store.append_history(
            "admin", mission.mission_id, role="contact", text=f"line-{idx}"
        )
    final = store.get_mission("admin", mission.mission_id)
    assert final is not None
    assert len(final.history) == MAX_HISTORY_ENTRIES
    assert final.history[-1].text == f"line-{MAX_HISTORY_ENTRIES + 4}"


def test_corrupt_missions_file_fails_closed(tmp_path):
    store = MissionStore(tmp_path, now_fn=_fixed_now)
    path = store.path_for("admin")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not valid json", encoding="utf-8")

    with pytest.raises(MissionStoreError) as exc_info:
        store.list_missions("admin")
    assert exc_info.value.reason == "invalid_json"

    # Writing must also fail closed and never overwrite corrupt state.
    with pytest.raises(MissionStoreError):
        store.create_mission(
            "admin",
            target_chat_id="chat-999",
            target_label="Test",
            objective="Obj",
            done_criteria="Done",
        )
    assert path.read_text(encoding="utf-8") == "{not valid json"

    # Unsupported version fails closed.
    path.write_text(json.dumps({"version": 99, "missions": []}), encoding="utf-8")
    with pytest.raises(MissionStoreError) as exc_ver:
        store.list_missions("admin")
    assert exc_ver.value.reason == "unsupported_version"


def test_concurrent_updates_preserve_all_writes(tmp_path):
    store = MissionStore(tmp_path, now_fn=_fixed_now)
    mission = store.create_mission(
        "admin",
        target_chat_id="chat-concurrent",
        target_label="Concurrent Contact",
        objective="Test locking",
        done_criteria="All writes preserved",
    )

    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            store.record_processed_message_id(
                "admin", mission.mission_id, f"concurrent-msg-{idx}"
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    loaded = store.get_mission("admin", mission.mission_id)
    assert loaded is not None
    assert len(loaded.processed_message_ids) == 20


def test_unknown_profile_rejected(tmp_path):
    store = MissionStore(tmp_path)
    with pytest.raises(MissionStoreError) as exc_info:
        store.list_missions("unknown-profile")
    assert exc_info.value.reason == "unknown_profile"
