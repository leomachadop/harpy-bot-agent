"""Tests for Fix 3: prompt detection and fork recovery of paused Hermes sessions."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from worker.hermes import HermesClient, HermesError
from worker.sessions import SessionRegistry
from worker.turns import chat_with_recovery


def test_unknown_run_status_triggers_immediate_fork_recovery(tmp_path):
    sessions = SessionRegistry(tmp_path / "sessions.json")
    forked: list[tuple[str, str]] = []
    started_sessions: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            body = json.loads(request.content.decode("utf-8"))
            sid = body["session_id"]
            started_sessions.append(sid)
            run_id = "run_old_unknown" if len(started_sessions) == 1 else "run_forked_ok"
            return httpx.Response(202, json={"run_id": run_id})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_old_unknown"):
            return httpx.Response(200, json={"run_id": "run_old_unknown", "status": "unknown"})
        if request.method == "POST" and "/api/sessions/" in request.url.path and request.url.path.endswith("/fork"):
            body = json.loads(request.content.decode("utf-8"))
            src = request.url.path.split("/api/sessions/")[1].split("/fork")[0]
            forked.append((src, body["session_id"]))
            return httpx.Response(201, json={"session": {"id": body["session_id"]}})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_forked_ok"):
            return httpx.Response(200, json={"run_id": "run_forked_ok", "status": "completed", "output": "Recovered!"})
        return httpx.Response(404)

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        poll_interval_seconds=0.0,
        transport=httpx.MockTransport(handler),
    )
    reply = chat_with_recovery(
        client=client,
        sessions=sessions,
        profile="admin",
        chat_id=123,
        message_thread_id=7,
        text="hello",
        session_id="harpy-admin-123-t7",
        session_key="k",
    )
    client.close()

    assert reply == "Recovered!"
    assert len(forked) == 1
    assert forked[0][0] == "harpy-admin-123-t7"
    assert sessions.current("admin", 123, 7) == forked[0][1]


def test_queued_behind_unknown_previous_run_recovers_immediately(tmp_path):
    state_path = tmp_path / "sessions.json"
    reg1 = SessionRegistry(state_path)
    reg1.record_run("harpy-admin-123-t9", "run_prev_crashed")

    # Reload from disk to prove persistence across worker restarts without breaking sessions.json
    reg2 = SessionRegistry(state_path)
    assert reg2.last_run_id("harpy-admin-123-t9") == "run_prev_crashed"

    stopped: list[str] = []
    forked: list[tuple[str, str]] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            call_count += 1
            return httpx.Response(202, json={"run_id": f"run_new_{call_count}"})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_new_1"):
            return httpx.Response(200, json={"run_id": "run_new_1", "status": "queued"})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_prev_crashed"):
            return httpx.Response(200, json={"run_id": "run_prev_crashed", "status": "unknown"})
        if request.method == "POST" and request.url.path.endswith("/stop"):
            stopped.append(request.url.path)
            return httpx.Response(200, json={"status": "cancelled"})
        if request.method == "POST" and request.url.path.endswith("/fork"):
            body = json.loads(request.content.decode("utf-8"))
            src = request.url.path.split("/api/sessions/")[1].split("/fork")[0]
            forked.append((src, body["session_id"]))
            return httpx.Response(201, json={"session": {"id": body["session_id"]}})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_new_2"):
            return httpx.Response(200, json={"run_id": "run_new_2", "status": "completed", "output": "Back online"})
        return httpx.Response(404)

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        poll_interval_seconds=0.0,
        queued_pause_timeout_seconds=15.0,
        transport=httpx.MockTransport(handler),
    )
    reply = chat_with_recovery(
        client=client,
        sessions=reg2,
        profile="admin",
        chat_id=123,
        message_thread_id=9,
        text="ping",
        session_id="harpy-admin-123-t9",
        session_key="k",
    )
    client.close()

    assert reply == "Back online"
    assert len(forked) == 1
    assert any("run_new_1" in p for p in stopped)
    assert reg2.last_run_id("harpy-admin-123-t9") is None


def test_normally_queued_run_behind_running_predecessor_is_not_treated_as_paused(tmp_path):
    sessions = SessionRegistry(tmp_path / "sessions.json")
    sessions.record_run("harpy-admin-55", "run_active_prev")
    polls = 0
    forked = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polls, forked
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            return httpx.Response(202, json={"run_id": "run_queued_normal"})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_active_prev"):
            return httpx.Response(200, json={"run_id": "run_active_prev", "status": "running"})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_queued_normal"):
            polls += 1
            if polls <= 3:
                return httpx.Response(200, json={"run_id": "run_queued_normal", "status": "queued"})
            return httpx.Response(200, json={"run_id": "run_queued_normal", "status": "completed", "output": "Normal reply"})
        if request.method == "POST" and request.url.path.endswith("/fork"):
            forked = True
            return httpx.Response(201, json={})
        return httpx.Response(404)

    clock = [0.0]

    def fake_monotonic() -> float:
        clock[0] += 10.0  # exceeds queued_pause_timeout_seconds=15.0 while prev is running!
        return clock[0]

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        timeout_seconds=120.0,
        poll_interval_seconds=0.0,
        queued_pause_timeout_seconds=15.0,
        transport=httpx.MockTransport(handler),
    )
    with patch("worker.hermes.time.monotonic", side_effect=fake_monotonic):
        reply = chat_with_recovery(
            client=client,
            sessions=sessions,
            profile="admin",
            chat_id=55,
            message_thread_id=None,
            text="wait nicely",
            session_id="harpy-admin-55",
            session_key="k",
        )
    client.close()

    assert reply == "Normal reply"
    assert forked is False
    assert sessions.current("admin", 55) == "harpy-admin-55"


def test_stuck_queued_without_known_predecessor_recovers_before_full_timeout(tmp_path):
    sessions = SessionRegistry(tmp_path / "sessions.json")
    forked: list[str] = []
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        if request.method == "POST" and request.url.path.endswith("/v1/runs"):
            call_count += 1
            return httpx.Response(202, json={"run_id": f"run_q_{call_count}"})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_q_1"):
            return httpx.Response(200, json={"run_id": "run_q_1", "status": "queued"})
        if request.method == "POST" and request.url.path.endswith("/stop"):
            return httpx.Response(200, json={"status": "cancelled"})
        if request.method == "POST" and request.url.path.endswith("/fork"):
            body = json.loads(request.content.decode("utf-8"))
            forked.append(body["session_id"])
            return httpx.Response(201, json={"session": {"id": body["session_id"]}})
        if request.method == "GET" and request.url.path.endswith("/v1/runs/run_q_2"):
            return httpx.Response(200, json={"run_id": "run_q_2", "status": "completed", "output": "Recovered from stuck queue"})
        return httpx.Response(404)

    clock = [0.0]

    def fake_monotonic() -> float:
        clock[0] += 8.0
        return clock[0]

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key="k",
        timeout_seconds=300.0,
        poll_interval_seconds=0.0,
        queued_pause_timeout_seconds=15.0,
        transport=httpx.MockTransport(handler),
    )
    with patch("worker.hermes.time.monotonic", side_effect=fake_monotonic):
        reply = chat_with_recovery(
            client=client,
            sessions=sessions,
            profile="admin",
            chat_id=77,
            message_thread_id=None,
            text="hello",
            session_id="harpy-admin-77",
            session_key="k",
        )
    client.close()

    assert reply == "Recovered from stuck queue"
    assert len(forked) == 1
