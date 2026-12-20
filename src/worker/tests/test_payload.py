from __future__ import annotations

import json

import pytest

from worker.payload import IncomingMessage, PayloadError, parse_payload
from worker.tests.conftest import make_payload


def test_parses_valid_v1_payload():
    payload = make_payload(
        profile="casa",
        chat_id=-1001234567890,
        chat_type="supergroup",
        from_id=42,
        message_id=7,
        text="olá casa",
        raw_update={"update_id": 1},
    )

    message = parse_payload(json.dumps(payload))

    assert isinstance(message, IncomingMessage)
    assert message.profile == "casa"
    assert message.chat_id == -1001234567890
    assert message.chat_type == "supergroup"
    assert message.from_id == 42
    assert message.message_id == 7
    assert message.text == "olá casa"
    assert message.raw_update == {"update_id": 1}
    assert message.telegram_user_id == "42"


def test_parses_partner_profile_and_explicit_telegram_user_id():
    message = parse_payload(
        json.dumps(make_payload(profile="partner", telegram_user_id="User123"))
    )
    assert message.profile == "partner"
    assert message.telegram_user_id == "User123"


def test_derives_telegram_user_id_from_from_id():
    message = parse_payload(json.dumps(make_payload(profile="partner", from_id=987654321)))
    assert message.profile == "partner"
    assert message.telegram_user_id == "987654321"


@pytest.mark.parametrize(
    "value",
    ["../evil", "12/34", "12\\34", "..", "user-1", "user.1", "a b", "", "-5", True, 1.5, []],
)
def test_rejects_unsafe_telegram_user_id(value):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(telegram_user_id=value)))
    assert excinfo.value.reason == "invalid_telegram_user_id"


def test_accepts_bytes_body():
    message = parse_payload(json.dumps(make_payload(profile="guest")).encode("utf-8"))
    assert message.profile == "guest"


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (None, "empty_body"),
        ("", "empty_body"),
        ("   ", "empty_body"),
        ("{not json", "invalid_json"),
        ("[]", "payload_not_object"),
        ('"text"', "payload_not_object"),
        (b"\xff\xfe", "invalid_json"),
    ],
)
def test_rejects_malformed_bodies(body, reason):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(body)
    assert excinfo.value.reason == reason


@pytest.mark.parametrize("version", [2, 0, "1", None, True, 1.0])
def test_rejects_unsupported_version(version):
    payload = make_payload()
    if version is None:
        payload.pop("v")
    else:
        payload["v"] = version

    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(payload))
    assert excinfo.value.reason == "unsupported_version"


@pytest.mark.parametrize("profile", ["root", "Admin", "", None, 1])
def test_rejects_unknown_profile(profile):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(profile=profile)))
    assert excinfo.value.reason == "unknown_profile"


@pytest.mark.parametrize("chat_type", ["channel", "PRIVATE", "", None])
def test_rejects_invalid_chat_type(chat_type):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(chat_type=chat_type)))
    assert excinfo.value.reason == "invalid_chat_type"


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("chat_id", "123", "invalid_chat_id"),
        ("chat_id", None, "invalid_chat_id"),
        ("chat_id", True, "invalid_chat_id"),
        ("from_id", 1.5, "invalid_from_id"),
        ("from_id", False, "invalid_from_id"),
        ("message_id", "abc", "invalid_message_id"),
        ("message_id", None, "invalid_message_id"),
    ],
)
def test_rejects_invalid_integer_fields(field, value, reason):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(**{field: value})))
    assert excinfo.value.reason == reason


@pytest.mark.parametrize("text", ["", "   ", None, 123, ["a"]])
def test_rejects_invalid_text(text):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(text=text)))
    assert excinfo.value.reason == "invalid_text"


@pytest.mark.parametrize("raw_update", [None, [], "{}"])
def test_rejects_invalid_raw_update(raw_update):
    payload = make_payload(raw_update=raw_update)
    if raw_update is None:
        payload.pop("raw_update")
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(payload))
    assert excinfo.value.reason == "invalid_raw_update"


def test_error_message_never_contains_user_text():
    secret_text = "my very private instruction"
    payload = make_payload(text=secret_text, chat_id="bad")

    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(payload))

    assert secret_text not in str(excinfo.value)
    assert "bad" not in str(excinfo.value)


def test_message_thread_id_defaults_to_none():
    message = parse_payload(json.dumps(make_payload()))

    assert message.message_thread_id is None


def test_parses_optional_message_thread_id():
    message = parse_payload(json.dumps(make_payload(message_thread_id=42)))

    assert message.message_thread_id == 42


def test_explicit_null_message_thread_id_is_treated_as_absent():
    message = parse_payload(json.dumps(make_payload(message_thread_id=None)))

    assert message.message_thread_id is None


@pytest.mark.parametrize("value", [0, -1, "42", True, False, 1.5, [], {}])
def test_rejects_invalid_message_thread_id(value):
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(message_thread_id=value)))

    assert excinfo.value.reason == "invalid_message_thread_id"
    assert str(excinfo.value) == "invalid_message_thread_id"


def test_payload_accepts_image_attachment_with_empty_text():
    payload = make_payload(
        text="",
        attachments=[
            {
                "kind": "photo",
                "file_id": "photo-1",
                "file_unique_id": "uniq-1",
                "width": 1280,
                "height": 960,
                "file_size": 190000,
            }
        ],
    )

    message = parse_payload(json.dumps(payload))

    assert message.text == ""
    assert len(message.attachments) == 1
    attachment = message.attachments[0]
    assert attachment.kind == "photo"
    assert attachment.file_id == "photo-1"
    assert attachment.width == 1280
    assert attachment.height == 960
    assert attachment.file_size == 190000


def test_payload_parses_document_attachment_metadata():
    payload = make_payload(
        text="sem compressão",
        attachments=[
            {
                "kind": "document",
                "file_id": "doc-1",
                "file_unique_id": "uniq-2",
                "file_name": "IMG_0001.JPG",
                "mime_type": "image/jpeg",
                "file_size": 1234567,
            }
        ],
    )

    message = parse_payload(json.dumps(payload))

    assert message.text == "sem compressão"
    attachment = message.attachments[0]
    assert attachment.kind == "document"
    assert attachment.file_name == "IMG_0001.JPG"
    assert attachment.mime_type == "image/jpeg"


@pytest.mark.parametrize(
    "attachments",
    [
        "not-a-list",
        [{"kind": "sticker", "file_id": "f1"}],
        [{"kind": "photo"}],
        [{"kind": "photo", "file_id": ""}],
        [{"kind": "photo", "file_id": "f1", "width": -1}],
        [{"kind": "photo", "file_id": "f1", "file_size": True}],
        ["not-a-dict"],
        [{"kind": "photo", "file_id": f"f{i}"} for i in range(11)],
    ],
)
def test_payload_rejects_invalid_attachments(attachments):
    payload = make_payload(text="", attachments=attachments)

    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(payload))

    assert excinfo.value.reason == "invalid_attachments"


def test_payload_with_attachments_still_rejects_blank_text_when_attachments_missing():
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(make_payload(text="  ")))
    assert excinfo.value.reason == "invalid_text"
