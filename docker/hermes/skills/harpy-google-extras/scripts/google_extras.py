#!/usr/bin/env python3
"""HarpyBot Google Extras CLI: full Contacts (People API) and Tasks (Tasks API).

Reuses the active profile's ``google_token.json`` and ``google_client_secret.json``
under ``HERMES_HOME`` (shared with the official ``google-workspace`` skill) and
the ``[google]`` extra shipped in ``/opt/hermes/.venv``.

All commands print JSON to stdout and never emit credential values in logs or errors.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import parse_qs, urlparse

# Keep every scope requested by upstream google-workspace v1.1.0 so re-auth
# never breaks the official skill, then add Contacts read/write and Tasks.
UPSTREAM_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/contacts.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/documents",
)
CONTACTS_WRITE_SCOPE = "https://www.googleapis.com/auth/contacts"
TASKS_SCOPE = "https://www.googleapis.com/auth/tasks"
EXTENDED_SCOPES: tuple[str, ...] = UPSTREAM_SCOPES + (CONTACTS_WRITE_SCOPE, TASKS_SCOPE)
REQUIRED_EXTRAS_SCOPES: tuple[str, ...] = (CONTACTS_WRITE_SCOPE, TASKS_SCOPE)

REDIRECT_URI = "http://localhost:1"
PERSON_FIELDS = "names,emailAddresses,phoneNumbers,organizations,biographies,metadata"


class GoogleExtrasError(RuntimeError):
    """User-facing error carrying a safe message (never credential values)."""


def get_hermes_home() -> Path:
    val = os.environ.get("HERMES_HOME", "").strip()
    return Path(val) if val else Path.home() / ".hermes"


def _token_path(hermes_home: Path | None = None) -> Path:
    return (hermes_home or get_hermes_home()) / "google_token.json"


def _client_secret_path(hermes_home: Path | None = None) -> Path:
    return (hermes_home or get_hermes_home()) / "google_client_secret.json"


def _pending_auth_path(hermes_home: Path | None = None) -> Path:
    return (hermes_home or get_hermes_home()) / "google_oauth_pending.json"


def _write_private_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with owner-only permissions (0600)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
        raise


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _granted_scopes_from_payload(payload: dict[str, Any]) -> list[str]:
    raw = payload.get("scopes") or payload.get("scope") or []
    if isinstance(raw, str):
        return [s for s in raw.split() if s]
    if isinstance(raw, list):
        return [str(s) for s in raw if str(s).strip()]
    return []


def _stored_token_scopes(token_path: Path) -> list[str]:
    if not token_path.exists():
        return list(EXTENDED_SCOPES)
    try:
        scopes = _granted_scopes_from_payload(_load_json(token_path))
    except (OSError, json.JSONDecodeError):
        return list(EXTENDED_SCOPES)
    return scopes or list(EXTENDED_SCOPES)


def _normalize_authorized_user_payload(payload: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(payload)
    if not normalized.get("type"):
        normalized["type"] = "authorized_user"
    return normalized


def _print_json(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _ensure_resource_name(resource_name: str) -> str:
    value = resource_name.strip()
    if not value:
        raise GoogleExtrasError("Contact resource name must not be empty.")
    return value if value.startswith("people/") else f"people/{value}"


def get_credentials(hermes_home: Path | None = None):
    """Load and auto-refresh Google OAuth credentials using only granted scopes."""
    token_path = _token_path(hermes_home)
    if not token_path.exists():
        raise GoogleExtrasError(
            f"No Google OAuth token found at {token_path}. "
            "Authorize with the official google-workspace setup.py or run 'auth url' / 'auth exchange'."
        )
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    scopes = _stored_token_scopes(token_path)
    creds = Credentials.from_authorized_user_file(str(token_path), scopes)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        payload = _normalize_authorized_user_payload(json.loads(creds.to_json()))
        payload["scopes"] = scopes
        _write_private_json(token_path, payload)
    if not creds.valid:
        raise GoogleExtrasError(
            f"Google OAuth token at {token_path} is invalid or expired. "
            "Re-authorize with 'auth url' / 'auth exchange'."
        )
    return creds


def build_service(api: str, version: str, hermes_home: Path | None = None):
    from googleapiclient.discovery import build

    return build(api, version, credentials=get_credentials(hermes_home))


def _format_api_error(exc: Exception, *, api_name: str, required_scope: str) -> str:
    status = getattr(getattr(exc, "resp", None), "status", None)
    text = str(exc)
    if status == 403 and (
        "insufficient" in text.lower()
        or "ACCESS_TOKEN_SCOPE_INSUFFICIENT" in text
        or "has not been used in project" in text
        or "disabled" in text.lower()
    ):
        return (
            f"Google {api_name} returned HTTP 403. Ensure {api_name} is enabled in Google Cloud "
            f"Console and the OAuth token includes {required_scope} "
            "(check with 'auth check', then re-authorize with 'auth url' / 'auth exchange')."
        )
    if status is not None:
        return f"Google {api_name} request failed with HTTP {status}."
    return f"Google {api_name} request failed ({type(exc).__name__})."


def _format_person(person: dict[str, Any]) -> dict[str, Any]:
    names = person.get("names") or []
    emails = person.get("emailAddresses") or []
    phones = person.get("phoneNumbers") or []
    orgs = person.get("organizations") or []
    bios = person.get("biographies") or []
    return {
        "resourceName": person.get("resourceName"),
        "etag": person.get("etag"),
        "displayName": names[0].get("displayName") if names else None,
        "givenName": names[0].get("givenName") if names else None,
        "familyName": names[0].get("familyName") if names else None,
        "emails": [e.get("value") for e in emails if e.get("value")],
        "phones": [p.get("value") for p in phones if p.get("value")],
        "organization": orgs[0].get("name") if orgs else None,
        "title": orgs[0].get("title") if orgs else None,
        "notes": bios[0].get("value") if bios else None,
    }


def _build_contact_fields(args: argparse.Namespace) -> tuple[dict[str, Any], list[str]]:
    body: dict[str, Any] = {}
    fields: list[str] = []

    if args.given_name is not None or args.family_name is not None:
        name: dict[str, str] = {}
        if args.given_name is not None:
            name["givenName"] = args.given_name
        if args.family_name is not None:
            name["familyName"] = args.family_name
        body["names"] = [name]
        fields.append("names")

    if args.email is not None:
        body["emailAddresses"] = [{"value": args.email}] if args.email else []
        fields.append("emailAddresses")

    if args.phone is not None:
        body["phoneNumbers"] = [{"value": args.phone}] if args.phone else []
        fields.append("phoneNumbers")

    if args.organization is not None or args.title is not None:
        org: dict[str, str] = {}
        if args.organization is not None:
            org["name"] = args.organization
        if args.title is not None:
            org["title"] = args.title
        body["organizations"] = [org] if org else []
        fields.append("organizations")

    if args.notes is not None:
        body["biographies"] = [{"value": args.notes, "contentType": "TEXT_PLAIN"}] if args.notes else []
        fields.append("biographies")

    return body, fields


def _format_task(task: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": task.get("id"),
        "title": task.get("title"),
        "status": task.get("status"),
        "notes": task.get("notes"),
        "due": task.get("due"),
        "completed": task.get("completed"),
        "updated": task.get("updated"),
        "parent": task.get("parent"),
    }


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def cmd_auth_check(args: argparse.Namespace) -> None:
    token_path = _token_path()
    if not token_path.exists():
        raise GoogleExtrasError(f"No token found at {token_path}.")
    try:
        payload = _load_json(token_path)
    except (OSError, json.JSONDecodeError) as exc:
        raise GoogleExtrasError(f"Could not read token file at {token_path} ({type(exc).__name__}).") from exc

    granted = _granted_scopes_from_payload(payload)
    missing = [s for s in REQUIRED_EXTRAS_SCOPES if s not in granted]
    missing_upstream = [s for s in UPSTREAM_SCOPES if s not in granted]
    _print_json({
        "token_path": str(token_path),
        "ready_for_contacts_write": CONTACTS_WRITE_SCOPE in granted,
        "ready_for_tasks": TASKS_SCOPE in granted,
        "missing_extras_scopes": missing,
        "missing_upstream_scopes": missing_upstream,
        "granted_scopes": granted,
    })
    if missing:
        sys.exit(1)


def _extract_code_and_state(raw: str) -> tuple[str, str | None]:
    text = raw.strip()
    if text.startswith("http://") or text.startswith("https://"):
        params = parse_qs(urlparse(text).query)
        code = (params.get("code") or [""])[0].strip()
        state = (params.get("state") or [None])[0]
        if not code:
            raise GoogleExtrasError("Redirect URL does not contain an authorization code.")
        return code, state
    return text, None


def cmd_auth_url(args: argparse.Namespace) -> None:
    client_secret_path = _client_secret_path()
    if not client_secret_path.exists():
        raise GoogleExtrasError(
            f"No client secret found at {client_secret_path}. "
            "Store your OAuth Desktop client JSON there first."
        )
    from google_auth_oauthlib.flow import Flow

    flow = Flow.from_client_secrets_file(
        str(client_secret_path),
        scopes=list(EXTENDED_SCOPES),
        redirect_uri=REDIRECT_URI,
    )
    auth_url, state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
    )
    pending: dict[str, Any] = {"state": state}
    code_verifier = getattr(flow, "code_verifier", None)
    if code_verifier:
        pending["code_verifier"] = code_verifier
    _write_private_json(_pending_auth_path(), pending)
    print(auth_url)


def cmd_auth_exchange(args: argparse.Namespace) -> None:
    client_secret_path = _client_secret_path()
    pending_path = _pending_auth_path()
    if not client_secret_path.exists():
        raise GoogleExtrasError(f"No client secret found at {client_secret_path}.")
    if not pending_path.exists():
        raise GoogleExtrasError("No pending OAuth session found. Run 'auth url' first.")

    pending = _load_json(pending_path)
    code, returned_state = _extract_code_and_state(args.code)
    if returned_state and returned_state != pending.get("state"):
        raise GoogleExtrasError("OAuth state mismatch. Run 'auth url' again to start a fresh session.")

    granted_scopes = list(EXTENDED_SCOPES)
    raw = args.code.strip()
    if raw.startswith("http://") or raw.startswith("https://"):
        scope_val = (parse_qs(urlparse(raw).query).get("scope") or [""])[0].strip()
        if scope_val:
            granted_scopes = scope_val.split()

    from google_auth_oauthlib.flow import Flow

    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    flow = Flow.from_client_secrets_file(
        str(client_secret_path),
        scopes=granted_scopes,
        redirect_uri=REDIRECT_URI,
        state=pending.get("state"),
    )
    if pending.get("code_verifier"):
        flow.code_verifier = pending["code_verifier"]
    flow.fetch_token(code=code)
    creds = flow.credentials
    payload = _normalize_authorized_user_payload(json.loads(creds.to_json()))
    actual_scopes = list(getattr(creds, "granted_scopes", None) or [])
    payload["scopes"] = actual_scopes or granted_scopes

    token_path = _token_path()
    _write_private_json(token_path, payload)
    pending_path.unlink(missing_ok=True)
    missing = [s for s in REQUIRED_EXTRAS_SCOPES if s not in payload["scopes"]]
    _print_json({
        "status": "authenticated" if not missing else "authenticated_partial",
        "token_path": str(token_path),
        "missing_extras_scopes": missing,
    })


# ---------------------------------------------------------------------------
# Contacts (People API v1)
# ---------------------------------------------------------------------------

def cmd_contacts_list(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("people", "v1")
        results = (
            service.people()
            .connections()
            .list(
                resourceName="people/me",
                pageSize=args.max,
                personFields=PERSON_FIELDS,
            )
            .execute()
        )
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    _print_json([_format_person(p) for p in results.get("connections", [])])


def cmd_contacts_search(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("people", "v1")
        results = (
            service.people()
            .searchContacts(
                query=args.query,
                pageSize=args.max,
                readMask=PERSON_FIELDS,
            )
            .execute()
        )
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    people = [r.get("person", {}) for r in results.get("results", [])]
    _print_json([_format_person(p) for p in people])


def cmd_contacts_get(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    resource_name = _ensure_resource_name(args.resource_name)
    try:
        service = service_factory("people", "v1")
        person = service.people().get(resourceName=resource_name, personFields=PERSON_FIELDS).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    _print_json(_format_person(person))


def cmd_contacts_create(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    body, fields = _build_contact_fields(args)
    if not fields:
        raise GoogleExtrasError("Provide at least one contact field (--given-name, --family-name, --email, --phone, --organization, --title, or --notes).")
    try:
        service = service_factory("people", "v1")
        created = service.people().createContact(body=body).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    _print_json(_format_person(created))


def cmd_contacts_update(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    resource_name = _ensure_resource_name(args.resource_name)
    body, fields = _build_contact_fields(args)
    if not fields:
        raise GoogleExtrasError("Provide at least one field to update.")
    try:
        service = service_factory("people", "v1")
        existing = service.people().get(resourceName=resource_name, personFields=PERSON_FIELDS).execute()
        etag = existing.get("etag")
        if not etag:
            raise GoogleExtrasError("Could not read contact etag required by People API updateContact.")
        body["etag"] = etag
        updated = (
            service.people()
            .updateContact(
                resourceName=resource_name,
                updatePersonFields=",".join(fields),
                body=body,
            )
            .execute()
        )
    except GoogleExtrasError:
        raise
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    _print_json(_format_person(updated))


def cmd_contacts_delete(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    resource_name = _ensure_resource_name(args.resource_name)
    try:
        service = service_factory("people", "v1")
        service.people().deleteContact(resourceName=resource_name).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="People API", required_scope=CONTACTS_WRITE_SCOPE)) from exc
    _print_json({"deleted": True, "resourceName": resource_name})


# ---------------------------------------------------------------------------
# Tasks (Tasks API v1)
# ---------------------------------------------------------------------------

def cmd_tasks_lists(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("tasks", "v1")
        results = service.tasklists().list(maxResults=args.max).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    items = [
        {"id": item.get("id"), "title": item.get("title"), "updated": item.get("updated")}
        for item in results.get("items", [])
    ]
    _print_json(items)


def cmd_tasks_list(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("tasks", "v1")
        results = (
            service.tasks()
            .list(
                tasklist=args.tasklist,
                maxResults=args.max,
                showCompleted=args.include_completed,
                showHidden=args.include_completed,
            )
            .execute()
        )
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json([_format_task(t) for t in results.get("items", [])])


def cmd_tasks_create(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    body: dict[str, Any] = {"title": args.title}
    if args.notes is not None:
        body["notes"] = args.notes
    if args.due is not None:
        body["due"] = args.due
    try:
        service = service_factory("tasks", "v1")
        created = service.tasks().insert(tasklist=args.tasklist, body=body).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json(_format_task(created))


def cmd_tasks_update(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    body: dict[str, Any] = {}
    if args.title is not None:
        body["title"] = args.title
    if args.notes is not None:
        body["notes"] = args.notes
    if args.due is not None:
        body["due"] = args.due
    if args.status is not None:
        body["status"] = args.status
        if args.status == "needsAction":
            body["completed"] = None
    if not body:
        raise GoogleExtrasError("Provide at least one field to update (--title, --notes, --due, or --status).")
    try:
        service = service_factory("tasks", "v1")
        updated = service.tasks().patch(tasklist=args.tasklist, task=args.task_id, body=body).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json(_format_task(updated))


def cmd_tasks_complete(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("tasks", "v1")
        updated = (
            service.tasks()
            .patch(tasklist=args.tasklist, task=args.task_id, body={"status": "completed"})
            .execute()
        )
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json(_format_task(updated))


def cmd_tasks_reopen(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("tasks", "v1")
        updated = (
            service.tasks()
            .patch(
                tasklist=args.tasklist,
                task=args.task_id,
                body={"status": "needsAction", "completed": None},
            )
            .execute()
        )
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json(_format_task(updated))


def cmd_tasks_delete(args: argparse.Namespace, service_factory: Callable[..., Any] = build_service) -> None:
    try:
        service = service_factory("tasks", "v1")
        service.tasks().delete(tasklist=args.tasklist, task=args.task_id).execute()
    except Exception as exc:
        raise GoogleExtrasError(_format_api_error(exc, api_name="Google Tasks API", required_scope=TASKS_SCOPE)) from exc
    _print_json({"deleted": True, "tasklist": args.tasklist, "id": args.task_id})


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def _add_contact_field_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--given-name", default=None, help="First name")
    parser.add_argument("--family-name", default=None, help="Last name")
    parser.add_argument("--email", default=None, help="Email address (empty string clears on update)")
    parser.add_argument("--phone", default=None, help="Phone number (empty string clears on update)")
    parser.add_argument("--organization", default=None, help="Organization / company name")
    parser.add_argument("--title", default=None, help="Job title")
    parser.add_argument("--notes", default=None, help="Biography / notes")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="HarpyBot Google Contacts & Tasks CLI")
    sub = parser.add_subparsers(dest="service", required=True)

    # auth
    auth_p = sub.add_parser("auth", help="Check or upgrade OAuth scopes in google_token.json")
    auth_sub = auth_p.add_subparsers(dest="action", required=True)
    p = auth_sub.add_parser("check", help="Check granted scopes without printing secrets")
    p.set_defaults(func=cmd_auth_check)
    p = auth_sub.add_parser("url", help="Print OAuth URL including Contacts write and Tasks scopes")
    p.set_defaults(func=cmd_auth_url)
    p = auth_sub.add_parser("exchange", help="Exchange OAuth authorization code or redirect URL")
    p.add_argument("code", help="Authorization code or full redirect URL")
    p.set_defaults(func=cmd_auth_exchange)

    # contacts
    con_p = sub.add_parser("contacts", help="Manage Google Contacts (People API v1)")
    con_sub = con_p.add_subparsers(dest="action", required=True)
    p = con_sub.add_parser("list", help="List contacts")
    p.add_argument("--max", type=int, default=50, help="Maximum contacts to return (default: 50)")
    p.set_defaults(func=cmd_contacts_list)
    p = con_sub.add_parser("search", help="Search contacts")
    p.add_argument("query", help="Search query")
    p.add_argument("--max", type=int, default=10, help="Maximum results (default: 10)")
    p.set_defaults(func=cmd_contacts_search)
    p = con_sub.add_parser("get", help="Get one contact by resourceName")
    p.add_argument("resource_name", help="Contact resource name (e.g. people/c123)")
    p.set_defaults(func=cmd_contacts_get)
    p = con_sub.add_parser("create", help="Create a contact")
    _add_contact_field_args(p)
    p.set_defaults(func=cmd_contacts_create)
    p = con_sub.add_parser("update", help="Update a contact (fetches etag automatically)")
    p.add_argument("resource_name", help="Contact resource name (e.g. people/c123)")
    _add_contact_field_args(p)
    p.set_defaults(func=cmd_contacts_update)
    p = con_sub.add_parser("delete", help="Delete a contact")
    p.add_argument("resource_name", help="Contact resource name (e.g. people/c123)")
    p.set_defaults(func=cmd_contacts_delete)

    # tasks
    tsk_p = sub.add_parser("tasks", help="Manage Google Tasks (Tasks API v1)")
    tsk_sub = tsk_p.add_subparsers(dest="action", required=True)
    p = tsk_sub.add_parser("lists", help="List task lists")
    p.add_argument("--max", type=int, default=20, help="Maximum task lists (default: 20)")
    p.set_defaults(func=cmd_tasks_lists)
    p = tsk_sub.add_parser("list", help="List tasks in a task list")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.add_argument("--max", type=int, default=50, help="Maximum tasks (default: 50)")
    p.add_argument("--include-completed", action="store_true", help="Include completed/hidden tasks")
    p.set_defaults(func=cmd_tasks_list)
    p = tsk_sub.add_parser("create", help="Create a task")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.add_argument("--title", required=True, help="Task title")
    p.add_argument("--notes", default=None, help="Task notes")
    p.add_argument("--due", default=None, help="Due timestamp in RFC3339 format (e.g. 2027-01-19T12:00:00Z)")
    p.set_defaults(func=cmd_tasks_create)
    p = tsk_sub.add_parser("update", help="Update a task")
    p.add_argument("task_id", help="Task ID")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.add_argument("--title", default=None, help="New task title")
    p.add_argument("--notes", default=None, help="New task notes")
    p.add_argument("--due", default=None, help="New due timestamp in RFC3339 format")
    p.add_argument("--status", choices=("needsAction", "completed"), default=None, help="New task status")
    p.set_defaults(func=cmd_tasks_update)
    p = tsk_sub.add_parser("complete", help="Mark a task completed")
    p.add_argument("task_id", help="Task ID")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.set_defaults(func=cmd_tasks_complete)
    p = tsk_sub.add_parser("reopen", help="Mark a completed task active again")
    p.add_argument("task_id", help="Task ID")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.set_defaults(func=cmd_tasks_reopen)
    p = tsk_sub.add_parser("delete", help="Delete a task")
    p.add_argument("task_id", help="Task ID")
    p.add_argument("--tasklist", default="@default", help="Task list ID (default: @default)")
    p.set_defaults(func=cmd_tasks_delete)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
        return 0
    except GoogleExtrasError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
