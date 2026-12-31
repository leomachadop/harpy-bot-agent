# HarpyBot — Local Agent (`harpy-bot-agent`)

Local runtime for the `@harpy_leo_bot` Telegram bot. It is the consumer side of
[`leomachadop/harpy-iac`](https://github.com/leomachadop/harpy-iac): it long-polls
`harpy-bot-queue` in AWS `sa-east-1`, validates the versioned `v=1` payload, routes each message
to an isolated **Hermes Agent** profile (`admin`, `guest`, `casa` or `partner`), and replies
directly to the Telegram Bot API. Everything runs with Docker Compose on a Windows 11 host; LLM
inference uses **DeepSeek** as the primary provider with automatic **xAI Grok** fallback (legacy
OpenRouter config remains supported).

## Architecture

```
Telegram (@harpy_leo_bot)
   │  webhook
   ▼
harpy-iac: Lambda → SQS harpy-bot-queue (sa-east-1, payload v=1, visibility 60s)
harpy-iac: Lambda → SQS harpy-bot-control-queue ({v:1, action: stop_all|pc_off|pc_cancel, request_id, requested_at, ...}, 60s retention)
                        │  long polling (WaitTimeSeconds=20, MaxNumberOfMessages=1)
                        ▼
Windows 11 host — Docker Compose (harpy-bot-agent); only host port is Caddy on 127.0.0.1:80
┌────────────────────────────────────────────────────────────────────────────────────────────┐
│ worker (python:3.14-slim, non-root uid 10001)                                              │
│   validate v=1 payload → ProfileRouter → TypingIndicator (sendChatAction typing)           │
│   → POST http://hermes:8642/p/<profile>/v1/runs → poll GET /v1/runs/<id> (cancellable)     │
│   → TelegramClient.sendMessage(chat_id, reply)  (split ≤ 4096 UTF-16 units, paced)         │
│   → sqs.delete_message   (delivered reply, poisoned message, or stopped turn)              │
│   failures: change_message_visibility(15s) → 3rd consecutive failure: error reply + delete │
│   ProcessingHeartbeat thread: change_message_visibility(360s) + worker heartbeat / 20s     │
│   ControlListener thread: admin-only stop_all (all turns + stale queued message barrier),  │
│     pc_off → atomic shutdown-request.json, pc_cancel → atomic cancel-request.json          │
│     in HARPY_POWER_DIR (/run/harpy-power, worker-only mount ./power)                       │
│   internal MCP endpoint :8787 (compose network only): ask_channel / dispatch_to_channel    │
│   admin /newtopic: createForumTopic → register topic in /workspaces/admin/topics.json     │
│                              │ compose network, hermes:8642                                │
│                              ▼                                                             │
│ hermes (ghcr.io/leomachadop/harpy-bot-hermes:$HARPY_VERSION ← hermes-agent:v1.1.0)         │
│   command: gateway run (s6-supervised multiplexed gateway)                                  │
│   /opt/data  ── named volume harpy_hermes_data (config, memory, sessions, state.db)        │
│     ├─ config.yaml rendered every boot (compression 120000/35000; admin browser.cdp_url)  │
│     ├─ default  owns API listener :8642, /p/default, safe toolset (not user-facing)        │
│     ├─ admin    /p/admin  full toolset ── /workspaces, /addons (bind mounts)               │
│     ├─ guest    /p/guest  web, memory, todo, skills, cronjob                               │
│     ├─ partner  /p/partner safe toolset; own *-partner add-ons only (no Docker)            │
│     └─ casa     /p/casa   same safe toolset, shared household memory scope                  │
│   named profiles: mcp_servers.harpy_channels → http://worker:8787/mcp (own API key bearer) │
│   networks: default, harpy_internal (hermes + docker-proxy), harpy_addons (add-ons)        │
│   DOCKER_HOST=tcp://docker-proxy:2375 (admin CLI/Compose; no host socket)                  │
│                              │ DeepSeek primary + xAI Grok fallback (fallback_providers)   │
│                              │ legacy OpenRouter still supported (LLM_PROVIDER=openrouter) │
│                              ▼                                                             │
│ docker-proxy (tecnativa/docker-socket-proxy:v0.5.0, internal-only, no ports)              │
│   /var/run/docker.sock:ro; CONTAINERS/IMAGES/NETWORKS/POST/EXEC/INFO/PING allowed;         │
│   VOLUMES=0, SWARM=0, BUILD=0 deny volume deletion and accidental image builds             │
│                                                                                            │
│ hermes-dashboard (same image, command: dashboard --host 0.0.0.0 --port 9119 --no-open)     │
│   shares harpy_hermes_data volume, basic auth (HERMES_DASHBOARD_BASIC_AUTH_*), expose 9119  │
│                              ▲ reverse_proxy (Host + WebSocket preserved)                  │
│   caddy (caddy:2.11.9-alpine) ── published ONLY on 127.0.0.1:80 ──► http://harpy.localhost │
│   watchtower (nickfedor/watchtower:1.25.1) ── label-only auto-updates of the HarpyBot      │
│                                          services from GHCR (docker.sock mount, no ports)   │
└──────────────────────────────┼─────────────────────────────────────────────────────────────┘
                               ▼
Windows host: scripts\host\power_watcher.ps1 (task HarpyBotAgent-PowerWatcher, SYSTEM/AtStartup)
  → validates shutdown-request.json/TTL → cancel window (~30s) → `docker compose stop`
  (abort on exit != 0) → POST /power/schedule-off (Bearer) → shutdown.exe /s /t 15
  (on failure POST /power/cancel-off); DRY_RUN=1 safe test
Host data dirs: state\ (worker activity/session state), workspaces\ (per-user files),
  addons\ (admin services), power\ (power-control handoff, worker-only mount; contents gitignored)
```

### Repository structure

```
README.md                          # user-facing overview and quick start
AGENTS.md                          # this document (contracts, invariants and operations)
install.ps1                        # self-contained installer/updater (one-liner via irm | iex)
run-harpy.ps1                      # root entrypoint wrapper → scripts/windows/run-harpy.ps1
harpy.cmd / harpy.ps1              # lightweight shims for the global `harpy` command
docker-compose.yml                 # hermes, docker-proxy, hermes-dashboard, caddy, watchtower, worker
docker/hermes/
  Dockerfile                       # FROM ${HERMES_IMAGE:-nousresearch/hermes-agent:v1.1.0} + docker CLI/Compose + [google] extra check
  .dockerignore                    # Hermes build allowlist: Dockerfile, hook, seed.py, templates
  50-harpy-profiles                # s6 cont-init hook: runs seed.py before gateway starts
                                   # (skipped when HARPY_SKIP_PROFILE_SEED=1, e.g. dashboard container)
  seed.py                          # stdlib-only profile seeder (also unit-tested)
  templates/default/               # config.yaml + SOUL.md for the gateway host profile
  templates/admin/                 # full toolset; add-ons/Docker autonomy + PC power rules
  templates/partner/               # safe toolset; isolated memory/sessions and API key
  templates/guest/                 # safe toolset (web, memory, todo, skills, cronjob)
  templates/casa/                  # safe toolset; shared household memory
src/worker/
  __main__.py main.py              # python -m worker entrypoint, client wiring
  config.py                        # Settings.from_env (errors name variables only)
  control.py                       # out-of-band control payload parser, ActiveTurnRegistry, ControlListener
  documents.py                     # Embedded text/Office/PDF validation, MarkItDown subprocess conversion, Markdown sanitization
  payload.py                       # parse_payload + IncomingMessage (v=1 contract, optional message_thread_id)
  profiles.py                      # PROFILE_NAMES, session_id_for/session_key_for (chat + topic), ProfileRouter
  sessions.py                      # active session ids per chat/topic + persisted 409 recovery overrides
  topics.py                        # /workspaces/<profile>/topics.json registry (read + locked atomic register)
  topic_commands.py                # admin /newtopic command parser
  channels.py                      # ToolContextRegistry + ask_channel / dispatch_to_channel service
  mcp_server.py                    # internal MCP (Streamable HTTP, legacy handshake) endpoint for Hermes
  turns.py                         # shared Hermes turn runner with 409 paused-session recovery
  workspaces.py                    # /workspaces/<telegram_user_id> validation + context injection
  telegram.py                      # TelegramClient, split_message, message_thread_id replies, createForumTopic
  hermes.py                        # HermesClient (/v1/runs + stop), HermesRunHandle, fork_session, error codes
  processor.py                     # TypingIndicator, ProcessingHeartbeat, MessageProcessor, /newtopic, stop
  worker.py                        # Worker: long-poll loop, heartbeat file, signals, MCP server lifecycle
  healthcheck.py                   # python -m worker.healthcheck
  logging_setup.py                 # root logging + noisy-logger suppression
  tests/                           # pytest suite (fakes + httpx.MockTransport, no network)
scripts/ci/
  next_version.py                  # Conventional Commits → next SemVer (release.yml)
scripts/windows/
  run-harpy.ps1                    # idempotent all-in-one setup/update runner (called by root wrapper)
  install.ps1                      # wrapper → root install.ps1 (same parameters/exit code)
  harpy-cli.ps1                    # implementation of the global `harpy` command
  harpy-lifecycle.ps1              # harpy pause / resume / reset (dot-sourced by harpy-cli.ps1)
  start-stack.ps1                  # waits for docker info → docker compose up -d
  register-tasks.ps1               # registers HarpyBotAgent-Stack + HarpyBotAgent-PowerWatcher
  unregister-tasks.ps1             # stops/removes Stack + PowerWatcher
  rollback.ps1                     # pins HARPY_VERSION in .env and recreates containers
scripts/host/
  power_watcher.ps1                # host-side pc_off consumer: TTL/cancel window, compose stop,
                                   # /power/schedule-off + /power/cancel-off, OS shutdown, DRY_RUN
docker-compose.dev.yml             # dev override: local build: for hermes and worker
Caddyfile                          # http://{$LOCAL_DASHBOARD_HOST:harpy.localhost} → hermes-dashboard:9119
.env.example                       # complete environment reference (copy to .env)
.dockerignore                      # worker build allowlist: requirements.txt + src/worker runtime only
requirements.txt                   # worker runtime deps: boto3, httpx
requirements-dev.txt               # -r requirements.txt + pytest
pytest.ini                         # testpaths = src/worker/tests, pythonpath = src
docker/worker/Dockerfile           # python:3.14-slim, user harpy (10001), CMD python -m worker
state/.gitkeep                     # host folder bind-mounted at /state in the worker only (contents gitignored)
workspaces/.gitkeep                # host per-user workspaces bind-mounted at /workspaces
addons/.gitkeep                    # host admin add-ons bind-mounted at /addons
addons-src/harpies/                # versioned source of the admin-managed Harpies add-on (deployed to /addons/harpies)
.github/workflows/ci.yml           # pytest (3.14) + docker compose config on PRs to main
.github/workflows/release.yml      # main: pytest → SemVer tag/release → GHCR images
```

## Component contracts

### 1. Incoming SQS payload (`v=1`)

Exact schema produced by `harpy-iac` (`src/worker/payload.py` validates every field):

```json
{
  "v": 1,
  "profile": "admin | guest | casa | partner",
  "chat_id": 123456789,
  "chat_type": "private | group | supergroup",
  "from_id": 123456789,
  "message_id": 200,
  "message_thread_id": 42,
  "text": "user instruction here",
  "raw_update": {},
  "reply_to": {
    "message_id": 321,
    "from_is_bot": true,
    "source": "quote | text | caption | media",
    "text": "quoted text (<= 800 chars)",
    "media": "[documento: harpy-admin-20261221-120000.md]"
  }
}
```

`reply_to` is optional (absent/null for plain messages or older producers). It carries
strictly one level of the directly replied message: `message_id`, `from_is_bot`
(`from.is_bot`, `false` when absent), `source` (`quote`, `text`, `caption`, or `media`
for media without text), `text` (selected `quote.text` first, then replied `text`/
`caption`, capped at 800 chars with `…`; empty for media-only replies) and an optional
`media` indicator (`[foto]`, `[documento: name.md]`, `[áudio: name]`, `[voz]`, …).
The worker never follows nested replies or `raw_update`. Missing or malformed `reply_to`
is treated as "no reply context" without discarding the message.

Optional `attachments` items keep `kind` as `"photo"` or `"document"` and may also include
optional `category` (`"image"`, `"text"`, or `"office"`) and `extension` (normalized lowercase
with leading dot). Older producers omitting both fields remain valid. Non-image documents are
processed inside the worker container (`src/worker/documents.py`) using `markitdown==0.1.10`
on Python 3.14 (`mem_limit: 1g` on `worker`); legacy `.doc` is unsupported in v1. Converted
files are written beside the original as `<stem>.converted.md`, context blocks expose
`category`, `readable_path`, and `conversion`, failures emit `attachment_error`, and
attachments with a leading `/` caption are never skipped.

`telegram_user_id` is derived from `from_id` when absent (and may be supplied
explicitly by the producer); it is validated as digits/alphanumeric only so it
can safely name the sender's `/workspaces/<telegram_user_id>/` directory. The
sender's `from_id`/workspace is always the owner of the turn; topic config never
swaps it for another user.

`message_thread_id` is optional and remains inside `v=1`: `harpy-iac` sends a
positive integer for Telegram forum topic messages and `null` (or omits the key,
for older producers) for private chats, regular groups and the forum General
topic. When absent/null the worker keeps the legacy behavior.

Validation rules (`PayloadError.reason` codes; no values are ever included):

| Condition | Reason code |
|---|---|
| body missing/blank | `empty_body` |
| not valid JSON / invalid UTF-8 | `invalid_json` |
| JSON value is not an object | `payload_not_object` |
| `v` missing, not integer `1`, or boolean | `unsupported_version` |
| `profile` not one of `admin`, `guest`, `casa`, `partner` | `unknown_profile` |
| `chat_type` not `private`, `group`, `supergroup` | `invalid_chat_type` |
| `chat_id` / `from_id` / `message_id` not a non-bool integer | `invalid_chat_id` / `invalid_from_id` / `invalid_message_id` |
| `message_thread_id` present and not a non-bool positive integer (`null`/absent is valid) | `invalid_message_thread_id` |
| `telegram_user_id` (or derived `from_id`) not digits/alphanumeric only | `invalid_telegram_user_id` |
| `text` not a non-blank string | `invalid_text` |
| `raw_update` missing or not an object | `invalid_raw_update` |

Invalid payloads are logged (`invalid_payload reason=<code> action=discard`) and the SQS message
is deleted immediately **without** a Telegram reply, because the payload (including `chat_id`) is
untrusted. Retrying a schema-invalid payload can never succeed.

### 2. Profile routing, sessions and memory (`src/worker/profiles.py`)

Profiles are isolated Hermes Agent profiles served by one multiplexed gateway:

| Profile | Hermes base URL | Toolsets (`platform_toolsets.api_server` / `.cron`) | `X-Hermes-Session-Id` | `X-Hermes-Session-Key` |
|---|---|---|---|---|
| `admin` | `http://hermes:8642/p/admin` | `[hermes-api-server]` / `[hermes-cli]` | `harpy-admin-<chat_id>` | `harpy-admin-<chat_id>` |
| `guest` | `http://hermes:8642/p/guest` | `[web, memory, todo, skills, cronjob]` (both) | `harpy-guest-<chat_id>` | `harpy-guest-<chat_id>` |
| `casa` | `http://hermes:8642/p/casa` | `[web, memory, todo, skills, cronjob]` (both) | `harpy-casa-<chat_id>` | `harpy-casa-household` |
| `partner` | `http://hermes:8642/p/partner` | `[web, memory, todo, skills, cronjob]` (both) | `harpy-partner-<chat_id>` | `harpy-partner-<chat_id>` |

- `X-Hermes-Session-Id` selects the transcript; Hermes loads and persists history in that profile's
  `state.db`, so the worker sends only the new user message (`messages: [{role: "user", ...}]`).
- `X-Hermes-Session-Key` scopes long-term memory providers independently of the transcript. `casa`
  uses the single `harpy-casa-household` key so every group chat shares the household memory, while
  each group keeps its own transcript session id.
- **Forum topic isolation:** when the payload carries a `message_thread_id`, the composite identity
  becomes `harpy-<profile>-<chat_id>-t<message_thread_id>` for `X-Hermes-Session-Id` and, for
  `admin`/`guest`/`partner`, also for `X-Hermes-Session-Key` (each topic has its own transcript and
  memory scope). `casa` keeps `harpy-casa-household` as its memory key even in topics; only the
  transcript is per topic. Messages without a thread id keep the base ids above, and the forum
  General topic therefore shares the chat's base session. Paused-session recovery overrides are
  persisted under the same topic-scoped base key (`...-t<thread>-r<12 hex>`).
- `partner`, `guest` and `casa` configs apply **both** an explicit allowlist (safe toolsets)
  **and** a global `agent.disabled_toolsets` blocklist (`terminal`, `file`, `browser`,
  `code_execution`, `delegation`, `computer_use`, `connections`, `catalog`, `kanban`,
  `session_search`, `image_gen`, `video_gen`, `tts`, `vision`, `x_search`, `video`, `project`,
  `desktop_ui`, `clarify`). The `cron` platform row exists because cron-fired turns resolve
  toolsets for the `cron` platform; leaving it on the default would re-enable shell/file tools for
  scheduled turns. `session_search` is blocked so one guest/casa/partner chat cannot recall another
  chat's transcripts.
- `partner` is a dedicated profile with its own `API_SERVER_KEY` (`HERMES_PARTNER_API_KEY`),
  isolated memory/sessions and the same safe toolset as `guest`/`casa`.
- `ProfileRouter` maps a profile name to its `HermesClient`; unknown profiles raise
  `UnknownProfileError` (unreachable through `parse_payload`, which already rejects them).

### 2.1 Forum topic registry (`src/worker/topics.py`)

Forum supergroups deliver `message_thread_id` for topic messages. Each Hermes profile can declare
its topics in `<workspaces_root>/<profile>/topics.json` (default `/workspaces/<profile>/topics.json`,
so `/workspaces/admin/topics.json`, `/workspaces/casa/topics.json`, …):

```json
{
  "version": 1,
  "topics": [
    {
      "chat_id": -1001234567890,
      "message_thread_id": 42,
      "name": "Financeiro",
      "role": "finance",
      "tools": ["web", "memory"],
      "can_notify": true,
      "owner_user_id": "12345678"
    }
  ]
}
```

- `chat_id` (non-bool integer) and `message_thread_id` (positive non-bool integer) identify the
  topic; `(chat_id, message_thread_id)` pairs must be unique.
- `role` (required) and `tools` entries are safe tokens (`[A-Za-z0-9_.-]{1,64}`); `name` is an
  optional single-line string (up to 128 chars); `tools` defaults to `[]` (deduplicated, order
  preserved); `can_notify` defaults to `false`; `owner_user_id` is optional and validated like
  `telegram_user_id`.
- Missing file → legacy behavior: no topic block in the request context and no permissions.
- Existing file + unlisted topic → `unassigned` (`role: "unassigned"`, `tools: []`,
  `can_notify: false`).
- Invalid/unreadable file → fails closed to `unassigned` for every topic; logs
  `topics_config_invalid profile=… reason=…` or `topics_config_unavailable profile=… error_type=…`
  with reason codes/exception types only (never file contents or ids). The file is cached by
  `(mtime_ns, size)` and reloaded when it changes; invalid content is logged once per version.
- Messages without `message_thread_id` never read the file.
- **Request context:** `role`, `tools` and `can_notify` are forwarded inside the Hermes
  `[HarpyBot request context]` block (`topic_role`, `topic_tools`, `topic_can_notify`, plus
  `chat_id`, `message_thread_id`, `topic_name`/`topic_owner_user_id` when set). Raw Hermes slash
  control commands are still forwarded without the context block.
- **Enforcement:** the worker-side channel tools (§2.2) enforce `tools`, `can_notify` and
  `owner_user_id`; the profile's Hermes `config.yaml` toolset remains the hard boundary for native
  Hermes tools.
- **Channel lookup:** `find_channel(profile, alias)` matches `role` or `name`
  (trimmed, case-insensitive); several matches raise `TopicConfigError("ambiguous_channel")`.
- **Registration (write path):** `register_topic(profile, topic)` is used by `/newtopic`. It takes
  an in-process lock plus a POSIX advisory `flock` on the sidecar `topics.json.lock`, re-reads and
  validates the current file (an invalid existing file is never overwritten:
  `TopicWriteError("invalid_existing_config")`), rejects duplicate `(chat_id, message_thread_id)`
  (`duplicate_topic`) and colliding role/name aliases (`duplicate_alias`), appends the entry
  (preserving unknown fields on existing entries) and replaces the file atomically (temp file +
  `fsync` + `os.replace`, mode `0644`, no temp file left behind). `precheck_new_topic` runs the
  alias checks before calling Telegram. Writes require `/workspaces/<profile>/` to be writable by
  the worker user (uid 10001; `/workspaces` is created writable in the container: `drwxrwxrwx` on
  Docker Desktop bind mounts); a write failure surfaces as a safe reply with the already-created
  Telegram `message_thread_id`.

### 2.2 Forum topic operations and cross-channel tools (`src/worker/topic_commands.py`, `channels.py`, `mcp_server.py`)

**`/newtopic` admin command** (handled by the worker, never sent to Hermes; requires
`profile == "admin"` — Lambda routing guarantees only admin-allowlisted senders reach the admin
profile):

```
/newtopic role=<role> [name=<topic name>] [tools=<tool1,tool2>] [notify=<true|false>]
```

- Options in any order; `name` may contain spaces (runs until the next `key=` option). Defaults:
  `name = role`, `tools = []`, `notify = false`. Invalid input replies with a reason code and
  `USAGE_TEXT` without raw-text echo. `/newtopic@<bot>` mention is accepted.
- Target forum chat: the current chat when the command is sent in a group/supergroup; in the admin
  private chat it uses the single distinct `chat_id` found in `/workspaces/admin/topics.json`
  (otherwise it asks the admin to send the command inside the forum).
- Flow: parse → pre-check aliases → `TelegramClient.create_forum_topic(chat_id, name)`
  (`createForumTopic`) → `TopicRegistry.register_topic("admin", TopicConfig(chat_id,
  message_thread_id, name, role, tools, can_notify, owner_user_id=<sender telegram_user_id>))` →
  reply in the originating chat/topic. Outcomes: `topic_created`, `topic_rejected` (not admin,
  bad syntax, no target forum, alias collision), `topic_failed` (Telegram error, or topic created
  but `topics.json` could not be written — the reply then includes the created
  `message_thread_id`). The SQS message is deleted after the reply; command handling never enters
  the retry/poison-pill policy, so an SQS redelivery cannot create a duplicate Telegram topic.
  Logs: `topic_command outcome=created|rejected|failed [reason=…|stage=…] profile=…` without the
  topic name or ids.

**Turn context token (`ToolContextRegistry`):** when a non-command turn runs in a registered topic
and the MCP server is wired, the worker registers a random `tool_context_token` (TTL
`TOOL_CONTEXT_TTL_SECONDS`, default 900 s) bound server-side to `(profile, chat_id,
message_thread_id, owner_user_id=<sender telegram_user_id>, role)`, adds `owner_user_id: <sender>`
and `tool_context_token: <token>` to the `[HarpyBot request context]` block, and revokes the token
in a `finally` block as soon as the Hermes turn (including the Telegram reply) ends. Messages
without a topic, legacy profiles without `topics.json` and slash-command turns get no token.

**MCP endpoint (`src/worker/mcp_server.py`):** a stdlib `ThreadingHTTPServer` started by the worker
(binding `0.0.0.0:8787` by default — `TOOLS_SERVER_HOST` / `TOOLS_SERVER_PORT`, `0` disables;
compose `expose: ["8787"]` only, never a host port). `POST /mcp` speaks JSON-RPC 2.0 MCP Streamable HTTP
with `Content-Type: application/json` responses: `initialize` (legacy handshake; echoes the
requested version when it is one of `2025-11-25`, `2025-06-18`, `2025-03-26`, `2024-11-05`, else
`2025-11-25`), `notifications/*` → `202` empty, `ping` → `{}`, `tools/list`, `tools/call`
(`isError: true` with a safe message for `ChannelToolError`). Unknown methods → `-32601`, unknown
tool / invalid params → `-32602`, malformed JSON → `-32700`, non-object → `-32600`; `GET`/`DELETE`
→ `405 Allow: POST`; wrong path → `404`; bodies over 256 KiB → `413`. Authentication:
`Authorization: Bearer <token>` must equal one of the per-profile `HERMES_*_API_KEY` values
(`hmac.compare_digest`); the matched profile is passed to the tools service. Requests without a
valid bearer get `401`. Bind failures at startup log `tools_server_failed error_type=…` and the
poll loop continues without the MCP endpoint; `Worker.run` stops the server in its `finally`.

**Out-of-band control commands (`src/worker/control.py`):** the `harpy-iac` Lambda writes
admin-only action payloads to `harpy-bot-control-queue` (never the main queue), strictly
validated by `parse_control_payload` (invalid payloads/unknown actions are logged and
discarded without a Telegram reply; only the `admin` profile is accepted — non-admin payloads
are rejected with `control_command_rejected reason=not_admin`):

```json
{"v": 1, "action": "stop_all", "request_id": "<uuid>", "requested_at": 1760000000,
 "profile": "admin", "chat_id": -100123, "chat_type": "supergroup", "from_id": 456,
 "message_id": 790, "message_thread_id": 42}
```
```json
{"v": 1, "action": "pc_off", "request_id": "<uuid>", "requested_at": 1760000000,
 "ttl_seconds": 60, "profile": "admin", "chat_id": 123, "chat_type": "private",
 "from_id": 456, "message_id": 790, "message_thread_id": null}
```
```json
{"v": 1, "action": "pc_cancel", "request_id": "<uuid>", "requested_at": 1760000000,
 "profile": "admin", "chat_id": 123, "chat_type": "private", "from_id": 456,
 "message_id": 790, "message_thread_id": null}
```

Legacy `{"v":1,"command":"stop","scope":"topic|all",...}` payloads remain accepted for
`admin` only during rollout. Chat context fields are used only for Telegram replies.
A daemon `ControlListener` thread long-polls the control queue (enabled only when
`SQS_CONTROL_QUEUE_URL` is set). Commands older than `CONTROL_STOP_MAX_AGE_SECONDS` are
discarded silently. Tuning env vars: `SQS_CONTROL_QUEUE_URL`, `CONTROL_WAIT_TIME_SECONDS`,
`CONTROL_MAX_MESSAGES`, `CONTROL_POLL_ERROR_BACKOFF_SECONDS`, `CONTROL_STOP_MAX_AGE_SECONDS`,
`HARPY_POWER_DIR` (default `/run/harpy-power` inside the container), `HERMES_RUN_POLL_INTERVAL_SECONDS`.
Logs never contain chat ids, tokens or message text.

- **`stop_all`**: sets the `StopAllBarrier` watermark (`requested_at`), asks
  `ActiveTurnRegistry.request_stop(scope="all")` to stop every active turn (main and nested
  channel turns) through `HermesRunHandle.request_stop()` (`POST /p/<profile>/v1/runs/<run_id>/stop`;
  a stop requested before the run starts is delivered as soon as the handle attaches),
  invokes the processor cleanup callback (`clear_pending_failures()`), replies when nothing is
  running/already stopping/failed and deletes the message. Outcomes/logs keep
  `stop_requested` (processor sends “Execution stopped.” in the topic and deletes the main
  message), `nothing_running`, `already_stopping`, `stop_failed`.
  **Pending queued tasks invalidation:** the worker requests `SentTimestamp` from
  `harpy-bot-queue`; any message sent before the latest `stop_all` watermark
  (`sent_ms <= requested_at * 1000`) is deleted without processing/replying
  (`message_discarded reason=stop_all`, `outcome=discarded_stop_all`) both in `Worker.poll_once`
  and in `MessageProcessor.handle_message` (closing the race with the listener thread).
  Messages sent after the stop keep normal processing.
- **`pc_off` (no LLM)**: atomically writes `shutdown-request.json` (temp file in the same
  directory + `fsync` + `os.replace`, no leftover temp) into `HARPY_POWER_DIR` with
  `{"request_id", "requested_at", "ttl_seconds"}`, logs and deletes the control message. It
  sends **no** Telegram success reply because the webhook Lambda already sent the single
  confirmation; missing/non-directory/unwritable `HARPY_POWER_DIR` logs a clear error
  (`power_command action=pc_off outcome=failed reason=power_dir_missing|power_dir_not_directory|write_failed`)
  and replies a failure message; nothing is created outside the directory.
- **`pc_cancel` (no LLM)**: atomically writes `cancel-request.json`
  (`{"request_id", "cancelled_at"}`) and removes `shutdown-request.json` if it exists. This
  covers cancels that arrive after the watcher already consumed `shutdown-request.json` during
  the 30s window. No success reply (the Lambda confirms the cancellation); missing/unwritable
  directory logs and replies failure.
- **Host `power_watcher.ps1` (`scripts/host/`)**: polls `HARPY_POWER_DIR` every 5s
  (`-PollSeconds`, `-Once` for a single cycle). When `shutdown-request.json` exists it
  validates the JSON (`request_id` UUID, numeric `requested_at`, positive `ttl_seconds`) and
  TTL (`now - requested_at > ttl_seconds` → expired: deletes the file, logs and does **not**
  act — this covers the watcher being offline at `pc_off` time). Valid requests delete
  `shutdown-request.json` **before** waiting the cancel window (~30s, configurable
  `-CancelWindowSeconds`) while polling `cancel-request.json` for the same `request_id`
  (consumed/invalid/stale cancel files are removed); a matching cancel logs and aborts before
  Docker/HTTP/OS. Otherwise it runs `docker compose --project-directory $HARPY_COMPOSE_DIR
  -f $HARPY_COMPOSE_FILE stop`: **exit != 0 aborts the cycle** without calling
  `/power/schedule-off` or shutting down. Only on exit 0 it POSTs
  `${HARPY_POWER_API_URL}/power/schedule-off` with
  `Authorization: Bearer ${HARPY_POWER_API_TOKEN}` and
  `{"request_id": "<same uuid>", "delay_seconds": 180}`; on HTTP failure
  `HARPY_POWER_ON_API_ERROR=continue` (default) logs and proceeds, `abort` logs and skips
  shutdown. Then it runs `shutdown.exe /s /t 15` (Windows) or `shutdown -h now` (Linux); if
  that command fails (exit != 0) it immediately POSTs
  `${HARPY_POWER_API_URL}/power/cancel-off` with the same `request_id` and logs the incident.
  `DRY_RUN=1` (or `-DryRun`) logs every command and HTTP payload (token redacted as
  `<redacted>`) without executing `docker compose stop`, real HTTP or OS shutdown.
  Configuration resolution: explicit parameter > process env > `<repo>\.env` > default.
  Standardized env vars: `HARPY_POWER_API_URL`, `HARPY_POWER_API_TOKEN` (same value as SSM
  `/harpy-bot/power-api-token`), `HARPY_POWER_DIR` (host `./power`; container
  `/run/harpy-power`), `HARPY_COMPOSE_DIR`, `HARPY_COMPOSE_FILE`,
  `HARPY_POWER_ON_API_ERROR`, `DRY_RUN`. Logs go to `<repo>\logs\power-watcher.log`; the
  token is never logged.
  **Boot without login (Windows):** `register-tasks.ps1` (called by `run-harpy.ps1` when
  elevated) registers `HarpyBotAgent-PowerWatcher` running as `SYSTEM`
  (`-UserId SYSTEM -LogonType ServiceAccount -RunLevel Highest`, trigger `AtStartup`,
  action `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden
  -File "<repo>\scripts\host\power_watcher.ps1"`). The task is registered with unlimited
  execution time (`-ExecutionTimeLimit ([TimeSpan]::Zero)` → `PT0S`), restart on failure
  (`-RestartCount 3 -RestartInterval 1 min`), `-AllowStartIfOnBatteries`
  (`DisallowStartIfOnBatteries = $false`) and `-DontStopIfGoingOnBatteries`
  (`StopIfGoingOnBatteries = $false`), plus a 5-minute repetition trigger so a silent exit is
  restarted (`MultipleInstances=IgnoreNew` skips the tick while the daemon is alive; Task
  Scheduler restart-on-failure alone never restarts an exit-0 run). Prefer
  `Startup`/`SYSTEM` over `-PowerWatcherTrigger Logon`: on Windows 11 with Windows Terminal as
  the default terminal an interactive task's hidden console is hosted by a visible Windows
  Terminal window, and closing that window stops the watcher (Task Scheduler then reports the
  run as successful with result 0, so it stays `Ready`). The `-WindowStyle Hidden` flag does not
  hide that Windows Terminal window. On Linux use a systemd unit
  (`ExecStart=/usr/bin/pwsh -NoProfile -File /opt/harpy/scripts/host/power_watcher.ps1`,
  `Restart=always`, `WantedBy=multi-user.target`). Set the env vars in the task/systemd unit
  (`EnvironmentVariables` / `Environment=`) or in `<repo>\.env`.
  **Daemon resilience:** every poll cycle runs inside `try/catch` (a transient error, locked
  file or malformed request is logged as ERROR and the next 5s tick keeps polling; TTL expiry
  deletes the file and returns to the loop), and `HARPY_POWER_API_URL` is trimmed of trailing
  slashes before appending `/power/schedule-off` or `/power/cancel-off`, so a URL ending in
  `/` never produces `//power/...`.
  **Offline behavior:** if the watcher is offline when `pc_off` arrives, the file stays on
  disk and is discarded by the 60s TTL on the next boot/poll (never replayed); the
  `shutdown-request.json` is deleted before waiting so a reboot cannot loop a shutdown.
  `/pcoff` + `/pccancel` + `power_watcher.ps1` is the only shutdown path.

**Hermes wiring (verified against `nousresearch/hermes-agent:v1.0.7` / MCP SDK 2.3.0):** `seed.py`
renders a native `mcp_servers.harpy_channels` block into every named profile's `config.yaml`
(`url: http://worker:8787/mcp`, `protocol: legacy`, `trust: full`, `timeout: 300`, `headers:
Authorization: Bearer <that profile's HERMES_<PROFILE>_API_KEY>`); the host `default` profile gets
no entry. With `protocol: legacy` Hermes calls `session.initialize()` (2025-11-25) instead of the
newer `server/discover` flow. `mcp_servers` is included automatically in the `api_server` toolset
resolution (`_get_platform_tools` merges enabled MCP servers; the toolset is `harpy_channels` /
`mcp-harpy_channels`), the security filter keeps the HTTP entry, and Hermes's
`validate_config_structure` reports no issues for the rendered configs. Tools are exposed to the
model as `mcp__harpy_channels__ask_channel` and `mcp__harpy_channels__dispatch_to_channel`. The
protocol exchange was exercised against the real Hermes MCP SDK in the container
(`initialize` → `notifications/initialized` → `tools/list` → `tools/call`).

**Tool authorization** (`ChannelTools.call(tool_name, arguments, profile=<bearer profile>)`):

1. Arguments: `tool_context_token`, `canal` (≤128 chars) and `pergunta` (`ask_channel`) or `acao`
   (`dispatch_to_channel`), non-empty text ≤4000 chars. Missing/invalid → `invalid_arguments`.
2. The token must be active and bound to the authenticated `profile` → else `no_active_context`.
3. Source topic = `topics.resolve(profile, chat_id, message_thread_id)` from the token: must be a
   registered topic (not `unassigned`) → else `source_not_registered`; its `tools` must include
   the tool → else `tool_not_allowed`; when the source declares `owner_user_id` it must equal the
   token's `owner_user_id` (the sender) → else `source_owner_mismatch`.
4. Destination = `topics.find_channel(profile, canal)` in the **same profile's** `topics.json`:
   missing → `channel_not_found`; ambiguous → `channel_ambiguous`; same topic as the source →
   `same_channel`; `owner_user_id` missing → `channel_owner_missing`; different from the sender's
   `owner_user_id` → `channel_owner_mismatch`; `can_notify: false` → `channel_notify_disabled`
   (checked for both tools).
5. Single-flight guard: only one nested channel turn at a time; concurrent/nested calls get
   `nested_call_in_progress` (nested turns receive no token, so dispatch loops are impossible).

**Behavior:** `ask_channel(canal, pergunta)` runs a Hermes turn for the destination topic using the
same profile and the destination topic's session id/key from `SessionRegistry` (409 recovery via
the shared `turns.chat_with_recovery`), with the destination's request-context block plus
`owner_user_id: <sender>`, `channel_request: ask_channel` and `source_channel_role: <source role>`;
it returns the answer (truncated to 8000 chars) and posts **nothing** to Telegram.
`dispatch_to_channel(canal, acao)` runs the same kind of turn and then posts the result in the
destination topic with `send_message(chat_id, result, message_thread_id=…)`; it returns a short
confirmation. Hermes failures → `channel_call_failed`; a stop requested for the source topic
cancels the nested run too → `channel_call_cancelled`; Telegram send failure after the action ran
→ `dispatch_delivery_failed` (the message states the action was executed). Nested turns are
registered in `ActiveTurnRegistry` under the source topic key (`context.chat_id`,
`context.message_thread_id`) so `/stop` for that topic cancels the parent turn and its in-flight
nested channel turns together. Logs:
`channel_tool tool=… profile=… outcome=ok`, `channel_tool_failed tool=… stage=hermes|telegram_send
error_type=… status_code=…`, `mcp_tool_call tool=… profile=… outcome=ok|denied reason=…`,
`mcp_tool_call_failed tool=… profile=… error_type=…` — never tokens, prompts, chat/user ids or
message text.

