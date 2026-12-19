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
                        │  long polling (WaitTimeSeconds=20, MaxNumberOfMessages=1)
                        ▼
Windows 11 host — Docker Compose (harpy-bot-agent); only host port is Caddy on 127.0.0.1:80
┌────────────────────────────────────────────────────────────────────────────────────────────┐
│ worker (python:3.15-slim, non-root uid 10001)                                              │
│   validate v=1 payload → ProfileRouter → TypingIndicator (sendChatAction typing)           │
│   → POST http://hermes:8642/p/<profile>/v1/chat/completions                                │
│   → TelegramClient.sendMessage(chat_id, reply)  (split ≤ 4096 UTF-16 units, paced)         │
│   → sqs.delete_message   (only after the reply was delivered)                              │
│   failures: change_message_visibility(15s) → 3rd consecutive failure: error reply + delete │
│   ProcessingHeartbeat thread: change_message_visibility(360s) + worker heartbeat / 20s     │
│                              │ compose network, hermes:8642                                │
│                              ▼                                                             │
│ hermes (ghcr.io/leomachadop/harpy-bot-hermes:$HARPY_VERSION ← hermes-agent:v1.0.7)         │
│   command: gateway run (s6-supervised multiplexed gateway)                                  │
│   /opt/data  ── named volume harpy_hermes_data (config, memory, sessions, state.db)        │
│     ├─ default  owns API listener :8642, /p/default, safe toolset (not user-facing)        │
│     ├─ admin    /p/admin  full toolset ── /state, /workspaces, /addons (bind mounts)       │
│     ├─ guest    /p/guest  web, memory, todo, skills, cronjob                               │
│     ├─ partner  /p/partner safe toolset; own *-partner add-ons only (no Docker)            │
│     └─ casa     /p/casa   same safe toolset, shared household memory scope                  │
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
Windows host: scripts\windows\shutdown-watchdog.ps1 → shutdown.exe /s /t 15
Host data dirs: state\ (signals), workspaces\ (per-user files), addons\ (admin services)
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
  Dockerfile                       # FROM ${HERMES_IMAGE:-nousresearch/hermes-agent:v1.0.7} + docker CLI/Compose
  .dockerignore                    # Hermes build allowlist: Dockerfile, hook, seed.py, templates
  50-harpy-profiles                # s6 cont-init hook: runs seed.py before gateway starts
                                   # (skipped when HARPY_SKIP_PROFILE_SEED=1, e.g. dashboard container)
  seed.py                          # stdlib-only profile seeder (also unit-tested)
  templates/default/               # config.yaml + SOUL.md for the gateway host profile
  templates/admin/                 # full toolset; add-ons/Docker autonomy + shutdown contract
  templates/partner/               # safe toolset; isolated memory/sessions and API key
  templates/guest/                 # safe toolset (web, memory, todo, skills, cronjob)
  templates/casa/                  # safe toolset; shared household memory
src/worker/
  __main__.py main.py              # python -m worker entrypoint, client wiring
  config.py                        # Settings.from_env (errors name variables only)
  payload.py                       # parse_payload + IncomingMessage (v=1 contract)
  profiles.py                      # PROFILE_NAMES, session_id_for/session_key_for, ProfileRouter
  sessions.py                      # active session ids per chat + persisted 409 recovery overrides
  workspaces.py                    # /workspaces/<telegram_user_id> validation + context injection
  telegram.py                      # TelegramClient, split_message, utf16_length
  hermes.py                        # HermesClient, fork_session, extract_reply_text, error codes
  processor.py                     # TypingIndicator, ProcessingHeartbeat, MessageProcessor
  worker.py                        # Worker: long-poll loop, heartbeat file, signals
  healthcheck.py                   # python -m worker.healthcheck
  logging_setup.py                 # root logging + noisy-logger suppression
  tests/                           # pytest suite (fakes + httpx.MockTransport, no network)
scripts/ci/
  next_version.py                  # Conventional Commits → next SemVer (release.yml)
