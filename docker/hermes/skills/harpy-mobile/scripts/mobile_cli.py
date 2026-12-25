#!/opt/harpy/mobile-venv/bin/python
"""Command-line helper for the harpy-mobile skill.

Every command prints one JSON object on stdout. Device commands take the
emulator lock first so concurrent Hermes runs never interleave taps.

Run with the dedicated mobilerun virtualenv::

    MOBILE=/opt/harpy/skills/harpy-mobile/scripts/mobile_cli.py
    /opt/harpy/mobile-venv/bin/python $MOBILE screenshot
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from harpy_mobile import checkpoint, client  # noqa: E402
from harpy_mobile.lock import EmulatorBusyError, emulator_lock  # noqa: E402


def _emit(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _connected_client() -> client.AdbClient:
    adb = client.AdbClient()
    adb.ensure_connected()
    return adb


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    adb = client.AdbClient()
    state = None
    error = None
    try:
        adb.ensure_connected(attempts=1)
        state = adb.device_state()
    except client.AdbError as exc:
        error = str(exc)
    return {
        "ok": state == "device",
        "target": adb.target,
        "state": state,
        "error": error,
        "adb": client.adb_binary_path(),
        "mobilerun": client.mobilerun_available(),
        "media_dir": str(client.media_dir()),
    }


def cmd_screenshot(args: argparse.Namespace) -> dict[str, Any]:
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        result = client.save_screenshot(adb, name=args.name, prefer_mobilerun=not args.adb_only)
    return {"ok": True, **result}


def cmd_downloads(args: argparse.Namespace) -> dict[str, Any]:
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        files = adb.list_files(args.remote_dir, args.limit)
    return {"ok": True, "remote_dir": args.remote_dir, "files": [f.as_dict() for f in files]}


def cmd_pull(args: argparse.Namespace) -> dict[str, Any]:
    remote = args.remote_path
    if "/" not in remote:
        remote = f"{args.remote_dir.rstrip('/')}/{remote}"
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        result = client.pull_to_media(adb, remote, name=args.name)
    return {"ok": True, **result}


def cmd_ui(args: argparse.Namespace) -> dict[str, Any]:
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        xml = adb.ui_dump()
    return {
        "ok": bool(xml),
        "fingerprint": checkpoint.screen_fingerprint(xml) if xml else None,
        "text": checkpoint.screen_text(xml),
    }


def cmd_checkpoint_create(args: argparse.Namespace) -> dict[str, Any]:
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        shot = client.save_screenshot(adb, name=None)
        xml = adb.ui_dump()
        data = checkpoint.create(
            app=args.app,
            summary=args.summary,
            ui_xml=xml,
            expected_text=args.expected_text,
            expected_total=args.expected_total,
            screenshot_path=str(shot["path"]),
            ttl_seconds=args.ttl,
        )
    return {
        "ok": True,
        "checkpoint": data,
        "screenshot": shot["directive"],
        "novnc_url": data["novnc_url"],
        "next": "Send summary, screenshot directive and noVNC link to the user, then end the run.",
    }


def cmd_checkpoint_show(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "checkpoint": checkpoint.get(args.action_id)}


def cmd_checkpoint_list(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "checkpoints": checkpoint.list_checkpoints()}


def cmd_checkpoint_confirm(args: argparse.Namespace) -> dict[str, Any]:
    with emulator_lock(args.lock_timeout):
        adb = _connected_client()
        xml = adb.ui_dump()
        data = checkpoint.confirm(args.action_id, xml)
    return {
        "ok": True,
        "checkpoint": data,
        "next": "Perform the final action now, then run checkpoint-executed with this action_id.",
    }


def cmd_checkpoint_executed(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "checkpoint": checkpoint.mark_executed(args.action_id)}


def cmd_checkpoint_cancel(args: argparse.Namespace) -> dict[str, Any]:
    return {"ok": True, "checkpoint": checkpoint.cancel(args.action_id)}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--lock-timeout", type=float, default=60.0, help="seconds to wait for the emulator lock")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="connect and report device state").set_defaults(func=cmd_status)

    shot = sub.add_parser("screenshot", help="save a screenshot and print its MEDIA directive")
    shot.add_argument("--name", help="optional file name")
    shot.add_argument("--adb-only", action="store_true", help="skip mobilerun and use adb screencap")
    shot.set_defaults(func=cmd_screenshot)

    downloads = sub.add_parser("downloads", help="list recent files on the device")
    downloads.add_argument("--remote-dir", default=client.DEFAULT_DOWNLOAD_DIR)
    downloads.add_argument("--limit", type=int, default=20)
    downloads.set_defaults(func=cmd_downloads)

    pull = sub.add_parser("pull", help="pull a device file and print its MEDIA/MEDIA_DOC directive")
    pull.add_argument("remote_path", help="absolute device path, or a file name inside --remote-dir")
    pull.add_argument("--remote-dir", default=client.DEFAULT_DOWNLOAD_DIR)
    pull.add_argument("--name", help="optional local file name")
    pull.set_defaults(func=cmd_pull)

    sub.add_parser("ui", help="dump UI text and fingerprint").set_defaults(func=cmd_ui)

    create = sub.add_parser("checkpoint-create", help="create a pending confirmation checkpoint")
    create.add_argument("--app", required=True)
    create.add_argument("--summary", required=True)
    create.add_argument("--expected-text")
    create.add_argument("--expected-total")
    create.add_argument("--ttl", type=int, default=checkpoint.DEFAULT_TTL_SECONDS)
    create.set_defaults(func=cmd_checkpoint_create)

    for name, func in (
        ("checkpoint-show", cmd_checkpoint_show),
        ("checkpoint-confirm", cmd_checkpoint_confirm),
        ("checkpoint-executed", cmd_checkpoint_executed),
        ("checkpoint-cancel", cmd_checkpoint_cancel),
    ):
        item = sub.add_parser(name)
        item.add_argument("action_id")
        item.set_defaults(func=func)

    sub.add_parser("checkpoint-list").set_defaults(func=cmd_checkpoint_list)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    func: Callable[[argparse.Namespace], dict[str, Any]] = args.func
    try:
        payload = func(args)
    except (client.AdbError, checkpoint.CheckpointError, EmulatorBusyError, ValueError) as exc:
        _emit({"ok": False, "error": str(exc), "error_type": type(exc).__name__})
        return 1
    _emit(payload)
    return 0 if payload.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
