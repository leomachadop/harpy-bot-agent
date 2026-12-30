from __future__ import annotations

import json
import logging

import pytest

from worker.topics import (
    DEFAULT_ROLE,
    TopicConfig,
    TopicConfigError,
    TopicRegistry,
    TopicWriteError,
    build_context_with_topic,
    format_topic_context,
    parse_topics,
    topic_to_dict,
)

CHAT_ID = -1001234567890


def _entry(**overrides):
    entry = {
        "chat_id": CHAT_ID,
        "message_thread_id": 42,
        "name": "Financeiro",
        "role": "finance",
        "tools": ["web", "memory"],
        "can_notify": True,
    }
    entry.update(overrides)
    return entry


def _write_topics(root, profile, payload):
    path = root / profile / "topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps({"version": 1, "topics": payload})
    path.write_text(text, encoding="utf-8")
    return path


def test_path_for_uses_profile_directory_under_workspaces_root(tmp_path):
    registry = TopicRegistry(tmp_path)

    assert registry.path_for("casa") == tmp_path / "casa" / "topics.json"
    assert registry.path_for("admin") == tmp_path / "admin" / "topics.json"


@pytest.mark.parametrize("profile", ["root", "../escape", "", "casa/../admin"])
def test_unknown_profile_is_rejected(tmp_path, profile):
    registry = TopicRegistry(tmp_path)

    with pytest.raises(ValueError):
        registry.resolve(profile, CHAT_ID, 42)


def test_missing_topics_file_returns_none(tmp_path):
    registry = TopicRegistry(tmp_path)

    assert registry.resolve("casa", CHAT_ID, 42) is None


def test_non_topic_message_returns_none_without_reading_file(tmp_path, caplog):
    _write_topics(tmp_path, "casa", "{not-json")
    registry = TopicRegistry(tmp_path)

    with caplog.at_level(logging.WARNING, logger="worker.topics"):
        assert registry.resolve("casa", CHAT_ID, None) is None

    assert caplog.text == ""


def test_listed_topic_is_resolved_with_all_fields(tmp_path):
    _write_topics(tmp_path, "casa", [_entry(owner_user_id=111)])
    registry = TopicRegistry(tmp_path)

    topic = registry.resolve("casa", CHAT_ID, 42)

    assert topic == TopicConfig(
        chat_id=CHAT_ID,
        message_thread_id=42,
        role="finance",
        tools=("web", "memory"),
        can_notify=True,
        name="Financeiro",
        owner_user_id="111",
    )


def test_unlisted_topic_returns_unassigned_defaults(tmp_path):
    _write_topics(tmp_path, "casa", [_entry()])
    registry = TopicRegistry(tmp_path)

    topic = registry.resolve("casa", CHAT_ID, 999)

    assert topic == TopicConfig(
        chat_id=CHAT_ID,
        message_thread_id=999,
        role=DEFAULT_ROLE,
        tools=(),
        can_notify=False,
    )
    assert registry.resolve("casa", CHAT_ID + 1, 42).role == DEFAULT_ROLE


def test_topic_is_scoped_by_chat_id_and_thread_id(tmp_path):
    _write_topics(tmp_path, "admin", [_entry(chat_id=-100111), _entry(chat_id=-100222, role="home")])
    registry = TopicRegistry(tmp_path)

    assert registry.resolve("admin", -100111, 42).role == "finance"
    assert registry.resolve("admin", -100222, 42).role == "home"
    assert registry.resolve("admin", -100333, 42).role == DEFAULT_ROLE


def test_optional_fields_default_when_omitted(tmp_path):
    _write_topics(
        tmp_path,
        "casa",
        [{"chat_id": CHAT_ID, "message_thread_id": 5, "role": "general"}],
    )
    registry = TopicRegistry(tmp_path)

    topic = registry.resolve("casa", CHAT_ID, 5)

    assert topic.name == ""
    assert topic.tools == ()
    assert topic.can_notify is False
    assert topic.owner_user_id is None


def test_profile_files_are_independent(tmp_path):
    _write_topics(tmp_path, "admin", [_entry(role="admin-role")])
    _write_topics(tmp_path, "casa", [_entry(role="casa-role")])
    registry = TopicRegistry(tmp_path)

    assert registry.resolve("admin", CHAT_ID, 42).role == "admin-role"
    assert registry.resolve("casa", CHAT_ID, 42).role == "casa-role"


