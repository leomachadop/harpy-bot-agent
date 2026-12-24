from __future__ import annotations

import importlib.util
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "docker" / "hermes" / "skills" / "harpy-google-extras" / "scripts" / "google_extras.py"
TEMPLATES_DIR = REPO_ROOT / "docker" / "hermes" / "templates"


@pytest.fixture()
def gext():
    spec = importlib.util.spec_from_file_location("harpy_google_extras", SCRIPT_PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _mock_people_service():
    service = MagicMock()
    people = service.people.return_value
    people.connections.return_value.list.return_value.execute.return_value = {
        "connections": [{"resourceName": "people/c1", "etag": "e1", "names": [{"displayName": "Ana Silva"}]}]
    }
    people.searchContacts.return_value.execute.return_value = {
        "results": [{"person": {"resourceName": "people/c2", "names": [{"displayName": "Beto"}]}}]
    }
    people.get.return_value.execute.return_value = {
        "resourceName": "people/c1",
        "etag": "etag-123",
        "names": [{"displayName": "Ana Silva", "givenName": "Ana", "familyName": "Silva"}],
    }
    people.createContact.return_value.execute.return_value = {
        "resourceName": "people/c99",
        "etag": "etag-new",
        "names": [{"displayName": "Maria Silva", "givenName": "Maria", "familyName": "Silva"}],
        "emailAddresses": [{"value": "maria@example.com"}],
    }
    people.updateContact.return_value.execute.return_value = {
        "resourceName": "people/c1",
        "etag": "etag-456",
        "phoneNumbers": [{"value": "+5511999990000"}],
    }
    people.deleteContact.return_value.execute.return_value = {}
    return service


def _mock_tasks_service():
    service = MagicMock()
    service.tasklists.return_value.list.return_value.execute.return_value = {
        "items": [{"id": "list-1", "title": "My Tasks", "updated": "2026-12-24T12:00:00Z"}]
    }
    tasks = service.tasks.return_value
    tasks.list.return_value.execute.return_value = {
        "items": [{"id": "t1", "title": "Pay bill", "status": "needsAction"}]
    }
    tasks.insert.return_value.execute.return_value = {
        "id": "t2", "title": "Buy coffee", "status": "needsAction", "due": "2027-01-19T12:00:00Z"
    }
    tasks.patch.return_value.execute.return_value = {
        "id": "t1", "title": "Updated", "status": "completed"
    }
    tasks.delete.return_value.execute.return_value = {}
    return service


def test_contacts_list_search_get_create_update_delete(gext, capsys):
    service = _mock_people_service()
    factory = lambda api, version: service

    gext.cmd_contacts_list(SimpleNamespace(max=10), service_factory=factory)
    data = json.loads(capsys.readouterr().out)
    assert data[0]["displayName"] == "Ana Silva"

    gext.cmd_contacts_search(SimpleNamespace(query="Beto", max=5), service_factory=factory)
    data = json.loads(capsys.readouterr().out)
    assert data[0]["resourceName"] == "people/c2"

    gext.cmd_contacts_get(SimpleNamespace(resource_name="c1"), service_factory=factory)
    data = json.loads(capsys.readouterr().out)
    assert data["resourceName"] == "people/c1"

    gext.cmd_contacts_create(
        SimpleNamespace(
            given_name="Maria",
            family_name="Silva",
            email="maria@example.com",
            phone="+5511988887777",
            organization="Acme",
            title="Engineer",
            notes="note",
        ),
        service_factory=factory,
    )
    created = json.loads(capsys.readouterr().out)
    assert created["resourceName"] == "people/c99"
    create_body = service.people.return_value.createContact.call_args.kwargs["body"]
    assert create_body["names"] == [{"givenName": "Maria", "familyName": "Silva"}]
    assert create_body["emailAddresses"] == [{"value": "maria@example.com"}]

    gext.cmd_contacts_update(
        SimpleNamespace(
            resource_name="people/c1",
            given_name=None,
            family_name=None,
            email=None,
            phone="+5511999990000",
            organization=None,
            title=None,
            notes=None,
        ),
        service_factory=factory,
    )
    capsys.readouterr()
    update_kwargs = service.people.return_value.updateContact.call_args.kwargs
    assert update_kwargs["resourceName"] == "people/c1"
    assert update_kwargs["updatePersonFields"] == "phoneNumbers"
    assert update_kwargs["body"]["etag"] == "etag-123"
    assert update_kwargs["body"]["phoneNumbers"] == [{"value": "+5511999990000"}]

    gext.cmd_contacts_delete(SimpleNamespace(resource_name="c1"), service_factory=factory)
    deleted = json.loads(capsys.readouterr().out)
    assert deleted == {"deleted": True, "resourceName": "people/c1"}


def test_contacts_create_and_update_require_at_least_one_field(gext):
    empty = SimpleNamespace(
        resource_name="people/c1",
        given_name=None,
        family_name=None,
        email=None,
        phone=None,
        organization=None,
        title=None,
        notes=None,
    )
    with pytest.raises(gext.GoogleExtrasError):
        gext.cmd_contacts_create(empty, service_factory=lambda *_: _mock_people_service())
    with pytest.raises(gext.GoogleExtrasError):
        gext.cmd_contacts_update(empty, service_factory=lambda *_: _mock_people_service())


def test_tasks_lists_list_create_update_complete_reopen_delete(gext, capsys):
    service = _mock_tasks_service()
    factory = lambda api, version: service

    gext.cmd_tasks_lists(SimpleNamespace(max=10), service_factory=factory)
    assert json.loads(capsys.readouterr().out)[0]["id"] == "list-1"

    gext.cmd_tasks_list(SimpleNamespace(tasklist="@default", max=20, include_completed=False), service_factory=factory)
    assert json.loads(capsys.readouterr().out)[0]["id"] == "t1"

    gext.cmd_tasks_create(
        SimpleNamespace(tasklist="@default", title="Buy coffee", notes="whole bean", due="2027-01-19T12:00:00Z"),
        service_factory=factory,
    )
    assert json.loads(capsys.readouterr().out)["id"] == "t2"
    insert_body = service.tasks.return_value.insert.call_args.kwargs["body"]
    assert insert_body == {"title": "Buy coffee", "notes": "whole bean", "due": "2027-01-19T12:00:00Z"}

    gext.cmd_tasks_update(
        SimpleNamespace(task_id="t1", tasklist="@default", title="Updated", notes=None, due=None, status=None),
        service_factory=factory,
    )
    capsys.readouterr()
    assert service.tasks.return_value.patch.call_args.kwargs["body"] == {"title": "Updated"}

    gext.cmd_tasks_complete(SimpleNamespace(task_id="t1", tasklist="@default"), service_factory=factory)
    capsys.readouterr()
    assert service.tasks.return_value.patch.call_args.kwargs["body"] == {"status": "completed"}

    gext.cmd_tasks_reopen(SimpleNamespace(task_id="t1", tasklist="@default"), service_factory=factory)
    capsys.readouterr()
    assert service.tasks.return_value.patch.call_args.kwargs["body"] == {"status": "needsAction", "completed": None}

    gext.cmd_tasks_delete(SimpleNamespace(task_id="t1", tasklist="@default"), service_factory=factory)
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "tasklist": "@default", "id": "t1"}


