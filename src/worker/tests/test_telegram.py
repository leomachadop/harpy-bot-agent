from __future__ import annotations

import base64
import email
import json
import logging

import httpx
import pytest

from worker.logging_setup import configure_logging
from worker.telegram import (
    INVALID_EMBEDDED_IMAGE_TEXT,
    TELEGRAM_MAX_CAPTION_LENGTH,
    TELEGRAM_MAX_MESSAGE_LENGTH,
    TELEGRAM_MAX_PHOTO_BYTES,
    TelegramClient,
    TelegramError,
    parse_media_directives,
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


def _parse_multipart(request: httpx.Request) -> tuple[dict[str, str], dict[str, tuple[str, str, bytes]]]:
    content_type = request.headers["content-type"]
    raw = (
        b"Content-Type: " + content_type.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n"
        + request.content
    )
    message = email.message_from_bytes(raw)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, str, bytes]] = {}
    for part in message.get_payload():
        name = part.get_param("name", header="content-disposition")
        payload = part.get_payload(decode=True)
        filename = part.get_filename()
        if filename:
            files[name] = (filename, part.get_content_type(), payload)
        else:
            fields[name] = payload.decode("utf-8")
    return fields, files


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


# ── MEDIA: directives and media delivery ─────────────────────────────────────


def test_parse_media_directives_extracts_single_and_multiple_media():
    reply = (
        "Here are the files:\n"
        "MEDIA:/workspaces/123/pic.png\n"
        "MEDIA:https://cdn.example.test/photo.jpg\n"
        "Done."
    )

    text, media = parse_media_directives(reply)

    assert text == "Here are the files:\nDone."
    assert media == ["/workspaces/123/pic.png", "https://cdn.example.test/photo.jpg"]


@pytest.mark.parametrize(
    "reply",
    [
        "plain reply without directives",
        "mention MEDIA:/tmp/inline.png in the middle of a line",
        "",
    ],
)
def test_parse_media_directives_leaves_plain_text_unchanged(reply):
    text, media = parse_media_directives(reply)

    assert text == reply
    assert media == []


def test_parse_media_directives_handles_media_only_and_whitespace():
    text, media = parse_media_directives("  MEDIA: /workspaces/a.webp  \n\n")

    assert text == ""
    assert media == ["/workspaces/a.webp"]


def test_media_constants_match_telegram_limits():
    assert TELEGRAM_MAX_CAPTION_LENGTH == 1024
    assert TELEGRAM_MAX_PHOTO_BYTES == 10 * 1024 * 1024