scripts/windows/
  run-harpy.ps1                    # idempotent all-in-one setup/update runner (called by root wrapper)
  install.ps1                      # wrapper → root install.ps1 (same parameters/exit code)
  harpy-cli.ps1                    # implementation of the global `harpy` command
  shutdown-watchdog.ps1            # watches state\shutdown.signal → shutdown /s /t <delay>
  start-stack.ps1                  # waits for docker info → docker compose up -d
  register-tasks.ps1               # registers HarpyBotAgent-Stack + HarpyBotAgent-ShutdownWatchdog
  unregister-tasks.ps1             # removes them
  rollback.ps1                     # pins HARPY_VERSION in .env and recreates containers
docker-compose.dev.yml             # dev override: local build: for hermes and worker
Caddyfile                          # http://{$LOCAL_DASHBOARD_HOST:harpy.localhost} → hermes-dashboard:9119
.env.example                       # complete environment reference (copy to .env)
.dockerignore                      # worker build allowlist: requirements.txt + src/worker runtime only
requirements.txt                   # worker runtime deps: boto3, httpx
requirements-dev.txt               # -r requirements.txt + pytest
pytest.ini                         # testpaths = src/worker/tests, pythonpath = src
docker/worker/Dockerfile           # python:3.15-slim, user harpy (10001), CMD python -m worker
state/.gitkeep                     # host folder bind-mounted at /state (contents gitignored)
workspaces/.gitkeep                # host per-user workspaces bind-mounted at /workspaces
addons/.gitkeep                    # host admin add-ons bind-mounted at /addons
.github/workflows/ci.yml           # pytest (3.15) + docker compose config on PRs to main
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
  "text": "user instruction here",
  "raw_update": {}
}
```

`telegram_user_id` is derived from `from_id` when absent (and may be supplied
explicitly by the producer); it is validated as digits/alphanumeric only so it
can safely name the sender's `/workspaces/<telegram_user_id>/` directory.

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

### 3. Hermes bridge (`src/worker/hermes.py`)

- Endpoint: `POST {HERMES_BASE_URL}/p/{profile}/v1/chat/completions`, default
  `HERMES_BASE_URL=http://hermes:8642`.
- Headers: `Authorization: Bearer <HERMES_<PROFILE>_API_KEY>`, `Content-Type: application/json`,
  `X-Hermes-Session-Id`, `X-Hermes-Session-Key`.
- Body: `{"model": HERMES_MODEL_ALIAS, "messages": [{"role": "user", "content": text}], "stream": false}`.
  `HERMES_MODEL_ALIAS` defaults to `hermes-agent`, which matches the host profile's
  `API_SERVER_MODEL_NAME` (the "virtual model" alias) so Hermes runs each profile with the model
  configured in that profile's `config.yaml`.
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
4. Resolve and create the sender workspace: validate `telegram_user_id` (digits/alphanumeric
   only, path traversal rejected), `mkdir -p /workspaces/<telegram_user_id>` (plus
   `/workspaces/shared/casa` for `casa`) and build the workspace request-context block.
5. Start `ProcessingHeartbeat`: every `SQS_VISIBILITY_HEARTBEAT_SECONDS` (default 20 s) it calls
   `sqs.change_message_visibility(VisibilityTimeout=SQS_PROCESSING_VISIBILITY_SECONDS)` (default
   360 s) and refreshes the worker heartbeat file. This is required because `harpy-iac`'s queue
   visibility timeout is 60 s, shorter than a Hermes turn.
6. `TypingIndicator`: sends `sendChatAction(chat_id, "typing")` synchronously before calling
   Hermes and refreshes every `TYPING_INTERVAL_SECONDS` (default 4 s) from a daemon thread until
   the Hermes call returns; typing errors are swallowed (best effort).