def test_registry_reloads_when_file_changes(tmp_path):
    path = _write_topics(tmp_path, "casa", [_entry(role="finance")])
    registry = TopicRegistry(tmp_path)
    assert registry.resolve("casa", CHAT_ID, 42).role == "finance"

    path.write_text(
        json.dumps(
            {"version": 1, "topics": [_entry(role="finance_v2", tools=["web"], can_notify=False)]}
        ),
        encoding="utf-8",
    )

    topic = registry.resolve("casa", CHAT_ID, 42)
    assert topic.role == "finance_v2"
    assert topic.tools == ("web",)
    assert topic.can_notify is False


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("not-json", "invalid_json"),
        ("[]", "topics_not_object"),
        ('{"version": 2, "topics": []}', "unsupported_version"),
        ('{"version": true, "topics": []}', "unsupported_version"),
        ('{"version": 1, "topics": {}}', "invalid_topics"),
        ('{"version": 1}', "invalid_topics"),
        (json.dumps({"version": 1, "topics": ["x"]}), "invalid_topic"),
        (json.dumps({"version": 1, "topics": [_entry(chat_id="x")]}), "invalid_chat_id"),
        (json.dumps({"version": 1, "topics": [_entry(chat_id=True)]}), "invalid_chat_id"),
        (
            json.dumps({"version": 1, "topics": [_entry(message_thread_id=0)]}),
            "invalid_message_thread_id",
        ),
        (
            json.dumps({"version": 1, "topics": [_entry(message_thread_id="42")]}),
            "invalid_message_thread_id",
        ),
        (json.dumps({"version": 1, "topics": [_entry(role="bad role")]}), "invalid_role"),
        (json.dumps({"version": 1, "topics": [_entry(role=None)]}), "invalid_role"),
        (json.dumps({"version": 1, "topics": [_entry(name="a\nb")]}), "invalid_name"),
        (json.dumps({"version": 1, "topics": [_entry(tools="web")]}), "invalid_tools"),
        (json.dumps({"version": 1, "topics": [_entry(tools=["web", 1])]}), "invalid_tools"),
        (json.dumps({"version": 1, "topics": [_entry(tools=["web/../x"])]}), "invalid_tools"),
        (json.dumps({"version": 1, "topics": [_entry(can_notify="yes")]}), "invalid_can_notify"),
        (
            json.dumps({"version": 1, "topics": [_entry(owner_user_id="../escape")]}),
            "invalid_owner_user_id",
        ),
        (json.dumps({"version": 1, "topics": [_entry(), _entry()]}), "duplicate_topic"),
    ],
)
def test_parse_topics_rejects_invalid_content_with_reason_codes(raw, reason):
    with pytest.raises(TopicConfigError) as excinfo:
        parse_topics(raw)

    assert excinfo.value.reason == reason


def test_invalid_file_fails_closed_to_unassigned_and_logs_safe_reason(tmp_path, caplog):
    secret_marker = "secret-marker-value"
    _write_topics(
        tmp_path,
        "casa",
        json.dumps({"version": 1, "topics": [_entry(role=secret_marker + " bad")]}),
    )
    registry = TopicRegistry(tmp_path)

    with caplog.at_level(logging.WARNING, logger="worker.topics"):
        topic = registry.resolve("casa", CHAT_ID, 42)

    assert topic.role == DEFAULT_ROLE
    assert topic.tools == ()
    assert topic.can_notify is False
    assert "topics_config_invalid" in caplog.text
    assert "profile=casa" in caplog.text
    assert "reason=invalid_role" in caplog.text
    assert secret_marker not in caplog.text
    assert str(CHAT_ID) not in caplog.text


def test_invalid_file_is_logged_once_while_unchanged(tmp_path, caplog):
    _write_topics(tmp_path, "casa", "{not-json")
    registry = TopicRegistry(tmp_path)

    with caplog.at_level(logging.WARNING, logger="worker.topics"):
        registry.resolve("casa", CHAT_ID, 42)
        registry.resolve("casa", CHAT_ID, 43)

    assert caplog.text.count("topics_config_invalid") == 1


def test_removed_file_returns_to_legacy_behavior(tmp_path, caplog):
    path = _write_topics(tmp_path, "casa", "{not-json")
    registry = TopicRegistry(tmp_path)
    with caplog.at_level(logging.WARNING, logger="worker.topics"):
        assert registry.resolve("casa", CHAT_ID, 42).role == DEFAULT_ROLE

    path.unlink()

    assert registry.resolve("casa", CHAT_ID, 42) is None


