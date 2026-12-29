"""Debounce default and cap, mission timing logs, and paused-session recovery for failed runs."""

from __future__ import annotations

import logging
import time

import pytest

from worker.config import Settings
from worker.hermes import HermesError
from worker.mission_evaluator import EvaluationDecision
from worker.missions import MissionStore
from worker.mission_engine import (
    DEFAULT_DEBOUNCE_MAX_WAIT_SECONDS,
    DEFAULT_DEBOUNCE_SECONDS,
    MissionEngine,
)
from worker.tests.test_hermes import _accepted, _make_client, _run_status, _sequence
from worker.tests.test_missions_engine_and_webhook import _StubEvaluator
from worker.tests.test_processor import _build_scripted
from worker.turns import is_paused_session_error


def test_default_debounce_is_twelve_seconds():
    assert DEFAULT_DEBOUNCE_SECONDS == 12.0
    assert DEFAULT_DEBOUNCE_MAX_WAIT_SECONDS == 30.0
    from worker.tests.test_missions_engine_and_webhook import _base_env

    assert Settings.from_env(_base_env()).missions_debounce_seconds == 12.0


def _engine(tmp_path, **kwargs):
    store = MissionStore(tmp_path)
    evaluator = _StubEvaluator(EvaluationDecision(action="wait"))
    engine = MissionEngine(store=store, evaluator=evaluator, **kwargs)
    mission = store.create_mission(
        "admin",
        target_chat_id="contact-cap",
        target_label="Cap Contact",
        objective="Check options",
        done_criteria="Options confirmed",
    )
    return store, evaluator, engine, mission


def test_continuous_stream_cannot_postpone_evaluation_past_cap(tmp_path):
    store, evaluator, engine, mission = _engine(
        tmp_path, debounce_seconds=0.3, debounce_max_wait_seconds=0.6
    )
    try:
        start = time.monotonic()
        for i in range(8):
            engine.handle_inbound(
                {"chat_id": "contact-cap", "text": f"part {i}", "message_id": f"c{i}"}
            )
            time.sleep(0.15)
            if evaluator.called_event.is_set():
                break
        assert evaluator.called_event.wait(timeout=2.0) is True
        elapsed = time.monotonic() - start
        # Without the cap the timer would keep resetting every 0.15s (< 0.3s).
        assert elapsed < 1.5
        assert len(evaluator.calls) >= 1
    finally:
        engine.stop()


def test_timing_logs_for_ingress_and_evaluation(tmp_path, caplog):
    store, evaluator, engine, mission = _engine(tmp_path, debounce_seconds=0.05)
    try:
        with caplog.at_level(logging.INFO, logger="worker.mission_engine"):
            engine.handle_inbound(
                {"chat_id": "contact-cap", "text": "secret inbound text", "message_id": "t1"}
            )
            assert evaluator.called_event.wait(timeout=2.0) is True
            time.sleep(0.05)
        assert "mission_ingress_received" in caplog.text
        assert "mission_evaluation_started" in caplog.text
        assert "mission_evaluation_finished" in caplog.text
        assert "duration_ms=" in caplog.text
        assert "secret inbound text" not in caplog.text
    finally:
        engine.stop()


@pytest.mark.parametrize(
    "error",
    [
        "unknown_execution",
        "persistence error: unknown_execution",
        {"code": "unknown_execution"},
        {"message": "AuthorityRefusal: unknown_execution"},
    ],
)
def test_failed_run_with_unknown_execution_exposes_error_code(error):
    client, _ = _make_client(_sequence(_accepted(), _run_status("failed", error=error)))
    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")
    assert excinfo.value.status_code is None
    assert excinfo.value.error_code == "unknown_execution"
    assert is_paused_session_error(excinfo.value)


def test_other_failed_run_has_no_error_code():
    client, _ = _make_client(
        _sequence(_accepted(), _run_status("failed", error="provider exploded"))
    )
    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")
    assert excinfo.value.error_code is None
    assert not is_paused_session_error(excinfo.value)


def test_failed_run_paused_error_triggers_recovery(settings, caplog):
    observed = HermesError("hermes run failed", error_code="unknown_execution")
    processor, sqs, telegram, client, _events = _build_scripted(
        settings, chat_outcomes=[observed, "Recovered reply"]
    )
    from worker.tests.test_processor import CHAT_ID, make_payload, make_sqs_message

    with caplog.at_level(logging.WARNING, logger="worker.processor"):
        outcome = processor.handle_message(
            make_sqs_message(make_payload(profile="admin", chat_id=CHAT_ID, text="hello"))
        )
    assert outcome == "replied"
    assert len(client.fork_calls) == 1
    assert "session_auto_recovered" in caplog.text
