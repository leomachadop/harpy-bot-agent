from __future__ import annotations

import json

import httpx
import pytest

from worker.hermes import (
    HermesClient,
    HermesError,
    HermesRunCancelled,
    extract_reply_text,
    is_hermes_command,
)

API_KEY = "admin-key-0123456789abcdef"
RUN_ID = "run_test_123"


def _make_client(handler, **kwargs):
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request, len(recorded))

    transport = httpx.MockTransport(wrapped)
    kwargs.setdefault("poll_interval_seconds", 0.0)
    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key=API_KEY,
        transport=transport,
        **kwargs,
    )
    return client, recorded


def _accepted(run_id: str = RUN_ID) -> httpx.Response:
    return httpx.Response(
        202, json={"run_id": run_id, "status": "started", "replayed": False}
    )


def _run_status(status: str, **extra) -> httpx.Response:
    return httpx.Response(
        200, json={"run_id": RUN_ID, "status": status, **extra}
    )


def _completed(output: str) -> httpx.Response:
    return _run_status("completed", output=output, completed=True)


def _sequence(*responses: httpx.Response):
    queue = list(responses)

    def handler(_request: httpx.Request, _count: int) -> httpx.Response:
        return queue.pop(0)

    return handler


def test_chat_starts_run_polls_status_and_returns_output():
    handler = _sequence(_accepted(), _run_status("running"), _completed("Hello from Hermes"))
    client, recorded = _make_client(handler)

    reply = client.chat(
        text="Oi, tudo bem?",
        session_id="harpy-admin-123",
        session_key="harpy-admin-123",
    )

    assert reply == "Hello from Hermes"
    assert len(recorded) == 3
    start = recorded[0]
    assert start.method == "POST"
    assert str(start.url) == "http://hermes:8642/p/admin/v1/runs"
    assert start.headers["authorization"] == f"Bearer {API_KEY}"
    assert start.headers["x-hermes-session-key"] == "harpy-admin-123"
    assert json.loads(start.content) == {
        "model": "hermes-agent",
        "input": "Oi, tudo bem?",
        "session_id": "harpy-admin-123",
    }
    for poll in recorded[1:]:
        assert poll.method == "GET"
        assert str(poll.url) == f"http://hermes:8642/p/admin/v1/runs/{RUN_ID}"
        assert poll.headers["authorization"] == f"Bearer {API_KEY}"


def test_chat_prepends_optional_context_block():
    client, recorded = _make_client(_sequence(_accepted(), _completed("Hello")))

    client.chat(
        text="Oi",
        session_id="s",
        session_key="k",
        context="[HarpyBot request context]\nworkspace: /workspaces/123",
    )

    body = json.loads(recorded[0].content)
    assert body["input"] == (
        "[HarpyBot request context]\nworkspace: /workspaces/123\n\nOi"
    )


def test_chat_uses_trailing_slash_base_and_custom_alias():
    recorded: list[httpx.Request] = []
    responses = [_accepted(), _completed("ok")]

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return responses.pop(0)

    client = HermesClient(
        base_url="http://hermes:8642/p/casa/",
        api_key="casa-key",
        model_alias="custom-model",
        transport=httpx.MockTransport(handler),
        poll_interval_seconds=0.0,
    )
    client.chat(text="hi", session_id="harpy-casa-1", session_key="harpy-casa-household")

    assert str(recorded[0].url) == "http://hermes:8642/p/casa/v1/runs"
    assert json.loads(recorded[0].content)["model"] == "custom-model"
    assert str(recorded[1].url) == f"http://hermes:8642/p/casa/v1/runs/{RUN_ID}"


def test_media_directives_are_returned_untouched():
    output = "Here is the file\nMEDIA:/opt/data/report.png\nMEDIA_DOC:/opt/data/archive.zip"
    client, _ = _make_client(_sequence(_accepted(), _completed(output)))

    assert (
        client.chat(text="hi", session_id="s", session_key="k")
        == output
    )