def test_single_local_photo_with_short_text_is_sent_with_caption(tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    client, recorded = _make_client(_ok)

    sent = client.send_message(
        -100999,
        f"Look at this!\nMEDIA:{photo}",
        message_thread_id=42,
    )

    assert sent == 1
    assert len(recorded) == 1
    request = recorded[0]
    assert str(request.url) == f"https://telegram.test/bot{BOT_TOKEN}/sendPhoto"
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    fields, files = _parse_multipart(request)
    assert fields == {
        "chat_id": "-100999",
        "message_thread_id": "42",
        "caption": "Look at this!",
    }
    assert files["photo"] == ("photo.png", "image/png", b"\x89PNG\r\n\x1a\nfake")


@pytest.mark.parametrize("suffix", [".jpg", ".jpeg", ".webp"])
def test_local_image_extensions_are_sent_as_photo(tmp_path, suffix):
    photo = tmp_path / f"pic{suffix}"
    photo.write_bytes(b"image-bytes")
    client, recorded = _make_client(_ok)

    client.send_message(7, f"MEDIA:{photo}")

    assert len(recorded) == 1
    assert recorded[0].url.path.endswith("/sendPhoto")
    _fields, files = _parse_multipart(recorded[0])
    assert files["photo"][0] == f"pic{suffix}"


def test_long_text_with_single_photo_is_split_from_photo(tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(b"png")
    client, recorded = _make_client(_ok, send_interval_seconds=0)
    body = "x" * (TELEGRAM_MAX_CAPTION_LENGTH + 1)

    sent = client.send_message(
        -100999,
        f"{body}\nMEDIA:{photo}",
        message_thread_id=42,
    )

    assert sent == 2
    assert len(recorded) == 2
    text_payload = json.loads(recorded[0].content)
    assert str(recorded[0].url).endswith("/sendMessage")
    assert text_payload == {
        "chat_id": -100999,
        "text": body,
        "link_preview_options": {"is_disabled": True},
        "message_thread_id": 42,
    }
    assert str(recorded[1].url).endswith("/sendPhoto")
    fields, files = _parse_multipart(recorded[1])
    assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
    assert files["photo"][0] == "photo.png"


def test_multiple_media_sends_text_then_each_photo_without_caption(tmp_path):
    first = tmp_path / "first.png"
    second = tmp_path / "second.jpg"
    first.write_bytes(b"one")
    second.write_bytes(b"two")
    client, recorded = _make_client(_ok, send_interval_seconds=0)

    sent = client.send_message(
        -100999,
        f"Two pictures\nMEDIA:{first}\nMEDIA:{second}",
        message_thread_id=42,
    )

    assert sent == 3
    assert len(recorded) == 3
    assert json.loads(recorded[0].content)["text"] == "Two pictures"
    assert json.loads(recorded[0].content)["message_thread_id"] == 42
    for request in recorded[1:]:
        assert str(request.url).endswith("/sendPhoto")
        fields, _files = _parse_multipart(request)
        assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
        assert "caption" not in fields


def test_non_image_file_is_sent_as_document(tmp_path):
    document = tmp_path / "report.pdf"
    document.write_bytes(b"%PDF-1.4 fake")
    client, recorded = _make_client(_ok, send_interval_seconds=0)

    client.send_message(-100999, f"Report\nMEDIA:{document}", message_thread_id=42)

    assert len(recorded) == 2
    assert json.loads(recorded[0].content)["text"] == "Report"
    request = recorded[1]
    assert str(request.url).endswith("/sendDocument")
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    fields, files = _parse_multipart(request)
    assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
    assert files["document"][0] == "report.pdf"
    assert files["document"][2] == b"%PDF-1.4 fake"


def test_oversized_image_is_sent_as_document(tmp_path, monkeypatch):
    photo = tmp_path / "huge.png"
    photo.write_bytes(b"12345")
    monkeypatch.setattr("worker.telegram.TELEGRAM_MAX_PHOTO_BYTES", 4)
    client, recorded = _make_client(_ok)

    client.send_message(7, f"MEDIA:{photo}")

    assert len(recorded) == 1
    request = recorded[0]
    assert str(request.url).endswith("/sendDocument")
    _fields, files = _parse_multipart(request)
    assert files["document"][0] == "huge.png"


def test_remote_image_url_is_sent_via_json_photo_with_caption():
    client, recorded = _make_client(_ok)

    received = client.send_message(
        -100999,
        "Remote image\nMEDIA:https://cdn.example.test/pic.jpg?size=large",
        message_thread_id=42,
    )

    assert received == 1
    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendPhoto")
    assert json.loads(recorded[0].content) == {
        "chat_id": -100999,
        "message_thread_id": 42,
        "caption": "Remote image",
        "photo": "https://cdn.example.test/pic.jpg?size=large",
    }


def test_remote_non_image_url_is_sent_as_document_after_text():
    client, recorded = _make_client(_ok)

    client.send_message(
        -100999,
        "File\nMEDIA:https://cdn.example.test/archive.zip",
        message_thread_id=42,
    )

    assert len(recorded) == 2
    assert json.loads(recorded[0].content)["text"] == "File"
    assert str(recorded[1].url).endswith("/sendDocument")
    assert json.loads(recorded[1].content) == {
        "chat_id": -100999,
        "message_thread_id": 42,
        "document": "https://cdn.example.test/archive.zip",
    }


def test_missing_local_media_falls_back_to_text(tmp_path):
    missing = tmp_path / "does-not-exist.png"
    client, recorded = _make_client(_ok)

    client.send_message(
        -100999,
        f"Here it is\nMEDIA:{missing}",
        message_thread_id=42,
    )

    assert len(recorded) == 1
    request = recorded[0]
    assert str(request.url).endswith("/sendMessage")
    assert json.loads(request.content) == {
        "chat_id": -100999,
        "text": f"Here it is\nMEDIA:{missing}",
        "link_preview_options": {"is_disabled": True},
        "message_thread_id": 42,
    }


def test_media_only_with_missing_file_falls_back_to_directive_text(tmp_path):
    missing = tmp_path / "missing.jpg"
    client, recorded = _make_client(_ok)

    client.send_message(9, f"MEDIA:{missing}")

    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendMessage")
    assert json.loads(recorded[0].content)["text"] == f"MEDIA:{missing}"


def test_media_only_with_existing_photo_sends_photo_without_caption(tmp_path):
    photo = tmp_path / "only.webp"
    photo.write_bytes(b"webp")
    client, recorded = _make_client(_ok)

    client.send_message(-100999, f"MEDIA:{photo}", message_thread_id=42)

    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendPhoto")
    fields, files = _parse_multipart(recorded[0])
    assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
    assert files["photo"] == ("only.webp", "image/webp", b"webp")


def test_invalid_thread_id_with_media_is_rejected_before_http(tmp_path):
    photo = tmp_path / "pic.png"
    photo.write_bytes(b"png")
    client, recorded = _make_client(_ok)

    with pytest.raises(ValueError):
        client.send_message(-100999, f"MEDIA:{photo}", message_thread_id=0)

    assert recorded == []


def test_text_without_media_keeps_original_send_message_behavior():
    client, recorded = _make_client(_ok)

    sent = client.send_message(99, "plain text")

    assert sent == 1
    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendMessage")
    assert json.loads(recorded[0].content) == {
        "chat_id": 99,
        "text": "plain text",
        "link_preview_options": {"is_disabled": True},
    }


# ── Inline base64 images ─────────────────────────────────────────────────────


def test_parse_media_directives_extracts_inline_and_media_data_images():
    png = base64.b64encode(b"\x89PNG\r\n\x1a\nfake").decode("ascii")
    jpg = base64.b64encode(b"\xff\xd8\xff\xe0fake").decode("ascii")
    png_uri = f"data:image/png;base64,{png}"
    jpg_uri = f"data:image/jpg;base64,{jpg}"
    reply = (
        "Here are the pictures:\n"
        f"![image]({png_uri})\n"
        f"MEDIA:{jpg_uri}\n"
        "Done."
    )

    text, media = parse_media_directives(reply)

    assert text == "Here are the pictures:\nDone."
    assert media == [png_uri, jpg_uri]


def test_single_inline_base64_image_is_sent_as_photo_with_caption():
    raw = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
    encoded = base64.b64encode(raw).decode("ascii")
    wrapped = encoded[:8] + "\n" + encoded[8:12] + " " + encoded[12:]
    client, recorded = _make_client(_ok)

    sent = client.send_message(
        -100999,
        f"Look at this!\n![image](data:image/jpeg;base64,{wrapped})",
        message_thread_id=42,
    )

    assert sent == 1
    assert len(recorded) == 1
    request = recorded[0]
    assert str(request.url) == f"https://telegram.test/bot{BOT_TOKEN}/sendPhoto"
    assert request.headers["content-type"].startswith("multipart/form-data; boundary=")
    fields, files = _parse_multipart(request)
    assert fields == {
        "chat_id": "-100999",
        "message_thread_id": "42",
        "caption": "Look at this!",
    }
    assert files["photo"] == ("image.jpg", "image/jpeg", raw)
    assert encoded.encode() not in request.content


def test_multiple_inline_base64_images_send_text_then_each_photo():
    png_raw = b"\x89PNG\r\n\x1a\nfirst"
    webp_raw = b"RIFF....WEBPsecond"
    png = base64.b64encode(png_raw).decode("ascii")
    webp = base64.b64encode(webp_raw).decode("ascii")
    client, recorded = _make_client(_ok, send_interval_seconds=0)

    sent = client.send_message(
        -100999,
        "Two pictures\n"
        f"![first](data:image/png;base64,{png})\n"
        f"![second](data:image/webp;base64,{webp})",
        message_thread_id=42,
    )

    assert sent == 3
    assert len(recorded) == 3
    text_payload = json.loads(recorded[0].content)
    assert str(recorded[0].url).endswith("/sendMessage")
    assert text_payload["text"] == "Two pictures"
    assert text_payload["message_thread_id"] == 42
    expected = [
        ("image.png", "image/png", png_raw),
        ("image.webp", "image/webp", webp_raw),
    ]
    for request, (filename, mime_type, raw) in zip(recorded[1:], expected):
        assert str(request.url).endswith("/sendPhoto")
        fields, files = _parse_multipart(request)
        assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
        assert "caption" not in fields
        assert files["photo"] == (filename, mime_type, raw)


def test_invalid_base64_image_is_replaced_by_short_notice_without_leaking(caplog):
    blob = "data:image/png;base64,!!!not-valid-base64!!!"
    client, recorded = _make_client(_ok)

    with caplog.at_level(logging.WARNING):
        sent = client.send_message(
            -100999,
            f"Broken picture\n![image]({blob})",
            message_thread_id=42,
        )

    assert sent == 1
    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendMessage")
    payload = json.loads(recorded[0].content)
    assert payload["message_thread_id"] == 42
    assert payload["text"] == f"Broken picture\n{INVALID_EMBEDDED_IMAGE_TEXT}"
    assert "not-valid-base64" not in payload["text"]
    assert "base64" not in payload["text"]
    assert "embedded_image_invalid" in caplog.text
    assert "not-valid-base64" not in caplog.text


def test_invalid_media_data_uri_is_replaced_by_short_notice_without_leaking(caplog):
    blob = "data:image/png;base64,AAAA%%%%"
    client, recorded = _make_client(_ok)

    with caplog.at_level(logging.WARNING):
        sent = client.send_message(-100999, f"MEDIA:{blob}", message_thread_id=42)

    assert sent == 1
    assert len(recorded) == 1
    assert str(recorded[0].url).endswith("/sendMessage")
    payload = json.loads(recorded[0].content)
    assert payload["text"] == INVALID_EMBEDDED_IMAGE_TEXT
    assert "AAAA" not in payload["text"]
    assert "embedded_image_invalid" in caplog.text


def test_oversized_inline_base64_image_is_sent_as_document(monkeypatch):
    raw = b"\x89PNG\r\n\x1a\noversized"
    encoded = base64.b64encode(raw).decode("ascii")
    monkeypatch.setattr("worker.telegram.TELEGRAM_MAX_PHOTO_BYTES", len(raw) - 1)
    client, recorded = _make_client(_ok)

    sent = client.send_message(
        -100999,
        f"Big picture\n![image](data:image/png;base64,{encoded})",
        message_thread_id=42,
    )

    assert sent == 2
    assert str(recorded[0].url).endswith("/sendMessage")
    assert json.loads(recorded[0].content)["text"] == "Big picture"
    assert str(recorded[1].url).endswith("/sendDocument")
    fields, files = _parse_multipart(recorded[1])
    assert fields == {"chat_id": "-100999", "message_thread_id": "42"}
    assert files["document"] == ("image.png", "image/png", raw)


def test_media_doc_directive_sends_local_file_as_document(tmp_path):
    photo = tmp_path / "original.jpg"
    photo.write_bytes(b"\xff\xd8jpeg-bytes")
    client, recorded = _make_client(_ok, send_interval_seconds=0)

    sent = client.send_message(-100999, f"segue original\nMEDIA_DOC:{photo}")

    assert sent == 2
    assert len(recorded) == 2
    assert str(recorded[0].url).endswith("/sendMessage")
    assert str(recorded[1].url).endswith("/sendDocument")
    _fields, files = _parse_multipart(recorded[1])
    assert files["document"] == ("original.jpg", "image/jpeg", b"\xff\xd8jpeg-bytes")


def test_media_doc_directive_with_remote_url_uses_json_document():
    client, recorded = _make_client(_ok, send_interval_seconds=0)

    sent = client.send_message(7, "MEDIA_DOC:https://example.com/original.jpg")

    assert sent == 1
    assert recorded[0].url.path.endswith("/sendDocument")
    assert json.loads(recorded[0].content) == {
        "chat_id": 7,
        "document": "https://example.com/original.jpg",
    }


def test_parse_media_directives_accepts_media_doc_lines():
    text, media = parse_media_directives("oi\nMEDIA_DOC:/workspaces/x/original.jpg")

    assert text == "oi"
    assert media == ["/workspaces/x/original.jpg"]


def test_get_file_returns_metadata():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/bot{BOT_TOKEN}/getFile"
        return httpx.Response(
            200,
            json={
                "ok": True,
                "result": {
                    "file_id": "f1",
                    "file_path": "photos/file_1.jpg",
                    "file_size": 3,
                },
            },
        )

    client, recorded = _make_client(handler)

    info = client.get_file("f1")

    assert info["file_path"] == "photos/file_1.jpg"
    assert json.loads(recorded[0].content) == {"file_id": "f1"}
    assert str(recorded[0].url) == f"https://telegram.test/bot{BOT_TOKEN}/getFile"


def test_download_file_writes_raw_bytes(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/file/bot{BOT_TOKEN}/photos/file_1.jpg"
        return httpx.Response(200, content=b"abc123")

    client, _recorded = _make_client(handler)
    destination = tmp_path / "out.jpg"

    size = client.download_file("photos/file_1.jpg", destination)

    assert size == 6
    assert destination.read_bytes() == b"abc123"


def test_download_file_rejects_files_over_limit(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 32)

    client, _recorded = _make_client(handler)

    with pytest.raises(TelegramError):
        client.download_file("photos/file_1.jpg", tmp_path / "out.jpg", max_bytes=16)


def test_download_file_rejects_path_traversal(tmp_path):
    client, _recorded = _make_client(_ok)

    with pytest.raises(TelegramError):
        client.download_file("../secret", tmp_path / "out.jpg")
