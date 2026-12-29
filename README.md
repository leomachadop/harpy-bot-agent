# HarpyBot

HarpyBot is a personal AI assistant you chat with on Telegram (`@harpy_leo_bot`) that runs on
your own Windows 11 PC in Docker. It keeps separate, isolated profiles for you (`admin`), your
partner, guests and the household group, answers with DeepSeek (falling back to xAI Grok if you
configure it), and remembers things across updates.

## Quick Start

You need Windows 11 with Docker Desktop, port 80 free on localhost, a DeepSeek API key (an xAI key
is optional), and the AWS/Telegram side from [`harpy-iac`](https://github.com/leomachadop/harpy-iac)
already deployed.

**1. Install.** Open PowerShell and run:

```powershell
irm https://raw.githubusercontent.com/leomachadop/harpy-bot-agent/main/install.ps1 | iex
```

This downloads the latest release (`harpy-bot-windows-vX.Y.Z.zip`) into
`%USERPROFILE%\harpy-bot`, puts the `harpy` command on your User `PATH` and starts setup.
You can re-run it whenever you like: your `.env`, data folders and Docker volumes are never
overwritten or deleted. For a manual install, download the zip from GitHub Releases, extract it and
run `.\install.ps1` (or `.\run-harpy.ps1` directly).

**2. Fill in `.env`.** The first run creates `.env` from `.env.example` and stops so you can
complete it. Edit `%USERPROFILE%\harpy-bot\.env` and set your AWS keys, `SQS_QUEUE_URL`,
`TELEGRAM_BOT_TOKEN`, `DEEPSEEK_API_KEY`, the five `HERMES_*_API_KEY` secrets (including
`HERMES_PARTNER_API_KEY`) and `HERMES_DASHBOARD_BASIC_AUTH_PASSWORD`. Add `XAI_API_KEY` if you
want the Grok fallback. `.env.example` explains every variable.

**3. Start.**

```powershell
harpy
```

Then open <http://harpy.localhost>, send a message to `@harpy_leo_bot` and check
`harpy logs worker` to see it reply.

## Everyday Commands

| Command | What it does |
|---|---|
| `harpy` / `harpy start` | Starts or updates the stack |
| `harpy update` | Installs the latest Windows release and restarts |
| `harpy restart [service]` | Recreates containers so `.env` changes apply |
| `harpy stop` | Stops the containers, keeping all data |
| `harpy status` | Shows container status and the dashboard URL |
| `harpy logs [service]` | Follows logs, e.g. `harpy logs worker` |
| `harpy pause [--keep names] [--dry-run]` | Stops non-essential containers (Android emulator, add-ons such as VPN or browser) and keeps the core stack running; `--keep whatsapp` keeps extra services running |
| `harpy pause status` | Shows whether Harpy is paused and which containers were stopped |
| `harpy resume` | Starts the containers stopped by `harpy pause` |
| `harpy reset <service> [--backup]` | Recreates the named Docker volumes of one service (`android`, `hermes`, `hermes-dashboard`, `caddy`) after you confirm by typing the service name; `--backup` saves them to `backups/volumes/` first |
| `harpy help` | Lists commands |

## What It Can Do

- **Profiles.** `admin` gets the full agent; `partner`, `guest` and `casa` (household groups)
  get a safe toolset, and each profile has its own sessions and memory.
- **Files and documents.** Each person gets a private folder under `workspaces/`. You can send
  text files, PDFs and Office documents, which the worker converts to Markdown for the assistant.
- **Add-ons.** From Telegram, `admin` can set up extra services in `addons/`, such as WhatsApp
  bridges or transcription, always asking for your approval first.
- **Forum topics.** Telegram supergroups with topics are supported, and `admin` can create topics
  with `/newtopic`.
- **Animated mascot.** `mascot/` contains a cute animated Harpy (sleeping,
  waking, listening, thinking, speaking, Aerie finance mode and more) as a
  dependency-free web component. The worker publishes its live state to
  `state/mascot-state.json`; open `mascot/index.html` to play with it.
- **Commands.** `/stop` stops running tasks. `/pcoff` shuts down the PC and cuts its smart
  outlet, and `/pccancel` cancels that within about 30 seconds. These are admin-only.
- **Google Workspace (optional, `admin` only).** Connect Gmail, Calendar, Drive, Sheets, Docs
  and Contacts with your own free Google Cloud OAuth Desktop client; the required Python
  libraries are verified in the Hermes image and tokens persist in `harpy_hermes_data`. See
  [AGENTS.md](AGENTS.md#google-workspace-admin-profile) for the setup runbook.

## Models

DeepSeek is the primary model (default `deepseek-flash`). With `XAI_API_KEY` set, HarpyBot falls
back to xAI Grok (default `grok-4.7`) when DeepSeek is unavailable. To change models, edit
`LLM_MODEL` or `LLM_FALLBACK_MODEL` in `.env`, then run `harpy restart hermes`.

## Updates and Your Data

Watchtower updates the containers automatically when a new release is published, and
`harpy update` refreshes the Windows scripts. Memory, sessions and skills live in the Docker
volume `harpy_hermes_data`; your `.env`, `workspaces/` and `addons/` stay on the host.
Updates keep all of it. Avoid `docker compose down -v`, which erases the volume.

To back up the volume:

```powershell
docker run --rm -v harpy_hermes_data:/data -v ${PWD}:/backup alpine tar czf /backup/harpy-data.tgz -C /data .
```

## Troubleshooting

- **`harpy` is not recognized:** open a new terminal, or re-run the installer.
- **The dashboard does not open:** run `harpy status` and make sure port 80 is free.
- **Provider errors:** check `harpy logs hermes` and your API keys, then `harpy restart hermes`.
- **Messages are not answered:** check `harpy logs worker`, the SQS settings and the webhook in
  `harpy-iac`.
- **`harpy update` fails:** read `logs\install.log` in the install folder.

## Development

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
```

To build the images locally instead of pulling them:

```powershell
docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build
```

## Android Emulator

The `admin` profile can control an Android emulator through the `harpy-mobile` skill.
The emulator runs as the `android` service and always starts together with the rest of the
Harpy stack.

```powershell
# harpy update / harpy start also publish noVNC on Tailscale automatically.
harpy update
# Stop only the emulator if ever needed:
docker compose stop android
```

- noVNC over Tailscale: `https://<tailscale-node>:6080` (same `harpy-tailscale` node as the
  browser, tailnet only). `harpy status` prints the current Android noVNC URL.
- noVNC on the PC itself: `http://127.0.0.1:6080`.
- The emulator survives container restarts and Windows reboots: it starts as root, repairs the
  `root` entry that the docker-android image removes from `/etc/passwd`, clears stale lock files
  and then drops back to the `androidusr` user.
- On Windows boot, if `harpy-tailscale` is not ready yet, the stack waits briefly for it before
  choosing the noVNC URL, and corrects the URL (recreating only `hermes`) if Tailscale becomes
  ready during startup.
- Screenshots and files pulled from the emulator are saved in `workspaces/outbox/mobile/`
  and delivered to Telegram with `MEDIA:` / `MEDIA_DOC:` lines.
- Sensitive actions pause on a checkpoint until you confirm in Telegram (10 minute expiry).
- Internal storage: a newly created AVD gets a 10 GB `/data` partition
  (`EMULATOR_DATA_PARTITION`, default `10240m`, overridable with `HARPY_ANDROID_DATA_PARTITION`).
  docker-android applies this only when it creates the AVD, so an existing AVD in the
  `android_avd_data` volume keeps the size it was created with.

## More Details

For the full configuration reference, architecture, contracts, operations and contributor
guidelines, see **[AGENTS.md](AGENTS.md)**.