def test_non_200_start_raises_error_with_status_only():
    client, _ = _make_client(
        lambda _r, _n: httpx.Response(500, text="internal traceback with " + API_KEY)
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert excinfo.value.status_code == 500
    assert "500" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert "traceback" not in str(excinfo.value)


def test_unauthorized_and_conflict_statuses_are_preserved():
    for status in (401, 404, 409, 429):
        client, _ = _make_client(
            lambda _r, _n, s=status: httpx.Response(s, json={"error": {}})
        )
        with pytest.raises(HermesError) as excinfo:
            client.chat(text="hi", session_id="s", session_key="k")
        assert excinfo.value.status_code == status


def test_409_unknown_execution_exposes_only_safe_error_code():
    client, _ = _make_client(
        lambda _r, _n: httpx.Response(
            409,
            json={
                "error": {
                    "message": "sensitive body text " + API_KEY,
                    "type": "invalid_request_error",
                    "param": None,
                    "code": "unknown_execution",
                }
            },
        )
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert excinfo.value.status_code == 409
    assert excinfo.value.error_code == "unknown_execution"
    assert "409" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert "sensitive body" not in str(excinfo.value)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(409, text="not json"),
        httpx.Response(409, json={}),
        httpx.Response(409, json={"error": "not a dict"}),
        httpx.Response(409, json={"error": {"message": "no code"}}),
        httpx.Response(409, json={"error": {"code": "bad code with spaces"}}),
        httpx.Response(409, json={"error": {"code": 123}}),
        httpx.Response(409, json=[1, 2, 3]),
    ],
)
def test_error_code_is_none_when_missing_or_invalid(response):
    client, _ = _make_client(lambda _r, _n: response)

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert excinfo.value.status_code == 409
    assert excinfo.value.error_code is None


def test_poll_non_200_preserves_status_and_error_code():
    client, _ = _make_client(
        _sequence(
            _accepted(),
            httpx.Response(404, json={"error": {"code": "run_not_found"}}),
        )
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert excinfo.value.status_code == 404
    assert excinfo.value.error_code == "run_not_found"


@pytest.mark.parametrize("status", ["cancelled", "interrupted"])
def test_cancelled_or_interrupted_run_raises_run_cancelled(status):
    client, _ = _make_client(
        _sequence(_accepted(), _run_status(status, interrupted=True, completed=False))
    )

    with pytest.raises(HermesRunCancelled):
        client.chat(text="hi", session_id="s", session_key="k")


def test_failed_run_raises_safe_error():
    client, _ = _make_client(
        _sequence(_accepted(), _run_status("failed", error="secret body " + API_KEY))
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "failed" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert "secret body" not in str(excinfo.value)


def test_on_run_started_receives_handle_and_can_request_stop():
    responses = [
        _accepted("run_stop_me"),
        httpx.Response(200, json={"run_id": "run_stop_me", "status": "stopping"}),
        _run_status("running"),
        _run_status("cancelled", interrupted=True, completed=False),
    ]
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return responses.pop(0)

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key=API_KEY,
        transport=httpx.MockTransport(handler),
        poll_interval_seconds=0.0,
    )
    handles = []
    stop_results = []

    def on_started(handle):
        handles.append(handle)
        stop_results.append(handle.request_stop())

    with pytest.raises(HermesRunCancelled):
        client.chat(
            text="long task",
            session_id="s",
            session_key="k",
            on_run_started=on_started,
        )

    assert len(handles) == 1
    assert handles[0].run_id == "run_stop_me"
    assert stop_results == [True]
    stop_request = recorded[1]
    assert stop_request.method == "POST"
    assert str(stop_request.url) == "http://hermes:8642/p/admin/v1/runs/run_stop_me/stop"
    assert stop_request.headers["authorization"] == f"Bearer {API_KEY}"


def test_wait_timeout_calls_stop_best_effort_and_raises_safe_error():
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.method == "POST" and str(request.url).endswith("/v1/runs"):
            return _accepted("run_slow")
        if request.method == "POST" and str(request.url).endswith("/stop"):
            return httpx.Response(200, json={"run_id": "run_slow", "status": "stopping"})
        return _run_status("running")

    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key=API_KEY,
        transport=httpx.MockTransport(handler),
        poll_interval_seconds=0.001,
        timeout_seconds=0.02,
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "timed out" in str(excinfo.value)
    stop_requests = [
        r for r in recorded if r.method == "POST" and str(r.url).endswith("/stop")
    ]
    assert len(stop_requests) == 1
    assert str(stop_requests[0].url).endswith("/v1/runs/run_slow/stop")


@pytest.mark.parametrize("status_code", [200, 202, 404, 409])
def test_stop_run_treats_accepted_and_finished_as_success(status_code):
    client, recorded = _make_client(lambda _r, _n: httpx.Response(status_code, json={}))

    client.stop_run("run_x")

    assert recorded[0].method == "POST"
    assert str(recorded[0].url) == "http://hermes:8642/p/admin/v1/runs/run_x/stop"


def test_stop_run_server_error_raises_safe_error():
    client, _ = _make_client(
        lambda _r, _n: httpx.Response(500, text="traceback " + API_KEY)
    )

    with pytest.raises(HermesError) as excinfo:
        client.stop_run("run_x")

    assert excinfo.value.status_code == 500
    assert API_KEY not in str(excinfo.value)
    assert "traceback" not in str(excinfo.value)


def test_request_stop_returns_false_on_transport_failure():
    def handler(request: httpx.Request, _count: int) -> httpx.Response:
        raise httpx.ConnectError("refused " + str(request.url), request=request)

    client, _ = _make_client(handler)
    from worker.hermes import HermesRunHandle

    handle = HermesRunHandle(client, "run_x")

    assert handle.request_stop() is False


def test_missing_or_invalid_run_id_raises_invalid_run_response():
    for body in ({"status": "started"}, {"run_id": ""}, {"run_id": 123}, ["run"]):
        client, _ = _make_client(
            lambda _r, _n, b=body: httpx.Response(202, json=b)
        )
        with pytest.raises(HermesError) as excinfo:
            client.chat(text="hi", session_id="s", session_key="k")
        assert "invalid" in str(excinfo.value)


def test_fork_session_posts_to_profile_fork_endpoint():
    client, recorded = _make_client(
        lambda _r, _n: httpx.Response(201, json={"object": "hermes.session"})
    )

    client.fork_session(
        source_session_id="harpy-admin-123", new_session_id="harpy-admin-123-r1"
    )

    assert len(recorded) == 1
    request = recorded[0]
    assert request.method == "POST"
    assert (
        str(request.url)
        == "http://hermes:8642/p/admin/api/sessions/harpy-admin-123/fork"
    )
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert json.loads(request.content) == {"session_id": "harpy-admin-123-r1"}


def test_fork_session_error_is_safe_and_preserves_error_code():
    responses = [
        httpx.Response(409, json={"error": {"code": "unknown_execution"}}),
        httpx.Response(500, text="internal traceback with " + API_KEY),
    ]
    client, _ = _make_client(lambda _r, _n: responses.pop(0))

    with pytest.raises(HermesError) as conflict:
        client.fork_session(source_session_id="s", new_session_id="n")
    assert conflict.value.status_code == 409
    assert conflict.value.error_code == "unknown_execution"

    with pytest.raises(HermesError) as failure:
        client.fork_session(source_session_id="s", new_session_id="n")
    assert failure.value.status_code == 500
    assert API_KEY not in str(failure.value)
    assert "traceback" not in str(failure.value)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/reset", True),
        ("/discard", True),
        ("/new", True),
        ("/reset now", True),
        ("  /discard", True),
        ("/reset@harpy_bot", True),
        ("hello", False),
        ("please /reset", False),
        ("/usr/local/bin/tool", False),
        ("/", False),
        ("", False),
    ],
)
def test_is_hermes_command_detection(text, expected):
    assert is_hermes_command(text) is expected


