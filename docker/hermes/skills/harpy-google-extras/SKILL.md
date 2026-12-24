---
name: harpy-google-extras
description: "Full Google Contacts (create/update/delete) and Google Tasks (list/create/update/complete/delete) reusing the admin profile Google OAuth token."
version: 1.0.0
author: HarpyBot
license: MIT
platforms: [linux]
required_credential_files:
  - path: google_token.json
    description: Google OAuth2 token shared with the official google-workspace skill
  - path: google_client_secret.json
    description: Google OAuth2 Desktop client credentials (needed only to re-authorize scopes)
metadata:
  hermes:
    tags: [Google, Contacts, People, Tasks, OAuth]
---

# Harpy Google Extras (Contacts & Tasks)

Extends the `admin` profile with full Google **Contacts** management (People API `v1`) and
Google **Tasks** management (Tasks API `v1`). It ships baked into the HarpyBot Hermes image at
`/opt/harpy/skills/harpy-google-extras` and reuses the same
`${HERMES_HOME}/google_token.json` and `${HERMES_HOME}/google_client_secret.json` files as the
official `google-workspace` skill (never modify or overwrite that skill).

Inside the `admin` agent shell, `HERMES_HOME` already points to `/opt/data/profiles/admin`:

```bash
GEXT="/opt/hermes/.venv/bin/python /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py"
```

When running from the host via `docker compose exec`, pass `-u hermes` and
`env HERMES_HOME=/opt/data/profiles/admin`.

## Check / upgrade OAuth scopes

The upstream `google-workspace` `setup.py` requests `contacts.readonly` and no `tasks` scope.
Check whether the stored token already grants full Contacts write and Tasks scopes:

```bash
$GEXT auth check
```

If `https://www.googleapis.com/auth/contacts` or `https://www.googleapis.com/auth/tasks` is
missing (after enabling **People API** and **Google Tasks API** in Google Cloud Console):

```bash
$GEXT auth url
# Open the URL, approve access, then exchange the code or full redirect URL (never in a shared chat):
$GEXT auth exchange "<CODE_OR_REDIRECT_URL>"
```

This preserves all 8 scopes from the official `google-workspace` skill plus `contacts`
(read/write) and `tasks` in the same `google_token.json`.

## Contacts (People API v1)

```bash
$GEXT contacts list --max 50
$GEXT contacts search "Maria" --max 10
$GEXT contacts get people/c1234567890
$GEXT contacts create --given-name "Maria" --family-name "Silva" --email "maria@example.com" --phone "+5511999990000" --organization "Acme" --notes "Met at meetup"
$GEXT contacts update people/c1234567890 --phone "+5511888880000" --email "new@example.com"
$GEXT contacts delete people/c1234567890
```

`contacts update` fetches the contact's current `etag` first and sends `updatePersonFields` for
only the flags you explicitly passed.

## Tasks (Tasks API v1)

```bash
$GEXT tasks lists --max 20
$GEXT tasks list --tasklist @default --max 50
$GEXT tasks list --tasklist @default --include-completed
$GEXT tasks create --tasklist @default --title "Pay IPVA" --notes "5x option" --due "2027-01-19T12:00:00Z"
$GEXT tasks update TASK_ID --tasklist @default --title "Pay IPVA (1/5)" --due "2027-01-19T15:00:00Z"
$GEXT tasks complete TASK_ID --tasklist @default
$GEXT tasks reopen TASK_ID --tasklist @default
$GEXT tasks delete TASK_ID --tasklist @default
```

## Safety

- Always confirm with the user before running `contacts delete` or `tasks delete`.
- Never print or paste `google_token.json`, `google_client_secret.json`, or OAuth codes/URLs into
  shared chats.