7. `client.chat(text=..., session_id=..., session_key=...)` with the workspace context block
   prepended to the user message (raw Hermes slash control commands are sent without the context
   block). The active session id comes from `SessionRegistry` (base `harpy-<profile>-<chat_id>` by
   default; a persisted override after recovery, stored at `HERMES_SESSION_STATE_PATH`, default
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
8. `telegram.send_message(chat_id, reply)`.
9. `sqs.delete_message(ReceiptHandle)` — delete failures are logged (`delete_failed`) but the
   outcome stays `replied`; SQS may redeliver (at-least-once semantics, documented).
10. Any exception in steps 4–8 → `_handle_failure`:
   - log `message_failed profile=… attempt=… max_attempts=… error_type=… status_code=…`;
   - if `attempt >= MAX_MESSAGE_ATTEMPTS` (default 3): send `ERROR_REPLY_TEXT` best effort, delete
     the message (even if the error reply fails), log `poison_pill`;
   - otherwise reset visibility to `SQS_RETRY_DELAY_SECONDS` (default 15 s) and return
     `retry_scheduled`; visibility reset failures are logged (`retry_visibility_failed`).

Loop (`Worker.run`): installs `SIGTERM`/`SIGINT` handlers that set a stop event (an in-flight
message is allowed to finish; a message interrupted by container stop is not deleted and is
redelivered later), calls `poll_once` repeatedly (`receive_message(QueueUrl, MaxNumberOfMessages,
WaitTimeSeconds, MessageSystemAttributeNames=["ApproximateReceiveCount"])`), and backs off
`POLL_ERROR_BACKOFF_SECONDS` (default 5 s) after poll errors.

Healthcheck: `python -m worker.healthcheck` exits 0 when `WORKER_HEARTBEAT_PATH` (default
`/tmp/worker-heartbeat`) was modified within `WORKER_HEARTBEAT_MAX_AGE_SECONDS` (default 90 s). The
poll loop refreshes it at least every long-poll wait, and `ProcessingHeartbeat` refreshes it during
long Hermes turns, so a stale file means the worker is stuck.

### 5. Telegram client (`src/worker/telegram.py`)

- `send_chat_action(chat_id, "typing")` and `send_message(chat_id, text)`; plain text (no
  `parse_mode`), `link_preview_options.is_disabled = true`.
- `split_message`: chunks at most 4096 **UTF-16 code units** (`utf16_length`), never splitting a
  surrogate pair; prefers `\n\n`, then `\n`, then space boundaries, hard-cutting only when needed;
  whitespace-only chunks are dropped; split separators are consumed.
- Pacing: sleeps `TELEGRAM_SEND_INTERVAL_SECONDS` (default 1.0 s) between consecutive chunks only.
- `429`: sleeps `parameters.retry_after` (clamped 0–120 s, default 1 s) and retries up to
  `TELEGRAM_MAX_RETRIES` (default 3); exhausted retries raise `TelegramError(status_code=429)`.
- Other non-200, `ok: false`, invalid JSON and timeouts raise `TelegramError` whose message only
  contains a generic text, exception type or HTTP status — never the body, URL or token.

### 6. Logging and privacy (`src/worker/logging_setup.py`)

- Format: `%(asctime)s %(levelname)s %(name)s %(message)s` to stdout.
- `httpx`, `httpcore`, `h11`, `urllib3`, `botocore`, `boto3`, `s3transfer` are pinned to WARNING so
  request URLs (the Telegram token is part of the URL path) and AWS request headers are never logged.
- Never log: message text, `chat_id`, `from_id`, `message_id` (Telegram), workspace user ids,
  session ids, tokens, API keys, `str(exc)` or tracebacks. Allowed: profile name, attempt counts,
  SQS/HTTP status codes, exception type names, error-code tokens and outcome labels (including
  `session_auto_recovered`, `session_recovery_failed`, `session_recovery_fork_failed`).
- `ConfigError`, `PayloadError`, `HermesError`, `TelegramError` and `SeedError` messages are built
  from variable names, reason codes and status codes only.

## Hermes Agent inside Docker

**Installation.** `docker/hermes/Dockerfile` is a thin layer over the official image
`nousresearch/hermes-agent:v1.0.7` (`ARG HERMES_IMAGE`, overridable via `HERMES_IMAGE` for dev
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
  is empty/placeholder; `platforms.api_server.enabled: true`, `platform_toolsets`, optional
  `terminal` (admin: `backend: local`, `cwd: /opt/data`), optional `agent.disabled_toolsets` (safe
  profiles).
- `SOUL.md`: admin persona with the shutdown-signal procedure, workspace rules and admin-only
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
  `name: harpy_addons`), and bind-mounts `./workspaces:/workspaces` and `./addons:/addons` in
  addition to `./state:/state`. `docker-proxy` is the only service besides `watchtower` that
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
  documented `hermes-dashboard` Compose pattern and still shipped in v1.0.7).
