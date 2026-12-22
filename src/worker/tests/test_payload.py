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


# --- Optional reply_to context ---


def test_reply_to_defaults_to_none_when_absent():
    message = parse_payload(json.dumps(make_payload()))

    assert message.reply_to is None


def test_parses_reply_to_bot_message_with_media():
    payload = make_payload(
        reply_to={
            "message_id": 321,
            "from_is_bot": True,
            "source": "caption",
            "text": "Resumo longo",
            "media": "[documento: harpy-admin-20261221-120000.md]",
        }
    )

    message = parse_payload(json.dumps(payload))

    assert message.reply_to is not None
    assert message.reply_to.message_id == 321
    assert message.reply_to.from_is_bot is True
    assert message.reply_to.source == "caption"
    assert message.reply_to.text == "Resumo longo"
    assert message.reply_to.media == "[documento: harpy-admin-20261221-120000.md]"


def test_parses_reply_to_quote_and_media_only_contexts():
    quoted = parse_payload(
        json.dumps(
            make_payload(
                reply_to={
                    "message_id": 10,
                    "from_is_bot": False,
                    "source": "quote",
                    "text": "trecho selecionado",
                }
            )
        )
    )
    media_only = parse_payload(
        json.dumps(
            make_payload(
                reply_to={
                    "message_id": 11,
                    "from_is_bot": False,
                    "source": "media",
                    "text": "",
                    "media": "[foto]",
                }
            )
        )
    )

    assert quoted.reply_to is not None and quoted.reply_to.source == "quote"
    assert quoted.reply_to.media is None
    assert media_only.reply_to is not None
    assert media_only.reply_to.source == "media"
    assert media_only.reply_to.text == ""
    assert media_only.reply_to.media == "[foto]"


def test_reply_to_text_is_truncated_defensively_to_800_characters():
    payload = make_payload(
        reply_to={
            "message_id": 12,
            "from_is_bot": True,
            "source": "text",
            "text": "x" * 1000,
        }
    )

    message = parse_payload(json.dumps(payload))

    assert message.reply_to is not None
    assert len(message.reply_to.text) == 800
    assert message.reply_to.text.endswith("…")


@pytest.mark.parametrize(
    "reply_to",
    [
        "not-an-object",
        123,
        [],
        {"message_id": 1, "from_is_bot": False, "source": "text"},
        {"message_id": 0, "from_is_bot": False, "source": "text", "text": "oi"},
        {"message_id": True, "from_is_bot": False, "source": "text", "text": "oi"},
        {"message_id": "1", "from_is_bot": False, "source": "text", "text": "oi"},
        {"message_id": 1, "from_is_bot": "yes", "source": "text", "text": "oi"},
        {"message_id": 1, "from_is_bot": False, "source": "external", "text": "oi"},
        {"message_id": 1, "from_is_bot": False, "source": "text", "text": 42},
        {"message_id": 1, "from_is_bot": False, "source": "text", "text": "   "},
        {"message_id": 1, "from_is_bot": False, "source": "media", "text": ""},
        {
            "message_id": 1,
            "from_is_bot": False,
            "source": "photo",
            "text": "oi",
            "media": "   ",
        },
        {
            "message_id": 1,
            "from_is_bot": False,
            "source": "text",
            "text": "oi",
            "media": 123,
        },
    ],
)
def test_malformed_reply_to_is_ignored_without_discarding_message(reply_to):
    message = parse_payload(json.dumps(make_payload(text="mensagem válida", reply_to=reply_to)))

    assert message.reply_to is None
    assert message.text == "mensagem válida"


def test_reply_to_from_is_bot_defaults_to_false_when_omitted():
    message = parse_payload(
        json.dumps(
            make_payload(
                reply_to={"message_id": 13, "source": "text", "text": "texto citado"}
            )
        )
    )

    assert message.reply_to is not None
    assert message.reply_to.from_is_bot is False


def test_reply_to_ignores_nested_fields():
    message = parse_payload(
        json.dumps(
            make_payload(
                reply_to={
                    "message_id": 14,
                    "from_is_bot": False,
                    "source": "text",
                    "text": "resposta direta",
                    "reply_to": {
                        "message_id": 9,
                        "from_is_bot": True,
                        "source": "text",
                        "text": "mensagem aninhada",
                    },
                }
            )
        )
    )

    assert message.reply_to is not None
    assert message.reply_to.message_id == 14
    assert message.reply_to.text == "resposta direta"


def test_payload_parses_optional_document_category_and_extension():
    payload = make_payload(
        text="",
        attachments=[
            {
                "kind": "document",
                "file_id": "doc-pdf-1",
                "file_name": "Statement.PDF",
                "mime_type": "application/pdf",
                "file_size": 4096,
                "category": "office",
                "extension": "PDF",
            }
        ],
    )
    message = parse_payload(json.dumps(payload))
    attachment = message.attachments[0]
    assert attachment.kind == "document"
    assert attachment.category == "office"
    assert attachment.extension == ".pdf"


@pytest.mark.parametrize(
    "extra",
    [
        {"category": "video"},
        {"category": 123},
        {"extension": ""},
        {"extension": "../pdf"},
        {"extension": 42},
        {"extension": "waytoolongextension"},
    ],
)
def test_payload_rejects_invalid_attachment_category_or_extension(extra):
    payload = make_payload(
        text="",
        attachments=[{"kind": "document", "file_id": "doc-1", **extra}],
    )
    with pytest.raises(PayloadError) as excinfo:
        parse_payload(json.dumps(payload))
    assert excinfo.value.reason == "invalid_attachments"