### 3. Hermes bridge (`src/worker/hermes.py`)

- Endpoints (runs API): `POST {HERMES_BASE_URL}/p/{profile}/v1/runs` (default
  `HERMES_BASE_URL=http://hermes:8642`) returns `202 {"run_id", "status": "started"}`;
  `GET .../v1/runs/{run_id}` is polled every `HERMES_RUN_POLL_INTERVAL_SECONDS` (default 0.25s)
  until a terminal status (`completed` → `output`, `cancelled`/`interrupted` →
  `HermesRunCancelled`, `failed` → `HermesError`); `POST .../v1/runs/{run_id}/stop` requests a
  hard interrupt (200/202 accepted, 404/409 treated as already finished). `HERMES_TIMEOUT_SECONDS`
  (default 300s) bounds the wait and triggers a best-effort stop before raising `HermesError`.
- Headers/body: `Authorization: Bearer <HERMES_<PROFILE>_API_KEY>`, `Content-Type: application/json`,
  `X-Hermes-Session-Key`; body `{"model": HERMES_MODEL_ALIAS, "input": text, "session_id": session_id}`.
  `HERMES_MODEL_ALIAS` defaults to `hermes-agent`, which matches the host profile's
  `API_SERVER_MODEL_NAME` (the "virtual model" alias) so Hermes runs each profile with the model
  configured in that profile's `config.yaml`. `chat()` accepts `on_run_started(handle)` so the
  worker can attach the run handle to its active turn before polling; the reply `output` is
  returned stripped and still carries `MEDIA:`/`MEDIA_DOC:` lines untouched for the Telegram
  client.
- Request context: the worker prepends a `[HarpyBot request context]` block to the user message
  with `profile`, `telegram_user_id`, the resolved `workspace` path
  (`/workspaces/<telegram_user_id>`) and, for `casa`, `shared_workspace` (`/workspaces/shared/casa`).
  `HermesClient.chat(..., context=...)` supports the same prepending directly for API callers.
  Raw Hermes slash control commands (`/reset`, `/discard`, `/new`, …; leading whitespace and
  `@bot` mention allowed, paths like `/usr/bin` excluded) are forwarded untouched without the
  context block so Hermes can recognize them natively.
- Response: `choices[0].message.content` (string or list of `text`/`output_text` parts), stripped;
  empty content, invalid JSON and non-200 raise `HermesError` with only a safe message, optional
  `status_code` and the safe OpenAI-style `error.code` token in `error_code` (for example
  `unknown_execution` on HTTP 409), never the response body.
