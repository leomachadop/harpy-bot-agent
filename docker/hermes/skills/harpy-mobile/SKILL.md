---
name: harpy-mobile
description: "Control the Android emulator over ADB: screenshots and device files delivered to Telegram, plus asynchronous confirmation checkpoints for sensitive actions."
version: 1.0.0
author: HarpyBot
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [Android, Emulator, ADB, mobilerun, Telegram, Checkpoint]
---

# Harpy Mobile (Android emulator)

Controls the `android` Compose service (budtmo/docker-android, Play Store image) from the
`admin` profile. The emulator is reachable as `android:5555` on the Compose network and its
screen is visible through noVNC at `HARPY_MOBILE_NOVNC_URL` (the harpy-tailscale HTTPS URL `https://<node>.ts.net:6080`, or `http://127.0.0.1:6080` locally). It always starts with the
Harpy stack (`docker compose up -d`). If it is stopped, start it again with
`docker compose start android` (admin add-ons path).

Always use the helper CLI with the dedicated Python 3.13 virtualenv (mobilerun does not
support the Python 3.14 of the Hermes venv):

```bash
MOBILE="/opt/harpy/mobile-venv/bin/python /opt/harpy/skills/harpy-mobile/scripts/mobile_cli.py"
$MOBILE status
```

Every command prints one JSON object. `ok: false` means stop and report the `error`.

## Concurrency

The emulator has one screen. Every device command takes an exclusive file lock
(`HARPY_MOBILE_STATE_DIR/.lock`, default `/opt/data/mobile-checkpoints/.lock`) and waits up to
`--lock-timeout` seconds (default 60). If it fails with `EmulatorBusyError`, tell the user the
emulator is busy and do not retry in a loop.

## Screenshots to Telegram

```bash
$MOBILE screenshot            # optional: --name cart.png, --adb-only
```

The screenshot is saved under `/workspaces/outbox/mobile/` and the JSON contains
`directive`, for example `MEDIA:/workspaces/outbox/mobile/screenshot-20261225-203000.png`.
Put that directive on its own line in the reply; the worker uploads the file to Telegram.

Why `/workspaces/outbox/mobile`: the worker mounts `hermes_data` at `/opt/data` read-only, but
`/opt/data` is mode 0700 owned by `hermes`, so the worker (uid 10001) cannot read files there.
`/workspaces` is mounted in both `hermes` and `worker` and is readable by the worker, and
`/workspaces/outbox` is the existing delivery folder. Never return `MEDIA:/opt/data/...`.

## Files, receipts and downloads from the emulator

```bash
$MOBILE downloads                          # newest first, /sdcard/Download
$MOBILE downloads --remote-dir /sdcard/Documents --limit 10
$MOBILE pull receipt.pdf                   # file name inside /sdcard/Download
$MOBILE pull /sdcard/Download/receipt.pdf  # or an absolute device path
```

`pull` copies the file into `/workspaces/outbox/mobile/` and returns `directive`:
`MEDIA:<path>` for `.png/.jpg/.jpeg/.webp` images, `MEDIA_DOC:<path>` for everything else
(PDF receipts, CSV, etc.). Put the directive on its own line in the reply.

## Safe vs sensitive actions

- **Safe** (do directly): open apps, browse, search, read screens, take screenshots, list or
  pull files, add items to a cart.
- **Sensitive** (always needs explicit user confirmation): placing an order, paying,
  confirming a purchase, sending money, submitting forms that commit the user, deleting
  data, changing account or payment settings.

## Sensitive action checkpoint (asynchronous)

1. Navigate to the review screen and **stop before the final button**.
2. Create the checkpoint (default TTL 600 s = 10 min):
   ```bash
   $MOBILE checkpoint-create --app iFood --summary "1x Pizza, total R$ 89,90" \
     --expected-text "Pizza" --expected-total "89,90"
   ```
   It saves the screenshot, the screen fingerprint and the expectations as
   `/opt/data/mobile-checkpoints/<action_id>.json` with `status: pending`.
3. Reply with: the summary, the `action_id`, the `screenshot` directive on its own line, and
   the noVNC link (`novnc_url`) so the user can review, solve a 2FA or check the cart.
   Ask the user to confirm by replying with the `action_id`. Then **end the run**.
4. When a later message confirms that `action_id`, re-validate before acting:
   ```bash
   $MOBILE checkpoint-confirm <action_id>
   ```
   It succeeds only if the checkpoint is still `pending`, the TTL has not passed, and the
   current screen still contains `--expected-text` / `--expected-total` (or, when neither was
   given, the screen fingerprint is unchanged). On failure (`ok: false`) do **not** tap;
   report the reason and, if useful, send a fresh screenshot.
5. Perform the final action, then mark it executed so it cannot be replayed:
   ```bash
   $MOBILE checkpoint-executed <action_id>
   ```
   Send the receipt screenshot (`$MOBILE screenshot`) or receipt file (`$MOBILE pull ...`).
6. If the user declines: `$MOBILE checkpoint-cancel <action_id>`.

Other commands: `$MOBILE checkpoint-show <action_id>`, `$MOBILE checkpoint-list`,
`$MOBILE ui` (current screen text and fingerprint).

Never execute a sensitive action without a successful `checkpoint-confirm` in the same run,
and never confirm on the user's behalf.