def test_duplicate_tools_are_deduplicated_preserving_order():
    index = parse_topics(
        json.dumps({"version": 1, "topics": [_entry(tools=["web", "memory", "web"])]})
    )

    assert index[(CHAT_ID, 42)].tools == ("web", "memory")


def test_format_topic_context_includes_permissions_and_owner():
    topic = TopicConfig(
        chat_id=-100999,
        message_thread_id=42,
        role="finance",
        tools=("web", "memory"),
        can_notify=True,
        name="Financeiro",
        owner_user_id="111",
    )

    text = format_topic_context(topic)

    assert text == "\n".join(
        [
            "chat_id: -100999",
            "message_thread_id: 42",
            "topic_name: Financeiro",
            "topic_role: finance",
            "topic_tools: web, memory",
            "topic_can_notify: true",
            "topic_owner_user_id: 111",
        ]
    )


def test_format_topic_context_for_unassigned_defaults():
    topic = TopicConfig(chat_id=-100999, message_thread_id=9, role=DEFAULT_ROLE)

    text = format_topic_context(topic)

    assert text == "\n".join(
        [
            "chat_id: -100999",
            "message_thread_id: 9",
            "topic_role: unassigned",
            "topic_tools: none",
            "topic_can_notify: false",
        ]
    )


def test_build_context_with_topic_injects_lines_inside_context_block():
    block = "\n".join(
        [
            "[HarpyBot request context]",
            "profile: casa",
            "telegram_user_id: 555",
            "workspace: /workspaces/555",
            "[/HarpyBot request context]",
        ]
    )
    topic = TopicConfig(
        chat_id=-100999,
        message_thread_id=42,
        role="finance",
        tools=("web",),
        can_notify=False,
    )

    merged = build_context_with_topic(block, topic)

    assert merged.startswith("[HarpyBot request context]\nprofile: casa\n")
    assert merged.endswith("topic_can_notify: false\n[/HarpyBot request context]")
    assert merged.count("[/HarpyBot request context]") == 1
    assert merged.index("topic_role: finance") < merged.index("[/HarpyBot request context]")


def test_build_context_with_topic_returns_block_unchanged_without_topic():
    block = "[HarpyBot request context]\nprofile: admin\n[/HarpyBot request context]"

    assert build_context_with_topic(block, None) == block


# --- Phase 2: channel lookup, registration and context extras ---


def _write_raw(root, profile, text):
    path = root / profile / "topics.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_find_channel_matches_role_or_name_case_insensitively(tmp_path):
    _write_topics(
        tmp_path,
        "admin",
        [
            _entry(message_thread_id=42, role="finance", name="Finanças"),
            _entry(message_thread_id=43, role="agenda", name="Agenda"),
        ],
    )
    registry = TopicRegistry(tmp_path)

    assert registry.find_channel("admin", "finance").message_thread_id == 42
    assert registry.find_channel("admin", "  FINANCE ").message_thread_id == 42
    assert registry.find_channel("admin", "finanças").message_thread_id == 42
    assert registry.find_channel("admin", "Agenda").message_thread_id == 43
    assert registry.find_channel("admin", "missing") is None
    assert registry.find_channel("admin", "") is None


def test_find_channel_missing_file_and_ambiguous_alias(tmp_path):
    registry = TopicRegistry(tmp_path)
    assert registry.find_channel("admin", "finance") is None

    _write_topics(
        tmp_path,
        "admin",
        [
            _entry(message_thread_id=42, role="finance", name="Money"),
            _entry(message_thread_id=43, role="money", name="Other"),
        ],
    )
    with pytest.raises(TopicConfigError) as excinfo:
        registry.find_channel("admin", "money")
    assert excinfo.value.reason == "ambiguous_channel"


def test_find_channel_unknown_profile_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        TopicRegistry(tmp_path).find_channel("root", "finance")


def test_list_topics_returns_entries_or_empty(tmp_path):
    registry = TopicRegistry(tmp_path)
    assert registry.list_topics("admin") == []

    _write_topics(
        tmp_path,
        "admin",
        [_entry(), _entry(message_thread_id=43, role="agenda", name="Agenda")],
    )

    assert {topic.message_thread_id for topic in registry.list_topics("admin")} == {42, 43}