- Session fork: `HermesClient.fork_session(source_session_id=..., new_session_id=...)` posts
  `{"session_id": new_session_id}` to `POST {HERMES_BASE_URL}/p/{profile}/api/sessions/<id>/fork`
  (Hermes' native transcript fork) so a paused session's conversation can continue on a fresh id.
- Timeouts: read timeout `HERMES_TIMEOUT_SECONDS` (default 300 s), connect timeout
  `HERMES_CONNECT_TIMEOUT_SECONDS` (default 10 s).

### 4. Worker pipeline and failure semantics (`src/worker/processor.py`, `src/worker/worker.py`)

Per SQS message (`MessageProcessor.handle_message`):

1. `parse_payload` — invalid → log + delete, outcome `discarded_invalid`.
2. Compute attempt: `max(SQS ApproximateReceiveCount, local_failures + 1)`; the local counter is a
   fallback for queues/fakes without the attribute and is cleared whenever the message is deleted.
3. Touch `ACTIVITY_FILE_PATH` (best effort; reserved for a future idle watchdog).
3a. Admin control command: text matching `/newtopic …` is handled in the worker (never sent to
    Hermes — see §2.2) and returns `topic_created`, `topic_rejected` or `topic_failed`.
4. Resolve and create the sender workspace: validate `telegram_user_id` (digits/alphanumeric
   only, path traversal rejected), `mkdir -p /workspaces/<telegram_user_id>` (plus
   `/workspaces/shared/casa` for `casa`) and build the workspace request-context block.
   The turn is registered in `ActiveTurnRegistry` (when wired) and unregistered in a
   `finally` block; `HermesRunCancelled` (from `/stop`) skips the Hermes reply and retry
   policy, sends “Execution stopped.” in the same topic, deletes the SQS message and returns
   outcome `stopped`.
5. Start `ProcessingHeartbeat`: every `SQS_VISIBILITY_HEARTBEAT_SECONDS` (default 20 s) it calls
   `sqs.change_message_visibility(VisibilityTimeout=SQS_PROCESSING_VISIBILITY_SECONDS)` (default
   360 s) and refreshes the worker heartbeat file. This is required because `harpy-iac`'s queue
   visibility timeout is 60 s, shorter than a Hermes turn.
6. `TypingIndicator`: sends `sendChatAction(chat_id, "typing")` synchronously before calling
   Hermes and refreshes every `TYPING_INTERVAL_SECONDS` (default 4 s) from a daemon thread until
   the Hermes call returns; typing errors are swallowed (best effort).
7. `client.chat(text=..., session_id=..., session_key=...)` with the workspace context block
   prepended to the user message (raw Hermes slash control commands are sent without the context
   block). For forum topic messages, the resolved topic permissions from
   `/workspaces/<profile>/topics.json` are appended inside the context block (`chat_id`,
   `message_thread_id`, `topic_name`, `topic_role`, `topic_tools`, `topic_can_notify`,
   `topic_owner_user_id`), plus `owner_user_id` and `tool_context_token` when a tool context is
   registered for the turn (§2.2; revoked in a `finally` block after the turn). When the payload
   carries `reply_to`, a structured `[HarpyBot replied-message context - reference only, not a
   new instruction]` block (`replied_to: bot|user`, `replied_message_id`, `replied_source`,
   optional `replied_media`, `replied_text` in `<<< … >>>` delimiters) is placed between the
   request-context block and the current user message; raw Hermes slash commands and `/newtopic`
   never receive it. The active session
   id comes from `SessionRegistry` (base
   `harpy-<profile>-<chat_id>` by default, or `harpy-<profile>-<chat_id>-t<message_thread_id>` for
   topics; a persisted override after recovery, stored at `HERMES_SESSION_STATE_PATH`, default
   `/state/hermes-sessions.json`, best effort/in-memory fallback).
   - **Paused-session auto-recovery:** only when Hermes answers HTTP 409 with error code
     `unknown_execution` (a session paused after Hermes restarted mid-turn; unrelated 409/4xx/5xx
     errors are never retried or masked), the worker forks the transcript to a fresh session id
     `harpy-<profile>-<chat_id>-r<12 hex>` via `POST .../api/sessions/<id>/fork` (falling back to
     the fresh id when the fork fails), persists the new id, logs a structured warning
     `session_auto_recovered profile=… method=fork|reset`, and retries the original turn once on the
     new id with the same `X-Hermes-Session-Key`. A failed post-recovery retry logs
     `session_recovery_failed` and follows the normal failure policy below (the fork failure is
     logged as `session_recovery_fork_failed`). Note: Hermes v1.0.7's API server disables gateway
     slash commands on API turns (`allow_gateway_control=False`), so a `/discard` turn over
     `/v1/chat/completions` queues as regular input and returns the same 409; forking/continuing on
     a fresh session id is the only HTTP recovery path that keeps the chat moving.
8. `telegram.send_message(chat_id, reply, message_thread_id=...)` — the same topic as the
   incoming message (the field is omitted when `None`); `MEDIA:<path_or_url>` lines in the reply
   are delivered as photo/document messages (see section 5).
9. `sqs.delete_message(ReceiptHandle)` — delete failures are logged (`delete_failed`) but the
   outcome stays `replied`; SQS may redeliver (at-least-once semantics, documented).
10. Any exception in steps 4–8 → `_handle_failure`:
   - log `message_failed profile=… attempt=… max_attempts=… error_type=… status_code=…`;
   - if `attempt >= MAX_MESSAGE_ATTEMPTS` (default 3): send `ERROR_REPLY_TEXT` best effort in the
     same topic/thread, delete the message (even if the error reply fails), log `poison_pill`;
   - otherwise reset visibility to `SQS_RETRY_DELAY_SECONDS` (default 15 s) and return
     `retry_scheduled`; visibility reset failures are logged (`retry_visibility_failed`).

Loop (`Worker.run`): installs `SIGTERM`/`SIGINT` handlers that set a stop event (an in-flight
message is allowed to finish; a message interrupted by container stop is not deleted and is
redelivered later), calls `poll_once` repeatedly (`receive_message(QueueUrl, MaxNumberOfMessages,
WaitTimeSeconds, MessageSystemAttributeNames=["ApproximateReceiveCount"])`), and backs off
`POLL_ERROR_BACKOFF_SECONDS` (default 5 s) after poll errors. It also starts/stops the
`ControlListener` thread when `SQS_CONTROL_QUEUE_URL` is set (a listener failure is logged as
`control_listener_failed` and the main poll loop keeps running).

Healthcheck: `python -m worker.healthcheck` exits 0 when `WORKER_HEARTBEAT_PATH` (default
`/tmp/worker-heartbeat`) was modified within `WORKER_HEARTBEAT_MAX_AGE_SECONDS` (default 90 s). The
poll loop refreshes it at least every long-poll wait, and `ProcessingHeartbeat` refreshes it during
long Hermes turns, so a stale file means the worker is stuck.

### 5. Telegram client (`src/worker/telegram.py`)

- `send_chat_action(chat_id, "typing", message_thread_id=None)` and
  `send_message(chat_id, text, message_thread_id=None, reply_to_message_id=None, topic_label=None)`;
  plain text (no `parse_mode`), `link_preview_options.is_disabled = true`. `message_thread_id` is
  attached to every chunk of `sendMessage`, to media/`sendDocument` requests and to
  `sendChatAction` only when set (positive integer), so topic replies and typing indicators stay
  inside the topic while private chats, regular groups and the forum General topic omit the field.
  Optional `reply_to_message_id` is preserved on text, Markdown-document, media and fallback requests.
- **Long replies become Markdown documents:** `send_message` is the single transport choke point
  for agent replies, `dispatch_to_channel`, control replies and any cron delivery. When the body
  exceeds `TELEGRAM_LONG_REPLY_THRESHOLD_CHARS` (default `3800`, valid `1..4096`) or the final
  payload exceeds Telegram's `4096` UTF-16 units, it is uploaded in memory via `sendDocument`
  (multipart, `text/markdown`, UTF-8, original Markdown with no Telegram escaping, no temp files).
  Filename: `harpy-<label>-YYYYMMDD-HHMMSS.md`, where `<label>` is the sanitized (`[a-z0-9-]`,
  max 40 chars) topic name/role passed by the processor or `dispatch_to_channel`, else
  `topico-<message_thread_id>` in a topic, else `general`; the timestamp uses `TZ` or
  `America/Sao_Paulo` by default. The caption is plain text (no `parse_mode`) with a preview of up
  to 600 chars/UTF-16 budget plus `Full response attached: <filename>`, always `<= 1024` UTF-16
  units. If `sendDocument` fails (`TelegramError`), the failure is logged as
  `long_reply_document_failed` (type/status only) and the original text falls back to paced
  `sendMessage` chunks. Chat history/sessions are untouched and explicit `MEDIA_DOC:` directives
  keep their own behavior.
- `MEDIA:` directives: lines starting with `MEDIA:` in a reply are parsed by
  `parse_media_directives` and removed from the text. A short remaining text (<= 1024 UTF-16
  units) with exactly one photo is sent as `sendPhoto` with the text as `caption`; otherwise the
  text is sent with `sendMessage` and each media item follows. Local files are uploaded as
  multipart/form-data (`sendPhoto` for `.png/.jpg/.jpeg/.webp` <= 10 MB, `sendDocument` for
  larger or other files); `http(s)` URLs use the JSON URL fields or `sendPhoto`/`sendDocument`.
  Missing or unreadable local files fall back to plain text containing the original `MEDIA:` line.
  Inline Markdown data images `![alt](data:image/<subtype>;base64,<payload>)` and
  `MEDIA:data:image/...;base64,...` are also extracted and removed from the text: the base64 payload
  (whitespace/newlines ignored) is decoded to bytes and uploaded via multipart `sendPhoto`
  (`jpeg`/`jpg`/`png`/`webp`, <= 10 MB) or `sendDocument` (larger), preserving `chat_id`,
  `message_thread_id` and the caption rules. Invalid base64/subtypes are replaced by a short
  `[invalid embedded image]` notice and logged as `embedded_image_invalid` without leaking the blob.
  `chat_id` and `message_thread_id` are preserved on every media request. `send_photo` and
  `send_document` are also public helpers.
- `split_message`: chunks at most 4096 **UTF-16 code units** (`utf16_length`), never splitting a
  surrogate pair; prefers `\n\n`, then `\n`, then space boundaries, hard-cutting only when needed;
  whitespace-only chunks are dropped; split separators are consumed.
- Pacing: sleeps `TELEGRAM_SEND_INTERVAL_SECONDS` (default 1.0 s) between consecutive text chunks
  and between text/media messages.
- `429`: sleeps `parameters.retry_after` (clamped 0–120 s, default 1 s) and retries up to
  `TELEGRAM_MAX_RETRIES` (default 3); exhausted retries raise `TelegramError(status_code=429)`.
- Other non-200, `ok: false`, invalid JSON and timeouts raise `TelegramError` whose message only
  contains a generic text, exception type or HTTP status — never the body, URL or token.
- `create_forum_topic(chat_id, name)` calls `createForumTopic` (name: 1–128 chars, single line) and
  returns the new `result.message_thread_id` (positive non-bool integer; anything else raises
  `TelegramError`). Same 429 retry and error-safety rules as the other methods.

### 6. Logging and privacy (`src/worker/logging_setup.py`)

- Format: `%(asctime)s %(levelname)s %(name)s %(message)s` to stdout.
- `httpx`, `httpcore`, `h11`, `urllib3`, `botocore`, `boto3`, `s3transfer` are pinned to WARNING so
  request URLs (the Telegram token is part of the URL path) and AWS request headers are never logged.
- Never log: message text, `chat_id`, `from_id`, `message_id` (Telegram), workspace user ids,
  session ids, tokens (including `tool_context_token` and MCP bearers), API keys, `str(exc)` or
  tracebacks. Allowed: profile name, attempt counts, SQS/HTTP status codes, exception type names,
  error-code tokens and outcome labels (including `session_auto_recovered`,
  `session_recovery_failed`, `session_recovery_fork_failed`, `topics_config_invalid`,
  `topics_config_unavailable`, `topic_command`, `topic_command_reply_failed`, `channel_tool`,
  `channel_tool_failed`, `mcp_tool_call`, `mcp_tool_call_failed`, `tools_server_started`,
  `tools_server_failed`, `tools_server_stop_failed`). The stdlib `http.server` access log is
  silenced and handler errors log only `mcp_request_error`.
- `ConfigError`, `PayloadError`, `HermesError`, `TelegramError` and `SeedError` messages are built
  from variable names, reason codes and status codes only.

## Conversation missions (`src/worker/missions.py`, `mission_engine.py`, `mission_scheduler.py`, `mission_tools.py`)

Optional, provider-agnostic engine for tracking conversations with external contacts
(enabled when `HARPY_MISSIONS_WEBHOOK_SECRET` is set). State lives per profile in
`/workspaces/<profile>/missions.json` (locked atomic writes) with an append-only
`missions_audit.jsonl`. Owners manage missions in natural language in Telegram (no slash
commands); Hermes calls the narrow worker MCP tools `create_mission`, `list_missions`,
`update_mission_status`, `approve_mission_reply`, `reject_mission_reply`, and
`answer_mission_escalation`. The worker owns every state transition, the sensitive-data
(DLP) filter, quiet hours, deadlines, follow-up caps, and outbound delivery.

- Statuses: `active`, `pending_approval`, `waiting_owner`, `paused`, `scheduled`, `closed`.
  At most one non-closed mission (including `scheduled`) exists per channel + target chat.
- `create_mission` accepts an optional `initial_message`. It is DLP-checked and delivered
  by the worker; on a DLP violation or delivery failure the mission is kept in
  `pending_approval` with the text as `pending_reply`.
- **Scheduled start (`start_at`):** optional ISO-8601 timestamp with an explicit timezone
  offset on `create_mission`, normalized to UTC. Naive or invalid timestamps, values in the
  past, and values not strictly before `deadline_at` are rejected. A future `start_at`
  stores the mission as `scheduled` and keeps `initial_message` in
  `scheduled_initial_message` without sending it; the opening message is DLP-checked at
  creation (violations are reported in the tool result) and checked again at activation.
- **Activation:** the worker's deterministic mission scheduler (never a Hermes cron job)
  activates due `scheduled` missions. The transition out of `scheduled` is a single locked
  compare-and-set, so ticks, restarts, and an owner "start now" cannot activate or send
  twice. The scheduler loop runs a tick immediately when the worker starts, so a mission
  whose `start_at` passed while the host was powered off is activated on startup
  (catch-up). If `deadline_at` also passed while off, the mission is closed with
  `deadline_reached` and the owner is notified; nothing is sent.
  - `approve` mode: the stored opening message becomes `pending_reply` in
    `pending_approval` and the originating Telegram topic is notified. Nothing is sent
    until the owner approves.
  - `auto` mode: the opening message is sent through the normal dispatch path, unless
    quiet hours apply, in which case it is held as `pending_reply` on the now `active`
    mission and flushed by the scheduler when quiet hours end. DLP violations, the
    outbound cap, missing delivery, and delivery errors fail closed to `pending_approval`.
    Before sending, the mission is marked `activation_dispatch_claimed`; if a restart
    interrupts the send, the next tick moves it to `pending_approval` instead of resending.
  - Without an opening message, the mission becomes `active` and the owner is notified
    that it started.
- **While scheduled:** no follow-ups and no evaluation. Inbound messages from the contact
  are recorded in history (deduplicated) and the owner is notified in the originating
  topic; the mission is not started early and nothing is replied.
- **Managing scheduled missions:** `list_missions` includes `scheduled` missions with
  `start_at`. `update_mission_status` with `start_at` reschedules a scheduled mission,
  with `status: "active"` starts it now (same activation path), and with
  `status: "closed"` cancels it. Pausing keeps it scheduled-but-paused; resuming before
  `start_at` returns it to `scheduled`.
- **Modes (`approve`, `hybrid`, `auto`):** `approve` (worker fail-closed default when omitted) holds every reply for owner approval; `auto` sends all DLP-safe replies; `hybrid` (recommended default in admin `SOUL.md`) sends low-risk info-gathering replies automatically and holds commitments/confirmations/payments/personal data for approval. The evaluator classifies `risk_level` (`low`|`high`, missing/unknown fails closed to `high`), and the worker also runs a deterministic accent-insensitive pt-BR/EN commitment guard (`inspect_commitment_guard`) that forces approval regardless of LLM output. After an automatic send in `hybrid` mode, the worker notifies the originating topic with what the contact said and what was sent. Optional `HARPY_MISSIONS_OWNER_TAKEOVER_ON_FROM_ME=true` pauses an active mission when a non-echo `from_me` outbound message arrives from the webhook.
- **`reply_and_close`:** the evaluator may send a final reply and close the mission in one step (`reply_and_close`, or `close` with `reply_text`). The reply goes through the same mode/DLP/guard/quiet-hours checks; when held for approval or deferred by quiet hours, `pending_close_reason` and `pending_close_summary` are persisted and executed automatically when the reply is sent (rejecting clears the close intent without sending or closing).
- **Next-step suggestions:** the evaluator may attach up to 5 structured `suggestions` (`referral` with label + phone or URL/handle + note, or `follow_up_at` with date + note), each with an optional `opening_message` (max 500 characters), on close. The evaluator prompt includes the current date in the display timezone; before persisting, the worker drops invalid or past follow-up dates and resolves day/month dates to their next occurrence. Suggestions are persisted on the mission and shown with their full opening message in the closing notification; accepted or rejected via `resolve_mission_suggestion` (or inline buttons). Accepting atomically creates the new mission and marks the suggestion accepted in one store transaction. Referral phones are normalized to the source mission's chat-id format; unusable or ambiguous numbers require an explicit `target_chat_id`. The stored opening message is used unless an explicit `initial_message` overrides it: referrals dispatch it immediately (held in `pending_approval` on DLP or commitment-guard flags), and follow-ups store it as `scheduled_initial_message` following the normal mode rules. The source deadline is inherited only if it leaves at least 2 days after the new start.
- **Pre-approved scheduled opening:** setting `preapprove_initial_message: true` on `create_mission` (or clicking the inline pre-approve button) stores a SHA-256 hash of `scheduled_initial_message` in `scheduled_initial_message_approved_hash`. At `start_at`, if the hash still matches, the worker sends the opening automatically (still subject to DLP, quiet hours, caps, and at-most-once delivery). Editing the text invalidates the hash.
- **Mission groups (`group`):** optional group name on `create_mission`. When all members of a multi-member group close, the worker emits one deduplicated consolidated pt-BR comparison assembled deterministically from each member's close summary (routine per-mission close notices without pending suggestions or hybrid auto-send are suppressed while siblings remain open).
- **Editing mission settings:** `update_mission_status` can change `mode`, `group` (null/empty clears), `subject` (null/empty clears), `max_outbound_messages` (1..100 and not below `outbound_count`), `deadline_at` (ISO-8601 with offset, future, after `start_at` when still scheduled; null clears), and `preapprove_initial_message` (binds the approval hash to the currently stored scheduled opening). These edits are rejected on closed missions and cannot be combined with `status`, `start_at`, `summary`, or `initial_message`. Changing mode does not send a pending draft. Each changed field is audited as `mission_settings_updated`.
- **Subject line:** optional `subject` on `create_mission` (max 120 chars) is persisted and returned by `list_missions`. Every mission notification adds `Assunto: ...` under the contact header (group summaries show it only per member), falling back to the first sentence of `objective` without splitting on common abbreviations or initials, truncated at a word boundary around 80 characters. When the mission has a group, `Grupo: ...` is shown too. Suggestion-created missions copy the source subject. Older files without `subject` load unchanged.
- **History inheritance:** `create_mission` accepts `inherit_history: true` to copy the history of the most recently closed mission for the same profile, channel, and chat if it was closed within 7 days. Outbound and follow-up counters stay at zero.
- **Owner-facing id redaction:** before the processor sends a Hermes reply to Telegram, known `m-` ids of that profile are replaced with the contact label. If the same line already contains the label or its short name (the part before `(` or ` - `), the id is removed together with its separator or parenthetical reference. Known `s-` suggestion ids are removed. Unknown lookalike strings are left unchanged.
- **Reply-loop guard:** in `auto` and `hybrid`, an automatic reply or follow-up is held for owner approval when the latest contact message has at least 15 characters and repeats an earlier contact message, or when at least 3 outbound messages were sent in the last 10 minutes.
- **Group summaries and owner closes:** missions closed by the owner remain in the consolidated comparison unless a newer member for the same chat exists in that group. A mission cancelled by the owner is also excluded if it never received a contact message. Pending suggestions of an owner-closed member are still notified, either individually or in the summary. The summary is still sent only when every remaining member is closed. A member scheduled far in the future still holds the summary until it finishes or is moved out of the group with the edit capability.
- **Reformatted pt-BR HTML notifications & inline buttons:** `format_mission_notification` / `render_mission_notification` renders pt-BR (configurable via `HARPY_MISSIONS_NOTIFICATION_LANGUAGE` and `HARPY_MISSIONS_DISPLAY_TIMEZONE`) using Telegram HTML with escaped dynamic text, bold contact names, blockquotes for messages/drafts, local timestamps, and no visible mission IDs or raw internal codes, falling back to plain text on HTML send failure. `MissionTelegramStateStore` (`mission_telegram_state.json`) maps Telegram `message_id` -> `mission_id` so replying to a notification invisibly injects `replied_mission_id` into `[HarpyBot replied-message context]`, tracks opaque callback tokens (`mcb:...`) bound to draft hashes for `Enviar` / `Editar` / `Cancelar` / suggestion buttons, and routes `Editar` replies deterministically in `MessageProcessor` without calling Hermes. Note: Telegram updates arrive via `harpy-iac`'s webhook Lambda -> SQS `harpy-bot-queue`, so forwarding `callback_query` updates in `harpy-iac` (and including `callback_query` in webhook `allowed_updates`) is required for inline button clicks in production; natural-language replies work immediately.
- Files written before this feature (without `start_at`, `scheduled_initial_message`,
  `activation_dispatch_claimed`, `schedule_activated`) load unchanged.

## Contact notices and approval-gated reply drafts (`src/worker/reply_drafts.py`)

Optional, provider-agnostic workflow for external messaging add-ons that post contact notices to
a registered Telegram forum topic and want approval-gated outbound replies (disabled fail-closed
when `HARPY_CONTACT_NOTICES_WEBHOOK_SECRET` is empty). State lives per profile in
`/workspaces/<profile>/reply_drafts_state.json` (locked atomic writes, bounded collections).

- **Webhook (`POST /webhooks/contact-notices`):** authenticated with
  `X-Contact-Notice-Webhook-Secret` (constant-time compare). Default `event: "notice"`
  validates that `(profile, telegram_chat_id, telegram_thread_id)` is a registered topic with
  `can_notify: true`, supports `idempotency_key` deduplication, posts the notice to Telegram,
  and persists `(chat_id, message_id) -> notice_id`. `event: "owner_answered"` invalidates
  pending drafts for `(profile, channel, target_chat_id)` and clears their inline buttons.
- **Reply context injection & inline instruction:** when the owner replies to a contact notice or a
  reply draft bubble in Telegram, `MessageProcessor` injects `replied_contact_notice_id`,
  `replied_contact_label`, and (for draft bubbles) `replied_reply_draft_id` into
  `[HarpyBot replied-message context]`, and adds a short `reply_draft_instruction` line to
  `[HarpyBot request context]` reminding Hermes to call `mcp__harpy_channels__propose_reply_draft`
  when the owner asks to compose or revise a reply (rather than listing options in chat or sending
  directly).
- **Opt-in automatic drafts:** topics with `"auto_reply_draft": true` in `topics.json` (off by
  default) trigger a non-blocking background Hermes call in an isolated ephemeral session
  (`reply-draft-<notice_id>-<nonce>`, `context=None`) when a new notice arrives. The worker
  parses strict JSON (`{"draft_text": "..."}`), and posts the same approval-gated bubble
  without ever sending outbound.
- **Single bubble for automatic drafts:** on opt-in topics the plain notice is held (persisted
  with `delivery_state: "held"`, webhook still returns promptly with
  `telegram_message_id: null`) while the draft is generated, bounded by a 75 second timeout.
  When the bubble is posted it is the only message, and it shows the full `notice_text`
  (including the header with contact name and time) without repeating the contact name in the
  bubble title. The plain notice is posted instead whenever no bubble is posted: generation
  failure, timeout, empty/invalid output, oversized draft, bubble delivery failure, or a pending
  draft already exists for the contact (for example reminder notices, which are posted
  immediately). If `owner_answered` arrives while the notice is held, neither message is
  posted. Held notices left unresolved by a restart are posted as plain notices at startup
  (unless the owner answered meanwhile). The bubble message is mapped to the notice, so replying
  to it still provides the notice context, and later revised drafts for that notice keep the
  full notice content. Send, Edit, Cancel, expiry, and `owner_answered` only remove the
  bubble's buttons, so the received content stays visible. Topics without `auto_reply_draft`
  are unchanged.
- **Informational posts (`event: "info"`):** same authentication, validation, topic checks
  and `idempotency_key` deduplication as `event: "notice"`, but the text is always posted
  immediately as a plain message: it is never held and never triggers an automatic reply
  draft, even on topics with `auto_reply_draft: true`. The posted message is mapped to a
  notice, so replying to it still provides the contact context. Used by the Harpies add-on
  for instant audio/video transcripts.
- **MCP tool (`propose_reply_draft`):** bound to the current turn's `tool_context_token`,
  same profile/chat/topic, and topic owner. Supersedes any prior pending draft for the same
  notice (clearing its buttons), stores the draft with a configurable TTL
  (`HARPY_REPLY_DRAFTS_TTL_SECONDS`, default `86400`), and posts a localized HTML approval
  bubble (styled like mission `pending_approval`, with no internal IDs) carrying
  `Send`/`Edit`/`Cancel` inline buttons (`hrd:` callback prefix) plus a Telegram
  `CopyTextButton` (`copy_text`) when the draft is 1-256 characters.
  `draft_text` is limited to `MAX_DRAFT_TEXT_CHARS` (2500) and is rejected with
  `draft_too_long` when the full draft cannot fit in the bubble. The bubble always
  shows the full draft; only the received-message excerpt is shortened so the HTML
  and plain variants stay within Telegram's 4096 UTF-16 unit limit. The footer tells
  the owner to use the buttons, or to reply to the bubble saying what to change to
  get a new draft (a text reply never sends or cancels). If posting the bubble to
  Telegram fails, the draft is marked `failed` (not left pending) and the tool
  raises `draft_bubble_delivery_failed` instead of reporting `pending_approval`.
- **Deterministic buttons and edit flow:** `MessageProcessor` routes `hrd:` callbacks and
  pending `Edit` replies directly in the worker with zero LLM calls, enforcing owner, chat,
  topic, draft-hash freshness, TTL, and idempotency. Approved or edited replies are delivered
  verbatim (no signature added) via the existing `HARPY_MISSIONS_OUTBOUND_URL` client.
  Replying directly to a draft bubble with revision instructions lets Hermes call
  `propose_reply_draft` again to supersede the previous draft.

## Hermes Agent inside Docker

**Installation.** `docker/hermes/Dockerfile` is a thin layer over the official image
`nousresearch/hermes-agent:v1.1.0` (`ARG HERMES_IMAGE`, overridable via `HERMES_IMAGE` for dev
builds). The release workflow publishes it to `ghcr.io/leomachadop/harpy-bot-hermes`, which
`docker-compose.yml` pulls by `HARPY_VERSION`; `docker-compose.dev.yml` builds it locally. It adds:

- `/opt/harpy/seed.py` — stdlib-only seeder (runs with `/opt/hermes/.venv/bin/python`);
- `/opt/harpy/profiles/{default,admin,partner,guest,casa}/{config.yaml,SOUL.md}`;
- `/etc/cont-init.d/50-harpy-profiles` — s6 cont-init hook (`#!/command/with-contenv /bin/sh`);
- Docker CLI and Docker Compose plugin (`docker-cli` + `docker-compose` Debian packages) so the
  `admin` profile can manage add-ons via `DOCKER_HOST=tcp://docker-proxy:2375` (the host socket is
  never mounted into this container).

The official entrypoint (`entrypoint-dispatch.sh` → s6 `/init` → `main-wrapper.sh`) is untouched.

**Invocation.** Compose runs `command: ["gateway", "run"]`. Hermes' s6 image starts one
multiplexed gateway per container (`gateway.multiplex_profiles: true` in the default profile).
The default profile owns the OpenAI-compatible API server listener (`API_SERVER_HOST=0.0.0.0`,
`API_SERVER_PORT=8642`, `API_SERVER_MODEL_NAME=hermes-agent`) and mirrors every native route under
`/p/<profile>/...`; the prefix middleware validates the profile against `profiles_to_serve()` and
scopes config/credentials/state to `/opt/data/profiles/<profile>`. Each named profile opts in with
`platforms.api_server.enabled: true` in its `config.yaml` (so it is served by the shared listener
instead of binding a second port) and authenticates with its own `API_SERVER_KEY` from its `.env`.

**Boot sequence (every container start):**

1. `01-hermes-setup` (official stage2 hook): UID remap, volume chown, seeds default config files
   only if missing, may generate a placeholder `API_SERVER_KEY` on a fresh volume.
2. `02-reconcile-profiles` (official): registers profile slots.
3. `50-harpy-profiles` (ours): skipped when `HARPY_SKIP_PROFILE_SEED=1` (the
   `hermes-dashboard` container, which shares the volume with the gateway). Otherwise `seed.py`
   validates the container env and atomically rewrites
   `.env` (0600), `config.yaml` (0640) and `SOUL.md` (0640) for `default` and
   `profiles/{admin,guest,casa,partner}`, chowning created directories/files to `hermes:hermes`. It
   never deletes or modifies anything else in `/opt/data` (`memories/`, `sessions/`, `state.db`,
   `skills/`, `logs/` persist). A validation failure aborts the hook (container boot fails visibly).
4. The gateway starts and serves the five profiles (`default`, `admin`, `guest`, `casa`,
   `partner`).

Environment for the seed (compose → `hermes` container): `DEEPSEEK_API_KEY`, `DEEPSEEK_BASE_URL`,
`LLM_PROVIDER` (optional override), `LLM_MODEL`, `XAI_API_KEY` (optional), `XAI_BASE_URL`,
`LLM_FALLBACK_MODEL`, legacy `OPENROUTER_API_KEY` / `LLM_BASE_URL`, `HERMES_DEFAULT_API_KEY`,
`HERMES_ADMIN_API_KEY`, `HERMES_GUEST_API_KEY`, `HERMES_CASA_API_KEY`,
`HERMES_PARTNER_API_KEY`, optional `FIRECRAWL_API_KEY`, `TAVILY_API_KEY`. No variable named
`API_SERVER_KEY` is passed in the container env, which avoids the stage2 duplicate-key warning;
the values live in the generated `.env` files (Hermes loads `$HERMES_HOME/.env` with override).

**Rendered files (per profile):**

- default `.env`: `API_SERVER_ENABLED=true`, `API_SERVER_PORT=8642`, `API_SERVER_HOST=0.0.0.0`,
  `API_SERVER_MODEL_NAME=hermes-agent`, `API_SERVER_KEY=<HERMES_DEFAULT_API_KEY>`,
  `HERMES_WRITE_SAFE_ROOT=/opt/data:/workspaces:/addons`, provider
  credentials that are present (`DEEPSEEK_API_KEY` + `DEEPSEEK_BASE_URL`, `XAI_API_KEY` +
  `XAI_BASE_URL`, legacy `OPENROUTER_API_KEY` + `OPENROUTER_BASE_URL`), optional web keys.
- named profile `.env`: `API_SERVER_ENABLED=true`, `API_SERVER_KEY=<HERMES_<PROFILE>_API_KEY>`,
  `HERMES_WRITE_SAFE_ROOT=/opt/data:/workspaces:/addons`, same provider credentials, optional web
  keys. No port/host (only the default profile binds the listener).
- `config.yaml` (templates under `docker/hermes/templates/<profile>/`): `_config_version: 59`
  (matching v1.0.7), `model.provider: __LLM_PROVIDER__`, `model.default: __LLM_MODEL__`,
  `model.base_url: __LLM_BASE_URL__` (replaced with JSON-quoted YAML scalars),
  `__FALLBACK_BLOCK__` replaced by a root-level `fallback_providers:` list
  (`- provider: "xai"`, `model`, `base_url`) when the xAI key is set, or removed entirely when it
  is empty/placeholder; `__MCP_BLOCK__` (named profiles only) replaced by the native
  `mcp_servers.harpy_channels` entry (`url: "http://worker:8787/mcp"`, `protocol: "legacy"`,
  `trust: "full"`, `timeout: 300`, `headers.Authorization: "Bearer <HERMES_<PROFILE>_API_KEY>"`),
  plus any enabled extra servers from `/addons/mcp-servers.json` whose `profiles` list includes
  that profile (default: none); the default profile template has no MCP placeholder and renders
  no `mcp_servers`;
  `platforms.api_server.enabled: true`, `platform_toolsets`, optional
  `terminal` (admin: `backend: local`, `cwd: /opt/data`), optional `agent.disabled_toolsets` (safe
  profiles). Every template carries the required `__COMPRESSION_BLOCK__` placeholder, rendered as
  `compression.threshold_tokens: 120000` and `compression.proactive_prune_tokens: 35000` from the
  constants in `seed.py` (a template without the placeholder fails the seed visibly). The seed
  rewrites every managed `config.yaml` on each boot, so existing profiles on disk are reconciled
  to these values at startup; `micro_compact` is not set by the block. The admin
  template carries the optional `__BROWSER_BLOCK__` placeholder, rendered as
  `browser.cdp_url: <HARPY_BROWSER_CDP_URL>` when that env var is set (empty/placeholder omits the
  block) so the browser endpoint survives container rebuilds.
- `SOUL.md`: admin persona with the owner-only `/pcoff`/`/pccancel` power rule (the agent never
  writes shutdown files or runs shutdown/power commands), workspace rules and admin-only
  add-ons/Docker autonomy guardrails (prebuilt images first, no unapproved builds, `--rm` and
  zero leftover temporary containers, strict `/addons/<name>/` Compose standard, plan-before-act
  with explicit approval, per-user add-on provisioning and a partner usage note); the partner
  safe profile may consume only its own `*-partner` add-ons on `harpy_addons` while Docker,
  container and `/addons/` management remain forbidden; guest/casa safe-scope personas with
  workspace rules and explicit no-add-ons/no-container-management restrictions; default
  host-profile notice.

**Multi-provider routing (Hermes v1.0.7).** Native failover is configured at the config root with
`fallback_providers:` (canonical in v1.0.7; the legacy single-dict `fallback_model` is merged by
`fallback_config.get_fallback_chain`). Entries are `{provider, model, base_url?}`; triggers are
HTTP 429/529/503 and connection failures. `smart_model_routing` is only an accepted legacy config
key written by the setup wizard — core v1.0.7 has no routing implementation behind it. Defaults:
primary `provider: deepseek`, `model: <LLM_MODEL>` (`deepseek-flash`), `base_url: <DEEPSEEK_BASE_URL>`
(`https://api.deepseek.com/v1`); fallback `provider: xai`, `model: <LLM_FALLBACK_MODEL>`
(`grok-4.7`), `base_url: <XAI_BASE_URL>` (`https://api.x.ai/v1`). Native provider profiles map
`DEEPSEEK_API_KEY` / `DEEPSEEK_BASE_URL` and `XAI_API_KEY` / `XAI_BASE_URL` (xAI transport is
`codex_responses`). When `XAI_API_KEY` is empty or matches the `.env.example` placeholder, the
profile is seeded DeepSeek-only with no `fallback_providers` key (no crash). Legacy OpenRouter
backward compatibility: when `DEEPSEEK_API_KEY` is empty/placeholder and `OPENROUTER_API_KEY` is
set, `seed.py` selects `provider: openrouter` with `LLM_MODEL` / `LLM_BASE_URL`
(`OPENROUTER_API_KEY` / `OPENROUTER_BASE_URL` in `.env`); `LLM_PROVIDER=deepseek|xai|openrouter`
forces the primary explicitly. `LLM_MODEL` defaults to `deepseek-flash` for DeepSeek and is
required for legacy OpenRouter. Verified against `nousresearch/hermes-agent:v1.0.7`: rendered
configs for all five profiles pass `validate_config_structure` with no issues and
`get_fallback_chain` returns the xAI entry when `XAI_API_KEY` is set (empty otherwise).

**Admin add-ons zone and Docker socket proxy.**

- `docker-proxy` (`tecnativa/docker-socket-proxy:v0.5.0`, container
  `harpy-docker-proxy`) mounts `/var/run/docker.sock:/var/run/docker.sock:ro`, attaches only to
  the internal `harpy_internal` network (`internal: true`) and **never publishes ports**. Its
  environment enables `CONTAINERS=1`, `IMAGES=1`, `NETWORKS=1`, `POST=1`, `EXEC=1`, `INFO=1`,
  `PING=1`, `VERSION=1`, `ALLOW_START=1`, `ALLOW_STOP=1`, `ALLOW_RESTARTS=1` and denies
  `VOLUMES=0`, `SWARM=0`, `SECRETS=0`, `CONFIGS=0`, `SERVICES=0`, `TASKS=0`, `NODES=0`,
  `SYSTEM=0`, `AUTH=0`, `BUILD=0`, `COMMIT=0`, `PLUGINS=0`. Core volumes such as
  `harpy_hermes_data` are therefore unreachable through the proxy, and `BUILD=0` rejects
  accidental `docker build` / `docker buildx` calls at the proxy level.
- `hermes` depends on `docker-proxy`, sets `DOCKER_HOST=tcp://docker-proxy:2375`, joins
  `default`, `harpy_internal` and the shared bridge network `harpy_addons` (pinned
  `name: harpy_addons`), and bind-mounts `./workspaces:/workspaces` and `./addons:/addons`
  (it does not mount `./state`; state is worker-only). `docker-proxy` is the only service besides `watchtower` that
  mounts the host Docker socket (and it does so read-only).
- `HERMES_WRITE_SAFE_ROOT` is set in compose to `"/opt/data:/workspaces:/addons"` and also seeded
  into every profile `.env` by `seed.py`. Hermes parses `HERMES_WRITE_SAFE_ROOT` as an
  `os.pathsep`-separated list of directory prefixes (`:` on Linux), so `write_file`/`patch` are
  allowed under `/opt/data`, `/workspaces` and `/addons` while the rest of the container
  filesystem stays protected (credential and protected-path denials still apply).
- `admin` `SOUL.md` guardrails for the add-ons zone:
  - **Prebuilt images first:** always prefer well-maintained prebuilt images; never invoke
    `docker build` / `docker buildx` unless no suitable prebuilt image exists AND the owner
    explicitly approves building a custom image; clean up any temporary builder afterwards.
  - **Zero orphan/temporary containers:** ephemeral test, probe or inspection containers MUST use
    `--rm`; before finishing any Docker task, check for and remove exited/leftover temporary
    containers created during the session while never touching core `harpy-*` containers.
  - **Lifecycle without raw `docker rm`:** unattended `api_server` turns block raw `docker rm`
    (and `docker compose rm`) as container destruction via Hermes' approval guard. The prompt
    forbids raw `docker rm` and directs add-on lifecycle management through Compose from the
    add-on folder: `docker compose up -d --force-recreate` to recreate services,
    `docker compose up -d --remove-orphans` (after deleting the obsolete service from its compose
    file) to remove replaced/orphaned containers and `docker compose down --remove-orphans` to
    tear down a stack (falling back to the compose-edit + `up -d --remove-orphans` path when the
    unattended guard refuses `down`).
  - **Strict Compose standard for `/addons/<name>/`:** every persistent add-on is a
    self-contained `/addons/<name>/docker-compose.yml` with an explicit Compose project name and
    `container_name`, `restart: unless-stopped`, persistent data stored strictly inside
    `/addons/<name>/`, `json-file` log rotation (`max-size: "10m"`, `max-file: "3"`), a sensible
    `mem_limit` (e.g. `512m`–`1g` for lightweight services) and attachment to `harpy_addons` with
    no host ports exposed by default (`127.0.0.1:<port>` only when the owner explicitly needs
    local browser access, never `0.0.0.0`).
  - **Declarative extra MCP servers (`/addons/mcp-servers.json`):** `seed.py` reads optional
    per-profile HTTP MCP servers from `/addons/mcp-servers.json` (overridable via
    `HARPY_MCP_CONFIG` or `--mcp-config`; missing file means no extra MCPs). Schema:
    `{"servers": {"<name>": {"enabled": true, "profiles": ["admin"], "url": "http://...",
    "protocol": "auto"|"legacy"|"handshake"|"stateless"|"modern", "trust": "full"|"untrusted",
    "timeout": 120, "headers": {...}, "tools": {"include": [...], "exclude": [...]}}}}`.
    Validation is strict: `profiles` must explicitly list named profiles (`admin`, `partner`,
    `guest`, `casa`) with no wildcards or implicit enablement, `harpy_channels` cannot be
    overridden, `default` gets no MCP servers, and header values never appear in error messages.
    Hermes automatically merges each profile's `mcp_servers` into its active toolset and tolerates
    offline add-on servers at startup (logging a warning without blocking gateway boot).
  - **Plan before acting:** before creating or starting a new add-on, present a short summary in
    plain Brazilian Portuguese (tool/image chosen, prebuilt vs. custom build, approximate RAM and
    disk footprint, data path) and wait for explicit owner approval; talk to the owner in
    natural, non-technical Brazilian Portuguese unless technical details or logs are requested.
  - **Core safety:** never stop/remove/restart/modify core containers (`harpy-hermes`,
    `harpy-hermes-dashboard`, `harpy-worker`, `harpy-caddy`, `harpy-watchtower`,
    `harpy-docker-proxy`) or touch `harpy_hermes_data`; summarize and confirm before destructive
    or heavy/host-exposed actions.
  - **Per-user add-on isolation:** when requested, provision separate per-user instances (for
    example `/addons/whatsapp-primary/` for admin and `/addons/whatsapp-partner/` for `partner`),
    each with its own container name, Compose project name, data directory and credentials on
    `harpy_addons`. When provisioning for `partner`, write a concise note with the internal
    service URL and usage instructions in the partner's workspace (or `/workspaces/shared/` when
    appropriate) without ever exposing `primary` or `admin` credentials.
