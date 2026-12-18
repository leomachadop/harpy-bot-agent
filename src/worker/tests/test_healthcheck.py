from __future__ import annotations

import os

from worker import healthcheck


def test_missing_heartbeat_is_unhealthy(tmp_path):
    assert healthcheck.is_healthy(str(tmp_path / "missing"), 90.0) is False


def test_fresh_heartbeat_is_healthy(tmp_path):
    heartbeat = tmp_path / "worker.heartbeat"
    heartbeat.write_text("1\n", encoding="utf-8")

    assert healthcheck.is_healthy(str(heartbeat), 90.0) is True


def test_stale_heartbeat_is_unhealthy(tmp_path):
    heartbeat = tmp_path / "worker.heartbeat"
    heartbeat.write_text("1\n", encoding="utf-8")
    old = os.path.getmtime(heartbeat) - 120
    os.utime(heartbeat, (old, old))

    assert healthcheck.is_healthy(str(heartbeat), 90.0) is False


def test_main_reads_environment(tmp_path, monkeypatch):
    heartbeat = tmp_path / "worker.heartbeat"
    heartbeat.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setenv("WORKER_HEARTBEAT_MAX_AGE_SECONDS", "90")
    assert healthcheck.main() == 0

    old = os.path.getmtime(heartbeat) - 120
    os.utime(heartbeat, (old, old))
    assert healthcheck.main() == 1

    monkeypatch.setenv("WORKER_HEARTBEAT_PATH", str(tmp_path / "missing"))
    assert healthcheck.main() == 1


def test_main_handles_invalid_max_age(tmp_path, monkeypatch):
    heartbeat = tmp_path / "worker.heartbeat"
    heartbeat.write_text("1\n", encoding="utf-8")
    monkeypatch.setenv("WORKER_HEARTBEAT_PATH", str(heartbeat))
    monkeypatch.setenv("WORKER_HEARTBEAT_MAX_AGE_SECONDS", "not-a-number")

    assert healthcheck.main() == 0