- Shares `hermes_data:/opt/data` with the gateway (upstream-supported Compose dashboard topology:
  second copy of Hermes beside the gateway; `dashboard.sessions` stays `legacy` because the fresh
  config does not enable the gateway session relay). It does **not** run the gateway or seed
  profiles: `HARPY_SKIP_PROFILE_SEED=1` makes `50-harpy-profiles` exit early, so only the `hermes`
  container rewrites the managed `.env`/`config.yaml`/`SOUL.md`. Boot order (`depends_on` on
  `hermes: service_healthy`) guarantees `/opt/data` is already seeded and initialized.
- `expose: ["9119"]` only — **no `ports:` mapping**. The dashboard is not reachable directly from
  the host.
- **Auth gate (required):** Hermes v1.0.7 refuses a non-loopback dashboard bind without a sign-in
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

1. `test` job: Python 3.15 `pytest` plus `docker compose config --quiet` for the base file and the dev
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
4. `docker/login-action@v3` logs in to `ghcr.io` with `GITHUB_TOKEN` (`packages: write`);
   `docker/setup-buildx-action@v3` enables the GHA cache; `docker/build-push-action@v6` builds and
   pushes `ghcr.io/leomachadop/harpy-bot-worker` (context `.`, `docker/worker/Dockerfile`) and
   `ghcr.io/leomachadop/harpy-bot-hermes` (context `./docker/hermes`, Dockerfile default base
   `nousresearch/hermes-agent:v1.0.7`), each tagged `X.Y.Z`, `X.Y` and `latest`, with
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
`HarpyBotAgent-ShutdownWatchdog` (Logon) through `register-tasks.ps1` (`-Force`, no duplicates;
skipped with a warning when not elevated); (5) logs `docker compose ps` and the dashboard URL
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
6. **Admin is the only shutdown writer:** only the admin `SOUL.md` instructs writing
   `/state/shutdown.signal`, and only for an explicit owner request. The host watchdog reacts only
   to the signal file — no automatic shutdown actions — and must keep the stale-signal safeguard.
7. **Managed vs persistent data:** `.env`, `config.yaml`, `SOUL.md` are declarative (reset on every
   Hermes boot from templates); memory, sessions and `state.db` live in the `harpy_hermes_data`
   volume and must never be touched by seeding.
8. **Sandbox boundary:** admin's terminal/file tools run inside the Hermes container as the
   unprivileged `hermes` user; host-facing mounts are `./state:/state`, `./workspaces:/workspaces`
   and admin-only `./addons:/addons`. The worker gets `./state` (best-effort `activity.heartbeat`)
   and `./workspaces` only. The Hermes container never mounts the host Docker socket; Docker CLI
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

## Testing

- Framework: `pytest` (`pytest.ini`: `testpaths = src/worker/tests`, `pythonpath = src`).
- No real network/AWS/Telegram/Hermes/Docker: Telegram and Hermes HTTP clients are exercised
  through `httpx.MockTransport`; SQS, Telegram and Hermes are faked in processor/worker tests;
  `docker/hermes/seed.py` is loaded with `importlib` and tested against the real templates.