def test_auth_check_flags_missing_scopes_without_leaking_secrets(gext, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token_path = tmp_path / "google_token.json"
    token_path.write_text(
        json.dumps({
            "token": "SUPER-SECRET-ACCESS-TOKEN",
            "refresh_token": "SUPER-SECRET-REFRESH-TOKEN",
            "scopes": list(gext.UPSTREAM_SCOPES),
        }),
        encoding="utf-8",
    )
    with pytest.raises(SystemExit) as exc:
        gext.cmd_auth_check(SimpleNamespace())
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "SUPER-SECRET" not in out
    payload = json.loads(out)
    assert payload["ready_for_contacts_write"] is False
    assert payload["ready_for_tasks"] is False
    assert payload["missing_extras_scopes"] == [gext.CONTACTS_WRITE_SCOPE, gext.TASKS_SCOPE]


def test_auth_check_passes_when_extended_scopes_granted(gext, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    token_path = tmp_path / "google_token.json"
    token_path.write_text(json.dumps({"scopes": list(gext.EXTENDED_SCOPES)}), encoding="utf-8")
    gext.cmd_auth_check(SimpleNamespace())
    payload = json.loads(capsys.readouterr().out)
    assert payload["ready_for_contacts_write"] is True
    assert payload["ready_for_tasks"] is True
    assert payload["missing_extras_scopes"] == []


def test_write_private_json_sets_0600_mode(gext, tmp_path):
    target = tmp_path / "google_token.json"
    gext._write_private_json(target, {"ok": True})
    mode = stat.S_IMODE(target.stat().st_mode)
    assert mode == 0o600


def test_stored_token_scopes_preserves_token_subset(gext, tmp_path):
    token_path = tmp_path / "google_token.json"
    token_path.write_text(json.dumps({"scopes": ["https://www.googleapis.com/auth/drive"]}), encoding="utf-8")
    assert gext._stored_token_scopes(token_path) == ["https://www.googleapis.com/auth/drive"]


def test_format_api_error_explains_403_scope_and_api(gext):
    class FakeHttpError(Exception):
        resp = SimpleNamespace(status=403)

    msg = gext._format_api_error(FakeHttpError("ACCESS_TOKEN_SCOPE_INSUFFICIENT"), api_name="Google Tasks API", required_scope=gext.TASKS_SCOPE)
    assert "HTTP 403" in msg
    assert "Google Tasks API" in msg
    assert gext.TASKS_SCOPE in msg


def test_external_skills_dir_is_scoped_only_to_admin():
    admin_cfg = (TEMPLATES_DIR / "admin" / "config.yaml").read_text(encoding="utf-8")
    assert "external_dirs:" in admin_cfg
    assert "- /opt/harpy/skills" in admin_cfg

    for profile in ("default", "guest", "casa", "partner"):
        cfg_path = TEMPLATES_DIR / profile / "config.yaml"
        if cfg_path.exists():
            content = cfg_path.read_text(encoding="utf-8")
            assert "/opt/harpy/skills" not in content, f"{profile} must not mount harpy-google-extras"


def test_dockerfile_and_dockerignore_ship_harpy_google_extras():
    dockerfile = (REPO_ROOT / "docker" / "hermes" / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (REPO_ROOT / "docker" / "hermes" / ".dockerignore").read_text(encoding="utf-8")
    assert "COPY skills/ /opt/harpy/skills/" in dockerfile
    assert "google_extras.py --help" in dockerfile
    assert "!skills/" in dockerignore
    assert "!skills/**" in dockerignore