def test_topic_to_dict_round_trips_through_parse_topics():
    topic = TopicConfig(
        chat_id=CHAT_ID,
        message_thread_id=42,
        role="finance",
        tools=("web",),
        can_notify=True,
        name="Financeiro",
        owner_user_id="111",
    )

    index = parse_topics(json.dumps({"version": 1, "topics": [topic_to_dict(topic)]}))

    assert index[(CHAT_ID, 42)] == topic


def test_register_topic_creates_file_and_directory_atomically(tmp_path):
    registry = TopicRegistry(tmp_path)
    topic = TopicConfig(
        chat_id=CHAT_ID,
        message_thread_id=42,
        role="finance",
        tools=("ask_channel",),
        can_notify=True,
        name="Financeiro",
        owner_user_id="111",
    )

    registry.register_topic("admin", topic)

    path = tmp_path / "admin" / "topics.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored == {"version": 1, "topics": [topic_to_dict(topic)]}
    assert registry.resolve("admin", CHAT_ID, 42) == topic
    assert registry.find_channel("admin", "finance") == topic
    assert not list(path.parent.glob("*.tmp"))
    assert not list(path.parent.glob(".*.tmp"))


def test_register_topic_appends_to_existing_file_preserving_entries(tmp_path):
    path = _write_topics(
        tmp_path, "admin", [_entry(role="finance", name="Financas", owner_user_id="111")]
    )
    registry = TopicRegistry(tmp_path)
    existing = registry.resolve("admin", CHAT_ID, 42)
    new_topic = TopicConfig(
        chat_id=CHAT_ID,
        message_thread_id=43,
        role="agenda",
        name="Agenda",
        tools=("ask_channel",),
        can_notify=True,
        owner_user_id="111",
    )

    registry.register_topic("admin", new_topic)

    stored = json.loads(path.read_text(encoding="utf-8"))
    assert [topic["role"] for topic in stored["topics"]] == ["finance", "agenda"]
    assert registry.resolve("admin", CHAT_ID, 42) == existing
    assert registry.resolve("admin", CHAT_ID, 43) == new_topic


def test_register_topic_keeps_unknown_entry_fields(tmp_path):
    custom = _entry(role="finance", name="Financas", owner_user_id="111")
    custom["custom_field"] = "kept"
    _write_topics(tmp_path, "admin", [custom])
    registry = TopicRegistry(tmp_path)

    registry.register_topic(
        "admin",
        TopicConfig(chat_id=CHAT_ID, message_thread_id=43, role="agenda", name="Agenda"),
    )

    stored = json.loads((tmp_path / "admin" / "topics.json").read_text(encoding="utf-8"))
    assert stored["topics"][0]["custom_field"] == "kept"
    assert len(stored["topics"]) == 2


def test_register_topic_rejects_duplicate_thread_and_aliases(tmp_path):
    path = _write_topics(
        tmp_path, "admin", [_entry(role="finance", name="Financas", owner_user_id="111")]
    )
    registry = TopicRegistry(tmp_path)
    before = path.read_text(encoding="utf-8")

    with pytest.raises(TopicWriteError) as excinfo:
        registry.register_topic(
            "admin",
            TopicConfig(
                chat_id=CHAT_ID,
                message_thread_id=42,
                role="other",
                name="Other",
                owner_user_id="111",
            ),
        )
    assert excinfo.value.reason == "duplicate_topic"

    with pytest.raises(TopicWriteError) as excinfo:
        registry.register_topic(
            "admin",
            TopicConfig(
                chat_id=CHAT_ID,
                message_thread_id=43,
                role="finance",
                name="Other2",
                owner_user_id="111",
            ),
        )
    assert excinfo.value.reason == "duplicate_alias"

    with pytest.raises(TopicWriteError) as excinfo:
        registry.register_topic(
            "admin",
            TopicConfig(
                chat_id=CHAT_ID,
                message_thread_id=43,
                role="agenda",
                name="FINANCAS",
                owner_user_id="111",
            ),
        )
    assert excinfo.value.reason == "duplicate_alias"

    assert path.read_text(encoding="utf-8") == before


def test_register_topic_refuses_to_overwrite_invalid_existing_config(tmp_path):
    path = _write_raw(tmp_path, "admin", "{not-json")
    registry = TopicRegistry(tmp_path)

    with pytest.raises(TopicWriteError) as excinfo:
        registry.register_topic(
            "admin",
            TopicConfig(
                chat_id=CHAT_ID,
                message_thread_id=42,
                role="finance",
                name="Finance",
                owner_user_id="111",
            ),
        )

    assert excinfo.value.reason == "invalid_existing_config"
    assert path.read_text(encoding="utf-8") == "{not-json"


