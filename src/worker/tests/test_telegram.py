from __future__ import annotations

import json
import logging

import httpx
import pytest

from worker.logging_setup import configure_logging
from worker.telegram import (
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TelegramClient,
    TelegramError,
    split_message,
    utf16_length,
)

BOT_TOKEN = "123456:TELEGRAM-SECRET-TOKEN"


def _make_client(handler, *, sleeps=None, **kwargs):
    recorded: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    client = TelegramClient(
        BOT_TOKEN,
        api_base="https://telegram.test",
        transport=transport,
        sleep=(sleeps.append if sleeps is not None else (lambda _: None)),
        **kwargs,
    )
    return client, recorded


def _ok(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True, "result": {}})


def test_utf16_length_counts_surrogate_pairs_as_two():
    assert utf16_length("abc") == 3
    assert utf16_length("😀") == 2
    assert utf16_length("a😀b") == 4


def test_split_message_returns_short_text_unchanged():
    assert split_message("hello") == ["hello"]
    assert split_message("") == []
    assert split_message("x" * TELEGRAM_MAX_MESSAGE_LENGTH) == [
        "x" * TELEGRAM_MAX_MESSAGE_LENGTH
    ]


def test_split_message_limit_must_be_sane():
    with pytest.raises(ValueError):
        split_message("abc", limit=1)


def test_split_message_prefers_newline_boundaries():
    paragraph = "a" * 50
    text = "\n".join([paragraph] * 6)

    chunks = split_message(text, limit=110)

    assert len(chunks) > 1
    assert all(utf16_length(chunk) <= 110 for chunk in chunks)
    assert all(chunk.strip() for chunk in chunks)
    assert all(chunk.startswith("a" * 50) for chunk in chunks)


def test_split_message_prefers_spaces_when_no_newline():
    words = " ".join(["word"] * 40)

    chunks = split_message(words, limit=60)

    assert len(chunks) > 1
    assert all(utf16_length(chunk) <= 60 for chunk in chunks)
    assert all(not chunk.startswith(" ") and not chunk.endswith(" ") for chunk in chunks)
    assert " ".join(chunks) == words


def test_split_message_hard_cuts_a_single_long_word():
    text = "z" * 100

    chunks = split_message(text, limit=30)

    assert [len(chunk) for chunk in chunks] == [30, 30, 30, 10]


def test_split_message_never_splits_emoji_and_respects_utf16_limit():
    emoji = "😀"
    text = emoji * 3000  # 6000 UTF-16 code units

    chunks = split_message(text, limit=TELEGRAM_MAX_MESSAGE_LENGTH)

    assert len(chunks) == 2
    assert all(utf16_length(chunk) <= TELEGRAM_MAX_MESSAGE_LENGTH for chunk in chunks)
    assert "".join(chunks) == text
    assert all(chunk.count(emoji) > 0 for chunk in chunks)


def test_split_message_preserves_all_non_whitespace_content():
    text = "\n".join(f"line {i} " + "content " * 30 for i in range(25))

    chunks = split_message(text, limit=500)

    assert len(chunks) > 1
    assert all(utf16_length(chunk) <= 500 for chunk in chunks)
    strip = lambda value: "".join(value.split())
    assert strip("".join(chunks)) == strip(text)


def test_send_chat_action_posts_typing():
    client, recorded = _make_client(_ok)

    client.send_chat_action(42, "typing")

    assert len(recorded) == 1
    request = recorded[0]
    assert request.method == "POST"
    assert str(request.url) == f"https://telegram.test/bot{BOT_TOKEN}/sendChatAction"
    assert json.loads(request.content) == {"chat_id": 42, "action": "typing"}


def test_send_message_sends_single_chunk_without_waiting():
    sleeps: list[float] = []
    client, recorded = _make_client(_ok, sleeps=sleeps, send_interval_seconds=1.0)

    sent = client.send_message(99, "hello there")

    assert sent == 1
    assert sleeps == []
    assert str(recorded[0].url) == f"https://telegram.test/bot{BOT_TOKEN}/sendMessage"
    assert json.loads(recorded[0].content) == {
        "chat_id": 99,
        "text": "hello there",
        "link_preview_options": {"is_disabled": True},
    }


def test_send_message_splits_and_paces_chunks():
    sleeps: list[float] = []
    client, recorded = _make_client(_ok, sleeps=sleeps, send_interval_seconds=1.5)
    text = "\n".join(["paragraph " * 60] * 8)

    sent = client.send_message(7, text)

    assert sent == len(recorded) > 1
    assert sleeps == [1.5] * (sent - 1)
    sent_texts = [json.loads(request.content)["text"] for request in recorded]
    assert all(utf16_length(chunk) <= TELEGRAM_MAX_MESSAGE_LENGTH for chunk in sent_texts)
    assert sent_texts == split_message(text)


def test_send_message_rejects_empty_text():
    client, recorded = _make_client(_ok)

    with pytest.raises(TelegramError):
        client.send_message(1, "")

    assert recorded == []


def test_retries_after_429_using_retry_after():
    responses = iter(
        [
            httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 2}}),
            httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}),
        ]
    )
    sleeps: list[float] = []
    client, recorded = _make_client(lambda _r: next(responses), sleeps=sleeps, max_retries=3)

    client.send_message(5, "hi")

    assert len(recorded) == 2
    assert sleeps == [2.0]