- `partner`, `guest`, `casa` and `default` have shell/file/code toolsets disabled. `partner` is
  explicitly forbidden from Docker, container management and `/addons/`, and may consume only
  add-on services provisioned for it (`*-partner` services on `harpy_addons`) while never
  accessing `*-primary` or `admin` add-ons; `guest`, `casa` and `default` forbid the add-ons area
  and container management entirely.
- Examples of add-on folders: `/addons/whatsapp-primary/`, `/addons/whatsapp-partner/`,
  `/addons/whisper/`.

**User workspaces.** `./workspaces:/workspaces` is mounted in both `hermes` and `worker`;
`WORKSPACES_ROOT=/workspaces` (worker). The worker validates `telegram_user_id`
(`^[A-Za-z0-9]{1,64}$`), creates `/workspaces/<telegram_user_id>/` (and
`/workspaces/shared/casa/` for `casa`), and passes the resolved path(s) in the request context.
Per-profile forum topic configuration lives at `/workspaces/<profile>/topics.json` (see §2.1); it
is read by the worker only for forum topic messages.
All profile `SOUL.md` files instruct reading/writing strictly inside the sender's workspace (or
`/workspaces/shared/casa/` for household files); only `admin` may access another user's folder
when explicitly requested, including writing the concise usage note (internal service URL,
instructions, never `primary`/`admin` credentials) for a `*-partner` add-on provisioned for the
partner profile.

**Healthcheck.** `curl -fsS http://127.0.0.1:8642/health` (no auth required); compose waits for
`service_healthy` before starting the worker.

**Credentials separation (do not break):**

| Secret | worker | hermes | hermes-dashboard |
|---|---|---|---|
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | yes | no | no |
| `TELEGRAM_BOT_TOKEN` | yes | **no** (single Telegram poller/sender) | no |
| `DEEPSEEK_API_KEY` / `XAI_API_KEY` / `OPENROUTER_API_KEY` | **no** | yes | no (env; the dashboard reads `/opt/data/.env` from the shared volume) |
| `HERMES_*_API_KEY` | yes (all 5; uses 4) | yes (seed input only) | no |
| `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `_PASSWORD` / `_SECRET` | no | no | yes |

`watchtower` only receives the optional GHCR credentials (`GHCR_USERNAME` / `GHCR_READ_TOKEN`,
mapped to `REPO_USER` / `REPO_PASS`; empty `GHCR_READ_TOKEN` by default because the packages are
public) and mounts `/var/run/docker.sock`; it never receives AWS, Telegram, provider LLM keys,
Hermes or dashboard secrets. `docker-proxy` receives no secrets: it mounts only
`/var/run/docker.sock:ro` on the internal network with no published ports.

`hermes:8642` and `hermes-dashboard:9119` are reachable only on the compose network (no host port).
The single host port published by the stack is Caddy on `127.0.0.1:80` (see below).

## Local dashboard reverse proxy (Caddy)

The Hermes web dashboard is exposed **locally only** at `http://harpy.localhost`
(`LOCAL_DASHBOARD_HOST`, default `harpy.localhost`) through Caddy. `*.localhost` resolves to
`127.0.0.1` natively in modern browsers (RFC 6761) — no Windows `hosts` entry is needed for the
default.

**`hermes-dashboard` service** (`container_name: harpy-hermes-dashboard`):

- Same derived image as `hermes`; `restart: unless-stopped`; starts after `hermes` is healthy.
- `command: ["dashboard", "--host", "0.0.0.0", "--port", "9119", "--no-open"]` — the legacy Hermes
  dashboard UI (upstream marks it deprecated in favor of the gateway Webapp, but it is the
  documented `hermes-dashboard` Compose pattern and still shipped in v1.1.0).
- Shares `hermes_data:/opt/data` with the gateway (upstream-supported Compose dashboard topology:
  second copy of Hermes beside the gateway; `dashboard.sessions` stays `legacy` because the fresh
  config does not enable the gateway session relay). It does **not** run the gateway or seed
  profiles: `HARPY_SKIP_PROFILE_SEED=1` makes `50-harpy-profiles` exit early, so only the `hermes`
  container rewrites the managed `.env`/`config.yaml`/`SOUL.md`. Boot order (`depends_on` on
  `hermes: service_healthy`) guarantees `/opt/data` is already seeded and initialized.
- `expose: ["9119"]` only — **no `ports:` mapping**. The dashboard is not reachable directly from
  the host.
- **Auth gate (required):** Hermes v1.1.0 refuses a non-loopback dashboard bind without a sign-in
  provider (`DashboardAuthRefusal`, exit 78; `--insecure` is a deprecated no-op). The compose env
  passes `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` (default `admin`),
  `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` and `HERMES_DASHBOARD_BASIC_AUTH_SECRET` (required via
  `.env`), plus `HERMES_DASHBOARD_PUBLIC_URL=http://${LOCAL_DASHBOARD_HOST:-harpy.localhost}` so the
  dashboard knows its public origin behind the proxy. Login: the `/login` page POSTs
  `{"provider": "basic", "username", "password"}` to `/auth/password-login`; HttpOnly `SameSite=Lax`
  session cookies are signed with the secret (unset secret = random per-process key = logins lost on
  restart; `HERMES_DASHBOARD_BASIC_AUTH_*` env values win over config because the seeded
  `/opt/data/.env` does not define them).
- Healthcheck: `curl -fsS http://127.0.0.1:9119/api/status` (public status endpoint; returns
  `auth_required: true` and `auth_providers: ["basic"]`).
- **Cross-container gateway status (`GATEWAY_HEALTH_URL`):** because `hermes-dashboard` runs in a
  separate container with its own PID namespace, local `gateway.pid` / `gateway_state.json` probes
  cannot see `harpy-hermes`. Setting `GATEWAY_HEALTH_URL: http://hermes:8642` enables the
  built-in HTTP liveness probe (`hermes_cli/web_server_gateway.py:_probe_gateway_health`, falling
  back from `/health/detailed` to the unauthenticated `/health` endpoint on the compose network)
  so `/api/status` reports `gateway_running: true` / `gateway_state: "running"`.
- **"Restart Gateway" button is unsupported in this split-container topology (expected):**
  `hermes_cli/container_boot.py` intentionally skips registering s6 gateway slots inside a
  dashboard-only container (`dashboard` argv) to prevent `flock()` races on shared `s6-log` files.
  Clicking **Restart Gateway** spawns `hermes -p default gateway restart` inside
  `harpy-hermes-dashboard`, which fails with `no such gateway 'default'` (`GatewayNotRegisteredError`).
  Do **not** create a `profiles/default` directory (root `/opt/data` is already the `default`
  multiplexer host). Restart the gateway through Docker Compose instead: `harpy restart hermes`
  (or `docker compose restart hermes`).
- **Transient startup MCP DNS warnings:** because `worker` waits for `hermes` to become healthy
  (`depends_on: hermes: condition: service_healthy`), `harpy-hermes` may log
  `harpy_channels` / `Name or service not known` while booting before `worker` enters Docker DNS.
  This clears once `harpy-worker` starts.

**`caddy` service** (`container_name: harpy-caddy`):

- `image: caddy:2.11.9-alpine`, `restart: unless-stopped`, depends on `hermes-dashboard: service_healthy`.
- Publishes **`127.0.0.1:80:80` only** — never `0.0.0.0:80:80` and never a bare `80:80`. Port 80 on
  localhost must be free.
- Mounts `./Caddyfile:/etc/caddy/Caddyfile:ro` plus named volumes `caddy_data:/data` and
  `caddy_config:/config`; receives `LOCAL_DASHBOARD_HOST` from `.env`.
