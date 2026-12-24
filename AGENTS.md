[... earlier output omitted: 1219 lines, 93044 characters dropped from the start ...]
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
  release and dashboard URL; `harpy logs [service]` tails container logs; `harpy help`.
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

## Conventions

- Code, comments, commit messages and documentation are written in English.
- Commits follow Conventional Commits (`feat(worker): …`, `fix(hermes): …`, `docs: …`).
- Configuration errors name the variable, never the value; error paths never print `str(exc)` for
  HTTP/AWS clients.
- New worker modules live under `src/worker/` and import as `worker.<module>` (`PYTHONPATH=/app` in
  the image, `pythonpath = src` in pytest).
- Hermes behavior is documented from the pinned upstream version (`v1.1.0`) — do not invent CLI
  flags or endpoints; verify against the image/source before wiring new behavior.