def test_429_exhausts_retries_and_raises_with_status():
    sleeps: list[float] = []
    client, recorded = _make_client(
        lambda _r: httpx.Response(429, json={"ok": False, "parameters": {"retry_after": 1}}),
        sleeps=sleeps,
        max_retries=1,
    )

    with pytest.raises(TelegramError) as excinfo:
        client.send_chat_action(5)

    assert excinfo.value.status_code == 429
    assert BOT_TOKEN not in str(excinfo.value)
    assert len(recorded) == 2
    assert sleeps == [1.0]


def test_non_200_raises_without_leaking_body_or_token():
    client, _ = _make_client(
        lambda _r: httpx.Response(500, json={"ok": False, "description": "internal-secret-detail"})
    )

    with pytest.raises(TelegramError) as excinfo:
        client.send_message(1, "hi")

    assert excinfo.value.status_code == 500
    assert "internal-secret-detail" not in str(excinfo.value)
    assert BOT_TOKEN not in str(excinfo.value)


def test_ok_false_with_http_200_raises():
    client, _ = _make_client(lambda _r: httpx.Response(200, json={"ok": False}))

    with pytest.raises(TelegramError) as excinfo:
        client.send_message(1, "hi")

    assert excinfo.value.status_code == 200


def test_timeout_raises_safe_error():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out talking to " + str(request.url), request=request)

    client, _ = _make_client(handler)

    with pytest.raises(TelegramError) as excinfo:
        client.send_message(1, "hi")

    assert BOT_TOKEN not in str(excinfo.value)
    assert "timed out" in str(excinfo.value)


def test_invalid_json_response_raises():
    client, _ = _make_client(lambda _r: httpx.Response(200, text="<html>oops</html>"))

    with pytest.raises(TelegramError):
        client.send_message(1, "hi")


def test_token_is_never_logged(caplog):
    configure_logging("DEBUG")
    client, _ = _make_client(_ok)

    with caplog.at_level(logging.DEBUG):
        client.send_chat_action(1)
        client.send_message(1, "hello")

    assert BOT_TOKEN not in caplog.text


def test_send_message_includes_message_thread_id_only_when_set():
    client, recorded = _make_client(_ok)

    client.send_message(-100999, "hello", message_thread_id=42)
    client.send_message(-100999, "general")

    first = json.loads(recorded[0].content)
    second = json.loads(recorded[1].content)
    assert first == {
        "chat_id": -100999,
        "text": "hello",
        "link_preview_options": {"is_disabled": True},
        "message_thread_id": 42,
    }
    assert second == {
        "chat_id": -100999,
        "text": "general",
        "link_preview_options": {"is_disabled": True},
    }


def test_send_chat_action_includes_message_thread_id_only_when_set():
    client, recorded = _make_client(_ok)

    client.send_chat_action(-100999, "typing", message_thread_id=42)
    client.send_chat_action(-100999, "typing")

    assert json.loads(recorded[0].content) == {
        "chat_id": -100999,
        "action": "typing",
        "message_thread_id": 42,
    }
    assert json.loads(recorded[1].content) == {"chat_id": -100999, "action": "typing"}


def test_split_topic_reply_keeps_message_thread_id_on_every_chunk():
    client, recorded = _make_client(_ok, send_interval_seconds=0)
    text = "\n".join(["paragraph " * 60] * 8)

    sent = client.send_message(-100999, text, message_thread_id=42)

    assert sent == len(recorded) > 1
    assert all(
        json.loads(request.content)["message_thread_id"] == 42 for request in recorded
    )


@pytest.mark.parametrize("thread_id", [0, -1, True, "42", 1.5])
def test_invalid_message_thread_id_is_rejected_before_http(thread_id):
    client, recorded = _make_client(_ok)

    with pytest.raises(ValueError):
        client.send_message(-100999, "hello", message_thread_id=thread_id)
    with pytest.raises(ValueError):
        client.send_chat_action(-100999, "typing", message_thread_id=thread_id)

    assert recorded == []


def test_create_forum_topic_posts_and_returns_thread_id():
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        return httpx.Response(
            200, json={"ok": True, "result": {"message_thread_id": 42, "name": "Financeiro"}}
        )

    client, _ = _make_client(handler)

    thread_id = client.create_forum_topic(-100999, "Financeiro")

    assert thread_id == 42
    assert str(recorded[0].url) == f"https://telegram.test/bot{BOT_TOKEN}/createForumTopic"
    assert json.loads(recorded[0].content) == {"chat_id": -100999, "name": "Financeiro"}


@pytest.mark.parametrize(
    "result", [{}, {"message_thread_id": "42"}, {"message_thread_id": 0}, {"message_thread_id": True}, None]
)
def test_create_forum_topic_rejects_invalid_response(result):
    client, _ = _make_client(lambda _r: httpx.Response(200, json={"ok": True, "result": result}))

    with pytest.raises(TelegramError):
        client.create_forum_topic(-100999, "Financeiro")


def test_create_forum_topic_http_error_does_not_leak_token_or_body():
    client, _ = _make_client(
        lambda _r: httpx.Response(400, json={"ok": False, "description": "Bad Request: secret-detail"})
    )

    with pytest.raises(TelegramError) as excinfo:
        client.create_forum_topic(-100999, "Financeiro")

    assert excinfo.value.status_code == 400
    assert "secret-detail" not in str(excinfo.value)
    assert BOT_TOKEN not in str(excinfo.value)


@pytest.mark.parametrize("name", ["", "   ", "a\nb", "x" * 129, None])
def test_create_forum_topic_rejects_invalid_names(name):
    client, recorded = _make_client(_ok)

    with pytest.raises(ValueError):
        client.create_forum_topic(-100999, name)

    assert recorded == []