- Coverage highlights:
  - `test_config.py` — defaults, overrides, bounds, secret-safe error messages.
  - `test_payload.py` — every validation branch and reason code.
  - `test_profiles.py` — profile URLs, session/memory keys, casa shared memory, partner isolation,
    router.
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
    `retry_after`, error safety, token never logged.
  - `test_hermes.py` — request shape, headers, URL prefix, error mapping, safe `error_code`
    extraction, session fork endpoint/error safety, slash-command detection, response extraction.
  - `test_processor.py` — success ordering, typing refresh/stop, retry/poison-pill paths, local
    failure counter, visibility heartbeat, invalid payload discard, delete/visibility failures,
    activity file, privacy of logs, 409 `unknown_execution` auto-recovery (fork + retry, fresh
    session fallback, retry-failure policy, strict scoping to 409 `unknown_execution`) and slash
    command passthrough without context prefix.
  - `test_sessions.py` — active session id resolution, recovery id format/uniqueness, persisted
    override reload, corrupt/invalid state-file handling and in-memory degradation.
  - `test_worker.py` — receive kwargs (20 s long polling, `ApproximateReceiveCount`), batch
    processing, poll-error recovery, stop/signal handling, heartbeat failure logging, close.
  - `test_healthcheck.py` — fresh/stale/missing heartbeat and env handling.
  - `test_hermes_seed.py` — DeepSeek primary + xAI Grok `fallback_providers` rendering for all
    profiles, DeepSeek-only mode when `XAI_API_KEY` is empty/placeholder, custom model/base URL
    overrides, legacy OpenRouter compatibility and `LLM_PROVIDER` override, per-profile keys
    (including isolated `partner`), toolset policies, workspace/add-ons prompt isolation,
    `HERMES_WRITE_SAFE_ROOT` seeding for every profile, env
    modes (POSIX), declarative re-seed preserving memory/state, validation-before-write, CLI error
    output.
  - `test_local_proxy_config.py` — Caddyfile route, pinned Caddy image bound to `127.0.0.1:80:80`
    only, dashboard internal-only with basic-auth env vars, `.env.example` dashboard settings,
    seed-hook skip flag/LF endings.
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
    Dockerfile COPY/ENV hygiene, pinned Python 3.15 base image / workflow versions / dependency
    ranges, `run-harpy.ps1` feature checks and root wrapper parameter forwarding, PowerShell syntax
    validation for all scripts, installer static contract (GitHub release download, PATH
    deduplication/User scope/`WM_SETTINGCHANGE`, protected `.env`/`state`/`logs`/`workspaces`/
    `addons`), installer behavioral tests with a fake release zip (`.env`/`state`/`workspaces`/
    `addons` preservation, malicious archive entries ignored, idempotent re-runs,
    `run-harpy.ps1` invocation/exit code propagation), `harpy` shim/CLI behavior for
    `start`/`update`/`status`/`logs`/`help` with a fake Docker CLI, and `run-harpy.ps1`
    first-run/re-run tests with a fake Docker CLI.
- Run locally: `python -m venv .venv && .venv\Scripts\python -m pip install -r requirements-dev.txt && .venv\Scripts\python -m pytest`.
  Code stays compatible with Python 3.11+ for local runs; CI and the worker image use 3.15.

## CI/CD

- `.github/workflows/ci.yml` runs on `pull_request` to `main`:
  - **Pytest** — Python 3.15, `pip install -r requirements-dev.txt`, `python -m pytest`.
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
  release and dashboard URL; `harpy logs [service]` tails container logs; `harpy help`.
- **`run-harpy.ps1`** (root wrapper and `scripts/windows/run-harpy.ps1`) — idempotent all-in-one runner: Docker Desktop check/start/wait; creates missing host data directories `state/`, `workspaces/`, `addons/` without touching existing contents; `.env`
  create-or-merge (never overwrites values, appends new template keys such as `DEEPSEEK_API_KEY`,
  `DEEPSEEK_BASE_URL`, `XAI_API_KEY`, `XAI_BASE_URL`, `LLM_FALLBACK_MODEL`,
  `HERMES_PARTNER_API_KEY`, auto-generates `HERMES_DASHBOARD_BASIC_AUTH_SECRET`, warns on
  placeholder required keys); `docker compose pull`
  + `up -d --remove-orphans`; Task Scheduler register/update via `register-tasks.ps1` unless
  `-SkipTasks`; status table + dashboard URL; logs to `logs\run-harpy.log`.