- `Caddyfile`: `http://{$LOCAL_DASHBOARD_HOST:harpy.localhost} { reverse_proxy hermes-dashboard:9119 }`.
  The explicit `http://` site serves plain HTTP and disables automatic HTTPS/certificates;
  `reverse_proxy` forwards WebSocket upgrades transparently and preserves the original `Host`
  (`harpy.localhost`), so the browser's `Origin: http://harpy.localhost` matches the host the
  request targets (accepted on the dashboard's `0.0.0.0` bind).

**Verified live against `v1.0.7`** (template `.env`, real Caddy + dashboard containers):

- `docker port harpy-caddy` → `80/tcp -> 127.0.0.1:80`; host listener only on `127.0.0.1`; `docker
  port harpy-hermes-dashboard` → empty; `http://127.0.0.1:9119` refused on the host.
- Through Caddy with `Host: harpy.localhost`: `GET /` → `302 /login?next=%2F`; `GET /api/status` →
  `{"auth_required": true, "auth_providers": ["basic"], "version": "1.0.7"}`; `GET /login` → 200.
- `POST /auth/password-login` `{"provider":"basic", ...}` → `200 {"ok":true,"next":"/"}` with
  `hermes_session_at`/`_rt` cookies; wrong password → `401`; authenticated `GET /api/sessions` → 200;
  a WebSocket upgrade request (`Origin: http://harpy.localhost`, `Upgrade: websocket`) reached the
  backend through Caddy (app-level 403 for the missing WS credential, `Via: 1.1 Caddy`).
- Dashboard logs: `basic` password provider registered in launch scope `/opt/data`; seed hook logged
  `[harpy] profile seeding skipped (HARPY_SKIP_PROFILE_SEED=1)`; `caddy validate` → valid config.

## Automated releases, GHCR and Watchtower

**Release workflow (`.github/workflows/release.yml`).** Runs on every push to `main`; `concurrency:
release-main` (no cancel) serializes merges so tags and images cannot race.

1. `test` job: Python 3.14 `pytest` plus `docker compose config --quiet` for the base file and the dev
   override. `release` has `needs: test`, so failures abort before anything is published.
2. `scripts/ci/next_version.py` computes the next SemVer from Conventional Commits since the latest
   reachable `vX.Y.Z` tag (non-semver/prerelease tags ignored): breaking (`!` before `:` or
   `BREAKING CHANGE:`/`BREAKING-CHANGE:` footer) → major; `feat` → minor; `fix`/`perf` → patch;
   other types (`docs`, `chore`, `ci`, `refactor`, `test`, `build`, `style`) do not release. With no
   tags the first release is `v1.0.0`; with no releasable commits the outputs are
   `should_release=false` and all release steps are skipped cleanly.
3. With `should_release=true`: lightweight tag `vX.Y.Z` at `GITHUB_SHA` is pushed and
   `gh release create --generate-notes --verify-tag` creates the GitHub Release using
   `GITHUB_TOKEN` (`contents: write`). The workflow then builds
   `harpy-bot-windows-${TAG}.zip` with `git archive --format=zip` containing only
   `docker-compose.yml`, `Caddyfile`, `.env.example`, `install.ps1`, `run-harpy.ps1`, `harpy.cmd`,
   `harpy.ps1`, `scripts/windows/` and `README.md`, and uploads it with
   `gh release upload "$TAG" ... --clobber`.
4. `docker/login-action@v4` logs in to `ghcr.io` with `GITHUB_TOKEN` (`packages: write`);
   `docker/setup-buildx-action@v4` enables the GHA cache; `docker/build-push-action@v7` builds and
   pushes `ghcr.io/leomachadop/harpy-bot-worker` (context `.`, `docker/worker/Dockerfile`) and
   `ghcr.io/leomachadop/harpy-bot-hermes` (context `./docker/hermes`, Dockerfile default base
   `nousresearch/hermes-agent:v1.1.0`), each tagged `X.Y.Z`, `X.Y` and `latest`, with
   `cache-from/cache-to: type=gha` scoped per image. Publishing in the same workflow avoids needing
   a PAT to trigger a second workflow.

**Compose images and dev override.**

- `docker-compose.yml` has **no `build:`**: `hermes` and `hermes-dashboard` use
  `ghcr.io/leomachadop/harpy-bot-hermes:${HARPY_VERSION:-latest}`, `worker` uses
  `ghcr.io/leomachadop/harpy-bot-worker:${HARPY_VERSION:-latest}` (`HARPY_VERSION` from `.env`,
  default `latest`).
- `docker-compose.dev.yml` overrides those services with local `build:` contexts, local image names
  (`harpy-bot-hermes:local`, `harpy-bot-worker:local`) and `watchtower.enable: "false"` so Watchtower
  never replaces a local build. Usage:
  `docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`.

**Public image hygiene and persistent volume.**

- The root `.dockerignore` is an allowlist (`*` then `!requirements.txt`, `!src/`,
  `!src/worker/`, `!src/worker/**`, with `src/worker/tests/` and caches excluded afterwards);
  `docker/hermes/.dockerignore` allowlists only `Dockerfile`, `50-harpy-profiles`, `seed.py`,
  `templates/`, `templates/**`. Both also keep an explicit denylist (`.env`, `.env.*`, `**/.env`,
  `*.env`, `docker-config.json`, `state/`, `logs/`, `workspaces/`, `addons/`, `.git/`, `.venv/`,
  `__pycache__/`) so no secrets, env files, local state or personal data can enter the public GHCR
  images. Dockerfiles
  copy only explicit runtime paths (`requirements.txt` + `src/worker`; `seed.py` + `templates/` +
  `50-harpy-profiles`).
- `docker-compose.yml` pins the Hermes volume at the top level as
  `volumes: hermes_data: name: harpy_hermes_data`, so the same volume is reused regardless of the
  working directory. No script under `scripts/windows/` calls `docker compose down` with volume
  removal or removes/prunes Docker volumes.

**Windows runner (`run-harpy.ps1` at the repo root → `scripts/windows/run-harpy.ps1`).** The root
`run-harpy.ps1` is a thin wrapper that forwards every parameter (`-RepoRoot`, `-DockerWaitSeconds`,
`-PollSeconds`, `-SkipTasks`, `-LogFile`) and the exit code to the implementation in
`scripts/windows/run-harpy.ps1`, so `.\run-harpy.ps1` works out-of-the-box from the repository root
and from the extracted release bundle; the inner script still works when invoked directly.
Idempotent, re-runnable setup/update entry point: (1) verifies Docker and starts Docker Desktop when the daemon is down (waits
`-DockerWaitSeconds`, default 300 s); creates missing host data directories `state/`,
`workspaces/` and `addons/` without touching existing contents; (2) missing `.env` → copies
`.env.example`, generates `HERMES_DASHBOARD_BASIC_AUTH_SECRET` (32 random bytes hex), lists required
keys needing values (including `HERMES_PARTNER_API_KEY`) and exits 0 without starting containers;
existing `.env` → never overwrites values, appends only keys missing from `.env` that exist in
`.env.example`, generates the dashboard secret when blank/placeholder, warns about other
empty/placeholder required keys; (3) runs `docker compose pull` then `docker compose up -d
--remove-orphans` (no build, no volume removal);
(4) unless `-SkipTasks`, registers/updates `HarpyBotAgent-Stack` (Startup/SYSTEM) and
`HarpyBotAgent-PowerWatcher` (Startup/SYSTEM, unlimited execution time, restart 3×/1 min,
battery flags off, 5-minute repetition safeguard) through `register-tasks.ps1` (`-Force`, no
duplicates; skipped with a warning when not elevated); (5) logs `docker compose ps` and the dashboard URL
(`http://${LOCAL_DASHBOARD_HOST:-harpy.localhost}`); logs to `logs\run-harpy.log`. The required
keys list includes `DEEPSEEK_API_KEY` (not the legacy `OPENROUTER_API_KEY`); existing `.env` files
still setting OpenRouter keep working while `DEEPSEEK_API_KEY` is empty/placeholder because
`seed.py` selects OpenRouter then.

**Windows installer and global `harpy` CLI (`install.ps1`, `harpy.cmd`, `harpy.ps1`,
`scripts/windows/harpy-cli.ps1`).**

- Root `install.ps1` is intentionally self-contained so the remote one-liner works:
  `irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex`
  (when invoked through `iex` it never calls `exit`, which would close the caller's shell).
  `scripts/windows/install.ps1` is a parameter/exit-code forwarding wrapper to root `install.ps1`.
- Parameters: `-InstallDir`, `-Version` (`vX.Y.Z` or `X.Y.Z`, pinned; default latest GitHub Release),
  `-ZipPath` (local bundle for offline install/update/tests), `-SkipRun`, `-SkipTasks`,
  `-SkipPathRegistration`. Default directory: an existing HarpyBot install found on `PATH`
  (detected by `harpy.cmd`/`harpy.ps1` + `scripts/windows/run-harpy.ps1` + `docker-compose.yml`),
  otherwise `%USERPROFILE%\harpy-bot`; `-InstallDir` always wins.
- Release download: `GET https://api.github.com/repos/leomachadop/harpy-bot-agent/releases/latest`
  (User-Agent/API headers, TLS 1.2) and asset `harpy-bot-windows-<tag>.zip`; pinned tags download
  directly from `https://github.com/leomachadop/harpy-bot-agent/releases/download/<tag>/harpy-bot-windows-<tag>.zip`.
- Extraction: extracts with `[System.IO.Compression.ZipFile]::ExtractToDirectory` (PS 5.1-safe;
  `Expand-Archive -Force` fails there with a 3-arg `ExtractToDirectory` overload error) into a GUID
  temp directory, validates required runtime files
  (`docker-compose.yml`, `Caddyfile`, `.env.example`, `run-harpy.ps1`, `install.ps1`, `harpy.cmd`,
  `harpy.ps1`, `scripts/windows/run-harpy.ps1`, `scripts/windows/harpy-cli.ps1`), then copies
  files into the install directory. `Test-ProtectedRelativePath` refuses `.env`, `state/**`,
  `logs/**`, `workspaces/**` and `addons/**` from the archive, destination files are never deleted
  (so existing `.env`, `state/`, `logs/`, `workspaces/` and `addons/` survive), `state/`,
  `workspaces/` and `addons/` are created if missing, `.harpy-version` records the installed tag,
  extracted scripts are unblocked (`Unblock-File`), and installer logs go to `logs\install.log`.
- PATH registration: `Merge-PathValue` deduplicates the install directory case-insensitively
  (also collapsing duplicate entries) in the **User** PATH registry value
  (`SetEnvironmentVariable("Path", ..., "User")`), updates the current process PATH, and broadcasts
  `WM_SETTINGCHANGE` (`SendMessageTimeout(HWND_BROADCAST=0xffff, 0x001A, "Environment")`) so new
  terminals pick up `harpy` immediately. No Machine-scope changes and no elevation required.
- After install/update it runs `<install>\run-harpy.ps1` with `-SkipTasks` when requested (unless
  `-SkipRun`), propagates the exit code, and never removes Docker volumes.
- Shims: root `harpy.cmd` (invokes `powershell.exe -NoProfile -ExecutionPolicy Bypass -File
  scripts\windows\harpy-cli.ps1 %*`) and root `harpy.ps1` (`& $cli @args`); both resolve
  `scripts\windows\harpy-cli.ps1` relative to their own directory (or parent for a `bin\` layout) so
  they work from any current directory. `harpy-cli.ps1` resolves the install root two levels above
  its `scripts\windows` location and dispatches:
  - no args / `start [args]` → `run-harpy.ps1` via child `powershell.exe -File` so flags such as
    `-SkipTasks` parse as named parameters (plain array splatting would pass them positionally);
  - `update [-Version vX.Y.Z] [-SkipTasks]` → `<install>\install.ps1 -InstallDir <install>` (which
    downloads/updates in place and runs `run-harpy.ps1`);
  - `restart [service]` → `docker compose ... up -d --force-recreate [service]` (recreates all
    containers, or just the named service, so `.env` changes are picked up; never removes volumes
    or touches `.env`/`state`; validates the optional service name, exit 2 on invalid args);
  - `stop` → `docker compose ... stop` (stops containers cleanly, keeps volumes/data; exit 2 on
    unexpected args);
  - `status` → `docker compose ... ps`, installed release and `Dashboard URL: http://<host>`;
  - `logs [service...]` → `docker compose ... logs -f [service...]`;
  - `help` / `-h` / `--help`; unknown commands exit 2.

**Watchtower (`container_name: harpy-watchtower`).**

- `image: nickfedor/watchtower:1.25.1` (maintained fork replacing the unmaintained
  `containrrr/watchtower:1.7.1`, whose client API `1.25` is rejected by Docker Engine 29+ with
  `minimum supported API version is 1.40`; the fork autonegotiates API >= 1.43 and keeps the same
  `WATCHTOWER_*` / `REPO_USER` / `REPO_PASS` env vars), `restart: unless-stopped`, mounts
  `/var/run/docker.sock:/var/run/docker.sock`, no published ports, `mem_limit: 128m`.
- Label-only mode: `WATCHTOWER_LABEL_ENABLE=true`; only `hermes`, `hermes-dashboard` and `worker`
  carry `com.centurylinklabs.watchtower.enable: "true"`. `caddy` and `watchtower` are never labeled.
- `WATCHTOWER_POLL_INTERVAL` comes from `.env` (default `300` s); `WATCHTOWER_CLEANUP=true` prunes
  replaced images.
- GHCR auth: the published packages are intended to be public (set visibility to Public once
  after the first release), so Watchtower pulls anonymously with `GHCR_READ_TOKEN=` empty in
  `.env`. If the packages are kept private instead, `REPO_USER` / `REPO_PASS` are populated from
  `GHCR_USERNAME` / `GHCR_READ_TOKEN` (read-only classic PAT with only `read:packages`; Watchtower
  uses them only when both are non-empty). Alternatively, leave both empty and mount a Docker
  `config.json` at `/config.json` (commented template line in `docker-compose.yml`;
  `docker-config.json` is gitignored).

**Rollback (`scripts/windows/rollback.ps1`).** `-Version X.Y.Z` (or `vX.Y.Z`) rewrites
`HARPY_VERSION` in `.env` (UTF-8, preserving other lines), pulls `hermes`, `hermes-dashboard` and
`worker` for the pinned tag, then runs `docker compose up -d --force-recreate hermes
hermes-dashboard worker`; logs to `logs\rollback.log`, supports `-WhatIf`. Immutable release tags
keep Watchtower from updating past the pinned version; set `HARPY_VERSION=latest` and run
`docker compose pull ... && docker compose up -d` to resume auto-updates.

## Invariants

1. **Delete-after-reply:** an SQS message is deleted only after `sendMessage` succeeded (or after
   the poison-pill path / invalid-payload discard). Never delete before replying.
2. **Bounded failures:** at most `MAX_MESSAGE_ATTEMPTS` (default 3) consecutive failures per
   message, then a friendly error reply and deletion.
3. **Visibility:** extend visibility while Hermes works (queue default is 60 s); retry delay on
   failure; `sqs:ChangeMessageVisibility` is part of the minimal IAM policy.
4. **Privacy:** never log message text, chat/user/message ids, tokens, API keys, exception strings
   or tracebacks; HTTP clients stay at WARNING.
5. **Profile isolation:** unique `API_SERVER_KEY` per profile (≥16 chars), separate `.env` and
   `config.yaml` per profile, safe profiles (`partner`, `guest`, `casa`, `default`) restricted on
   both `api_server` and `cron` platforms plus the global `disabled_toolsets` blocklist.
6. **PC power is owner-command only:** only the owner's admin-profile Telegram commands `/pcoff`
   and `/pccancel` (Lambda → control queue → worker handoff files → host `power_watcher.ps1`)
   can stop the stack, schedule the outlet cut or shut the PC down; there are no automatic
   shutdown actions. The admin `SOUL.md` explicitly forbids the agent from creating shutdown
   files or signals or running shutdown/power commands.
7. **Managed vs persistent data:** `.env`, `config.yaml`, `SOUL.md` are declarative (reset on every
   Hermes boot from templates); memory, sessions and `state.db` live in the `harpy_hermes_data`
   volume and must never be touched by seeding.
8. **Sandbox boundary:** admin's terminal/file tools run inside the Hermes container as the
   unprivileged `hermes` user; host-facing mounts for Hermes are `./workspaces:/workspaces`
   and admin-only `./addons:/addons` (Hermes no longer mounts `./state`). The worker gets
   `./state` (best-effort `activity.heartbeat` and `hermes-sessions.json`), `./workspaces`, a
   read-only `hermes_data:/opt/data:ro` (Hermes-generated media) and the worker-only power
   handoff mount `${HARPY_POWER_DIR:-./power}:/run/harpy-power`
   (`HARPY_POWER_DIR=/run/harpy-power` inside the worker); it never mounts `./addons`. Hermes
   never mounts `./power` or `./state` and the power mount exposes no host ports. The Hermes container never mounts the host Docker socket; Docker CLI
   access goes exclusively through the internal `docker-proxy` (`DOCKER_HOST=tcp://docker-proxy:2375`).
9. **Line endings:** `.gitattributes` forces LF for text (including the extension-less
   `docker/hermes/50-harpy-profiles` hook) and CRLF for `*.ps1` and `*.cmd`.
10. **No secrets in git:** `.env`, `.env.*` (except `.env.example`), `state/*` (except `.gitkeep`),
    `workspaces/*` (except `.gitkeep`), `addons/*` (except `.gitkeep`) and `logs/` are ignored.
11. **Caddy is localhost-only:** the `caddy` service must publish only `127.0.0.1:80:80` (never
    `0.0.0.0`, never a bare `80:80`); `LOCAL_DASHBOARD_HOST` defaults to `harpy.localhost`; the
    `Caddyfile` routes only `http://{$LOCAL_DASHBOARD_HOST:harpy.localhost}` to
    `hermes-dashboard:9119`. `test_local_proxy_config.py` guards these invariants.
12. **Dashboard stays internal and authenticated:** `hermes-dashboard` has no host `ports:` (only
    `expose: 9119`), shares `hermes_data` without seeding profiles (`HARPY_SKIP_PROFILE_SEED=1`),
    and must keep a Hermes sign-in provider (`HERMES_DASHBOARD_BASIC_AUTH_*`); never rely on
    `--insecure` (deprecated no-op) and never bind the dashboard without an auth provider.
13. **Release pipeline:** `release.yml` must run tests before releasing, derive the version from
    Conventional Commits via `scripts/ci/next_version.py`, create the tag/release and push both
    GHCR images with `X.Y.Z`, `X.Y` and `latest` tags using `GITHUB_TOKEN` and the GHA cache;
    `docker-compose.yml` pulls GHCR images selected by `HARPY_VERSION` and contains no `build:`
    (local builds only in `docker-compose.dev.yml`).
14. **Watchtower stays scoped:** label-only (`WATCHTOWER_LABEL_ENABLE=true`), labels only on
    `hermes`, `hermes-dashboard` and `worker`, poll interval from `WATCHTOWER_POLL_INTERVAL`
    (default 300), `WATCHTOWER_CLEANUP=true`, anonymous pulls of the public GHCR packages by
    default (optional read-only `GHCR_USERNAME`/`GHCR_READ_TOKEN` mapped to
    `REPO_USER`/`REPO_PASS`, or mounted Docker config, only for private packages), and no published
    ports. `test_release_config.py` guards invariants 13–14.
15. **Public image hygiene:** `.dockerignore` (root and `docker/hermes/`) must stay allowlist-based
    and exclude `.env*`, `state/`, `logs/`, `.git/`, `.venv/`, `docker-config.json`, tests and
    caches; Dockerfiles may only copy explicit runtime files, never the build context root or
    secret-like `ENV` values.
16. **Persistent volume safety:** `docker-compose.yml` must keep the top-level
    `hermes_data: name: harpy_hermes_data` pin; no script under `scripts/windows/` may remove Docker
    volumes or run compose down with volume deletion.
17. **Idempotent Windows runner:** `run-harpy.ps1` (root wrapper forwarding to
    `scripts/windows/run-harpy.ps1`) must never overwrite existing `.env` values,
    only append newly introduced template keys, never use `--build`, never remove volumes, skip
    task registration with `-SkipTasks`, and print status + dashboard URL; `release.yml` must attach
    `harpy-bot-windows-vX.Y.Z.zip` with the minimal Windows runtime files, including the root
    `run-harpy.ps1`, `install.ps1`, `harpy.cmd` and `harpy.ps1`.
18. **Windows installer and global `harpy` CLI:** root `install.ps1` (self-contained for
    `irm ... | iex`) and `scripts/windows/install.ps1` (wrapper) must stay idempotent, accept
    `-InstallDir` / `-Version` / `-ZipPath` / `-SkipRun` / `-SkipTasks` /
    `-SkipPathRegistration`, auto-detect an existing install on PATH (default
    `%USERPROFILE%\harpy-bot`), never overwrite `.env` or delete `state/`/`logs/`, never remove
    Docker volumes, register the install directory in the **User** PATH without duplicates, and
    broadcast `WM_SETTINGCHANGE`. `harpy.cmd` / `harpy.ps1` must dispatch to
    `scripts/windows/harpy-cli.ps1` supporting `harpy`/`start`, `update` (in place, preserving
    `.env`/`state`, then `run-harpy.ps1`), `restart [service]` (`up -d --force-recreate`, no
    volume/env/state changes), `stop` (`compose stop`, no volume removal), `status` (compose ps +
    dashboard URL) and `logs [service]`. `test_windows_setup.py` guards invariants 15–18.
19. **Multi-provider routing:** every Hermes profile (default, admin, guest, casa, partner) must
    render DeepSeek as the primary (`provider: deepseek`, default model `deepseek-flash`,
    `DEEPSEEK_BASE_URL`/`https://api.deepseek.com/v1`, `DEEPSEEK_API_KEY`) and, when a non-placeholder
    `XAI_API_KEY` is set, an automatic fallback via Hermes v1.0.7's native `fallback_providers`
    entry (`provider: xai`, model `LLM_FALLBACK_MODEL` default `grok-4.7`, `XAI_BASE_URL` /
    `https://api.x.ai/v1`). Empty/placeholder `XAI_API_KEY` must render DeepSeek-only without
    `fallback_providers` and without failing. Legacy `.env` files with `OPENROUTER_API_KEY` must
    keep working (OpenRouter selected when `DEEPSEEK_API_KEY` is absent/placeholder, or explicitly
    with `LLM_PROVIDER=openrouter`), and provider credentials must never be passed to the worker.
    `docker/hermes/seed.py` validates before writing and never echoes secret values;
    `test_hermes_seed.py` and `test_release_config.py` guard these contracts.
20. **Dedicated partner profile:** `partner` exists alongside `admin`, `guest` and `casa` with its
    own `HERMES_PARTNER_API_KEY`, isolated memory/sessions, safe toolset and templates under
    `docker/hermes/templates/partner/`; the worker routes `/p/partner/`, validates
    `HERMES_PARTNER_API_KEY`, and `seed.py` seeds it with the same DeepSeek + Grok fallback chain.
    No personal names are used for profile identifiers, env vars or docs examples.
21. **Per-user workspaces:** `./workspaces:/workspaces` is mounted in `hermes` and `worker`;
    `telegram_user_id` is derived from `from_id` (or provided explicitly) and strictly validated
    as digits/alphanumeric only (`^[A-Za-z0-9]{1,64}$`) before path use; the worker creates
    `/workspaces/<telegram_user_id>/` (plus `/workspaces/shared/casa/` for `casa`) and forwards the
    resolved paths in the Hermes request context; profile `SOUL.md` prompts require reads/writes
    only inside the sender's workspace (or shared casa folder), with admin allowed across users
    only on explicit request; `install.ps1` and `run-harpy.ps1` preserve `workspaces/` on updates.
22. **Admin-only add-ons, Docker proxy and add-on governance:** only `admin` has shell/file/code
    tools and add-ons autonomy; `partner`, `casa`, `guest` and `default` forbid Docker/container
    management and the `/addons/` directory and disable those toolsets. `docker-proxy`
    (`tecnativa/docker-socket-proxy:v0.5.0`) mounts `/var/run/docker.sock:ro`, joins only the
    internal `harpy_internal` network, publishes no host ports, enables only the endpoints needed
    for auxiliary containers/images/networks (`CONTAINERS`, `IMAGES`, `NETWORKS`, `POST`, `EXEC`,
    `INFO`, `PING`, start/stop/restarts) and keeps `VOLUMES=0`, `SWARM=0` and `BUILD=0` so
    `harpy_hermes_data` cannot be deleted and `docker build` / `buildx` calls are rejected at the
    proxy level. `hermes` reaches it via `DOCKER_HOST=tcp://docker-proxy:2375`, joins
    `harpy_addons` (`name: harpy_addons`, bridge) and mounts `./addons:/addons`. `hermes` sets
    `HERMES_WRITE_SAFE_ROOT="/opt/data:/workspaces:/addons"` (colon-separated `os.pathsep` list,
    also seeded into every profile `.env`) so `write_file`/`patch` cover exactly `/opt/data`,
    `/workspaces` and `/addons` while the rest of the filesystem stays protected. Admin guardrails
    require: prebuilt images first and no `docker build`/`buildx` unless no prebuilt image fits
    and the owner explicitly approves a custom image (temporary builders cleaned up); ephemeral
    containers use `--rm` and leftover temporary containers are removed before finishing (never
    core `harpy-*`); raw `docker rm` / `docker compose rm` are never used — unattended `api_server`
    turns block them as container destruction, so lifecycle goes through
    `docker compose up -d --force-recreate`, `docker compose up -d --remove-orphans` or
    `docker compose down --remove-orphans`; every persistent add-on is a self-contained
    `/addons/<name>/docker-compose.yml` with explicit project and container names,
    `restart: unless-stopped`, data strictly inside `/addons/<name>/`, `json-file` log rotation
    (`max-size: "10m"`, `max-file: "3"`), a sensible `mem_limit` (e.g. `512m`–`1g`), `harpy_addons`
    attachment and no host ports by default (`127.0.0.1:<port>` only on explicit request, never
    `0.0.0.0`); a short plain-Portuguese summary (image, prebuilt vs. custom, RAM/disk footprint,
    data path) and explicit owner approval before creating or starting a new add-on; confirmation
    before destructive or heavy/host-exposed actions; no modification of core containers
    (`harpy-hermes`, `harpy-hermes-dashboard`, `harpy-worker`, `harpy-caddy`, `harpy-watchtower`,
    `harpy-docker-proxy`) or `harpy_hermes_data`. Admin may provision isolated per-user add-on
    instances (e.g. `/addons/whatsapp-primary/` and `/addons/whatsapp-partner/`) with distinct
    container names, Compose projects, data directories and credentials on `harpy_addons`, and
    writes a concise usage note with the internal service URL into the partner's workspace (or
    `/workspaces/shared/`) without exposing `primary` or `admin` credentials. `partner` may
    consume only its own `*-partner` services and is forbidden from accessing `*-primary` or
    `admin` add-ons. `install.ps1` and `run-harpy.ps1` preserve `addons/` on updates.
    `test_partner_addons_config.py` and `test_hermes_seed.py` guard these invariants.
23. **Transparent paused-session recovery and slash commands:** `HermesError` carries only the safe
    OpenAI-style `error.code` token alongside `status_code`; the worker auto-recovers only on HTTP
    409 with `error_code == "unknown_execution"` by forking the transcript onto a fresh session id
    (fallback: fresh session id) via `HermesClient.fork_session`, persisting the per-chat override
    in `SessionRegistry` (`HERMES_SESSION_STATE_PATH`, default `/state/hermes-sessions.json`,
    mounted `./state:/state`), logging `session_auto_recovered profile=… method=fork|reset`, and
    retrying the original turn once with the same session key; a failed retry logs
    `session_recovery_failed` and falls through to the normal retry/poison-pill policy. Raw Hermes
    slash control commands (`/reset`, `/discard`, `/new`, …) are forwarded without the injected
    request-context block while regular messages keep it. Unrelated 4xx/5xx responses and other
    409 error codes never trigger recovery. `test_processor.py`, `test_hermes.py` and
    `test_sessions.py` guard these contracts.
24. **Forum topic isolation and `topics.json`:** payload `message_thread_id` is optional within
    `v=1` (a non-bool positive integer or `null`/absent). Topic messages use the composite identity
    `harpy-<profile>-<chat_id>-t<message_thread_id>` for the Hermes session id and, for
    `admin`/`guest`/`partner`, the session key (`casa` keeps `harpy-casa-household`); typing
    indicators, normal replies and poison-pill error replies carry the same `message_thread_id`;
    non-topic messages keep the legacy ids, payloads and replies. Topic permissions come only from
    `/workspaces/<profile>/topics.json`: unlisted topics are `unassigned` when the file exists, a
    missing file keeps legacy behavior, invalid files fail closed to `unassigned` and log safe
    reason codes only. Sender identity (`from_id`/workspace) is never replaced by topic data.
    `role`/`tools`/`can_notify`/`owner_user_id` are forwarded in the request context and enforced
    for the worker-side channel tools (§2.2). `test_topics.py`, `test_payload.py`,
    `test_profiles.py`, `test_sessions.py`, `test_telegram.py` and `test_processor.py` guard these
    contracts.
25. **Cross-channel tools, `/newtopic` and the internal MCP endpoint:** `/newtopic` is admin-only,
    handled by the worker before Hermes, creates the topic with Telegram `createForumTopic`, then
    registers it in `/workspaces/admin/topics.json` via the locked atomic write (pre-checked
    aliases, `owner_user_id` = sender, invalid existing files never overwritten); command handling
    deletes the SQS message and never enters the retry policy (no duplicate topics). Cross-channel
    tools (`ask_channel`, `dispatch_to_channel`) are served only by the worker MCP server on the
    compose network (`expose` 8787, never a host port), authenticate callers by matching the
    `Bearer` token against the per-profile `HERMES_*_API_KEY` values, and require: an active
    `tool_context_token` bound to that profile (revoked after the turn, TTL fallback), a registered
    source topic whose `tools` allow the tool (and whose `owner_user_id`, when set, matches the
    sender), and a destination in the same profile's `topics.json` with a matching `owner_user_id`
    and `can_notify: true`. The sender's `owner_user_id` is propagated into every nested turn's
    context; nested turns get no token and cannot start another channel call (single-flight).
    `ask_channel` is silent; `dispatch_to_channel` posts the result in the destination topic.
    `seed.py` wires the native `mcp_servers.harpy_channels` entry (`protocol: legacy`,
    `trust: full`, per-profile bearer) into every named profile; the default host profile gets
    none. Logs never contain tokens, prompts, chat/user ids or message text. `test_topics.py`,
    `test_topic_commands.py`, `test_channels.py`, `test_mcp_server.py`, `test_processor.py`,
    `test_telegram.py`, `test_hermes_seed.py`, `test_local_proxy_config.py` and `test_worker.py`
    guard these contracts.

## Testing

- Framework: `pytest` (`pytest.ini`: `testpaths = src/worker/tests`, `pythonpath = src`).
- No real network/AWS/Telegram/Hermes/Docker: Telegram and Hermes HTTP clients are exercised
  through `httpx.MockTransport`; SQS, Telegram and Hermes are faked in processor/worker tests;
  `docker/hermes/seed.py` is loaded with `importlib` and tested against the real templates.
- Coverage highlights:
  - `test_config.py` — defaults, overrides, bounds, secret-safe error messages, tools server
    settings (`TOOLS_SERVER_HOST`, `TOOLS_SERVER_PORT`, `TOOL_CONTEXT_TTL_SECONDS`).
  - `test_payload.py` — every validation branch and reason code, including the optional
    `message_thread_id` (absent/null/valid/invalid) and optional `reply_to` (quote, bot/user,
    caption, media-only, defensive 800-char truncation, malformed ignored without discarding).
  - `test_profiles.py` — profile URLs, session/memory keys (per chat and per forum topic), casa
    shared memory, partner isolation, invalid thread ids, router.
  - `test_topics.py` — `topics.json` parsing/validation reason codes, unlisted-topic `unassigned`
    defaults, missing-file legacy behavior, reload on change, fail-closed logging without contents,
    request-context formatting and extra lines, channel lookup by role/name (ambiguous/missing),
    topic listing and locked atomic registration (append, duplicate topic/alias, invalid existing
    file refused, unknown fields preserved, pre-check without writing, write errors).
  - `test_topic_commands.py` — `/newtopic` detection (mention/args) and parsing (defaults, option
    order, multi-word name, deduplicated tools, every rejection reason, no raw-text echo).
  - `test_channels.py` — tool context registry (profile binding, expiry, revoke), tool schemas,
    `ask_channel` silent nested turn (destination topic session/key, context block, owner
    propagation, truncation, casa household key), `dispatch_to_channel` posting in the destination
    topic, the full authorization matrix (arguments, active context, source registration/tools/
    owner, destination not found/ambiguous/self/owner missing/mismatch/`can_notify` off),
    delivery/agent failure mapping, nested-call single-flight guard, nested 409 recovery and log
    privacy.
  - `test_mcp_server.py` — MCP endpoint over real HTTP: legacy `initialize` negotiation and
    fallback, notifications → 202, `ping`, `tools/list`, `tools/call` success/`isError`/sanitized
    failures, JSON-RPC error codes, bearer auth → profile mapping, 401/404/405/413, idempotent
    start/stop, plus an end-to-end run (`MessageProcessor` → prompt token → HTTP MCP `tools/call`
    → `ChannelTools` → nested Hermes turn → token revoked).
  - `test_workspaces.py` — telegram_user_id validation/path-traversal rejection, workspace and
    shared casa directory creation, request-context formatting.
  - `test_partner_addons_config.py` — partner env wiring, compose mounts/networks, internal-only
    least-privilege docker-proxy (`BUILD=0`, `VOLUMES=0`, `SWARM=0`), `HERMES_WRITE_SAFE_ROOT`
    colon-separated allowlist (`/opt/data`, `/workspaces`, `/addons`), Dockerfile Docker
    CLI/Compose install, host-dir preservation, admin add-on governance prompt invariants
    (prebuilt images first, `--rm`/zero orphan containers, Compose lifecycle instead of raw
    `docker rm`, strict Compose standard, plan-before-act in plain Portuguese, per-user isolation
    and partner usage note) and partner add-on access restrictions (`*-partner` only, no
    Docker/`/addons/` management).
  - `test_telegram.py` — UTF-16 splitting (newlines, spaces, hard cut, emoji), pacing, 429
    `retry_after`, error safety, token never logged, `message_thread_id` on `sendMessage` chunks
    and `sendChatAction` (omitted when `None`, invalid ids rejected before HTTP), `createForumTopic`
    payload/response validation/name validation and unsafe-error handling, `MEDIA:` parsing,
    multipart `sendPhoto`/`sendDocument` (caption, multiple media, >10 MB document, URL media,
    thread id), missing-file text fallback and inline base64 data images (single with caption,
    multiple, >10 MB document, invalid base64 replaced by notice without leaking the blob), plus
    long replies as in-memory Markdown `sendDocument` (threshold/4096 trigger, pure UTF-8 Markdown,
    sanitized topic/general filename with `America/Sao_Paulo`/`TZ` timestamp, plain-text caption
    <= 1024 UTF-16, `message_thread_id`/`reply_to_message_id` preservation, chunked fallback on
    upload failure and untouched explicit `MEDIA_DOC:`).
  - `test_hermes.py` — runs API start/poll/stop request shape, headers, URL prefix, terminal
    statuses (`completed` output with `MEDIA:`/`MEDIA_DOC:` untouched, `cancelled`/`interrupted`
    → `HermesRunCancelled`, `failed`), safe error mapping and `error_code` extraction, timeout
    best-effort stop, `on_run_started` handle/stop, `stop_run` status handling, session fork
    endpoint/error safety, slash-command detection, response extraction.
  - `test_control.py` — legacy and action (`stop_all`/`pc_off`/`pc_cancel`) payload validation
    branches (UUID, TTL, unknown actions), `ActiveTurnRegistry` topic/all matching, pending stop
    before run start, already-stopping, retry after failure, nested-turn keys, handle errors
    without leaking details, `ControlListener` replies/deletion/stale/invalid payloads/backoff/
    start-stop lifecycle, admin-only rejections for every control action, `stop_all` barrier
    watermark + cleanup callback, `StopAllBarrier`/`SentTimestamp` helpers, and `pc_off`/
    `pc_cancel` atomic JSON files (`shutdown-request.json`, `cancel-request.json`,
    removal of existing shutdown requests, no duplicate Telegram success reply vs. failure
    replies on missing/non-directory/unwritable errors, no temp files left).
  - `test_power_watcher.py` — `power_watcher.ps1` syntax (PS 5.1/7), expired TTL and malformed
    request removal, daemon loop keeps polling after expired/malformed requests and processes a
    later valid request, full success path (`docker compose stop` → authenticated
    `/power/schedule-off` with `request_id`/`delay_seconds=180` → OS shutdown), trailing slash
    in `HARPY_POWER_API_URL` never producing `//power/...`, cancel during
    the wait window aborting before Docker/HTTP/OS, `docker compose stop` exit != 0 aborting
    without schedule-off/shutdown, schedule-off HTTP failure with `continue` vs. `abort`,
    unreachable API behavior, shutdown failure calling `/power/cancel-off` with the same
    `request_id`, `DRY_RUN=1` (no docker/HTTP/shutdown, commands + redacted payload logged,
    token never logged), and stale cancel-request cleanup.
  - `test_processor.py` — success ordering, typing refresh/stop, retry/poison-pill paths, local
    failure counter, visibility heartbeat, invalid payload discard, delete/visibility failures,
    activity file, privacy of logs, 409 `unknown_execution` auto-recovery (fork + retry, fresh
    session fallback, retry-failure policy, strict scoping to 409 `unknown_execution`) and slash
    command passthrough without context prefix, plus forum topics (topic-scoped session/key,
    topic context lines, `unassigned` defaults, typing/reply/poison-pill reply in the topic,
    topic-scoped 409 recovery, general-topic isolation), plus `tool_context_token` injection and
    revocation (success, slash/non-topic turns, failures), `/newtopic` (create + register + reply
    in origin chat/topic, private-chat target inference, non-admin rejection, invalid syntax,
    duplicate alias pre-check, Telegram failure, registration failure reporting the created
    thread, message deletion and no Hermes call), out-of-band stop (in-flight cancellation
    with topic confirmation, pre-start cancellation, confirmation failure, token revocation and
    other-topic isolation), and structured reply-context injection (bot/user author, quote/media
    sources, truncation, placement before the user message, non-recursion and raw slash-command
    exemption).
  - `test_sessions.py` — active session id resolution (chat and topic), recovery id
    format/uniqueness, persisted override reload, corrupt/invalid state-file handling and
    in-memory degradation.
  - `test_worker.py` — receive kwargs (20 s long polling, `ApproximateReceiveCount` +
    `SentTimestamp`), batch processing, poll-error recovery, stop/signal handling, heartbeat
    failure logging, close, tools-server start/stop lifecycle, bind-failure tolerance,
    control-listener start/stop lifecycle, heartbeat callback wiring and `stop_all` barrier
    invalidation/discard of messages queued before the stop (worker + processor).
  - `test_healthcheck.py` — fresh/stale/missing heartbeat and env handling.
  - `test_hermes_seed.py` — DeepSeek primary + xAI Grok `fallback_providers` rendering for all
    profiles, DeepSeek-only mode when `XAI_API_KEY` is empty/placeholder, custom model/base URL
    overrides, legacy OpenRouter compatibility and `LLM_PROVIDER` override, per-profile keys
    (including isolated `partner`), toolset policies, workspace/add-ons prompt isolation,
    `HERMES_WRITE_SAFE_ROOT` seeding for every profile, native `mcp_servers.harpy_channels`
    rendering per named profile (per-profile bearer, `protocol: legacy`, `trust: full`, timeout) and
    its absence on the default profile, required `__COMPRESSION_BLOCK__` rendering
    (`threshold_tokens: 120000`, `proactive_prune_tokens: 35000`) for every profile and reseed,
    including reconciliation of previous values already on disk,
    admin `__BROWSER_BLOCK__` rendering from `HARPY_BROWSER_CDP_URL` (omitted when unset,
    placeholder ignored, invalid URL fails before writing), env
    modes (POSIX), declarative re-seed preserving memory/state, validation-before-write, CLI error
    output.
  - `test_local_proxy_config.py` — Caddyfile route, pinned Caddy image bound to `127.0.0.1:80:80`
    only, dashboard internal-only with basic-auth env vars, `.env.example` dashboard settings,
    seed-hook skip flag/LF endings, worker MCP port exposed internally (`expose: 8787`) with no
    host port.
  - `test_release_config.py` — `next_version.py` bump rules (breaking/minor/patch/ignored/no tags) and
    git tag-range behavior; release workflow order/permissions/tags/GHA cache; Windows runtime zip
    asset packaging (including root `install.ps1`, `run-harpy.ps1`, `harpy.cmd`, `harpy.ps1`);
    GHCR compose images without `build:`; dev override; maintained
    `nickfedor/watchtower:1.25.1` image compatible with Docker Engine 29+ and Watchtower label-only
    settings; `.env.example` multi-provider settings (`DEEPSEEK_API_KEY`, `XAI_API_KEY`,
    `LLM_MODEL=deepseek-flash`, `LLM_FALLBACK_MODEL=grok-4.7`, legacy `OPENROUTER_API_KEY`);
    compose provider env wiring to `hermes` only; rollback script wiring.
  - `test_windows_setup.py` — pinned `harpy_hermes_data` volume, no volume-removal commands in any
    Windows script (including root wrappers/installer/shims), `.dockerignore` allowlists and
    Dockerfile COPY/ENV hygiene, pinned Python 3.14 base image / workflow versions / dependency
    ranges, `run-harpy.ps1` feature checks and root wrapper parameter forwarding, PowerShell syntax
    validation for all scripts, installer static contract (GitHub release download, PATH
    deduplication/User scope/`WM_SETTINGCHANGE`, protected `.env`/`state`/`logs`/`workspaces`/
    `addons`), installer behavioral tests with a fake release zip (`.env`/`state`/`workspaces`/
    `addons` preservation, malicious archive entries ignored, idempotent re-runs,
    `run-harpy.ps1` invocation/exit code propagation), `harpy` shim/CLI behavior for
    `start`/`update`/`status`/`logs`/`help` with a fake Docker CLI, and `run-harpy.ps1`
    first-run/re-run tests with a fake Docker CLI. Task/compose invariants cover
    `register-tasks.ps1` registering `HarpyBotAgent-PowerWatcher` with unlimited execution
    time, restart on failure, battery flags and the 5-minute repetition safeguard, Hermes
    not mounting `./state`, and the admin `SOUL.md` pointing natural-language shutdown
    requests to `/pcoff` instead of writing trigger files.
- Run locally: `python -m venv .venv && .venv\Scripts\python -m pip install -r requirements-dev.txt && .venv\Scripts\python -m pytest`.
  Code stays compatible with Python 3.11+ for local runs; CI and the worker image use 3.14.

## CI/CD

- `.github/workflows/ci.yml` runs on `pull_request` to `main`:
  - **Pytest** — Python 3.14, `pip install -r requirements-dev.txt`, `python -m pytest`.
  - **Docker Compose config** — `cp .env.example .env && docker compose config --quiet` and the same
    with `-f docker-compose.yml -f docker-compose.dev.yml`.
- `.github/workflows/release.yml` runs on `push` to `main`: tests → SemVer computation from
  Conventional Commits → Git tag + GitHub Release (generated notes) + Windows runtime bundle →
  GHCR images (see [Automated releases, GHCR and Watchtower](#automated-releases-ghcr-and-watchtower)).

## Windows host integration (`install.ps1`, `harpy`, `run-harpy.ps1`, `scripts/windows/`)

- **`install.ps1`** (root self-contained implementation + `scripts/windows/install.ps1` wrapper) —
  idempotent installer/updater with global `harpy` command: works via
  `irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex` or
  locally; default `%USERPROFILE%\harpy-bot` (override `-InstallDir`, auto-detect existing install
  on PATH); downloads/latest or `-Version vX.Y.Z` GitHub Release `harpy-bot-windows-vX.Y.Z.zip`
  (or local `-ZipPath`), copies runtime files without overwriting `.env` or touching `state/`/
  `logs/`/`workspaces/`/`addons/`, writes `.harpy-version`, registers install dir in User PATH
  idempotently and broadcasts `WM_SETTINGCHANGE`, then runs `run-harpy.ps1` (skip `-SkipRun`,
  forward `-SkipTasks`); logs to `logs\install.log`.
- **`harpy.cmd` / `harpy.ps1` + `scripts/windows/harpy-cli.ps1`** — global `harpy` command from any
  working directory: `harpy` / `harpy start [args]` runs `run-harpy.ps1`; `harpy update
  [-Version vX.Y.Z] [-SkipTasks]` updates the Windows bundle in place preserving `.env`/`state`
  and runs `run-harpy.ps1`; `harpy restart [service]` recreates containers with `docker compose
  up -d --force-recreate` (optionally scoped to a service); `harpy stop` stops them with `docker
  compose stop` without removing volumes; `harpy status` shows `docker compose ps`, installed
  release and dashboard URL; `harpy logs [service]` tails container logs; `harpy pause [--keep <name>[,<name>]] [--dry-run]` stops non-essential containers (the `android` Compose service and add-on containers on the `harpy_addons` network) while core services (`hermes`, `worker`, `docker-proxy`, `hermes-dashboard`, `caddy`, `watchtower`) keep running, records the stopped container names in `state/pause-state.json`, and `harpy pause status` reports it; `harpy resume` starts exactly the recorded containers; `harpy reset <service> [--backup] [--confirm <service>] [--dry-run]` recreates the named volumes of one service (`android`: `harpy_android_avd_data`; `hermes`: `harpy_hermes_data` + `harpy_adb_keys`; `hermes-dashboard`: `harpy_hermes_data`; `caddy`: `harpy_caddy_data` + `harpy_caddy_config`) by stopping and removing every stack container that mounts them, optionally archiving each volume to `backups/volumes/<timestamp>-<service>/`, removing the volumes and running `docker compose up -d` for those services, and never deletes anything without explicit confirmation (typing the service name, or `--confirm <service>` when non-interactive); `harpy help`. Pause/resume/reset live in `scripts/windows/harpy-lifecycle.ps1`, dot-sourced by the CLI.
- **`run-harpy.ps1`** (root wrapper and `scripts/windows/run-harpy.ps1`) — idempotent all-in-one runner: Docker Desktop check/start/wait; creates missing host data directories `state/`, `workspaces/`, `addons/` without touching existing contents; `.env`
  create-or-merge (never overwrites values, appends new template keys such as `DEEPSEEK_API_KEY`,
  `DEEPSEEK_BASE_URL`, `XAI_API_KEY`, `XAI_BASE_URL`, `LLM_FALLBACK_MODEL`,
  `HERMES_PARTNER_API_KEY`, auto-generates `HERMES_DASHBOARD_BASIC_AUTH_SECRET`, warns on
  placeholder required keys); `docker compose pull`
  + `up -d --remove-orphans`; Task Scheduler register/update via `register-tasks.ps1` unless
  `-SkipTasks` (`HarpyBotAgent-Stack` and `HarpyBotAgent-PowerWatcher`, both Startup/SYSTEM);
  status table + dashboard URL; logs to `logs\run-harpy.log`.
- **`start-stack.ps1`** — verifies `docker-compose.yml` and `.env`, waits up to `-DockerWaitSeconds`
  (300 s) for `docker info`, then runs `docker compose --project-directory <repo> -f <compose> --env-file <env> up -d`,
  logging to `logs\stack-start.log`.
- **`register-tasks.ps1`** — registers (does not start) two tasks via the `ScheduledTasks` module;
  requires elevation when any trigger is `Startup` (SYSTEM principal):
  - `HarpyBotAgent-Stack`: default `-StackTrigger Startup` (AtStartup, SYSTEM, Highest) →
    `start-stack.ps1`; `-StackTrigger Logon` runs as the current user. 15-minute limit, restart 3×/1 min.
  - `HarpyBotAgent-PowerWatcher`: default `-PowerWatcherTrigger Startup` (AtStartup, SYSTEM,
    Highest) → `scripts\host\power_watcher.ps1`; `Logon` runs as the current user instead
    (avoid on Windows 11 with Windows Terminal as default terminal: the hidden console opens a
    visible Windows Terminal window whose closure kills the watcher). Registered with
    `-ExecutionTimeLimit ([TimeSpan]::Zero)` (PT0S / unlimited), `-RestartCount 3
    -RestartInterval 1 min`, `-AllowStartIfOnBatteries` (DisallowStartIfOnBatteries = $false),
    `-DontStopIfGoingOnBatteries` (StopIfGoingOnBatteries = $false),
    `-MultipleInstances IgnoreNew` and a 5-minute repetition trigger so an exit-0 run is
    restarted too.
  - Flags: `-RepoRoot`, `-TaskUser`, `-SkipStackTask`, `-SkipPowerWatcherTask`,
    `-WhatIf` (`SupportsShouldProcess`).
- **`unregister-tasks.ps1`** — stops and removes `HarpyBotAgent-Stack` and
  `HarpyBotAgent-PowerWatcher`.
- **`rollback.ps1`** — manual rollback helper: `-Version` (`X.Y.Z` or `vX.Y.Z`, validated) rewrites
  `HARPY_VERSION` in `.env`, pulls and force-recreates `hermes`, `hermes-dashboard` and `worker`;
  logs to `logs\rollback.log`, supports `-WhatIf`.
- **Docker Desktop caveat:** an `AtStartup`/SYSTEM task only succeeds if the Docker engine is up
  without a user session. Docker Desktop starts its engine with the user session, so either enable
  start-at-sign-in and use `-StackTrigger Logon`, or run a Docker engine that starts as a system
  service (e.g. Docker Engine with systemd inside WSL2).
- **Host `power_watcher.ps1` boot without login and DRY_RUN runbook:** `register-tasks.ps1`/
  `run-harpy.ps1` register `HarpyBotAgent-PowerWatcher` as `SYSTEM`
  (`LogonType ServiceAccount`, `RunLevel Highest`, trigger `AtStartup`) running
  `powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "<repo>\scripts\host\power_watcher.ps1"`
  with unlimited execution time, restart on failure, battery flags off and a 5-minute
  repetition safeguard. The env vars are read from `<repo>\.env` (process env wins).
  On Linux host use a systemd unit with `pwsh` (`Restart=always`,
  `WantedBy=multi-user.target`). For the safe test set `DRY_RUN=1` (or pass `-DryRun`), keep the
  stack running and run one cycle with `-Once` or leave it running: the log
  (`logs\power-watcher.log`) shows the exact `docker compose ... stop` command, the redacted
  `POST ${HARPY_POWER_API_URL}/power/schedule-off` payload (`request_id`, `delay_seconds=180`)
  and the OS shutdown command without executing any of them. If the watcher is offline when
  `pc_off` arrives, the file remains in `HARPY_POWER_DIR` and is discarded by its 60s TTL on
  the next boot/poll; the request file is deleted before the 30s cancel window so a reboot
  never loops a shutdown.
- **Future idle-timeout options (not implemented on purpose):** (1) user-input idle via
  `GetLastInputInfo` (15–30 min) valid only in an interactive session; (2) bot-activity-aware idle
  combining user input with `state/activity.heartbeat` (the worker already refreshes it on each
  processed message); (3) disabled by default, enabled via `-IdleTimeoutMinutes`. Any future option
  must keep `/pcoff` + `/pccancel` + `power_watcher.ps1` as the only shutdown path.

## Host prerequisites, IAM, dashboard login and backups

- **Windows host:** Windows 11 with Docker Desktop (WSL2 backend) and Docker Compose v2; port 80 on
  localhost must be free for Caddy (`127.0.0.1:80`). The installer/CLI requires Windows PowerShell
  5.1+ and needs no elevation for User PATH registration (Task Scheduler `SYSTEM`/AtStartup
  registration does require elevation).
- **AWS/Telegram side:** `harpy-iac` deployed in `sa-east-1` with the `harpy-bot-queue` and
  `harpy-bot-control-queue` SQS queues and the Telegram webhook registered; bot token from
  BotFather (`@harpy_leo_bot`). Set `SQS_CONTROL_QUEUE_URL` from
  `terraform -chdir=infra output -raw sqs_control_queue_url` in `.env` (empty disables the
  control listener) and `HARPY_BROWSER_CDP_URL` (optional, e.g. the addon endpoint
  `http://172.19.0.240:9223`) to keep `browser.cdp_url` in the admin profile. Minimal IAM
  policy for the AWS user whose access key goes into `.env` (queue-only permissions):

  ```json
  {
    "Version": "2012-10-17",
    "Statement": [
      {
        "Sid": "HarpyBotQueueConsume",
        "Effect": "Allow",
        "Action": [
          "sqs:ReceiveMessage",
          "sqs:DeleteMessage",
          "sqs:GetQueueAttributes",
          "sqs:ChangeMessageVisibility"
        ],
        "Resource": "arn:aws:sqs:sa-east-1:<AWS_ACCOUNT_ID>:harpy-bot-queue"
      },
      {
        "Sid": "HarpyBotControlQueueConsume",
        "Effect": "Allow",
        "Action": [
          "sqs:ReceiveMessage",
          "sqs:DeleteMessage",
          "sqs:GetQueueAttributes"
        ],
        "Resource": "arn:aws:sqs:sa-east-1:<AWS_ACCOUNT_ID>:harpy-bot-control-queue"
      }
    ]
  }
  ```

  Replace `<AWS_ACCOUNT_ID>`. No `sqs:SendMessage`, no wildcard resource.
- **LLM keys:** `DEEPSEEK_API_KEY` (primary; default `deepseek-flash`), optional `XAI_API_KEY`
  (Grok fallback; default `grok-4.7`), legacy `OPENROUTER_API_KEY` with `LLM_MODEL` / `LLM_BASE_URL`.
- **Dashboard login:** `http://harpy.localhost` (or `LOCAL_DASHBOARD_HOST`), basic-auth username
  `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` (default `admin`) and password
  `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD`. `HERMES_DASHBOARD_BASIC_AUTH_SECRET` signs session
  cookies and is auto-generated by `run-harpy.ps1` when blank/placeholder. Non-`*.localhost` custom
  hostnames require a Windows `hosts` entry pointing to `127.0.0.1` (RFC 6761 resolves
  `*.localhost` natively). The dashboard has no host port and is reachable only through Caddy.
- **Watchtower and public GHCR packages:** the release packages are intended to be public; after the
  first release set both packages to Public once (GitHub → profile → Packages → package → Package
  settings → Change visibility → Public) so Watchtower and `docker compose pull` pull anonymously
  with `GHCR_READ_TOKEN=` empty. For private packages set `GHCR_USERNAME` / `GHCR_READ_TOKEN`
  (classic PAT with only `read:packages`) or mount a Docker `config.json` at `/config.json`.
- **Backups:** `harpy_hermes_data` holds memories, sessions, `state.db`, skills and profile config;
  `.env` and host `state/`, `logs/`, `workspaces/` and `addons/` live on the Windows host. Back up
  the volume with:

  ```powershell
  docker run --rm -v harpy_hermes_data:/data -v ${PWD}:/backup alpine tar czf /backup/harpy-data.tgz -C /data .
  ```

  Keep a copy of `.env`, `workspaces/` and `addons/` alongside the archive. Restore by extracting
  the archive into a fresh `harpy_hermes_data` volume before starting the stack (managed profile
  files are re-seeded at boot).

## Operations quick reference

```powershell
irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex   # install/update + `harpy` on PATH
.\install.ps1                                     # local installer/updater (-InstallDir/-Version/-ZipPath)
harpy                                             # idempotent setup/update (runs run-harpy.ps1, same as `harpy start`)
harpy start -SkipTasks                            # run-harpy.ps1 forwarding -SkipTasks
harpy update                                      # download latest Windows bundle in place + run-harpy.ps1
harpy update -Version v1.2.0                      # pinned bundle update
harpy restart                                     # recreate all containers (picks up .env)
harpy restart hermes                              # recreate one service only
harpy stop                                        # stop containers cleanly (keeps volumes)
harpy status                                      # docker compose ps + dashboard URL
harpy logs worker                                 # tail container logs
harpy pause                                       # stop emulator + add-ons, keep core services
harpy pause --keep whatsapp                       # same, but keep the whatsapp add-on running
harpy pause status                                # show paused state
harpy resume                                      # start containers stopped by harpy pause
harpy reset android --backup                      # back up and recreate the emulator volume (asks confirmation)
.\run-harpy.ps1                                   # idempotent setup/update (add -SkipTasks to skip tasks)
docker compose up -d                              # start (pulls GHCR images per HARPY_VERSION)
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build   # local dev build
docker compose ps                                 # health status
docker compose logs -f worker                     # worker logs
docker compose logs -f hermes                     # gateway + seed hook logs
docker compose logs -f docker-proxy               # add-ons Docker socket proxy logs
docker compose logs -f caddy hermes-dashboard     # reverse proxy + dashboard logs
docker compose logs -f watchtower                 # auto-updater logs
docker compose up -d --force-recreate hermes worker            # after rotating HERMES_*_API_KEY (all 5 keys)
docker compose up -d --force-recreate hermes-dashboard caddy   # after changing LOCAL_DASHBOARD_HOST / dashboard credentials
docker compose up -d --force-recreate caddy                    # after editing Caddyfile
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version 1.0.0
docker compose down                               # stop, keep volume (memory/sessions)
docker compose down -v                            # stop, erase harpy_hermes_data and caddy volumes
docker exec harpy-hermes curl -sS http://127.0.0.1:8642/health
docker exec harpy-hermes curl -sS -H "Authorization: Bearer <key>" http://127.0.0.1:8642/p/guest/v1/toolsets
docker exec harpy-hermes docker compose version   # admin add-ons CLI (DOCKER_HOST=docker-proxy)
curl.exe -I http://harpy.localhost                # dashboard via Caddy (expect 302 -> /login)
docker port harpy-caddy                           # must be 80/tcp -> 127.0.0.1:80
docker port harpy-hermes-dashboard                # must be empty (no host port)
docker port harpy-docker-proxy                    # must be empty (internal network only)
docker port harpy-worker                          # must be empty (MCP channel tools are internal only)
```

## Detailed user guide (moved from README)

The README is a short, human-facing overview. Everything that used to be in the longer README is kept below verbatim (headings demoted by one level), so operational details, configuration tables, runbooks and behavior notes remain available here. Where this section and an earlier section describe the same behavior, the earlier contract sections remain authoritative.

HarpyBot is a personal Telegram AI assistant that runs on your Windows 11 PC. Messages sent to
`@harpy_leo_bot` wake the local Docker stack, which routes each chat to an isolated profile
(`admin`, `guest`, `casa` or `partner`), answers with **DeepSeek** (and automatically falls back to
**xAI Grok** when configured) and replies in Telegram. Everything runs locally: memory, sessions and
per-user files persist across updates, and the containers update themselves automatically.

### Quick Start (Windows)

**You need:** Windows 11 with Docker Desktop, port 80 free on localhost, a DeepSeek API key (and
optionally an xAI key), plus the `harpy-iac` AWS/Telegram side already deployed (`harpy-bot-queue`
and the bot webhook).

#### 1. Install or update

Open PowerShell and run the one-liner:

```powershell
irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex
```

It downloads the latest GitHub Release (`harpy-bot-windows-vX.Y.Z.zip`) into
`%USERPROFILE%\harpy-bot`, adds the `harpy` command to your User `PATH` and runs the setup. Safe to
re-run any time: your `.env`, `state/`, `logs/`, `workspaces/`, `addons/` and Docker data are never
overwritten or deleted.

Prefer a manual install? Download `harpy-bot-windows-vX.Y.Z.zip` from GitHub Releases, extract it,
then run `.\install.ps1` (or `.\run-harpy.ps1` directly). To pin a version or use a local zip:

```powershell
.\install.ps1 -Version v1.2.0
.\install.ps1 -ZipPath .\harpy-bot-windows-v1.2.0.zip -SkipRun
```

#### 2. Fill in `.env`

On the first run, `.env` is created from `.env.example` and setup stops before starting containers
to tell you what is still missing. Edit `%USERPROFILE%\harpy-bot\.env` (or `.\.env` in the repo) and
set:

| Variable | Value |
|---|---|
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | IAM user credentials for your SQS queue |
| `SQS_QUEUE_URL` | Queue URL from `terraform -chdir=infra output -raw sqs_queue_url` in `harpy-iac` |
| `TELEGRAM_BOT_TOKEN` | Bot token from BotFather (`@harpy_leo_bot`) |
| `DEEPSEEK_API_KEY` | DeepSeek API key (primary model, default `deepseek-flash`) |
| `XAI_API_KEY` | Optional xAI API key for automatic Grok fallback (`grok-4.7`); leave empty for DeepSeek only |
| `HERMES_DEFAULT_API_KEY`, `HERMES_ADMIN_API_KEY`, `HERMES_GUEST_API_KEY`, `HERMES_CASA_API_KEY`, `HERMES_PARTNER_API_KEY` | Five independent random secrets, 16+ characters each (e.g. run `[guid]::NewGuid().ToString('N')` five times) |
| `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` | Password for the local dashboard at `http://harpy.localhost` |
| `HERMES_DASHBOARD_BASIC_AUTH_SECRET` | Auto-generated on first run; signs dashboard sessions |
| `HARPY_POWER_API_URL` | Optional power control: `harpy-iac` Function URL (`terraform -chdir=infra output -raw power_api_base_url`) |
| `HARPY_POWER_API_TOKEN` | Optional power control: same value as SSM `/harpy-bot/power-api-token` (never commit) |
| `HARPY_POWER_DIR`, `HARPY_COMPOSE_DIR`, `HARPY_COMPOSE_FILE`, `HARPY_POWER_ON_API_ERROR`, `DRY_RUN` | Optional host `power_watcher` settings (see “Power control” below; defaults `./power`, repo root, `docker-compose.yml`, `continue`, `0`) |

Everything else has a sensible default — see `.env.example` for the full reference.

#### 3. Start and open the dashboard

```powershell
harpy
```

(or `.\run-harpy.ps1` from the repo/extracted bundle). It pulls the images, starts the containers
and prints their status. Open **http://harpy.localhost** and sign in with
`HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD`.

Send a message to `@harpy_leo_bot` on Telegram and watch `harpy logs worker` to confirm it replies.

### Everyday Usage

| Command | What it does |
|---|---|
| `harpy` or `harpy start` | Syncs `.env`, pulls images and starts/updates the stack |
| `harpy update` | Downloads the latest Windows release in place (keeping `.env`/`state`) and restarts the stack |
| `harpy update -Version v1.2.0` | Same, pinned to a release tag |
| `harpy restart` | Recreates all containers (`docker compose up -d --force-recreate`) so `.env` changes are picked up; keeps `.env`, `state/` and Docker volumes |
| `harpy restart hermes` | Same, scoped to one service (`hermes`, `worker`, `hermes-dashboard`, `caddy`, `watchtower`) |
| `harpy stop` | Stops the containers cleanly (`docker compose stop`); data and volumes stay intact |
| `harpy status` | Shows `docker compose ps` and the dashboard URL |
| `harpy logs worker` | Tails logs (`worker`, `hermes`, `hermes-dashboard`, `caddy`, `watchtower`, or all services) |
| `harpy pause [--keep names]` | Stops non-essential containers (Android emulator, add-ons) and keeps core services running |
| `harpy resume` | Starts the containers stopped by `harpy pause` |
| `harpy reset <service> [--backup]` | Recreates one service's named Docker volumes after explicit confirmation |
| `harpy help` | Lists commands |

These commands work from any terminal directory. Without the `harpy` command, run `.\run-harpy.ps1`
from the repo/bundle folder or use `docker compose` directly.

#### Profiles

| Profile | Where it's used | What it can do |
|---|---|---|
| `admin` | your private chat or a private forum supergroup mapped to `admin` | Full agent: shell/file tools inside the container, web, memory, todos, schedules, per-user workspaces and the admin add-ons zone (prebuilt images, Compose standard and plan-before-act governance); PC power is controlled by the owner with the `/pcoff`/`/pccancel` Telegram commands, never by the agent |
| `partner` | private chat for the household partner | Safe tools only: web, memory, todos, skills and reminders, with isolated sessions, memory and API key; may consume only `*-partner` add-on services provisioned by `admin` (never Docker or `/addons/` management) |
| `guest` | private chats for guests | Safe tools only: web, memory, todos, skills and reminders |
| `casa` | group / supergroup chats not mapped to another profile | Same safe tools as `guest`, with one shared household memory |

Each profile keeps its own sessions and credentials; profiles never see another profile's
transcript or memory. The internal `default` profile only serves the API listener. Every profile
is seeded with `compression.threshold_tokens: 120000` and `compression.proactive_prune_tokens:
35000`; the admin profile keeps its `browser.cdp_url` when `HARPY_BROWSER_CDP_URL` is set in `.env`.
The worker listens to the `harpy-bot-control-queue` (set `SQS_CONTROL_QUEUE_URL` from the
`harpy-iac` Terraform output) to interrupt running turns out of band.

#### Telegram forum topics

Telegram forum supergroups (groups with Topics enabled) are supported. Each topic message keeps its
own Hermes session (`harpy-<profile>-<chat_id>-t<thread_id>`); replies, typing indicators and error
replies go to the same topic, and the sender's workspace is always the message owner's. Topic
permissions are read from `workspaces\<profile>\topics.json` on the host (mounted as
`/workspaces/<profile>/topics.json` in the containers): each topic maps `chat_id` +
`message_thread_id` to a `role`, allowed `tools`, `can_notify` and `owner_user_id`. Topics not
listed there are treated as `unassigned` (no tools, notifications off); when the file does not
exist the bot keeps the legacy behavior and messages without a topic (private chats, regular
groups, the forum General topic) never read it.

**Creating topics from Telegram (admin only):** inside the forum (or in your admin private chat
once one forum topic is registered), send:

```
/newtopic role=<role> [name=<topic name>] [tools=<tool1,tool2>] [notify=<true|false>]
```

The worker calls Telegram's `createForumTopic`, registers the new topic in
`/workspaces/admin/topics.json` (with `owner_user_id` = your Telegram user id) and replies in the
same chat/topic. `tools` defaults to none and `notify` to `false`. The bot must be an admin in the
forum with permission to manage topics.

**Cross-channel tools:** in a registered topic whose `tools` include `ask_channel` and/or
`dispatch_to_channel`, the agent can talk to other topics of the same profile's `topics.json` by
role or name. `ask_channel(canal, pergunta)` silently asks the destination channel and returns its
answer without posting anything there; `dispatch_to_channel(canal, acao)` runs the action in the
destination channel and posts the result in that destination topic. Both require the destination
topic to have `can_notify: true` and an `owner_user_id` equal to the sender of the message, so a
user can never act in another user's channel. Hermes reaches these tools through a native,
internal-only MCP endpoint (`http://worker:8787/mcp`, compose network only, authenticated with each
profile's own Hermes API key).

A private forum can be routed to your `admin` profile (with its add-ons and credentials) from the
`harpy-iac` side via the `/harpy-bot/group-profiles` SSM parameter; unmapped supergroups keep the
`casa` profile. A mapped group only serves senders whose own allowlist profile matches the mapped
profile.

#### Stopping a running task / global stop

An **admin** can send `/stop` (or the `/stop all`, `/cancel`, `/cancel all` aliases) to stop every
active turn (global `stop_all`). The webhook Lambda routes `stop_all` through the out-of-band
control queue, never the normal message queue; the worker interrupts every active Hermes run
(`/v1/runs/<run_id>/stop`) and discards normal messages that were already queued before the stop
(`SentTimestamp` barrier), confirming “Execution stopped.” in the interrupted topic. Non-admin
profiles are rejected by both the Lambda and the worker.

#### Power control (`/pcoff`, `/pccancel` + host `power_watcher`)

Admin-only PC + Tuya outlet control (no LLM, no Tuya credentials on the PC, no energy-consumption
reading):

1. `/pcoff` reads Tuya `switch_1`; if OFF it replies that the PC is already offline and nothing is
   scheduled. If ON it triggers the shutdown directly (no two-step confirmation — the ~30s cancel
   window with `/pccancel` is the safety net): it creates a UUID `request_id`, stores
   `status: "requested"` in `/harpy-bot/power-state` (SSM, `harpy-iac`) and enqueues `pc_off` with
   `ttl_seconds: 60`. `/pcoff confirm` is still accepted as an alias for the same flow.
2. The worker writes `shutdown-request.json` atomically into `HARPY_POWER_DIR` (the worker-only
   mount `${HARPY_POWER_DIR:-./power}:/run/harpy-power`). The Lambda sends the single confirmation
   message; the worker stays silent on success and only reports real failures (for example an
   unwritable power directory), so `/pcoff` produces exactly one Telegram confirmation.
3. The host watcher `scripts\host\power_watcher.ps1` (Windows host) polls every 5s, validates the
   JSON and TTL (expired requests — e.g. watcher offline when `pc_off` arrived — are deleted and
   ignored on the next boot), deletes `shutdown-request.json` **before** the ~30s cancel window
   (no shutdown loop), and each second checks `cancel-request.json` for the same `request_id`.
   If cancelled it aborts before Docker/Tuya/OS. Otherwise it runs `docker compose stop`; if that
   returns non-zero it logs and aborts **without** calling `/power/schedule-off` or shutting down.
   Only on exit 0 it POSTs `${HARPY_POWER_API_URL}/power/schedule-off` with
   `Authorization: Bearer ${HARPY_POWER_API_TOKEN}` and
   `{"request_id": "<same uuid>", "delay_seconds": 180}` (HTTP failure follows
   `HARPY_POWER_ON_API_ERROR`: `continue` default or `abort`), then runs `shutdown.exe /s /t 15`.
   If the shutdown command fails it immediately calls `/power/cancel-off` with the same
   `request_id` and logs the incident.
4. `/pccancel` marks the active request `cancelled` in `/harpy-bot/power-state`, enqueues
   `pc_cancel` (the worker removes `shutdown-request.json` if present and atomically writes
   `cancel-request.json`, covering cancels that arrive after the watcher consumed the request
   file during the 30s window), and a late `/power/schedule-off` is rejected with `409`. The
   Lambda sends the single cancellation confirmation; the worker only reports real failures.

**Environment variables read by `power_watcher.ps1`** (explicit parameter > process env >
`<repo>\.env` > default; the token is never logged):

| Variable | Meaning |
|---|---|
| `HARPY_POWER_API_URL` | `harpy-iac` Function URL base (`terraform -chdir=infra output -raw power_api_base_url`) |
| `HARPY_POWER_API_TOKEN` | Same value as SSM `/harpy-bot/power-api-token` (never commit; never logged) |
| `HARPY_POWER_DIR` | Host directory shared with the worker (default `./power`; container sees `/run/harpy-power`) |
| `HARPY_COMPOSE_DIR` | Stack directory for `docker compose stop` (default repo root) |
| `HARPY_COMPOSE_FILE` | Compose file (default `docker-compose.yml`, resolved against `HARPY_COMPOSE_DIR`) |
| `HARPY_POWER_ON_API_ERROR` | `continue` (default: log and proceed) or `abort` (log and skip OS shutdown) |
| `DRY_RUN` | `1` = safe test: logs commands and HTTP payload (token redacted) without stopping containers, calling the API or shutting down |

**Boot without login.** `run-harpy.ps1`/`register-tasks.ps1` (elevated) register the Windows task
`HarpyBotAgent-PowerWatcher` running as `SYSTEM` at startup (`AtStartup`, no login required)
with action
`powershell.exe -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "<repo>\scripts\host\power_watcher.ps1"`.
The task has no execution time limit (`ExecutionTimeLimit` disabled), restarts on failure
(3 attempts, 1 minute apart), starts on batteries and keeps running when going on battery, and
has a 5-minute repetition trigger so a silent exit is restarted (`MultipleInstances=IgnoreNew`
ignores the tick while the watcher is alive). The env vars come from `<repo>\.env`. Avoid a
logon-scoped interactive task on Windows 11 when Windows Terminal is the default terminal: its
hidden console is hosted by a visible Windows Terminal window and closing that window stops the
watcher. On a Linux host use a systemd unit:
`ExecStart=/usr/bin/pwsh -NoProfile -File /opt/harpy/scripts/host/power_watcher.ps1`,
`Restart=always`, `WantedBy=multi-user.target`, with `Environment=` lines for the vars.
PC shutdown uses only the `/pcoff` + `/pccancel` + `power_watcher.ps1` flow.

**DRY_RUN test runbook.** Set `DRY_RUN=1` (`.env` or env), keep the stack running, then:

```powershell
# optional: one cycle only
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\host\power_watcher.ps1 -Once
# or leave it running (polls every 5s) and send /pcoff / /pccancel from the admin chat
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\host\power_watcher.ps1
Get-Content .\logs\power-watcher.log -Tail 30
```

In `DRY_RUN=1` the log shows the exact `docker compose ... stop` command, the redacted
`POST .../power/schedule-off` payload (`request_id`, `delay_seconds: 180`) and the OS shutdown
command without executing any of them. Remove `DRY_RUN=1` only after the full cycle passes.

**Production order:** (1) merge/deploy `harpy-bot-agent` + configure `power_watcher` with
`DRY_RUN=1`; (2) configure the `/harpy-bot/power-api-token` secret in SSM and deploy `harpy-iac`;
(3) run the full `/pcoff` + `/pccancel` + cycle with `DRY_RUN=1`; (4) only then remove
`DRY_RUN=1` for the first real shutdown.

#### Restarts during an active turn

If Hermes restarts while it is answering, Hermes pauses that conversation
(`unknown_execution`). The next Telegram message recovers automatically: the worker continues the
conversation on a forked session (keeping the transcript, falling back to a fresh session if the
fork is unavailable), keeps the same long-term memory, and retries your message once — no error
reply and no manual cleanup. The worker logs `session_auto_recovered`, and the active session id
override is kept in `state\hermes-sessions.json`. Messages starting with a Hermes slash command
such as `/reset`, `/discard` or `/new` are forwarded to Hermes without the injected request
context block.

#### User workspaces and admin add-ons

- **Per-user files (`workspaces/`):** every Telegram sender gets a persistent folder under
  `%USERPROFILE%\harpy-bot\workspaces` (in the install directory). The worker validates the sender
  ID and creates `workspaces\<telegram_user_id>\`, passing that resolved path to Hermes in the
  request context; the `casa` profile also gets a shared household folder at
  `workspaces\shared\casa`. Profiles are instructed to read and write only inside the sender's
  workspace (and `/workspaces/shared/casa/` for shared household files); only `admin` may access
  another user's folder when explicitly asked.
- **Admin add-ons zone (`addons/`):** the `admin` profile can create, configure and run auxiliary
  Docker services through natural language in Telegram — for example WhatsApp bridges, Whisper
  transcription or custom MCP servers. Each service lives in its own self-contained folder under
  `%USERPROFILE%\harpy-bot\addons\<name>\` (for example `addons\whatsapp-primary\`,
  `addons\whatsapp-partner\` or `addons\whisper\`) managed by its own `docker-compose.yml` with an
  explicit Compose project and container name, `restart: unless-stopped`, persistent data stored
  inside the add-on folder, JSON log rotation (`max-size: "10m"`, `max-file: "3"`), a sensible
  memory limit (`mem_limit`, e.g. `512m`–`1g` for lightweight services) and no host ports by
  default (`127.0.0.1:<port>` only when you explicitly need local browser access). Every add-on
  attaches to the shared `harpy_addons` network so it can reach `harpy-hermes` by container name.
- **Add-on governance:** `admin` always prefers well-maintained prebuilt images and never runs
  `docker build` / `docker buildx` unless no prebuilt image fits and you explicitly approve a
  custom build (any temporary builder is cleaned up afterwards). Ephemeral test, probe or
  inspection containers always use `--rm`, and leftover temporary containers are removed before
  finishing without touching core `harpy-*` containers. Before creating or starting a new add-on,
  `admin` sends a short summary in plain Brazilian Portuguese (image/tool, prebuilt vs. custom
  build, approximate RAM/disk footprint and data path) and waits for your explicit approval; it
  also talks to you in natural, non-technical Portuguese unless you ask for technical details or
  logs. Because unattended `api_server` turns block raw `docker rm` as container destruction,
  `admin` manages add-on lifecycle through Compose (`docker compose up -d --force-recreate`,
  `docker compose up -d --remove-orphans` and `docker compose down --remove-orphans`) and never
  relies on raw `docker rm`.
- **Per-user add-on isolation:** you can ask `admin` for separate add-on instances per profile —
  for example `addons\whatsapp-primary\` for `admin` and `addons\whatsapp-partner\` for `partner`,
  each with its own container name, Compose project, data directory and credentials on
  `harpy_addons`. When provisioning an add-on for `partner`, `admin` writes a short note with the
  internal service URL and usage instructions in the partner workspace (or `/workspaces/shared/`
  when appropriate) and never exposes `primary` or `admin` credentials. `partner` may consume only
  its own `*-partner` services and is strictly forbidden from accessing `*-primary` or `admin`
  add-ons.
- **Docker safety:** the Hermes container never mounts the host Docker socket. It reaches Docker
  only through `docker-proxy` (`tecnativa/docker-socket-proxy`, internal network, no host port,
  socket mounted read-only, volume and swarm APIs disabled, and `BUILD=0` so `docker build` /
  `buildx` calls are rejected by the proxy) via `DOCKER_HOST=tcp://docker-proxy:2375`. The `admin`
  prompt forbids touching core containers (`harpy-hermes`, `harpy-hermes-dashboard`,
  `harpy-worker`, `harpy-caddy`, `harpy-watchtower`, `harpy-docker-proxy`) or the
  `harpy_hermes_data` volume, and asks for confirmation before destructive actions or heavy/exposed
  containers. `HERMES_WRITE_SAFE_ROOT` is set to `/opt/data:/workspaces:/addons` (colon-separated
  prefixes parsed by Hermes, also seeded in every profile `.env`), so `write_file`/`patch` work in
  the Hermes data volume, per-user workspaces and add-ons while the rest of the container
  filesystem stays protected. `partner`, `casa`, `guest` and `default` have no shell/file tools and
  are explicitly forbidden from Docker, container management and the `/addons/` directory;
  `partner` can only consume the `*-partner` services provisioned for it.

#### DeepSeek + Grok fallback

Every profile uses **DeepSeek** first — `LLM_MODEL`, default `deepseek-flash`, via
`https://api.deepseek.com/v1`. If you set `XAI_API_KEY`, Hermes automatically retries with **xAI
Grok** — `LLM_FALLBACK_MODEL`, default `grok-4.7`, via `https://api.x.ai/v1` — on rate limits,
overload, server errors or connection failures. Without `XAI_API_KEY` it runs DeepSeek-only.

To change models, edit `LLM_MODEL` / `LLM_FALLBACK_MODEL` (and optionally `DEEPSEEK_BASE_URL` /
`XAI_BASE_URL`) in `.env`, then apply them with:

```powershell
harpy restart hermes
```

(`harpy restart` without a service recreates every container; it is equivalent to
`docker compose up -d --force-recreate [service]` and never removes volumes or edits `.env`.)

Existing OpenRouter setups keep working: your `OPENROUTER_API_KEY`, `LLM_MODEL` and `LLM_BASE_URL`
are preserved, and you can force OpenRouter with `LLM_PROVIDER=openrouter`.

#### Document attachments

The worker handles Telegram document attachments directly inside `harpy-bot-worker`
(no extra container or sidecar):

- **Text pass-through:** `.md`, `.markdown`, `.txt`, `.csv`, and `.json` are validated as UTF-8
  (`cp1252` files are transcoded to `<stem>.converted.md` in UTF-8).
- **Office & PDF conversion:** `.pdf`, `.docx`, `.xlsx`, `.xls`, and `.pptx` are verified for
  magic bytes and container/PDF integrity, converted with embedded `MarkItDown`
  (`enable_plugins=False`) in a bounded child subprocess, sanitized (cleaning `NaN`/`Unnamed:N`,
  empty rows, orphan separators, and sparse form tables), and saved as `<stem>.converted.md`
  next to the original under `/workspaces/<telegram_user_id>/incoming/`.
- **Limits and errors:** Files above 20 MB, binary null-byte text files, password-protected or
  scanned/empty PDFs, corrupted archives, timeouts (`DOCUMENT_CONVERT_TIMEOUT_SECONDS`, default
  `60`), and unsupported formats (including legacy `.doc` in v1) are reported back via
  `attachment_error` so Hermes explains the reason instead of guessing missing contents.

### Google Workspace (`admin` profile)

The optional `official/productivity/google-workspace` skill lets the `admin` profile use Gmail,
Calendar, Drive, Sheets, Docs and Contacts with your own Google Cloud OAuth Desktop client (no
Nous Portal plan required, US$ 0.00 cost on Google Cloud APIs for personal use).

- **Release versioning:** bumping the base image from `nousresearch/hermes-agent:v1.0.7` to
  `v1.1.0` is shipped as a **major** release (`v2.0.0` from `v1.14.0`). Existing
  `harpy_hermes_data` volume data and `seed.py` behavior are preserved; roll back by reverting
  `ARG HERMES_IMAGE` to `v1.0.7` or pinning a previous tag with `scripts\windows\rollback.ps1`.
- **Pre-installed dependencies (no `--install-deps` needed):** the upstream
  `nousresearch/hermes-agent:v1.1.0` image builds the sealed `/opt/hermes/.venv` with
  `--all-extras` (excluding only opt-in `kittentts`), which already ships the `[google]` extra:
  `google-api-python-client==2.204.1`, `google-auth==2.63.6`, `google-auth-oauthlib==1.5.0`,
  `google-auth-httplib2==0.4.4`, `httplib2==0.32.1` and `pyasn1==0.6.5`.
  `docker/hermes/Dockerfile` verifies all of those imports at build time so every published
  `ghcr.io/leomachadop/harpy-bot-hermes` image guarantees them. Do **not** run
  `setup.py --install-deps`: the dependencies are already baked into the image.
- **Persistence across restarts and Watchtower updates:** the skill directory
  (`/opt/data/profiles/admin/skills/`), client secret
  (`/opt/data/profiles/admin/google_client_secret.json`) and auto-refreshing OAuth token
  (`/opt/data/profiles/admin/google_token.json`) all live inside the `harpy_hermes_data` volume,
  owned by the unprivileged `hermes` user. `seed.py` only rewrites `.env`, `config.yaml` and
  `SOUL.md` at boot, so skills and Google credentials survive container rebuilds and automatic
  Watchtower updates untouched.

#### 1. Google Cloud OAuth setup (one-time)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create or select a project.
2. Under **APIs & Services → Library**, enable the APIs you need:
   - **Gmail API**
   - **Google Calendar API**
   - **Google Drive API**
   - **Google Sheets API**
   - **Google Docs API**
   - **People API** (for Contacts)
   - **Google Tasks API** (for Tasks via `harpy-google-extras`)
3. Under **APIs & Services → OAuth consent screen**, configure the app (External or Internal) and
   add your Google account as a test user if required.
4. **Publish the app to "In production"** (personal use does not require external verification for
   your own account, though Google shows an "unverified app" warning once during sign-in). Leaving
   the consent screen in **Testing** mode causes refresh tokens to expire every 7 days.
5. Under **APIs & Services → Credentials → Create Credentials → OAuth client ID**, choose
   **Desktop app**, create the client, and download the `client_secret_*.json` file.

#### 2. Install and authorize on the `admin` profile

Run these commands from the HarpyBot folder (where `docker-compose.yml` lives). Always pass
`-u hermes` so created files are owned by `hermes`, not `root`, and never print or commit the
JSON/token contents.

```bash
# 1. Install the skill scoped to the admin profile (persists in /opt/data/profiles/admin/skills/)
docker compose exec -u hermes hermes \
  hermes -p admin skills install official/productivity/google-workspace

# 2. Stream the downloaded OAuth Desktop JSON into the volume with mode 0600 (bash/POSIX)
docker compose exec -T -u hermes hermes sh -c \
  'umask 077 && cat > /opt/data/profiles/admin/google_client_secret.json' \
  < ~/Downloads/client_secret_XXXX.json

# 3. Register the client secret and print the authorization URL
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py \
  --client-secret /opt/data/profiles/admin/google_client_secret.json

docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py --auth-url

# 4. Open the printed URL in your browser, approve access, and exchange the code or full redirect URL
#    (do not paste the code or redirect URL into a shared chat)
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py \
  --auth-code "<CODE_OR_REDIRECT_URL>"

# 5. Verify stored credentials locally and with a live Calendar API call
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py --check

docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py --check-live

# Revoke and delete the stored token at any time
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/data/profiles/admin/skills/productivity/google-workspace/scripts/setup.py --revoke
```

On Windows PowerShell, step 2 becomes:

```powershell
Get-Content -Raw "$env:USERPROFILE\Downloads\client_secret_XXXX.json" | `
  docker compose exec -T -u hermes hermes sh -c 'umask 077 && cat > /opt/data/profiles/admin/google_client_secret.json'
```

#### Contacts write & Tasks (`harpy-google-extras` baked skill)

The upstream `official/productivity/google-workspace` skill only exposes `contacts list` and has
no Tasks commands; its `setup.py` requests `contacts.readonly` and no `tasks` scope. To add
full Contacts (`list`, `search`, `get`, `create`, `update`, `delete`) and Tasks
(`lists`, `list`, `create`, `update`, `complete`, `reopen`, `delete`) without editing or
fighting the official skill in the volume, HarpyBot bakes a separate skill at
`/opt/harpy/skills/harpy-google-extras` into `ghcr.io/leomachadop/harpy-bot-hermes` and exposes
it **only to the `admin` profile** via `skills.external_dirs` in
`docker/hermes/templates/admin/config.yaml`. It reuses the same
`/opt/data/profiles/admin/google_token.json` and `google_client_secret.json` files and the
pre-installed `[google]` packages in `/opt/hermes/.venv`. `seed.py` and the other profiles
(`default`, `guest`, `casa`, `partner`) are unchanged.

```bash
# 1. Check whether the stored token already grants contacts (write) and tasks scopes
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py auth check

# 2. Only if missing (after enabling People API and Google Tasks API in GCP Console):
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py auth url

docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py \
  auth exchange "<CODE_OR_REDIRECT_URL>"

# 3. Examples
docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py contacts create \
  --given-name "Maria" --family-name "Silva" --email "maria@example.com"

docker compose exec -u hermes hermes \
  env HERMES_HOME=/opt/data/profiles/admin \
  /opt/hermes/.venv/bin/python \
  /opt/harpy/skills/harpy-google-extras/scripts/google_extras.py tasks list --tasklist @default
```

Upgrading the token via `auth url` / `auth exchange` keeps all 8 scopes requested by upstream
`google-workspace` plus `https://www.googleapis.com/auth/contacts` and
`https://www.googleapis.com/auth/tasks`, so the official skill continues working without changes.

#### Scopes and security notes

- **Requested scopes (`google_api.py` in Hermes `v1.1.0`):** `gmail.readonly`, `gmail.send`,
  `gmail.modify`, `calendar`, `drive`, `contacts.readonly`, `spreadsheets` and `documents`.
  `setup.py` has no built-in read-only flag.
- **Credential storage:** `google_client_secret.json` and `google_token.json` are stored in plain
  JSON inside `harpy_hermes_data` (`/opt/data/profiles/admin/`) with private permissions
  (`0600` via `umask 077` and `setup.py`'s `write_private_json`). Treat backups of
  `harpy_hermes_data` as sensitive.
- **Profile isolation:** only senders on the `admin` allowlist in `harpy-iac` reach `/p/admin`
  (authenticated with `HERMES_ADMIN_API_KEY`). `default`, `guest`, `casa` and `partner` keep
  `connections`, `terminal` and `file` disabled.
- **Prompt-injection risk:** the `admin` profile also has local `terminal` and `docker-proxy`
  access. Reading untrusted emails or Drive documents increases prompt-injection exposure; keep
  human confirmation before irreversible actions such as sending email, deleting events or changing
  add-ons.

### Updates, Data & Safety

- **Automatic updates:** Watchtower checks the GHCR images every 5 minutes
  (`WATCHTOWER_POLL_INTERVAL`) and updates only the HarpyBot services when a new release is
  published. `harpy update` refreshes the Windows-side scripts, compose file and CLI.
- **Your data stays safe:** conversations, memories, skills and profile state live in the Docker
  named volume `harpy_hermes_data`, not inside the containers. Updates and re-runs never delete it,
  and your `.env`, `state/` (worker activity heartbeat and session state), `logs/`,
  `workspaces/`, `addons/` and `power/` (ephemeral power-control handoff) are preserved as well. Avoid `docker compose down -v` unless
  you want to erase everything.
- **Backup in one line:**

  ```powershell
  docker run --rm -v harpy_hermes_data:/data -v ${PWD}:/backup alpine tar czf /backup/harpy-data.tgz -C /data .
  ```

  This writes `harpy-data.tgz` in the current folder. Keep a copy of `.env` and of the host
  `workspaces\` and `addons\` folders too, since they live on the host rather than in the volume.

### Troubleshooting & Advanced

<details>
<summary><strong>Common problems</strong></summary>

- **`harpy` is not recognized** — open a new terminal (the installer broadcasts the PATH change), or
  re-run the installer and check that the install folder is in your User `PATH`.
- **Dashboard does not open** — run `harpy status`; port 80 on localhost must be free and Caddy
  listens only on `127.0.0.1:80`.
- **Provider errors** — check `harpy logs hermes`, confirm `DEEPSEEK_API_KEY` (and `XAI_API_KEY` if
  used), then recreate Hermes: `harpy restart hermes`.
- **`harpy update` fails** — read `logs\install.log` in the install folder
  (`%USERPROFILE%\harpy-bot\logs`).
- **Watchtower is not picking up releases** — check `harpy logs watchtower`; `HARPY_VERSION` in
  `.env` must be `latest` (a pinned version freezes updates). Roll back a release with
  `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version <previous>`.
- **Messages not answered** — `harpy logs worker`; check SQS credentials/queue URL and that the
  Telegram webhook is registered in `harpy-iac`.
- **Add-on container issues** — check `harpy logs hermes` and `harpy logs docker-proxy`; the
  `admin` profile manages add-ons under `/addons/<name>/` using the strict Compose standard on the
  `harpy_addons` network, cannot run `docker build`/`buildx` through the proxy (`BUILD=0`) and
  cannot touch core HarpyBot containers or volumes. It can write under `/opt/data`, `/workspaces`
  and `/addons` (`HERMES_WRITE_SAFE_ROOT`), uses Compose lifecycle commands instead of raw
  `docker rm`, and per-user add-ons stay isolated: `partner` only uses its own `*-partner`
  services and never gets Docker or `/addons/` access.

</details>

<details>
<summary><strong>Private GHCR packages</strong></summary>

The release images are meant to be public and need no token. If you keep them private, create a
classic PAT with only `read:packages`, set `GHCR_USERNAME` and `GHCR_READ_TOKEN` in `.env`, then
recreate Watchtower: `docker compose up -d --force-recreate watchtower`. Alternatively, mount a
Docker `config.json` at `/config.json` (commented example in `docker-compose.yml`).
</details>

<details>
<summary><strong>Scheduled tasks (boot and power watcher)</strong></summary>

When run from an elevated PowerShell prompt, `harpy` registers two Scheduled Tasks:

- `HarpyBotAgent-Stack` — starts the stack at boot or logon.
- `HarpyBotAgent-PowerWatcher` — runs `scripts\host\power_watcher.ps1` at boot without login
  (`SYSTEM`), with unlimited execution time, restart on failure, no battery restrictions and a
  5-minute repetition safeguard. It consumes the `/pcoff` requests written by the worker.

PC shutdown is handled only by `/pcoff` + `/pccancel` + `power_watcher.ps1`.

Use `harpy start -SkipTasks` to skip task registration. Because Docker Desktop starts with your user
session, logon (`-StackTrigger Logon`) is usually the right choice for the stack task; prefer the
default Startup/`SYSTEM` trigger for the power watcher (an interactive hidden console on Windows 11
can be hosted by a Windows Terminal window that stops the watcher when closed). Remove the
tasks with `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\unregister-tasks.ps1`.
</details>

<details>
<summary><strong>Local development</strong></summary>

Build the custom images locally instead of pulling from GHCR (Watchtower ignores local builds):

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

For direct Compose commands, use `docker compose ps`, `docker compose logs -f worker`, or
`harpy restart hermes` after changing provider settings in `.env`.
</details>

<details>
<summary><strong>AWS / Telegram side</strong></summary>

`harpy-iac` must be deployed in `sa-east-1` with the `harpy-bot-queue` SQS queue and the Telegram
webhook registered. The IAM user needs only `sqs:ReceiveMessage`, `sqs:DeleteMessage`,
`sqs:GetQueueAttributes` and `sqs:ChangeMessageVisibility` on that queue; the minimal IAM policy JSON
is in `AGENTS.md`.
</details>

For architecture, contracts, invariants and contributor details, see
**[AGENTS.md](AGENTS.md)**.

## Android emulator automation (`harpy-mobile`)

- `docker-compose.yml` defines the `android` service without a Compose profile, so it always
  starts with the rest of the stack (`docker compose up -d`, `harpy update`). It can be stopped
  individually with `docker compose stop android`. It uses
  `budtmo/docker-android:emulator_playstore_14.0`, the rolling free Play Store Android 14 tag,
  intentionally left unpinned per the owner's preference. It needs `/dev/kvm`, persists the AVD
  in the `android_avd_data` volume (`/home/androidusr`), sets `WEB_VNC=true`, and publishes
  noVNC on the host as `127.0.0.1:6080:6080`. `hermes` has no `depends_on` on it.
- Restart safety: on its first successful start docker-android runs `sudo sed -i '1d' /etc/passwd`,
  which deletes the `root` line from the container's writable layer. On a later container restart
  or Windows reboot, `sudo` fails with `sudo: unknown user root`, `/dev/kvm` stays unreadable and
  the emulator dies. The service therefore starts as `user: "0:0"` with an inline bash
  `entrypoint` (inline because the Windows release bundle ships `docker-compose.yml` but no extra
  helper files). On every start it restores `root:x:0:0:root:/root:/bin/bash` when `^root:` is
  missing, runs `chown 1300:1301 /dev/kvm`, removes only stale lock files (`/tmp/.X*-lock`,
  `/tmp/.X11-unix/X*` and top-level `*.lock` entries in `/home/androidusr/emulator`, in
  `/home/androidusr/.android/avd/*.avd` and in AVD directories referenced by `path` or
  `path.rel` in `/home/androidusr/.android/avd/*.ini`; never `.img`, `.qcow2` or
  other AVD data). docker-android creates the AVD in `/home/androidusr/emulator` and records
  that location in its `.ini` pointer. Cleaned directories must resolve to a subdirectory of
  `/home/androidusr`. Lock symlinks are unlinked without following them; lock directories are
  removed only when they contain plain files, and any containing subdirectories, configuration
  or disk images are left untouched. Startup then sets `HOME=/home/androidusr` and `USER=androidusr`, and drops to `1300:1301`
  with `setpriv --reuid=1300 --regid=1301 --init-groups` before running the image's `run.sh`.
  `command: []` prevents the image `Cmd` from being appended as an argument.
- Data partition: the `android` service sets
  `EMULATOR_DATA_PARTITION: ${HARPY_ANDROID_DATA_PARTITION:-10240m}`, so a newly created AVD gets a
  10 GB `/data` partition instead of the emulator default of 6 GB. docker-android writes the value
  to `disk.dataPartition.size` in the AVD `config.ini` only when it creates the AVD; an existing
  AVD persisted in `android_avd_data` is not resized by changing this variable.
- `hermes` joins the default Compose network, where the emulator container is reachable as
  `android:5555` (docker-android forwards its container IP port 5555 to the emulator ADB).
  The `adb_keys` volume is mounted at `/opt/data/.android` (HOME of the `hermes` user, uid
  10000) so the ADB key survives image rebuilds.
- `docker/hermes/Dockerfile` installs `android-tools-adb` and `mobilerun==1.0.0`. The Hermes
  venv is Python 3.14 and mobilerun requires `>=3.11,<3.14`, so mobilerun lives in a separate
  Python 3.13 venv at `/opt/harpy/mobile-venv`.
- The skill is baked at `/opt/harpy/skills/harpy-mobile` and exposed to `admin` through
  `skills.external_dirs`. `scripts/mobile_cli.py` provides `status`, `screenshot`, `downloads`,
  `pull`, `ui` and `checkpoint-*` commands and prints JSON.
- Concurrency: device commands take an exclusive `fcntl.flock` on
  `${HARPY_MOBILE_STATE_DIR:-/opt/data/mobile-checkpoints}/.lock`.
- Checkpoints: `checkpoint-create` stores `<action_id>.json` (`pending`, TTL default 600 s,
  screen fingerprint, optional `expected_text`/`expected_total`). The run then replies with the
  summary, screenshot and noVNC link and ends. After explicit confirmation,
  `checkpoint-confirm` requires `pending`, an unexpired TTL and a matching screen;
  `checkpoint-executed` then prevents replay. Cancelled and expired checkpoints cannot run.
- Tailscale noVNC: the `harpy-tailscale` add-on (container `harpy-tailscale`, network
  `harpy_addons`, plain `tailscaled` without containerboot) serves the browser add-on at
  `https://<node>.ts.net` (port 443). `android` also joins `harpy_addons`, so the Tailscale node
  reaches noVNC at `http://android:6080`. `scripts/windows/tailscale-novnc.ps1` publishes it on a
  dedicated HTTPS port of the same node with
  `tailscale serve --bg --https=6080 http://android:6080`, giving
  `https://<node>.ts.net:6080/`. A dedicated port keeps noVNC root-relative assets (`/app/...`,
  `/core/...`) and the `/websockify` WebSocket working. The command is idempotent (skipped when
  `serve status --json` already maps `:6080` to `http://android:6080`) and never resets the
  existing 443 handlers.
- `run-harpy.ps1` (`harpy start`/`harpy update`) and `start-stack.ps1` (boot task) dot-source that
  script. Before `docker compose up` they set `HARPY_MOBILE_NOVNC_URL` in `.env` to
  `https://<node>.ts.net:6080` (node name read from `tailscale status --json`) or to
  `http://127.0.0.1:6080` when `harpy-tailscale` is not running. A custom value that is neither
  of those is kept. When the `harpy-tailscale` container exists but is not ready yet (typical on
  Windows boot), they first wait up to `HARPY_TAILSCALE_WAIT_SECONDS` (default 120, polling every
  `HARPY_TAILSCALE_POLL_SECONDS`, default 3) for `BackendState` `Running` with a DNS name. After
  `up` they publish the serve endpoint; if the URL in `.env` is still the local fallback and
  Tailscale is ready by then, they write the Tailscale URL and recreate only `hermes`
  (`docker compose up -d --no-deps hermes`). Manual overrides are never changed. Failures are
  logged and never fail the stack start. `harpy status` and the runner summary print `Android noVNC URL`.
- Media delivery: the worker mounts `hermes_data` at `/opt/data` read-only, but `/opt/data` is
  mode 0700 owned by `hermes`, so the worker (uid 10001) cannot read it. Screenshots and pulled
  files are written to `${HARPY_MOBILE_MEDIA_DIR:-/workspaces/outbox/mobile}` with mode 0644.
  `/workspaces` is bind-mounted in both containers and readable by the worker. The CLI returns
  `MEDIA:<path>` for images and `MEDIA_DOC:<path>` for other files.

## Conventions

- Code, comments, commit messages and documentation are written in English.
- Commits follow Conventional Commits (`feat(worker): …`, `fix(hermes): …`, `docs: …`).
- Configuration errors name the variable, never the value; error paths never print `str(exc)` for
  HTTP/AWS clients.
- New worker modules live under `src/worker/` and import as `worker.<module>` (`PYTHONPATH=/app` in
  the image, `pythonpath = src` in pytest).
- Hermes behavior is documented from the pinned upstream version (`v1.1.0`) — do not invent CLI
  flags or endpoints; verify against the image/source before wiring new behavior.
