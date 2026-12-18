# HarpyBot — Local Agent (`harpy-bot-agent`)

Local, Docker-based runtime for **HarpyBot** that complements
[`leomachadop/harpy-iac`](https://github.com/leomachadop/harpy-iac) (deployed in AWS `sa-east-1`).
It consumes the `v=1` messages from **Amazon SQS** (`harpy-bot-queue`), routes each one to the
matching **Hermes Agent** profile (`admin`, `guest` or `casa`) and replies directly to the
**Telegram Bot API** (`sendMessage`).

- **Runtime:** Docker Compose on a Windows 11 host — one Hermes Agent container + one Hermes Dashboard
  container + Caddy (local-only reverse proxy) + one Python 3.15 worker + Watchtower (auto-updater).
- **Agent runtime:** [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent)
  official image `nousresearch/hermes-agent:v1.0.7` wrapped by `docker/hermes/Dockerfile` and
  published to GHCR (base image overridable via `HERMES_IMAGE` for dev builds).
- **LLM:** OpenRouter (`LLM_BASE_URL`, `LLM_MODEL`, `OPENROUTER_API_KEY`).
- **Dashboard:** Hermes Dashboard through Caddy at **`http://harpy.localhost`** (no port number, no
  Windows `hosts` edit — see [Hermes Dashboard](#hermes-dashboard-local-only-via-caddy)).
- **Releases & auto-update:** Conventional Commits on `main` → versioned tag + GitHub Release +
  GHCR images, consumed by `docker-compose.yml` and updated automatically by Watchtower
  ([Automated releases & auto-update](#automated-releases--auto-update)).
- **Windows host integration:** PowerShell watchdog for the AI-requested shutdown (`shutdown.signal`)
  and Task Scheduler helpers for boot/shutdown.

## Architecture

```
Telegram (@harpy_leo_bot)
   │  webhook (X-Telegram-Bot-Api-Secret-Token)
   ▼
harpy-iac: Lambda → SQS harpy-bot-queue (sa-east-1) — payload v=1
                        │  long polling (WaitTimeSeconds=20, MaxNumberOfMessages=1)
                        ▼
Windows 11 host — Docker Compose (only host port: Caddy on 127.0.0.1:80)
┌───────────────────────────────────────────────────────────────────────────────────────────┐
│ worker (python:3.15-slim)                                                                  │
│   validate v=1 payload → profile router → sendChatAction(typing, refreshed every 4s)      │
│   → POST http://hermes:8642/p/<profile>/v1/chat/completions                                │
│       Authorization: Bearer <HERMES_<PROFILE>_API_KEY>                                     │
│       X-Hermes-Session-Id:  harpy-<profile>-<chat_id>                                      │
│       X-Hermes-Session-Key: harpy-<profile>-<chat_id> | harpy-casa-household               │
│   → sendMessage to chat_id (split ≤ 4096 UTF-16 units, paced) → SQS delete_message         │
│   failures: visibility retry 15s; 3rd consecutive failure → friendly reply + delete        │
│   while Hermes works: visibility extended every 20s + worker heartbeat refreshed           │
│                              │ internal compose network (hermes:8642)                      │
│                              ▼                                                             │
│ hermes (ghcr.io/leomachadop/harpy-bot-hermes:$HARPY_VERSION ← hermes-agent:v1.0.7)         │
│   command: gateway run — s6-supervised multiplexed gateway, /opt/data volume                │
│     ├─ default  owns the :8642 API listener, safe toolset (not addressed by users)         │
│     ├─ admin    /p/admin  full toolset, shell/file inside container ── /state ──► ./state  │
│     ├─ guest    /p/guest  web, memory, todo, skills, cronjob                               │
│     └─ casa     /p/casa   same safe toolset + shared household memory                      │
│                              │ OpenRouter (OPENROUTER_API_KEY + LLM_MODEL + LLM_BASE_URL)  │
│                              ▼                                                             │
│ hermes-dashboard (:9119, compose network only, shares /opt/data volume, basic auth)         │
│        ▲                    ▲                                                              │
│        │ reverse_proxy      │ browser: http://harpy.localhost (LOCAL_DASHBOARD_HOST)        │
│   caddy (caddy:2.11.9-alpine) ◄──┴── published ONLY on 127.0.0.1:80 (never 0.0.0.0)        │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
Windows host: scripts\windows\shutdown-watchdog.ps1 watches .\state\shutdown.signal
              → logs the reason → shutdown.exe /s /t 15
```

See **[AGENTS.md](AGENTS.md)** for the full component contracts, invariants and development conventions.

## Repository structure

```
README.md                          # this guide
AGENTS.md                          # architecture, contracts, invariants and operations
run-harpy.ps1                      # root entrypoint wrapper → scripts/windows/run-harpy.ps1
docker-compose.yml                 # hermes, hermes-dashboard, caddy, watchtower, worker (GHCR images)
docker-compose.dev.yml             # development override: local build: for hermes and worker
Caddyfile                          # local-only reverse proxy: http://<LOCAL_DASHBOARD_HOST> → hermes-dashboard:9119
.env.example                       # every environment variable (copy to .env)
.dockerignore                      # worker build allowlist (no .env/state/logs/tests in public images)
requirements.txt                   # worker runtime dependencies (boto3, httpx)
requirements-dev.txt               # runtime + pytest
pytest.ini                         # pytest configuration (testpaths = src/worker/tests)
docker/
  worker/Dockerfile                # python:3.15-slim, non-root harpy user
  hermes/
    Dockerfile                     # thin image derived from nousresearch/hermes-agent:v1.0.7
    .dockerignore                  # Hermes build allowlist (seeder, hook, templates only)
    50-harpy-profiles              # s6 cont-init hook that runs seed.py on every boot
    seed.py                        # renders default/admin/guest/casa profiles into /opt/data
    templates/<profile>/           # config.yaml + SOUL.md per profile
src/worker/
  __main__.py  main.py             # entrypoint: python -m worker
  config.py                        # env settings (errors name variables only)
  payload.py                       # v=1 payload parser/validator
  profiles.py                      # profile routing + session/memory keys
  telegram.py                      # Telegram Bot API client + message splitting
  hermes.py                        # Hermes API server client
  processor.py                     # per-message pipeline, typing, visibility heartbeat, poison pill
  worker.py                        # SQS long-poll loop, heartbeat, graceful shutdown
  healthcheck.py                   # python -m worker.healthcheck (Docker healthcheck)
  logging_setup.py                 # silences httpx/botocore so tokens are never logged
  tests/                           # pytest unit tests with fakes, no network/AWS/Telegram
scripts/ci/
  next_version.py                  # Conventional Commits → next SemVer (used by release.yml)
scripts/windows/
  run-harpy.ps1                    # idempotent all-in-one setup/update runner (called by root wrapper)
  shutdown-watchdog.ps1            # watches state\shutdown.signal → shutdown /s /t 15
  start-stack.ps1                  # waits for Docker, runs docker compose up -d
  register-tasks.ps1               # Task Scheduler: HarpyBotAgent-Stack + -ShutdownWatchdog
  unregister-tasks.ps1             # removes the scheduled tasks
  rollback.ps1                     # pins HARPY_VERSION in .env and recreates containers
state/.gitkeep                     # host <-> container mount for shutdown.signal (gitignored content)
.github/workflows/ci.yml           # CI: pytest (3.15) + docker compose config on PRs to main
.github/workflows/release.yml      # main: pytest → SemVer tag/release → GHCR images
```

## Profiles and isolation

| Profile | Where `harpy-iac` assigns it | Hermes route | Toolsets | Memory scope | Host access |
|---|---|---|---|---|---|
| `admin` | private chat whose allowlist value is `admin` | `/p/admin` | `hermes-api-server` (full: terminal, file, browser, web, memory, cronjob, delegation…) inside the container | per chat (`harpy-admin-<chat_id>`) | writes `./state/shutdown.signal` only |
| `guest` | private chat whose allowlist value is `guest` | `/p/guest` | `web`, `memory`, `todo`, `skills`, `cronjob` + global `disabled_toolsets` blocklist | per chat (`harpy-guest-<chat_id>`) | none |
| `casa` | `group` / `supergroup` chats | `/p/casa` | same safe toolset as `guest` | **shared household** (`harpy-casa-household`) | none |

- **Sessions:** the worker sends `X-Hermes-Session-Id: harpy-<profile>-<chat_id>`; Hermes keeps the
  transcript in that profile's `state.db` (the worker sends only the new user message).
- **Long-term memory:** `X-Hermes-Session-Key` scopes long-term memory providers; every `casa` group
  chat uses the same `harpy-casa-household` key, while `admin`/`guest` use a per-chat key.
- **Credentials:** every profile has its own `API_SERVER_KEY` (`HERMES_ADMIN_API_KEY`,
  `HERMES_GUEST_API_KEY`, `HERMES_CASA_API_KEY`, plus `HERMES_DEFAULT_API_KEY` for the host profile).
  A key from one profile is rejected with `401` on another profile's prefix; unknown prefixes return `404`.
- **Sandbox:** all profiles live in the same Hermes container. `admin`'s terminal/file tools run
  **inside the container** as the unprivileged `hermes` user — never on the Windows host. The only
  host-facing capability is the `./state` bind mount used for the shutdown signal.
- The `default` profile only owns the multiplexed API listener on port `8642` and stays on the
  restricted safe toolset; it is not addressed by users.

## How Hermes Agent is installed, invoked and wired to OpenRouter

- **Install:** `docker/hermes/Dockerfile` derives an image on top of the official prebuilt image
  `nousresearch/hermes-agent:v1.0.7` (Docker Hub, `amd64`/`arm64`; ~1.4 GB pull on first run) and
  adds `seed.py`, the profile templates (`/opt/harpy/profiles`) and the s6 cont-init hook
  `/etc/cont-init.d/50-harpy-profiles`; the official entrypoint and s6 supervision tree are
  untouched. The release workflow publishes it to `ghcr.io/leomachadop/harpy-bot-hermes`, which is
  what production compose pulls; `docker-compose.dev.yml` builds the same Dockerfile locally.
- **Invoke:** the service runs `command: ["gateway", "run"]`. Hermes starts one multiplexed gateway
  process (one container, `gateway.multiplex_profiles: true`); the `default` profile owns the
  OpenAI-compatible API server on `0.0.0.0:8642` (reachable only on the compose network) and serves
  the named profiles at `/p/<profile>/v1/...` with per-profile authentication.
- **Boot sequence:** `50-harpy-profiles` runs `seed.py` as root before the gateway starts. It
  validates the container env and writes, for `default` and for `profiles/{admin,guest,casa}` in
  `/opt/data` (`HERMES_HOME`, volume `harpy_hermes_data`):
  - `.env` (mode `0600`): `API_SERVER_*`, `OPENROUTER_API_KEY`, `OPENROUTER_BASE_URL`, optional web keys;
  - `config.yaml` (mode `0640`): model, toolsets, `platforms.api_server.enabled: true`;
  - `SOUL.md` (mode `0640`): profile identity/instructions (admin shutdown procedure, safe-scope rules).
  These three files are declarative and rewritten on every boot; `memories/`, `sessions/`,
  `state.db`, `skills/` and `logs/` stay in the volume and are never touched.
- **OpenRouter wiring:** each profile's `.env` receives `OPENROUTER_API_KEY` and
  `OPENROUTER_BASE_URL=${LLM_BASE_URL}`; its `config.yaml` sets `model.provider: openrouter`,
  `model.default: ${LLM_MODEL}` and `model.base_url: ${LLM_BASE_URL}`. No OpenRouter key is passed
  to the worker. Optional `FIRECRAWL_API_KEY` / `TAVILY_API_KEY` raise web-search limits — Hermes'
  keyless search fallback works without them.
- **Worker call:** `POST http://hermes:8642/p/<profile>/v1/chat/completions` with
  `Authorization: Bearer <profile key>`, `model: "hermes-agent"` (Hermes' virtual alias; the real
  model comes from the profile config), `messages: [{"role": "user", "content": text}]`,
  `stream: false`, and the two session headers above.
- **Isolation from Telegram:** Hermes never receives `TELEGRAM_BOT_TOKEN`; only the worker polls and
  replies on Telegram, so there is no second bot poller.

Verified against the real `v1.0.7` image: `admin` lists the full toolset while `guest`/`casa` list
only `web, memory, todo, skills, cronjob`; cross-profile keys return `401`; unknown profiles return
`404`; a chat completion with a stubbed OpenRouter endpoint resolves
`provider=openrouter, model=${LLM_MODEL}, base_url=${LLM_BASE_URL}` and continues the session via
`X-Hermes-Session-Id`.

## Hermes Dashboard (local-only via Caddy)

Open **`http://harpy.localhost`** in a browser on the Windows host — no port number and no `hosts`
file edit.

```
browser ── http://harpy.localhost ──► caddy (127.0.0.1:80 only)
                                          │ reverse_proxy (Host + WebSocket preserved)
                                          ▼
                                   hermes-dashboard:9119 (compose network only, no host port)
                                          │ shares the harpy_hermes_data volume (/opt/data)
                                          ▼
                                   Hermes gateway data: state.db, config, profiles, sessions
```

**How it works**

- `caddy` runs `caddy:2.11.9-alpine` and publishes **only** `127.0.0.1:80:80` — never `0.0.0.0`. The
  root `Caddyfile` routes `http://{$LOCAL_DASHBOARD_HOST:harpy.localhost}` to
  `reverse_proxy hermes-dashboard:9119` (Caddy proxies WebSocket upgrades transparently and keeps
  the original `Host` header).
- `hermes-dashboard` runs the Hermes web dashboard (`dashboard --host 0.0.0.0 --port 9119
  --no-open`) from the same derived image, shares the `harpy_hermes_data` volume with the gateway
  and has **no host port** (`expose` only). It starts after `hermes` is healthy and skips profile
  seeding (`HARPY_SKIP_PROFILE_SEED=1`), so only the gateway container rewrites the managed files.
- `*.localhost` hostnames (RFC 6761) resolve to `127.0.0.1` natively in modern browsers
  (Chrome/Edge/Firefox/Safari), so `harpy.localhost` works without editing
  `C:\Windows\System32\drivers\etc\hosts`. If you set `LOCAL_DASHBOARD_HOST` to a non-`*.localhost`
  name (e.g. `harpy.home.arpa`), add that name to the Windows `hosts` file pointing to `127.0.0.1`.
- **Port 80 on localhost must be free.** Caddy binds `127.0.0.1:80`; if another service already
  listens on port 80 (e.g. IIS or another web server), stop it or `docker compose up` fails with a
  port-allocation error.
- **Sign-in is mandatory:** Hermes v1.0.7 refuses a non-loopback dashboard bind without a sign-in
  provider (fail closed). The stack uses Hermes' bundled username/password provider with
  `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` from `.env`;
  `HERMES_DASHBOARD_BASIC_AUTH_SECRET` signs session cookies so logins survive restarts.
  `HERMES_DASHBOARD_PUBLIC_URL=http://${LOCAL_DASHBOARD_HOST}` tells the dashboard its public
  origin behind Caddy.
- The dashboard is the legacy `hermes dashboard` UI (marked deprecated upstream in favor of the
  gateway Webapp) and manages the same Hermes data volume as the gateway. Config files seeded from
  the repo templates (`.env`, `config.yaml`, `SOUL.md`) are still rewritten on gateway boot; treat
  the dashboard password and session secret as secrets and never publish port 80 beyond loopback.

**Verify**

```powershell
docker compose ps                       # hermes, hermes-dashboard, caddy, worker healthy/running
docker port harpy-caddy                 # 80/tcp -> 127.0.0.1:80 (loopback only)
docker port harpy-hermes-dashboard      # empty: no host port
curl.exe -I http://harpy.localhost      # 302 -> /login?next=%2F
docker compose logs -f caddy hermes-dashboard
```

Log in at `http://harpy.localhost` with the credentials from `.env`. After editing `Caddyfile` or
`LOCAL_DASHBOARD_HOST`, apply with `docker compose up -d --force-recreate caddy` (and
`hermes-dashboard` when the hostname changed so `HERMES_DASHBOARD_PUBLIC_URL` is updated).

## Prerequisites

- Windows 11 with Docker Desktop (WSL2 backend) and Docker Compose v2 (`docker compose version`).
- `harpy-iac` deployed in `sa-east-1`: `harpy-bot-queue` exists, Telegram webhook registered.
- An AWS IAM user with the minimal policy below (access key + secret).
- The Telegram bot token of `@harpy_leo_bot` (BotFather).
- An OpenRouter API key and a model id supported by Hermes Agent (e.g. `anthropic/claude-sonnet-5.5`).
- Port **80 on localhost free** for Caddy (`127.0.0.1:80`), used by `http://harpy.localhost`.

## Minimal IAM policy

Attach this inline policy to the AWS user whose access key goes into `.env`:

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

Replace `<AWS_ACCOUNT_ID>`. The policy grants nothing else: no `sqs:SendMessage`, no wildcard
resource. Queue URL from `harpy-iac`: `terraform -chdir=infra output -raw sqs_queue_url`.

## Setup

### One-step Windows setup (recommended)

The idempotent runner can be executed any time: first install, updates, or after pulling a new
release. From the repository root (or the extracted `harpy-bot-windows-vX.Y.Z.zip` release bundle):

```powershell
.\run-harpy.ps1
```

What it does:

1. Verifies Docker is installed; if the daemon is not running it starts Docker Desktop and waits
   for the engine (up to 300 s by default).
2. **First run** (no `.env` yet): copies `.env.example` to `.env`, generates
   `HERMES_DASHBOARD_BASIC_AUTH_SECRET`, prints the required variables that still need values and
   exits cleanly **without starting containers**. Edit `.env` to fill in those values.
3. **Re-runs** (`.env` exists): never overwrites existing values; appends only keys newly
   introduced by `.env.example` to the end of `.env`; generates
   `HERMES_DASHBOARD_BASIC_AUTH_SECRET` when blank/placeholder; warns about other required keys
   that are still empty/placeholder.
4. Runs `docker compose pull` and `docker compose up -d --remove-orphans` (no local build; never
   removes the persistent `harpy_hermes_data` volume or any other volume).
5. Registers or updates the scheduled tasks (`HarpyBotAgent-Stack` at boot without login and
   `HarpyBotAgent-ShutdownWatchdog`), reusing the existing entries without duplicates. This step
   requires an elevated PowerShell prompt; without elevation it is skipped with a warning. Pass
   `-SkipTasks` when you only want to start/update the containers.
6. Prints the `docker compose ps` health table and the dashboard URL (default
   `http://harpy.localhost`).

Logs are written to `logs\run-harpy.log`. Common options: `-SkipTasks`, `-DockerWaitSeconds <n>`,
`-PollSeconds <n>`, `-RepoRoot <path>`.

The runtime bundle attached to each GitHub Release (`harpy-bot-windows-vX.Y.Z.zip`) contains only
`docker-compose.yml`, `Caddyfile`, `.env.example`, `run-harpy.ps1`, `scripts/windows/` and
`README.md`: extract it and run `.\run-harpy.ps1`. (The root script is a thin wrapper that forwards
all parameters to `scripts\windows\run-harpy.ps1`, which still works if invoked directly.) The
named volume `harpy_hermes_data` is pinned in `docker-compose.yml`, so memory and sessions survive
updates and are reused regardless of the working directory; none of the Windows scripts (including
the root wrapper) removes Docker volumes.

### Manual setup

```powershell
git clone https://github.com/leomachadop/harpy-bot-agent.git
cd harpy-bot-agent
Copy-Item .env.example .env
# Edit .env and fill in every required value. Generate four distinct Hermes keys, e.g.:
#   -join (1..48 | ForEach-Object { '{0:x}' -f (Get-Random -Maximum 16) })   # 48 hex chars
# Also set the dashboard login (HERMES_DASHBOARD_BASIC_AUTH_USERNAME/PASSWORD)
# and a random HERMES_DASHBOARD_BASIC_AUTH_SECRET (same generator, 64 hex chars).
# The GHCR packages are public, so Watchtower needs no token (leave
# GHCR_READ_TOKEN empty; see "Automated releases & auto-update" below).
docker compose up -d
docker compose ps
```

The first run pulls the released images from GHCR (`ghcr.io/leomachadop/harpy-bot-hermes` ~1.4 GB
plus the worker image), Caddy and Watchtower. The dashboard waits for Hermes to be healthy, Caddy
waits for the dashboard, and the worker waits for Hermes before it starts polling. To build the
custom images locally from source during development instead of pulling them, use the dev override:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

### Verify

```powershell
docker compose ps                       # harpy-hermes, harpy-hermes-dashboard, harpy-caddy, harpy-worker, harpy-watchtower
docker compose logs hermes | Select-String "seeded HarpyBot"
docker exec harpy-hermes curl -sS http://127.0.0.1:8642/health
# guest must list only web/memory/todo/skills/cronjob as enabled:
docker exec harpy-hermes curl -sS -H "Authorization: Bearer $env:HERMES_GUEST_API_KEY" http://127.0.0.1:8642/p/guest/v1/toolsets
# dashboard through Caddy (expect 302 -> /login?next=%2F):
curl.exe -I http://harpy.localhost
```

Open `http://harpy.localhost` and sign in with the dashboard credentials from `.env`. Then send a
message to `@harpy_leo_bot` from an allowlisted Telegram account (PC on) and follow
`docker compose logs -f worker`.

## Operations

| Task | Command |
|---|---|
| Follow logs | `docker compose logs -f worker` / `docker compose logs -f hermes` / `docker compose logs -f caddy hermes-dashboard` / `docker compose logs -f watchtower` |
| Restart stack | `docker compose restart` |
| Reload Caddy after editing `Caddyfile` | `docker compose up -d --force-recreate caddy` |
| Change dashboard hostname / credentials | edit `LOCAL_DASHBOARD_HOST` or `HERMES_DASHBOARD_BASIC_AUTH_*` in `.env`, then `docker compose up -d --force-recreate hermes-dashboard caddy` |
| Upgrade Hermes base image | edit `ARG HERMES_IMAGE` in `docker/hermes/Dockerfile` and merge with a releasable commit (e.g. `fix(hermes): bump base image`); the release workflow publishes a new image and Watchtower updates it. For local builds set `HERMES_IMAGE` in `.env` and run the dev compose command |
| Change model / base URL | edit `LLM_MODEL` / `LLM_BASE_URL` in `.env`, then `docker compose up -d hermes` |
| Change a profile's tools/persona | edit `docker/hermes/templates/<profile>/`, then either merge with a releasable commit (Watchtower updates) or rebuild locally with the dev compose command |
| One-step setup/update (idempotent) | `.\run-harpy.ps1` (add `-SkipTasks` to skip Task Scheduler changes) |
| Roll back a release | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version 1.0.0` |
| Resume auto-updates | set `HARPY_VERSION=latest` in `.env`, then `docker compose pull hermes hermes-dashboard worker; docker compose up -d` |
| Stop, keep memory/sessions | `docker compose down` |
| Stop and erase all profiles' memory/sessions | `docker compose down -v` |
| Reset one profile's memory/sessions | `docker compose stop hermes`, `docker run --rm -v harpy_hermes_data:/data alpine sh -c "rm -rf /data/profiles/guest"`, `docker compose up -d hermes` (managed files are re-seeded at boot) |

- Worker logs never contain message text, chat/user ids, tokens or API keys — only profile names,
  attempt counts, exception types and HTTP status codes.
- Changing `HERMES_*_API_KEY` values requires recreating both services so the worker and Hermes agree:
  `docker compose up -d --force-recreate hermes worker`.

## Automated releases & auto-update

Merging to `main` triggers [`.github/workflows/release.yml`](.github/workflows/release.yml):

1. **Tests first:** `pytest` and `docker compose config` run before anything is published; a failure
   aborts the release.
2. **Conventional Commits → SemVer:** the next version is computed from commits since the last
   `vX.Y.Z` tag — `fix:` / `perf:` → patch, `feat:` → minor, `feat!:` or a `BREAKING CHANGE:` footer
   → major. The first release (no tags yet) is `v1.0.0`. Non-releasable commits (`docs:`, `chore:`,
   `ci:`, `refactor:`, `test:`, `build:`, `style:`) publish nothing and the workflow exits cleanly.
3. **Tag, Release & Windows bundle:** the workflow creates the `vX.Y.Z` tag and a GitHub Release
   with auto-generated notes (`GITHUB_TOKEN`, `contents: write`), then attaches
   `harpy-bot-windows-vX.Y.Z.zip` containing only `docker-compose.yml`, `Caddyfile`, `.env.example`,
   `run-harpy.ps1`, `scripts/windows/` and `README.md`.
4. **Images:** in the same workflow (no extra PAT needed) it builds and pushes
   `ghcr.io/leomachadop/harpy-bot-hermes` (shared by `hermes` and `hermes-dashboard`) and
   `ghcr.io/leomachadop/harpy-bot-worker`, each tagged `X.Y.Z`, `X.Y` and `latest`, using the GitHub
   Actions build cache (`type=gha`) and `packages: write`. The packages are intended to be public so
   the host pulls them without logging in. `.dockerignore` allowlists keep `.env` files, host state,
   logs, tests and other local files out of the public images.

`docker-compose.yml` pulls the published images using `HARPY_VERSION` from `.env` (default
`latest`). [`docker-compose.dev.yml`](docker-compose.dev.yml) overrides them with local `build:`
contexts and excludes local builds from Watchtower
(`docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build`).

### Watchtower (automatic updates)

The `watchtower` service runs the maintained fork `nickfedor/watchtower:1.25.1` (replacing the
unmaintained `containrrr/watchtower:1.7.1`, whose Docker client sends API `1.25` and crash-loops on
Docker Engine 29+ with `client version 1.25 is too old. Minimum supported API version is 1.40`).
The fork autonegotiates a compatible Docker API version (>= 1.43; `1.57` on Engine 29) and keeps
the same `WATCHTOWER_*` / `REPO_USER` / `REPO_PASS` settings. It runs in label-only mode
(`WATCHTOWER_LABEL_ENABLE=true`): only `hermes`, `hermes-dashboard` and `worker` carry
`com.centurylinklabs.watchtower.enable=true`. It polls GHCR every `WATCHTOWER_POLL_INTERVAL`
seconds (default `300`), pulls newer images for tagged `latest`, restarts the affected containers and
prunes the old images (`WATCHTOWER_CLEANUP=true`). `caddy` and `watchtower` itself are never
auto-updated. Mounting `/var/run/docker.sock` gives Watchtower root-equivalent access to the Docker
engine — keep the service without published ports.

**Public GHCR packages (default — no token needed):** the release packages are meant to be public,
so Watchtower and `docker compose pull` pull them anonymously and the default `.env.example`
already has `GHCR_READ_TOKEN=` empty. Newly created GHCR packages start private, so after the first
release set both packages to **Public** once:

1. Open the package settings (GitHub → your profile → Packages → package → Package settings →
   Change visibility → Public), or go directly to
   <https://github.com/users/leomachadop/packages/container/harpy-bot-hermes/settings> and
   <https://github.com/users/leomachadop/packages/container/harpy-bot-worker/settings>.
2. Keep `GHCR_USERNAME=leomachadop` and `GHCR_READ_TOKEN=` empty in `.env`.

**Optional — private packages:** if you prefer to keep the packages private, create a classic
personal access token with **only** the `read:packages` scope at
<https://github.com/settings/tokens/new?scopes=read:packages>, set `GHCR_READ_TOKEN=<the token>` in
`.env` and run `docker compose up -d --force-recreate watchtower` (the compose file maps
`GHCR_USERNAME` / `GHCR_READ_TOKEN` to `REPO_USER` / `REPO_PASS`; both must be non-empty). As an
alternative, leave both values empty and mount a Docker `config.json` (from `docker login ghcr.io`)
at `/config.json` in the `watchtower` service (the mount line is prepared, commented, in
`docker-compose.yml`).

### Rollback

If an automatic update misbehaves, pin the previous release tag and recreate the HarpyBot
containers:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\rollback.ps1 -Version 1.0.0
```

The script writes `HARPY_VERSION=1.0.0` to `.env`, pulls that image tag from GHCR and runs
`docker compose up -d --force-recreate hermes hermes-dashboard worker` (actions are logged to
`logs\rollback.log`; `-WhatIf` previews the change). Release tags are immutable, so Watchtower will
not move the stack off the pinned release. To resume automatic updates, set `HARPY_VERSION=latest`
in `.env` and run `docker compose pull hermes hermes-dashboard worker; docker compose up -d`.

## Windows host integration (boot and shutdown)

Scripts live in [`scripts/windows/`](scripts/windows/).

### All-in-one runner (`run-harpy.ps1`)

`run-harpy.ps1` at the repository root is the easiest way to install or update the Windows host; it
forwards all parameters (such as `-SkipTasks` and `-DockerWaitSeconds`) to
`scripts\windows\run-harpy.ps1`, which contains the implementation. It is idempotent and can
be re-run at any time. First run (no `.env`): it copies `.env.example` to `.env`, generates the
dashboard session secret, lists the variables that still need values and exits without starting
containers. Fill in `.env`, then run it again: it preserves every existing value, appends only new
variables from `.env.example`, pulls the released images, runs `docker compose up -d
--remove-orphans`, registers/updates the scheduled tasks (skip with `-SkipTasks`) and prints the
container status plus `http://harpy.localhost`. Use an elevated PowerShell prompt if you want the
boot-without-login (`SYSTEM`/AtStartup) stack task registered.

### Shutdown from Telegram (explicit request only)

The `admin` profile's `SOUL.md` instructs Hermes to write `/state/shutdown.signal` (with a short
reason) **only** when the owner explicitly asks, in natural language, to turn off the PC. The host
directory `./state` is bind-mounted at `/state` in the Hermes container.

`shutdown-watchdog.ps1` polls `state\shutdown.signal`; when it appears it:

1. logs the reason to `logs\shutdown-watchdog.log`;
2. renames the signal to `shutdown.signal.triggered-<timestamp>` (so it cannot retrigger later);
3. runs `shutdown.exe /s /t 15 /c "HarpyBot shutdown request"` — `shutdown /a` on the PC aborts within 15 s.

A `shutdown.signal` found when the watchdog starts is treated as stale (e.g. left over from the
previous shutdown) and renamed to `shutdown.signal.stale-<timestamp>`, preventing shutdown loops.
Use `-DryRun` to exercise the whole flow without running `shutdown.exe`.

> For now the host is turned off **only** by this explicit request. There are no automatic actions.

### Registering the scheduled tasks

Run from an **elevated** PowerShell prompt (the default stack task runs as `SYSTEM` at startup):

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\register-tasks.ps1

# Start them now (registration alone does not start anything):
Start-ScheduledTask -TaskName HarpyBotAgent-Stack
Start-ScheduledTask -TaskName HarpyBotAgent-ShutdownWatchdog

Get-ScheduledTask -TaskName 'HarpyBotAgent-*' | Get-ScheduledTaskInfo
```

| Task | Default trigger | Runs |
|---|---|---|
| `HarpyBotAgent-Stack` | At startup as `SYSTEM` (no user login) | `start-stack.ps1` — waits up to 300 s for `docker info`, then `docker compose up -d` |
| `HarpyBotAgent-ShutdownWatchdog` | At logon of the current user | `shutdown-watchdog.ps1 -ShutdownDelaySeconds 15` |

Options: `-StackTrigger Logon`, `-WatchdogTrigger Startup`, `-ShutdownDelaySeconds <n>`,
`-SkipStackTask`, `-SkipWatchdogTask`, `-WhatIf`. Remove with
`powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\unregister-tasks.ps1`.

> **Docker Desktop caveat:** the `AtStartup`/`SYSTEM` task runs without any user logging in, but the
> Docker *engine* must actually be up. Docker Desktop on Windows normally starts its Linux engine
> together with the user session, so either enable "Start Docker Desktop when you sign in" and also
> register the stack task at logon (`-StackTrigger Logon`), or run a Docker engine that starts as a
> system service (for example Docker Engine with systemd inside WSL2). `start-stack.ps1` simply waits
> for the engine and logs a timeout if it never appears.

### Future work — idle timeout options (intentionally not implemented)

The host currently never shuts down automatically. Options considered for later:

1. **User-input idle timeout** — `GetLastInputInfo` (e.g. 15–30 min without keyboard/mouse). Only
   meaningful in an interactive user session (a `SYSTEM` task in session 0 would see no input and
   shut the PC down right after boot).
2. **Bot-activity-aware idle timeout** — the worker already refreshes `state/activity.heartbeat` on
   every processed message; idle could mean no user input **and** no bot activity for N minutes, so
   long Hermes tasks or active Telegram use do not power the PC off.
3. **Disabled by default** — enabled only through an explicit `-IdleTimeoutMinutes` parameter in the
   scheduled task.

Any future option should keep `shutdown.signal` as the primary path and the stale-signal safeguard.

## SQS payload contract (`v=1`)

Produced by `harpy-iac`; validated strictly by the worker:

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

- Any schema mismatch (unknown version/profile/chat_type, wrong types, empty text) is logged with a
  reason code only and the message is **discarded without a Telegram reply** (the payload, including
  `chat_id`, is untrusted).
- Processing failures (Hermes non-200/timeout/empty reply, Telegram errors) are retried with a 15 s
  visibility delay; on the **3rd consecutive failure** the worker sends a friendly error reply and
  deletes the message (poison pill). Attempts come from SQS `ApproximateReceiveCount` with a local
  fallback counter.
- While Hermes is working, a heartbeat thread extends the message visibility to 360 s every 20 s —
  `harpy-iac`'s queue visibility timeout is only 60 s, shorter than a Hermes turn can take.
- The SQS message is deleted **only after** the Telegram reply is delivered.

## Configuration reference

All variables are documented in [`.env.example`](.env.example). The main ones:

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `AWS_REGION` | no | `sa-east-1` | SQS region |
| `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | yes | — | IAM user credentials (worker only) |
| `SQS_QUEUE_URL` | yes | — | `harpy-bot-queue` URL |
| `TELEGRAM_BOT_TOKEN` | yes | — | Bot token (worker only) |
| `OPENROUTER_API_KEY` | yes | — | OpenRouter key (Hermes only) |
| `LLM_BASE_URL` | no | `https://openrouter.ai/api/v1` | OpenRouter-compatible base URL |
| `LLM_MODEL` | yes | — | OpenRouter model id used by Hermes |
| `HERMES_DEFAULT_API_KEY` | yes | — | `API_SERVER_KEY` of the host profile (≥16 chars) |
| `HERMES_ADMIN_API_KEY` / `HERMES_GUEST_API_KEY` / `HERMES_CASA_API_KEY` | yes | — | Per-profile `API_SERVER_KEY` (≥16 chars each) |
| `LOCAL_DASHBOARD_HOST` | no | `harpy.localhost` | Hostname Caddy serves the Hermes Dashboard on (`http://<host>` → `hermes-dashboard:9119`) |
| `HERMES_DASHBOARD_BASIC_AUTH_USERNAME` | no | `admin` | Dashboard login username |
| `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` | yes | — | Dashboard login password (Hermes requires a sign-in provider for the non-loopback bind) |
| `HERMES_DASHBOARD_BASIC_AUTH_SECRET` | yes | — | Session-cookie signing secret (≥32 random bytes; keeps logins valid across restarts) |
| `FIRECRAWL_API_KEY` / `TAVILY_API_KEY` | no | — | Higher web search limits for guest/casa |
| `HARPY_VERSION` | no | `latest` | Image tag pulled by `docker-compose.yml` (`latest` for auto-update; pin `X.Y.Z` to freeze/rollback) |
| `WATCHTOWER_POLL_INTERVAL` | no | `300` | Watchtower registry poll interval (seconds) |
| `GHCR_USERNAME` / `GHCR_READ_TOKEN` | no | `leomachadop` / empty | Optional Watchtower GHCR credentials (`REPO_USER` / `REPO_PASS`); leave empty for public packages, or use a `read:packages` token for private ones |
| `HERMES_IMAGE` | no | `nousresearch/hermes-agent:v1.0.7` | Base image for local dev builds (`docker-compose.dev.yml`) |
| `MAX_MESSAGE_ATTEMPTS`, `SQS_RETRY_DELAY_SECONDS`, `HERMES_TIMEOUT_SECONDS`, `TELEGRAM_SEND_INTERVAL_SECONDS`, … | no | see `.env.example` | Worker tuning knobs |

## Local tests

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest          # no network, AWS, Telegram or Hermes required
docker compose config --quiet           # after copying .env.example to .env
docker compose -f docker-compose.yml -f docker-compose.dev.yml config --quiet
.venv\Scripts\python scripts\ci\next_version.py   # preview the next release version
```

## CI/CD

- [`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on PRs to `main`: `pytest` on Python
  3.15 and `docker compose config --quiet` (base and dev override) using `.env.example` as `.env`.
  No secrets are needed in CI.
- [`.github/workflows/release.yml`](.github/workflows/release.yml) runs on pushes to `main` and
  publishes releases and GHCR images as described in
  [Automated releases & auto-update](#automated-releases--auto-update).

## Troubleshooting

| Symptom | Check |
|---|---|
| `harpy-worker` stays created / waiting | `harpy-hermes` must become healthy first: `docker compose logs hermes`. First boot takes ~30–60 s (plus the image pull). |
| Hermes exits or is unhealthy | Required env vars missing, or a `HERMES_*_API_KEY` shorter than 16 characters (`docker compose logs hermes`). |
| `docker compose up` fails on port 80 | Another process listens on port 80 (`Get-NetTCPConnection -LocalPort 80 -State Listen`); stop it — Caddy only binds `127.0.0.1:80`. |
| `http://harpy.localhost` does not open | `docker compose ps` (caddy running, hermes-dashboard healthy), `docker port harpy-caddy` must show `127.0.0.1:80`, `docker compose logs caddy hermes-dashboard`. Non-`*.localhost` custom hostnames need a Windows `hosts` entry → `127.0.0.1`. |
| Dashboard keeps redirecting to `/login` or login fails | Use `HERMES_DASHBOARD_BASIC_AUTH_USERNAME`/`PASSWORD` from `.env`; recreating the container after changing them logs out existing browsers. Check `/api/status` shows `"auth_providers": ["basic"]`. |
| Dashboard restarts or refuses to start | A sign-in provider is required on the non-loopback bind: ensure `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD` and `_SECRET` are set in `.env` (`docker compose logs hermes-dashboard`). |
| Worker logs `poll_failed` | Wrong credentials/region/queue URL or no network access to SQS. |
| Worker logs `message_failed` with `status_code=401` | `HERMES_*_API_KEY` differs between worker and Hermes → `docker compose up -d --force-recreate hermes worker`. |
| Worker logs `invalid_payload` | Producer/consumer schema mismatch (payload is discarded without reply). |
| Hermes replies with provider error | Check `OPENROUTER_API_KEY`, `LLM_MODEL` and `LLM_BASE_URL`; `docker compose logs hermes`. |
| Web search fails for guest/casa | Keyless search providers are rate limited — set `FIRECRAWL_API_KEY` or `TAVILY_API_KEY` and recreate Hermes. |
| Watchtower does not pick up a new release | `docker compose logs watchtower`; `HARPY_VERSION` must be `latest` (pinned tags are immutable); ensure containers have the `com.centurylinklabs.watchtower.enable=true` label; wait up to `WATCHTOWER_POLL_INTERVAL` seconds. |
| `harpy-watchtower` restarts with `client version 1.25 is too old` | The stack pins the maintained `nickfedor/watchtower:1.25.1` image, which autonegotiates the Docker API (Engine 29+ requires >= 1.40). Recreate the service with `docker compose up -d --force-recreate watchtower`. |
| GHCR pull fails with `denied` / `unauthorized` | Packages are still private: set both packages to Public once in GitHub (recommended), or set `GHCR_USERNAME`/`GHCR_READ_TOKEN` (`read:packages`) in `.env` and recreate `watchtower`. |
| Bad automatic update | Run `scripts\windows\rollback.ps1 -Version <previous>`; inspect the GitHub Release notes / tags to pick the version. |
| PC does not shut down | `state\shutdown.signal` exists on the host? `Get-ScheduledTaskInfo -TaskName HarpyBotAgent-ShutdownWatchdog`; read `logs\shutdown-watchdog.log`. `shutdown /a` cancels a scheduled shutdown. |
| Running watchdog manually | `powershell -NoProfile -ExecutionPolicy Bypass -File scripts\windows\shutdown-watchdog.ps1` (add `-DryRun` to test). |
