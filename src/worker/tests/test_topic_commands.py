from __future__ import annotations

import pytest

from worker.topic_commands import (
    USAGE_TEXT,
    NewTopicRequest,
    TopicCommandError,
    is_newtopic_command,
    parse_newtopic_command,
)


@pytest.mark.parametrize(
    "text",
    [
        "/newtopic",
        "/newtopic role=finance",
        "   /newtopic role=finance name=Financeiro",
        "/newtopic@harpy_leo_bot role=finance",
        "/newtopic@harpy_leo_bot",
    ],
)
def test_is_newtopic_command_accepts_command_and_bot_mention(text):
    assert is_newtopic_command(text) is True


@pytest.mark.parametrize(
    "text",
    ["", "/new", "/reset", "/newtopic2 role=x", "hello /newtopic role=x", "/newtopics role=x", None],
)
def test_is_newtopic_command_rejects_other_texts(text):
    assert is_newtopic_command(text) is False


def test_parse_minimal_command_uses_defaults():
    request = parse_newtopic_command("/newtopic role=finance")

    assert request == NewTopicRequest(
        role="finance", name="finance", tools=(), can_notify=False
    )


def test_parse_all_options_in_any_order_with_multiword_name():
    request = parse_newtopic_command(
        "/newtopic notify=on name=Minhas Finanças tools=ask_channel, web, ask_channel role=fin"
    )

    assert request == NewTopicRequest(
        role="fin",
        name="Minhas Finanças",
        tools=("ask_channel", "web"),
        can_notify=True,
    )


def test_parse_accepts_bot_mention_and_notify_falsey_values():
    request = parse_newtopic_command("/newtopic@harpy_leo_bot role=agenda notify=off")

    assert request.role == "agenda"
    assert request.can_notify is False


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("/newtopic", "missing_options"),
        ("/newtopic   ", "missing_options"),
        ("/newtopic finance", "missing_options"),
        ("/newtopic prefix role=finance", "invalid_syntax"),
        ("/newtopic role=", "missing_role"),
        ("/newtopic name=Agenda", "missing_role"),
        ("/newtopic role=bad role", "invalid_role"),
        ("/newtopic role=finance name=", "invalid_name"),
        ("/newtopic role=finance name=a\nb", "invalid_name"),
        ("/newtopic role=finance tools=a,,b", "invalid_tools"),
        ("/newtopic role=finance tools=bad tool", "invalid_tools"),
        ("/newtopic role=finance notify=maybe", "invalid_notify"),
        ("/newtopic role=finance color=blue", "unknown_option"),
        ("/newtopic role=finance role=agenda", "duplicate_option"),
    ],
)
def test_parse_rejects_invalid_commands_with_reason_codes(text, reason):
    with pytest.raises(TopicCommandError) as excinfo:
        parse_newtopic_command(text)

    assert excinfo.value.reason == reason
    assert str(excinfo.value) == reason


def test_parse_error_never_echoes_raw_text():
    secret = "very-private-token-value"
    with pytest.raises(TopicCommandError) as excinfo:
        parse_newtopic_command(f"/newtopic role={secret} extra")

    assert secret not in str(excinfo.value)


def test_usage_text_documents_every_option():
    for option in ("role=", "name=", "tools=", "notify="):
        assert option in USAGE_TEXT
