# Add-on sources

`addons/` holds host runtime data for admin-managed add-ons and is gitignored
(it contains `.env` secrets and runtime state). `addons-src/` keeps the
versioned, reviewable source of add-ons that are maintained through pull
requests.

## harpies

Deterministic monitor for the Harpies Telegram topic. Source files:

- `harpies/watcher.py`: the service (Python standard library only).
- `harpies/test_watcher.py`, `harpies/test_instant_transcripts.py`: unit tests
  (`python -m pytest addons-src/harpies`).
- `harpies/SKILL.md`: the admin `harpies` skill.
- `harpies/README.md`: add-on overview.

Not included here, because they stay on the host: `docker-compose.yml`,
`.env`, `data/` and the sync script. Deploy by copying the changed source
files into `/addons/harpies/` (and `SKILL.md` into the admin `harpies`
skill directory), then recreate the container from `/addons/harpies` with
`docker compose up -d --force-recreate`. Never copy `.env` or `data/`.

Contact names, phone numbers and Telegram chat/topic ids in these files are
placeholders.
