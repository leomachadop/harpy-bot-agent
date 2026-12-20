# HarpyBot

HarpyBot is a personal Telegram AI assistant that runs on your Windows 11 PC. Messages sent to
`@harpy_leo_bot` wake the local Docker stack, which routes each chat to an isolated profile
(`admin`, `guest`, `casa` or `partner`), answers with **DeepSeek** (and automatically falls back to
**xAI Grok** when configured) and replies in Telegram. Everything runs locally: memory, sessions and
per-user files persist across updates, and the containers update themselves automatically.

## Quick Start (Windows)

**You need:** Windows 11 with Docker Desktop, port 80 free on localhost, a DeepSeek API key (and
optionally an xAI key), plus the `harpy-iac` AWS/Telegram side already deployed (`harpy-bot-queue`
and the bot webhook).

### 1. Install or update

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

### 2. Fill in `.env`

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

Everything else has a sensible default — see `.env.example` for the full reference.

### 3. Start and open the dashboard

```powershell
harpy
```

(or `.\run-harpy.ps1` from the repo/extracted bundle). It pulls the images, starts the containers
and prints their status. Open **http://harpy.localhost** and sign in with
`HERMES_DASHBOARD_BASIC_AUTH_USERNAME` / `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD`.

Send a message to `@harpy_leo_bot` on Telegram and watch `harpy logs worker` to confirm it replies.

## Everyday Usage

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

### Profiles

| Profile | Where it's used | What it can do |
|---|---|---|
| `admin` | your private chat or a private forum supergroup mapped to `admin` | Full agent: shell/file tools inside the container, web, memory, todos, schedules, per-user workspaces and the admin add-ons zone (prebuilt images, Compose standard and plan-before-act governance) — and can request PC shutdown when you ask explicitly |
| `partner` | private chat for the household partner | Safe tools only: web, memory, todos, skills and reminders, with isolated sessions, memory and API key; may consume only `*-partner` add-on services provisioned by `admin` (never Docker or `/addons/` management) |
| `guest` | private chats for guests | Safe tools only: web, memory, todos, skills and reminders |
| `casa` | group / supergroup chats not mapped to another profile | Same safe tools as `guest`, with one shared household memory |

Each profile keeps its own sessions and credentials; profiles never see another profile's
transcript or memory. The internal `default` profile only serves the API listener. Every profile
is seeded with `compression.threshold_tokens: 120000` and `compression.proactive_prune_tokens:
48000`; the admin profile keeps its `browser.cdp_url` when `HARPY_BROWSER_CDP_URL` is set in `.env`.
The worker listens to the `harpy-bot-control-queue` (set `SQS_CONTROL_QUEUE_URL` from the
`harpy-iac` Terraform output) to interrupt running turns out of band.

### Telegram forum topics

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

### Stopping a running task

Send `/stop` or `/cancel` in the same chat/topic to interrupt the task running there; the bot
acknowledges immediately and confirms “Execution stopped.” once the turn ends (or says nothing is
running). An admin can send `/stop all` (or `/cancel all`) to stop every active turn. The webhook
Lambda routes these commands through the out-of-band control queue, never the normal message queue.

### Restarts during an active turn

If Hermes restarts while it is answering, Hermes pauses that conversation
(`unknown_execution`). The next Telegram message recovers automatically: the worker continues the
conversation on a forked session (keeping the transcript, falling back to a fresh session if the
fork is unavailable), keeps the same long-term memory, and retries your message once — no error
reply and no manual cleanup. The worker logs `session_auto_recovered`, and the active session id
override is kept in `state\hermes-sessions.json`. Messages starting with a Hermes slash command
such as `/reset`, `/discard` or `/new` are forwarded to Hermes without the injected request
context block.

### User workspaces and admin add-ons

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

### DeepSeek + Grok fallback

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

## Updates, Data & Safety

- **Automatic updates:** Watchtower checks the GHCR images every 5 minutes
  (`WATCHTOWER_POLL_INTERVAL`) and updates only the HarpyBot services when a new release is
  published. `harpy update` refreshes the Windows-side scripts, compose file and CLI.
- **Your data stays safe:** conversations, memories, skills and profile state live in the Docker
  named volume `harpy_hermes_data`, not inside the containers. Updates and re-runs never delete it,
  and your `.env`, `state/` (shutdown signal), `logs/`, `workspaces/` and `addons/` are preserved as
  well. Avoid `docker compose down -v` unless you want to erase everything.
- **Backup in one line:**

  ```powershell
  docker run --rm -v harpy_hermes_data:/data -v ${PWD}:/backup alpine tar czf /backup/harpy-data.tgz -C /data .
  ```

  This writes `harpy-data.tgz` in the current folder. Keep a copy of `.env` and of the host
  `workspaces\` and `addons\` folders too, since they live on the host rather than in the volume.

## Troubleshooting & Advanced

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
<summary><strong>Scheduled tasks (boot and shutdown watchdog)</strong></summary>

When run from an elevated PowerShell prompt, `harpy` registers two Scheduled Tasks:

- `HarpyBotAgent-Stack` — starts the stack at boot or logon.
- `HarpyBotAgent-ShutdownWatchdog` — watches `state\shutdown.signal` and shuts down the PC when the
  `admin` profile writes it after an explicit request.

Use `harpy start -SkipTasks` to skip task registration. Because Docker Desktop starts with your user
session, logon (`-StackTrigger Logon`) is usually the right choice for the stack task. Remove the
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
