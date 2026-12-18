from __future__ import annotations

import logging

from worker.logging_setup import NOISY_LOGGERS, configure_logging, error_status_code


class _WithStatus(Exception):
    status_code = 429


class _WithBotocoreResponse(Exception):
    response = {"ResponseMetadata": {"HTTPStatusCode": 403}, "Error": {"Code": "InvalidClientTokenId"}}


class _WithBrokenResponse(Exception):
    response = "not-a-dict"


def test_error_status_code_prefers_status_code_attribute():
    assert error_status_code(_WithStatus()) == 429


def test_error_status_code_reads_botocore_response_metadata():
    assert error_status_code(_WithBotocoreResponse()) == 403


def test_error_status_code_falls_back_to_dash():
    assert error_status_code(RuntimeError("boom")) == "-"
    assert error_status_code(_WithBrokenResponse()) == "-"


def test_configure_logging_silences_noisy_clients():
    configure_logging("DEBUG")

    assert logging.getLogger().level == logging.DEBUG
    for name in NOISY_LOGGERS:
        assert logging.getLogger(name).level == logging.WARNING


def test_configure_logging_falls_back_on_unknown_level():
    configure_logging("not-a-level")

    assert logging.getLogger().level == logging.INFO