- **`shutdown-watchdog.ps1`** — polls `-StateDir` (default `<repo>\state`) every `-PollSeconds`
  for `shutdown.signal`. On signal: reads reason (sanitized, ≤200 chars), archives to
  `shutdown.signal.triggered-<timestamp>`, logs to `logs\shutdown-watchdog.log`, runs
  `shutdown.exe /s /t <ShutdownDelaySeconds> /c "HarpyBot shutdown request"` (default 15 s; `shutdown /a`
  aborts). On startup, a pre-existing `shutdown.signal` is archived as `shutdown.signal.stale-<ts>`
  and ignored (prevents boot loops). `-DryRun` consumes the signal and logs without running
  `shutdown.exe`. No automatic/idle shutdown exists today.
- **`start-stack.ps1`** — verifies `docker-compose.yml` and `.env`, waits up to `-DockerWaitSeconds`
  (300 s) for `docker info`, then runs `docker compose --project-directory <repo> -f <compose> --env-file <env> up -d`,
  logging to `logs\stack-start.log`.
- **`register-tasks.ps1`** — registers (does not start) two tasks via the `ScheduledTasks` module;
  requires elevation when any trigger is `Startup` (SYSTEM principal):
  - `HarpyBotAgent-Stack`: default `-StackTrigger Startup` (AtStartup, SYSTEM, Highest) →
    `start-stack.ps1`; `-StackTrigger Logon` runs as the current user. 15-minute limit, restart 3×/1 min.
  - `HarpyBotAgent-ShutdownWatchdog`: default `-WatchdogTrigger Logon` (interactive current user,
    Limited) → `shutdown-watchdog.ps1 -StateDir <repo>\state -ShutdownDelaySeconds N`. No execution
    time limit, restart 3×/1 min.
  - Flags: `-RepoRoot`, `-TaskUser`, `-ShutdownDelaySeconds`, `-SkipStackTask`, `-SkipWatchdogTask`,
    `-WhatIf` (`SupportsShouldProcess`).
- **`unregister-tasks.ps1`** — stops and removes both tasks.
- **`rollback.ps1`** — manual rollback helper: `-Version` (`X.Y.Z` or `vX.Y.Z`, validated) rewrites
  `HARPY_VERSION` in `.env`, pulls and force-recreates `hermes`, `hermes-dashboard` and `worker`;
  logs to `logs\rollback.log`, supports `-WhatIf`.
- **Docker Desktop caveat:** an `AtStartup`/SYSTEM task only succeeds if the Docker engine is up
  without a user session. Docker Desktop starts its engine with the user session, so either enable
  start-at-sign-in and use `-StackTrigger Logon`, or run a Docker engine that starts as a system
  service (e.g. Docker Engine with systemd inside WSL2).
- **Future idle-timeout options (not implemented on purpose):** (1) user-input idle via
  `GetLastInputInfo` (15–30 min) valid only in an interactive session; (2) bot-activity-aware idle
  combining user input with `state/activity.heartbeat` (the worker already refreshes it on each
  processed message); (3) disabled by default, enabled via `-IdleTimeoutMinutes`. Any future option
  must keep `shutdown.signal` as the primary path and the stale-signal safeguard.

## Host prerequisites, IAM, dashboard login and backups

- **Windows host:** Windows 11 with Docker Desktop (WSL2 backend) and Docker Compose v2; port 80 on
  localhost must be free for Caddy (`127.0.0.1:80`). The installer/CLI requires Windows PowerShell
  5.1+ and needs no elevation for User PATH registration (Task Scheduler `SYSTEM`/AtStartup
  registration does require elevation).
- **AWS/Telegram side:** `harpy-iac` deployed in `sa-east-1` with the `harpy-bot-queue` SQS queue
  and the Telegram webhook registered; bot token from BotFather (`@harpy_leo_bot`). Minimal IAM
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
```

## Conventions

- Code, comments, commit messages and documentation are written in English.
- Commits follow Conventional Commits (`feat(worker): …`, `fix(hermes): …`, `docs: …`).
- Configuration errors name the variable, never the value; error paths never print `str(exc)` for
  HTTP/AWS clients.
- New worker modules live under `src/worker/` and import as `worker.<module>` (`PYTHONPATH=/app` in
  the image, `pythonpath = src` in pytest).
- Hermes behavior is documented from the pinned upstream version (`v1.0.7`) — do not invent CLI
  flags or endpoints; verify against the image/source before wiring new behavior.
