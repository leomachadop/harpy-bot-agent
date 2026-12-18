# HarpyBot — Local Agent (`harpy-bot-agent`)

Local runtime for the `@harpy_leo_bot` Telegram bot. It is the consumer side of
[`leomachadop/harpy-iac`](https://github.com/leomachadop/harpy-iac): it long-polls
`harpy-bot-queue` in AWS `sa-east-1`, validates the versioned `v=1` payload, routes each message
to an isolated **Hermes Agent** profile (`admin`, `guest` or `casa`), and replies directly to the
Telegram Bot API. Everything runs with Docker Compose on a Windows 11 host; LLM inference goes
through **OpenRouter**.

## Architecture

```
Telegram (@harpy_leo_bot)
   │  webhook
   ▼
harpy-iac: Lambda → SQS harpy-bot-queue (sa-east-1, payload v=1, visibility 60s)
                        │  long polling (WaitTimeSeconds=20, MaxNumberOfMessages=1)
                        ▼
Windows 11 host — Docker Compose (harpy-bot-agent), no host ports published
┌────────────────────────────────────────────────────────────────────────────────────────────┐
│ worker (python:3.13-slim, non-root uid 10001)                                              │
│   validate v=1 payload → ProfileRouter → TypingIndicator (sendChatAction typing)           │
│   → POST http://hermes:8642/p/<profile>/v1/chat/completions                                │
│   → TelegramClient.sendMessage(chat_id, reply)  (split ≤ 4096 UTF-16 units, paced)         │
│   → sqs.delete_message   (only after the reply was delivered)                              │
│   failures: change_message_visibility(15s) → 3rd consecutive failure: error reply + delete │
│   ProcessingHeartbeat thread: change_message_visibility(360s) + worker heartbeat / 20s     │
│                              │ compose network, hermes:8642                                │
│                              ▼                                                             │
│ hermes (harpy-bot-hermes:local ← nousresearch/hermes-agent:v1.0.7)                         │
│   command: gateway run (s6-supervised multiplexed gateway)                                  │
│   /opt/data  ── named volume harpy_hermes_data (config, memory, sessions, state.db)        │
│     ├─ default  owns API listener :8642, /p/default, safe toolset (not user-facing)        │
│     ├─ admin    /p/admin  hermes-api-server full toolset ── /state ──► ./state (bind mount) │
│     ├─ guest    /p/guest  web, memory, todo, skills, cronjob                               │
│     └─ casa     /p/casa   same safe toolset, shared household memory scope                  │
│                              │ OpenRouter (LLM_BASE_URL, LLM_MODEL)                        │
└──────────────────────────────┼─────────────────────────────────────────────────────────────┘
                               ▼
Windows host: scripts\windows\shutdown-watchdog.ps1 → shutdown.exe /s /t 15
```

### Repository structure

```
README.md                          # user-facing overview and quick start
AGENTS.md                          # this document (contracts, invariants and operations)
docker-compose.yml                 # services hermes + worker, volume harpy_hermes_data
.env.example                       # complete environment reference (copy to .env)
requirements.txt                   # worker runtime deps: boto3, httpx
requirements-dev.txt               # -r requirements.txt + pytest
pytest.ini                         # testpaths = src/worker/tests, pythonpath = src
docker/worker/Dockerfile           # python:3.13-slim, user harpy (10001), CMD python -m worker
docker/hermes/
  Dockerfile                       # FROM ${HERMES_IMAGE:-nousresearch/hermes-agent:v1.0.7}
  50-harpy-profiles                # s6 cont-init hook: runs seed.py before gateway starts
  seed.py                          # stdlib-only profile seeder (also unit-tested)
  templates/default/               # config.yaml + SOUL.md for the gateway host profile
  templates/admin/                 # full toolset; SOUL.md documents the shutdown signal contract
  templates/guest/                 # safe toolset (web, memory, todo, skills, cronjob)
  templates/casa/                  # safe toolset; shared household memory
src/worker/
  __main__.py main.py              # python -m worker entrypoint, client wiring
  config.py                        # Settings.from_env (errors name variables only)
  payload.py                       # parse_payload + IncomingMessage (v=1 contract)
  profiles.py                      # PROFILE_NAMES, session_id_for/session_key_for, ProfileRouter
  telegram.py                      # TelegramClient, split_message, utf16_length
  hermes.py                        # HermesClient, extract_reply_text
  processor.py                     # TypingIndicator, ProcessingHeartbeat, MessageProcessor
  worker.py                        # Worker: long-poll loop, heartbeat file, signals
  healthcheck.py                   # python -m worker.healthcheck
  logging_setup.py                 # root logging + noisy-logger suppression
  tests/                           # pytest suite (fakes + httpx.MockTransport, no network)
scripts/windows/
  shutdown-watchdog.ps1            # watches state\shutdown.signal → shutdown /s /t <delay>
  start-stack.ps1                  # waits for docker info → docker compose up -d
  register-tasks.ps1               # registers HarpyBotAgent-Stack + HarpyBotAgent-ShutdownWatchdog
  unregister-tasks.ps1             # removes them
state/.gitkeep                     # host folder bind-mounted at /state (contents gitignored)
.github/workflows/ci.yml           # pytest (3.13) + docker compose config on PRs to main
```

## Component contracts

### 1. Incoming SQS payload (`v=1`)

Exact schema produced by `harpy-iac` (`src/worker/payload.py` validates every field):

```json
{
  "v": 1,
  "profile": "admin | guest | casa",
  "chat_id": 123456789,
  "chat_type": "private | group | supergroup",
  "from_id": 123456789,
  "message_id": 200,
  "text": "user instruction here",
  "raw_update": {}
}
```

Validation rules (`PayloadError.reason` codes; no values are ever included):

| Condition | Reason code |
|---|---|
| body missing/blank | `empty_body` |
| not valid JSON / invalid UTF-8 | `invalid_json` |
| JSON value is not an object | `payload_not_object` |
| `v` missing, not integer `1`, or boolean | `unsupported_version` |
| `profile` not one of `admin`, `guest`, `casa` | `unknown_profile` |
| `chat_type` not `private`, `group`, `supergroup` | `invalid_chat_type` |
| `chat_id` / `from_id` / `message_id` not a non-bool integer | `invalid_chat_id` / `invalid_from_id` / `invalid_message_id` |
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

- `X-Hermes-Session-Id` selects the transcript; Hermes loads and persists history in that profile's
  `state.db`, so the worker sends only the new user message (`messages: [{role: "user", ...}]`).
- `X-Hermes-Session-Key` scopes long-term memory providers independently of the transcript. `casa`
  uses the single `harpy-casa-household` key so every group chat shares the household memory, while
  each group keeps its own transcript session id.
- `guest` and `casa` configs apply **both** an explicit allowlist (safe toolsets) **and** a global
  `agent.disabled_toolsets` blocklist (`terminal`, `file`, `browser`, `code_execution`,
  `delegation`, `computer_use`, `connections`, `catalog`, `kanban`, `session_search`, `image_gen`,
  `video_gen`, `tts`, `vision`, `x_search`, `video`, `project`, `desktop_ui`, `clarify`). The
  `cron` platform row exists because cron-fired turns resolve toolsets for the `cron` platform;
  leaving it on the default would re-enable shell/file tools for scheduled turns. `session_search`
  is blocked so one guest/casa chat cannot recall another chat's transcripts.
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
- Response: `choices[0].message.content` (string or list of `text`/`output_text` parts), stripped;
  empty content, invalid JSON and non-200 raise `HermesError` with only a safe message and optional
  `status_code`.
- Timeouts: read timeout `HERMES_TIMEOUT_SECONDS` (default 300 s), connect timeout
  `HERMES_CONNECT_TIMEOUT_SECONDS` (default 10 s).

### 4. Worker pipeline and failure semantics (`src/worker/processor.py`, `src/worker/worker.py`)

Per SQS message (`MessageProcessor.handle_message`):

1. `parse_payload` — invalid → log + delete, outcome `discarded_invalid`.
2. Compute attempt: `max(SQS ApproximateReceiveCount, local_failures + 1)`; the local counter is a
   fallback for queues/fakes without the attribute and is cleared whenever the message is deleted.
3. Touch `ACTIVITY_FILE_PATH` (best effort; reserved for a future idle watchdog).
4. Start `ProcessingHeartbeat`: every `SQS_VISIBILITY_HEARTBEAT_SECONDS` (default 20 s) it calls
   `sqs.change_message_visibility(VisibilityTimeout=SQS_PROCESSING_VISIBILITY_SECONDS)` (default
   360 s) and refreshes the worker heartbeat file. This is required because `harpy-iac`'s queue
   visibility timeout is 60 s, shorter than a Hermes turn.
5. `TypingIndicator`: sends `sendChatAction(chat_id, "typing")` synchronously before calling
   Hermes and refreshes every `TYPING_INTERVAL_SECONDS` (default 4 s) from a daemon thread until
   the Hermes call returns; typing errors are swallowed (best effort).
6. `client.chat(text=..., session_id=..., session_key=...)`.
7. `telegram.send_message(chat_id, reply)`.
8. `sqs.delete_message(ReceiptHandle)` — delete failures are logged (`delete_failed`) but the
   outcome stays `replied`; SQS may redeliver (at-least-once semantics, documented).
9. Any exception in steps 6–7 → `_handle_failure`:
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
- Never log: message text, `chat_id`, `from_id`, `message_id` (Telegram), tokens, API keys,
  `str(exc)` or tracebacks. Allowed: profile name, attempt counts, SQS/HTTP status codes, exception
  type names, outcome labels.
- `ConfigError`, `PayloadError`, `HermesError`, `TelegramError` and `SeedError` messages are built
  from variable names, reason codes and status codes only.

## Hermes Agent inside Docker

**Installation.** `docker/hermes/Dockerfile` is a thin layer over the official image
`nousresearch/hermes-agent:v1.0.7` (`ARG HERMES_IMAGE`, overridable from `.env`). It adds:

- `/opt/harpy/seed.py` — stdlib-only seeder (runs with `/opt/hermes/.venv/bin/python`);
- `/opt/harpy/profiles/{default,admin,guest,casa}/{config.yaml,SOUL.md}`;
- `/etc/cont-init.d/50-harpy-profiles` — s6 cont-init hook (`#!/command/with-contenv /bin/sh`).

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
3. `50-harpy-profiles` (ours): `seed.py` validates the container env and atomically rewrites
   `.env` (0600), `config.yaml` (0640) and `SOUL.md` (0640) for `default` and
   `profiles/{admin,guest,casa}`, chowning created directories/files to `hermes:hermes`. It never
   deletes or modifies anything else in `/opt/data` (`memories/`, `sessions/`, `state.db`,
   `skills/`, `logs/` persist). A validation failure aborts the hook (container boot fails visibly).
4. The gateway starts and serves the four profiles.

Environment for the seed (compose → `hermes` container): `OPENROUTER_API_KEY`, `LLM_MODEL`,
`LLM_BASE_URL`, `HERMES_DEFAULT_API_KEY`, `HERMES_ADMIN_API_KEY`, `HERMES_GUEST_API_KEY`,
`HERMES_CASA_API_KEY`, optional `FIRECRAWL_API_KEY`, `TAVILY_API_KEY`. No variable named
`API_SERVER_KEY` is passed in the container env, which avoids the stage2 duplicate-key warning; the
values live in the generated `.env` files (Hermes loads `$HERMES_HOME/.env` with override).

**Rendered files (per profile):**

- default `.env`: `API_SERVER_ENABLED=true`, `API_SERVER_PORT=8642`, `API_SERVER_HOST=0.0.0.0`,
  `API_SERVER_MODEL_NAME=hermes-agent`, `API_SERVER_KEY=<HERMES_DEFAULT_API_KEY>`,
  `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL=<LLM_BASE_URL>`, optional web keys.
- named profile `.env`: `API_SERVER_ENABLED=true`, `API_SERVER_KEY=<HERMES_<PROFILE>_API_KEY>`,
  `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`, optional web keys. No port/host (only the default
  profile binds the listener).
- `config.yaml` (templates under `docker/hermes/templates/<profile>/`): `_config_version: 59`
  (matching v1.0.7), `model.provider: openrouter`, `model.default: __LLM_MODEL__`,
  `model.base_url: __LLM_BASE_URL__` (replaced with JSON-quoted YAML scalars), `platforms.api_server.enabled: true`,
  `platform_toolsets`, optional `terminal` (admin: `backend: local`, `cwd: /opt/data`), optional
  `agent.disabled_toolsets` (safe profiles).
- `SOUL.md`: admin persona with the shutdown-signal procedure; guest/casa safe-scope personas;
  default host-profile notice.

**OpenRouter wiring.** `OPENROUTER_API_KEY` + `OPENROUTER_BASE_URL` in each profile's `.env` and
`model.provider: openrouter`, `model.default: <LLM_MODEL>`, `model.base_url: <LLM_BASE_URL>` in
`config.yaml`. Verified live against `nousresearch/hermes-agent:v1.0.7` with a stub endpoint:
requests arrive at `<LLM_BASE_URL>/chat/completions` with `model=<LLM_MODEL>` and
`Authorization: Bearer <OPENROUTER_API_KEY>`, and `X-Hermes-Session-Id` continues the transcript
(second turn carried the first turn's messages).

**Healthcheck.** `curl -fsS http://127.0.0.1:8642/health` (no auth required); compose waits for
`service_healthy` before starting the worker.

**Credentials separation (do not break):**

| Secret | worker | hermes |
|---|---|---|
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | yes | no |
| `TELEGRAM_BOT_TOKEN` | yes | **no** (single Telegram poller/sender) |
| `OPENROUTER_API_KEY` | **no** | yes |
| `HERMES_*_API_KEY` | yes (all 4; uses 3) | yes (seed input only) |

No `ports:` are published to the host; `hermes:8642` is reachable only on the compose network.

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
   `config.yaml` per profile, safe profiles restricted on both `api_server` and `cron` platforms
   plus the global `disabled_toolsets` blocklist.
6. **Admin is the only shutdown writer:** only the admin `SOUL.md` instructs writing
   `/state/shutdown.signal`, and only for an explicit owner request. The host watchdog reacts only
   to the signal file — no automatic shutdown actions — and must keep the stale-signal safeguard.
7. **Managed vs persistent data:** `.env`, `config.yaml`, `SOUL.md` are declarative (reset on every
   Hermes boot from templates); memory, sessions and `state.db` live in the `harpy_hermes_data`
   volume and must never be touched by seeding.
8. **Sandbox boundary:** admin's terminal/file tools run inside the Hermes container as the
   unprivileged `hermes` user; the only host-facing mount is `./state:/state`. The worker gets
   `./state` only to refresh the best-effort `activity.heartbeat`.
9. **Line endings:** `.gitattributes` forces LF for text (including the extension-less
   `docker/hermes/50-harpy-profiles` hook) and CRLF for `*.ps1`.
10. **No secrets in git:** `.env`, `.env.*` (except `.env.example`), `state/*` (except `.gitkeep`)
    and `logs/` are ignored.

## Testing

- Framework: `pytest` (`pytest.ini`: `testpaths = src/worker/tests`, `pythonpath = src`).
- No real network/AWS/Telegram/Hermes/Docker: Telegram and Hermes HTTP clients are exercised
  through `httpx.MockTransport`; SQS, Telegram and Hermes are faked in processor/worker tests;
  `docker/hermes/seed.py` is loaded with `importlib` and tested against the real templates.
- Coverage highlights:
  - `test_config.py` — defaults, overrides, bounds, secret-safe error messages.
  - `test_payload.py` — every validation branch and reason code.
  - `test_profiles.py` — profile URLs, session/memory keys, casa shared memory, router.
  - `test_telegram.py` — UTF-16 splitting (newlines, spaces, hard cut, emoji), pacing, 429
    `retry_after`, error safety, token never logged.
  - `test_hermes.py` — request shape, headers, URL prefix, error mapping, response extraction.
  - `test_processor.py` — success ordering, typing refresh/stop, retry/poison-pill paths, local
    failure counter, visibility heartbeat, invalid payload discard, delete/visibility failures,
    activity file, privacy of logs.
  - `test_worker.py` — receive kwargs (20 s long polling, `ApproximateReceiveCount`), batch
    processing, poll-error recovery, stop/signal handling, heartbeat failure logging, close.
  - `test_healthcheck.py` — fresh/stale/missing heartbeat and env handling.
  - `test_hermes_seed.py` — rendered files, per-profile keys, toolset policies, env modes (POSIX),
    declarative re-seed preserving memory/state, validation-before-write, CLI error output.
- Run locally: `python -m venv .venv && .venv\Scripts\python -m pip install -r requirements-dev.txt && .venv\Scripts\python -m pytest`.
  Code stays compatible with Python 3.11+ for local runs; CI and the worker image use 3.13.

## CI/CD

`.github/workflows/ci.yml` runs on `pull_request` to `main`:

- **Pytest** — Python 3.13, `pip install -r requirements-dev.txt`, `python -m pytest`.
- **Docker Compose config** — `cp .env.example .env && docker compose config --quiet`.

## Windows host integration (`scripts/windows/`)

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
- **Docker Desktop caveat:** an `AtStartup`/SYSTEM task only succeeds if the Docker engine is up
  without a user session. Docker Desktop starts its engine with the user session, so either enable
  start-at-sign-in and use `-StackTrigger Logon`, or run a Docker engine that starts as a system
  service (e.g. Docker Engine with systemd inside WSL2).
- **Future idle-timeout options (not implemented on purpose):** (1) user-input idle via
  `GetLastInputInfo` (15–30 min) valid only in an interactive session; (2) bot-activity-aware idle
  combining user input with `state/activity.heartbeat` (the worker already refreshes it on each
  processed message); (3) disabled by default, enabled via `-IdleTimeoutMinutes`. Any future option
  must keep `shutdown.signal` as the primary path and the stale-signal safeguard.

## Operations quick reference

```powershell
docker compose up -d --build                      # start / rebuild after template changes
docker compose ps                                 # health status
docker compose logs -f worker                     # worker logs
docker compose logs -f hermes                     # gateway + seed hook logs
docker compose up -d --force-recreate hermes worker   # after rotating HERMES_*_API_KEY
docker compose down                               # stop, keep volume (memory/sessions)
docker compose down -v                            # stop, erase harpy_hermes_data
docker exec harpy-hermes curl -sS http://127.0.0.1:8642/health
docker exec harpy-hermes curl -sS -H "Authorization: Bearer <key>" http://127.0.0.1:8642/p/guest/v1/toolsets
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