def test_empty_output_raises_empty_response():
    client, _ = _make_client(_sequence(_accepted(), _completed("")))

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "empty" in str(excinfo.value)


def test_whitespace_only_output_raises_empty_response():
    client, _ = _make_client(_sequence(_accepted(), _completed("   \n ")))

    with pytest.raises(HermesError):
        client.chat(text="hi", session_id="s", session_key="k")


@pytest.mark.parametrize(
    "responses",
    [
        [httpx.Response(202, text="not json")],
        [_accepted(), httpx.Response(200, text="not json")],
        [_accepted(), httpx.Response(200, json=["not", "object"])],
        [_accepted(), httpx.Response(200, json={"status": 123})],
    ],
)
def test_invalid_json_or_shape_raises_safe_error(responses):
    queue = list(responses)
    client, _ = _make_client(lambda _r, _n: queue.pop(0))

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert API_KEY not in str(excinfo.value)


def test_timeout_raises_safe_error():
    def handler(request: httpx.Request, _count: int) -> httpx.Response:
        raise httpx.ReadTimeout("timed out " + str(request.url), request=request)

    client, _ = _make_client(handler)

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "timed out" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)


def test_connection_error_raises_safe_error():
    def handler(request: httpx.Request, _count: int) -> httpx.Response:
        raise httpx.ConnectError("refused " + str(request.url), request=request)

    client, _ = _make_client(handler)

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "ConnectError" in str(excinfo.value)
    assert "refused" not in str(excinfo.value)


def test_extract_reply_text_supports_string_and_parts():
    assert extract_reply_text({"choices": [{"message": {"content": "  hi  "}}]}) == "hi"
    assert (
        extract_reply_text(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "part one "},
                                {"type": "image", "text": "ignored"},
                                {"type": "output_text", "text": "part two"},
                            ]
                        }
                    }
                ]
            }
        )
        == "part one part two"
    )
    assert extract_reply_text({}) == ""
    assert extract_reply_text(None) == ""
    assert extract_reply_text({"choices": [None]}) == ""
    assert extract_reply_text({"choices": [{"message": {"content": None}}]}) == ""
