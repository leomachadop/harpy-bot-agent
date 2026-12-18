from __future__ import annotations

import json

import httpx
import pytest

from worker.hermes import HermesClient, HermesError, extract_reply_text

API_KEY = "admin-key-0123456789abcdef"


def _make_client(handler, **kwargs):
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    client = HermesClient(
        base_url="http://hermes:8642/p/admin",
        api_key=API_KEY,
        transport=transport,
        **kwargs,
    )
    return client, recorded


def _completion(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "choices": [
                {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
        },
    )


def test_chat_posts_openai_payload_with_session_headers():
    client, recorded = _make_client(lambda _r: _completion("Hello from Hermes"))

    reply = client.chat(
        text="Oi, tudo bem?",
        session_id="harpy-admin-123",
        session_key="harpy-admin-123",
    )

    assert reply == "Hello from Hermes"
    assert len(recorded) == 1
    request = recorded[0]
    assert request.method == "POST"
    assert str(request.url) == "http://hermes:8642/p/admin/v1/chat/completions"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["x-hermes-session-id"] == "harpy-admin-123"
    assert request.headers["x-hermes-session-key"] == "harpy-admin-123"
    assert json.loads(request.content) == {
        "model": "hermes-agent",
        "messages": [{"role": "user", "content": "Oi, tudo bem?"}],
        "stream": False,
    }


def test_chat_prepends_optional_context_block():
    client, recorded = _make_client(lambda _r: _completion("Hello"))

    client.chat(
        text="Oi",
        session_id="s",
        session_key="k",
        context="[HarpyBot request context]\nworkspace: /workspaces/123",
    )

    body = json.loads(recorded[0].content)
    assert body["messages"] == [
        {
            "role": "user",
            "content": "[HarpyBot request context]\nworkspace: /workspaces/123\n\nOi",
        }
    ]


def test_chat_uses_trailing_slash_base_and_custom_alias():
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return _completion("ok")

    client = HermesClient(
        base_url="http://hermes:8642/p/casa/",
        api_key="casa-key",
        model_alias="hermes-agent",
        transport=httpx.MockTransport(handler),
    )
    client.chat(text="hi", session_id="harpy-casa-1", session_key="harpy-casa-household")

    assert str(recorded[0].url) == "http://hermes:8642/p/casa/v1/chat/completions"


def test_non_200_raises_error_with_status_only():
    client, _ = _make_client(
        lambda _r: httpx.Response(500, text="internal traceback with " + API_KEY)
    )

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert excinfo.value.status_code == 500
    assert "500" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)
    assert "traceback" not in str(excinfo.value)


def test_unauthorized_and_conflict_statuses_are_preserved():
    for status in (401, 404, 409, 429):
        client, _ = _make_client(lambda _r, s=status: httpx.Response(s, json={"error": {}}))
        with pytest.raises(HermesError) as excinfo:
            client.chat(text="hi", session_id="s", session_key="k")
        assert excinfo.value.status_code == status


def test_empty_choices_raise_empty_response():
    client, _ = _make_client(lambda _r: httpx.Response(200, json={"choices": []}))

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "empty" in str(excinfo.value)


def test_whitespace_only_content_raises_empty_response():
    client, _ = _make_client(lambda _r: _completion("   \n "))

    with pytest.raises(HermesError):
        client.chat(text="hi", session_id="s", session_key="k")


def test_invalid_json_raises_safe_error():
    client, _ = _make_client(lambda _r: httpx.Response(200, text="not json"))

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "JSON" in str(excinfo.value)


def test_timeout_raises_safe_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out " + str(request.url), request=request)

    client, _ = _make_client(handler)

    with pytest.raises(HermesError) as excinfo:
        client.chat(text="hi", session_id="s", session_key="k")

    assert "timed out" in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)


def test_connection_error_raises_safe_error():
    def handler(request: httpx.Request) -> httpx.Response:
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
