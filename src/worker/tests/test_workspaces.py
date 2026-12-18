from __future__ import annotations

from pathlib import Path

import pytest

from worker.workspaces import (
    WorkspaceError,
    build_prompt_with_context,
    casa_shared_workspace_dir,
    ensure_workspace,
    format_workspace_context,
    validate_telegram_user_id,
    workspace_dir_for,
)


@pytest.mark.parametrize("value", [123456789, "123456789", "User123", 0])
def test_validate_telegram_user_id_accepts_digits_and_alphanumeric(value):
    assert validate_telegram_user_id(value) == str(value)


@pytest.mark.parametrize(
    "value",
    [
        "",
        " 123",
        "123 ",
        "../evil",
        "..",
        "1/2",
        "1\\2",
        "user-1",
        "user.1",
        "user_1",
        "a b",
        "-1",
        "a;b",
        "é",
        None,
        True,
        False,
        1.5,
        [],
        {},
    ],
)
def test_validate_telegram_user_id_rejects_unsafe_values(value):
    with pytest.raises(WorkspaceError) as excinfo:
        validate_telegram_user_id(value)
    assert excinfo.value.reason == "invalid_telegram_user_id"
    if isinstance(value, str) and value:
        assert value not in str(excinfo.value)


def test_workspace_dir_is_strictly_under_root(tmp_path):
    root = tmp_path / "workspaces"
    assert workspace_dir_for("12345", workspaces_root=root) == root / "12345"
    assert casa_shared_workspace_dir(workspaces_root=root) == root / "shared" / "casa"

    with pytest.raises(WorkspaceError):
        workspace_dir_for("../outside", workspaces_root=root)


def test_ensure_workspace_creates_user_dir_and_casa_shared_dir(tmp_path):
    root = tmp_path / "workspaces"

    admin = ensure_workspace("admin", 111, workspaces_root=root)
    assert admin.telegram_user_id == "111"
    assert admin.workspace_dir == root / "111"
    assert admin.workspace_dir.is_dir()
    assert admin.shared_dir is None
    assert not (root / "shared").exists()

    casa = ensure_workspace("casa", "222", workspaces_root=root)
    assert casa.workspace_dir == root / "222"
    assert casa.workspace_dir.is_dir()
    assert casa.shared_dir == root / "shared" / "casa"
    assert casa.shared_dir.is_dir()


def test_ensure_workspace_rejects_path_traversal(tmp_path):
    root = tmp_path / "workspaces"
    with pytest.raises(WorkspaceError):
        ensure_workspace("admin", "../../etc", workspaces_root=root)
    assert not (tmp_path / "etc").exists()


def test_workspace_context_block_and_prompt(tmp_path):
    context = ensure_workspace("casa", 999, workspaces_root=tmp_path / "ws")
    block = format_workspace_context(context)

    assert block.startswith("[HarpyBot request context]")
    assert block.endswith("[/HarpyBot request context]")
    assert "profile: casa" in block
    assert "telegram_user_id: 999" in block
    assert f"workspace: {context.workspace_dir}" in block
    assert f"shared_workspace: {context.shared_dir}" in block

    prompt = build_prompt_with_context("hello there", block)
    assert prompt == f"{block}\n\nhello there"
    assert build_prompt_with_context("hello", "") == "hello"