def test_register_topic_validates_new_topic_fields(tmp_path):
    registry = TopicRegistry(tmp_path)

    with pytest.raises(TopicWriteError) as excinfo:
        registry.register_topic(
            "admin", TopicConfig(chat_id=CHAT_ID, message_thread_id=42, role="bad role", name="x")
        )

    assert excinfo.value.reason == "invalid_topic"


def test_register_topic_propagates_write_errors(tmp_path):
    blocker = tmp_path / "admin"
    blocker.write_text("not a directory", encoding="utf-8")
    registry = TopicRegistry(tmp_path)

    with pytest.raises(OSError):
        registry.register_topic(
            "admin",
            TopicConfig(chat_id=CHAT_ID, message_thread_id=42, role="finance", name="Finance"),
        )


def test_precheck_new_topic_checks_aliases_without_writing(tmp_path):
    path = _write_topics(
        tmp_path, "admin", [_entry(role="finance", name="Financas", owner_user_id="111")]
    )
    before = path.read_text(encoding="utf-8")
    registry = TopicRegistry(tmp_path)

    registry.precheck_new_topic("admin", role="agenda", name="Agenda")

    with pytest.raises(TopicWriteError) as excinfo:
        registry.precheck_new_topic("admin", role="agenda", name="financas")

    assert excinfo.value.reason == "duplicate_alias"
    assert path.read_text(encoding="utf-8") == before
    assert not path.with_name("topics.json.lock").exists()


def test_precheck_new_topic_on_missing_file_is_allowed(tmp_path):
    TopicRegistry(tmp_path).precheck_new_topic("admin", role="finance", name="Financeiro")


def test_precheck_rejects_invalid_existing_config(tmp_path):
    _write_raw(tmp_path, "admin", "[]")

    with pytest.raises(TopicWriteError) as excinfo:
        TopicRegistry(tmp_path).precheck_new_topic("admin", role="finance", name="Financeiro")

    assert excinfo.value.reason == "invalid_existing_config"


def test_build_context_with_topic_appends_extra_lines_inside_block():
    block = "\n".join(
        [
            "[HarpyBot request context]",
            "profile: admin",
            "[/HarpyBot request context]",
        ]
    )
    topic = TopicConfig(
        chat_id=-100999,
        message_thread_id=42,
        role="finance",
        tools=("ask_channel",),
        can_notify=True,
    )

    merged = build_context_with_topic(
        block, topic, extra_lines=("owner_user_id: 111", "tool_context_token: tok")
    )

    assert merged.startswith("[HarpyBot request context]\nprofile: admin\n")
    assert merged.endswith("tool_context_token: tok\n[/HarpyBot request context]")
    assert merged.index("topic_role: finance") < merged.index("owner_user_id: 111")
    assert merged.count("[/HarpyBot request context]") == 1


def test_build_context_with_topic_without_topic_still_appends_extra_lines():
    block = "[HarpyBot request context]\nprofile: admin\n[/HarpyBot request context]"

    merged = build_context_with_topic(block, None, extra_lines=("owner_user_id: 111",))

    assert merged == (
        "[HarpyBot request context]\nprofile: admin\n"
        "owner_user_id: 111\n[/HarpyBot request context]"
    )


def test_parse_topics_auto_reply_draft_defaults_false_and_validates_bool():
    raw_default = json.dumps({"version": 1, "topics": [_entry()]})
    parsed_default = parse_topics(raw_default)
    topic_default = parsed_default[(CHAT_ID, 42)]
    assert topic_default.auto_reply_draft is False
    assert "auto_reply_draft" not in topic_to_dict(topic_default)

    raw_enabled = json.dumps({"version": 1, "topics": [_entry(auto_reply_draft=True)]})
    parsed_enabled = parse_topics(raw_enabled)
    topic_enabled = parsed_enabled[(CHAT_ID, 42)]
    assert topic_enabled.auto_reply_draft is True
    assert topic_to_dict(topic_enabled)["auto_reply_draft"] is True

    raw_invalid = json.dumps({"version": 1, "topics": [_entry(auto_reply_draft="yes")]})
    with pytest.raises(TopicConfigError) as excinfo:
        parse_topics(raw_invalid)
    assert excinfo.value.reason == "invalid_auto_reply_draft"
