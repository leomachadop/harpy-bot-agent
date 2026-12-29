"""Tests for Fix 4: deterministic mission follow-up defaults, localization, quiet hours, and editing."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from worker.config import ConfigError, Settings
from worker.mission_delivery import MissionDeliveryClient
from worker.mission_dlp import inspect_commitment_guard, inspect_reply
from worker.mission_engine import MissionEngine
from worker.mission_scheduler import (
    DEFAULT_FOLLOWUP_TEMPLATE,
    DEFAULT_FOLLOWUP_TEMPLATE_PT_BR,
    MissionScheduler,
    resolve_default_followup_template,
)
from worker.mission_tools import CREATE_MISSION, UPDATE_MISSION_STATUS, MissionTools
from worker.missions import MissionAuditLog, MissionStore, QuietHours, parse_quiet_hours_spec


def _base_env() -> dict[str, str]:
    return {
        "AWS_REGION": "sa-east-1",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "SQS_QUEUE_URL": "https://sqs.sa-east-1.amazonaws.com/123/harpy-bot-queue",
        "TELEGRAM_BOT_TOKEN": "123:abc",
        "HERMES_ADMIN_API_KEY": "admin-api-key-123456",
        "HERMES_GUEST_API_KEY": "guest-api-key-123456",
        "HERMES_CASA_API_KEY": "casa-api-key-1234567",
        "HERMES_PARTNER_API_KEY": "partner-api-key-1234",
    }


def _build_env(
    tmp_path,
    clock: list[datetime],
    *,
    default_followup_after_hours: float = 24.0,
    default_max_followups: int = 1,
    default_quiet_hours: QuietHours | None = None,
    notification_language: str = "pt-BR",
    default_followup_template: str = "",
):
    store = MissionStore(tmp_path)
    audit = MissionAuditLog(tmp_path)
    sent: list[dict[str, Any]] = []

    class _FakeDelivery(MissionDeliveryClient):
        def __init__(self) -> None:
            super().__init__(outbound_url="http://delivery.local/send")

        def send_message(self, *, channel: str, chat_id: str, text: str, mission_id: str) -> None:
            sent.append({"channel": channel, "chat_id": chat_id, "text": text, "mission_id": mission_id})

    engine = MissionEngine(
        store=store,
        evaluator=None,
        delivery=_FakeDelivery(),
        audit_log=audit,
        now_fn=lambda: clock[0],
    )
    tools = MissionTools(
        engine,
        default_followup_after_hours=default_followup_after_hours,
        default_max_followups=default_max_followups,
        default_quiet_hours=default_quiet_hours,
    )
    scheduler = MissionScheduler(
        engine,
        now_fn=lambda: clock[0],
        notification_language=notification_language,
        default_followup_template=default_followup_template,
    )
    return store, engine, tools, scheduler, sent


def test_settings_mission_followup_defaults_and_overrides():
    s = Settings.from_env(_base_env())
    assert s.missions_followup_after_hours == 24.0
    assert s.missions_max_followups == 1
    assert s.missions_default_followup_template == ""
    assert s.missions_default_quiet_hours == ""

    env = {
        **_base_env(),
        "HARPY_MISSIONS_FOLLOWUP_AFTER_HOURS": "12",
        "HARPY_MISSIONS_MAX_FOLLOWUPS": "2",
        "HARPY_MISSIONS_DEFAULT_FOLLOWUP_TEMPLATE": "Custom nudge",
        "HARPY_MISSIONS_DEFAULT_QUIET_HOURS": "21-8",
    }
    s2 = Settings.from_env(env)
    assert s2.missions_followup_after_hours == 12.0
    assert s2.missions_max_followups == 2
    assert s2.missions_default_followup_template == "Custom nudge"
    assert s2.missions_default_quiet_hours == "21-8"

    # Explicit 0 disables defaults
    s3 = Settings.from_env(
        {**_base_env(), "HARPY_MISSIONS_FOLLOWUP_AFTER_HOURS": "0", "HARPY_MISSIONS_MAX_FOLLOWUPS": "0"}
    )
    assert s3.missions_followup_after_hours == 0.0
    assert s3.missions_max_followups == 0

    # Invalid quiet hours spec fails fast
    with pytest.raises(ConfigError):
        Settings.from_env({**_base_env(), "HARPY_MISSIONS_DEFAULT_QUIET_HOURS": "not-a-window"})


def test_create_mission_applies_defaults_and_respects_explicit_zero(tmp_path):
    clock = [datetime(2026, 12, 29, 15, 0, 0, tzinfo=timezone.utc)]
    qh = parse_quiet_hours_spec("21-8", default_timezone="America/Sao_Paulo")
    store, _, tools, _, _ = _build_env(tmp_path, clock, default_quiet_hours=qh)

    # Omitted -> gets 24h / 1 / default quiet hours
    r1 = json.loads(
        tools.call(
            CREATE_MISSION,
            {"target_chat_id": "c1", "target_label": "Ana", "objective": "Get quote", "done_criteria": "Reply received", "mode": "auto"},
            profile="admin",
        )
    )
    m1 = store.get_mission("admin", r1["mission_id"])
    assert m1 is not None
    assert m1.followup_after_hours == 24.0
    assert m1.max_followups == 1
    assert m1.quiet_hours == qh

    # Explicit max_followups=0 disables
    r2 = json.loads(
        tools.call(
            CREATE_MISSION,
            {
                "target_chat_id": "c2",
                "target_label": "Bia",
                "objective": "Get quote",
                "done_criteria": "Reply received", "mode": "auto",
                "max_followups": 0,
            },
            profile="admin",
        )
    )
    m2 = store.get_mission("admin", r2["mission_id"])
    assert m2 is not None
    assert m2.max_followups == 0
    assert m2.followup_after_hours is None

    # Explicit followup_after_hours=0 disables
    r3 = json.loads(
        tools.call(
            CREATE_MISSION,
            {
                "target_chat_id": "c3",
                "target_label": "Caio",
                "objective": "Get quote",
                "done_criteria": "Reply received", "mode": "auto",
                "followup_after_hours": 0,
            },
            profile="admin",
        )
    )
    m3 = store.get_mission("admin", r3["mission_id"])
    assert m3 is not None
    assert m3.followup_after_hours is None
    assert m3.max_followups == 0


def test_pt_br_default_followup_is_localized_safe_and_deferred_until_allowed_window(tmp_path):
    # Verify pt-BR default passes DLP and commitment guard
    assert inspect_reply(DEFAULT_FOLLOWUP_TEMPLATE_PT_BR, ()).ok is True
    assert inspect_commitment_guard(DEFAULT_FOLLOWUP_TEMPLATE_PT_BR).triggered is False
    assert resolve_default_followup_template("pt-BR") == DEFAULT_FOLLOWUP_TEMPLATE_PT_BR
    assert resolve_default_followup_template("en") == DEFAULT_FOLLOWUP_TEMPLATE
    assert resolve_default_followup_template("pt-BR", "Oi, tudo bem?") == "Oi, tudo bem?"

    # 2026-12-29 22:00 BRT == 2026-12-30 01:00 UTC (inside quiet_hours 21-8 America/Sao_Paulo)
    t_create = datetime(2026, 12, 29, 1, 0, 0, tzinfo=timezone.utc)  # 22:00 BRT Dec 28
    clock = [t_create]
    qh = parse_quiet_hours_spec("21-8", default_timezone="America/Sao_Paulo")
    store, _, tools, scheduler, sent = _build_env(
        tmp_path, clock, default_quiet_hours=qh, notification_language="pt-BR"
    )
    r = json.loads(
        tools.call(
            CREATE_MISSION,
            {"target_chat_id": "c-quiet", "target_label": "Clinica", "objective": "Check slot", "done_criteria": "Reply received", "mode": "auto"},
            profile="admin",
        )
    )

    from dataclasses import replace
    store.update_mission(
        "admin",
        r["mission_id"],
        lambda m: replace(m, created_at=t_create.isoformat(), last_outbound_at=t_create.isoformat()),
    )

    # Exactly 24h later -> 22:00 BRT (inside quiet hours 21-8): MUST NOT send yet
    clock[0] = t_create + timedelta(hours=24)
    s_quiet = scheduler.run_once()
    assert s_quiet["followups_sent"] == 0
    assert sent == []

    # Next allowed window opens at 08:00 BRT == 11:00 UTC on Dec 30: MUST send immediately
    clock[0] = datetime(2026, 12, 30, 11, 0, 0, tzinfo=timezone.utc)
    s_open = scheduler.run_once()
    assert s_open["followups_sent"] == 1
    assert len(sent) == 1
    assert sent[0]["text"] == DEFAULT_FOLLOWUP_TEMPLATE_PT_BR
    updated = store.get_mission("admin", r["mission_id"])
    assert updated is not None and updated.followup_count == 1


def test_update_mission_status_edits_followup_settings_in_place(tmp_path):
    clock = [datetime(2026, 12, 29, 15, 0, 0, tzinfo=timezone.utc)]
    store, _, tools, _, _ = _build_env(tmp_path, clock)
    r = json.loads(
        tools.call(
            CREATE_MISSION,
            {"target_chat_id": "c-edit", "target_label": "Dani", "objective": "Check", "done_criteria": "Reply received", "mode": "hybrid"},
            profile="admin",
        )
    )
    mid = r["mission_id"]

    # Update both fields
    res1 = json.loads(
        tools.call(
            UPDATE_MISSION_STATUS,
            {"mission_id": mid, "followup_after_hours": 48, "max_followups": 2},
            profile="admin",
        )
    )
    assert res1["followup_after_hours"] == 48.0
    assert res1["max_followups"] == 2
    assert "followup_after_hours" in res1["changed"]
    assert "max_followups" in res1["changed"]

    # Disable via 0
    res2 = json.loads(
        tools.call(
            UPDATE_MISSION_STATUS,
            {"mission_id": mid, "followup_after_hours": 0, "max_followups": 0},
            profile="admin",
        )
    )
    assert res2["followup_after_hours"] is None
    assert res2["max_followups"] == 0
    m = store.get_mission("admin", mid)
    assert m is not None and m.followup_after_hours is None and m.max_followups == 0
