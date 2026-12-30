"""Tests for mascot video stickers, Telegram sticker API, config, and worker hooks."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from worker.config import PROFILE_NAMES, ConfigError, Settings
from worker.mascot import MASCOT_STATES, STATE_EMOJI_MAP, MascotStickers, map_sticker_set
from worker.mission_engine import MissionNotification
from worker.mission_tools import MissionTelegramNotifier
from worker.missions import Mission
from worker.processor import MessageProcessor
from worker.profiles import ProfileRouter
from worker.telegram import TelegramClient, TelegramError
from worker.tests.conftest import BASE_ENV, make_payload, make_sqs_message

REPO_ROOT = Path(__file__).resolve().parents[3]


def _build_full_sticker_set() -> dict[str, Any]:
    return {
        "name": "example_mascot_pack",
        "title": "Example Mascot",
        "stickers": [
            {"file_id": f"fid-{state}", "emoji": STATE_EMOJI_MAP[state]}
            for state in MASCOT_STATES
        ],
    }


class FakeStickerTelegram:
    def __init__(
        self,
        *,
        sticker_set: dict[str, Any] | None = None,
        fail_get_set: bool = False,
        fail_send_sticker: bool = False,
        fail_delete: bool = False,
    ) -> None:
        self.sticker_set = sticker_set if sticker_set is not None else _build_full_sticker_set()
        self.fail_get_set = fail_get_set
        self.fail_send_sticker = fail_send_sticker
        self.fail_delete = fail_delete
        self.get_set_calls: list[str] = []
        self.sent_stickers: list[dict[str, Any]] = []
        self.deleted_messages: list[tuple[int, int]] = []
        self.sent_messages: list[dict[str, Any]] = []
        self.events: list[tuple[Any, ...]] = []
        self._next_id = 500
        self._lock = threading.Lock()

    def get_sticker_set(self, name: str) -> dict[str, Any]:
        with self._lock:
            self.get_set_calls.append(name)
            self.events.append(("getStickerSet", name))
        if self.fail_get_set:
            raise TelegramError("getStickerSet failed", status_code=500)
        return self.sticker_set

    def send_sticker(
        self,
        chat_id: int,
        sticker: str,
        *,
        message_thread_id: int | None = None,
        disable_notification: bool = True,
    ) -> int | None:
        if self.fail_send_sticker:
            raise TelegramError("sendSticker failed", status_code=500)
        with self._lock:
            self._next_id += 1
            msg_id = self._next_id
            self.sent_stickers.append(
                {
                    "chat_id": chat_id,
                    "sticker": sticker,
                    "message_thread_id": message_thread_id,
                    "disable_notification": disable_notification,
                    "message_id": msg_id,
                }
            )
            self.events.append(("sendSticker", chat_id, message_thread_id, sticker, msg_id))
        return msg_id

    def delete_message(self, chat_id: int, message_id: int) -> None:
        if self.fail_delete:
            raise TelegramError("deleteMessage failed", status_code=400)
        with self._lock:
            self.deleted_messages.append((chat_id, message_id))
            self.events.append(("deleteMessage", chat_id, message_id))

    def send_chat_action(
        self, chat_id: int, action: str = "typing", *, message_thread_id: int | None = None
    ) -> None:
        return None

    def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        message_thread_id: int | None = None,
        topic_label: str | None = None,
    ) -> int:
        with self._lock:
            self.sent_messages.append(
                {
                    "chat_id": chat_id,
                    "text": text,
                    "message_thread_id": message_thread_id,
                }
            )
            self.events.append(("sendMessage", chat_id, message_thread_id, text))
        return 1

    def send_formatted_message(
        self,
        chat_id: int,
        html_text: str,
        *,
        plain_fallback: str | None = None,
        message_thread_id: int | None = None,
        reply_markup: dict[str, Any] | None = None,
    ) -> int:
        return self.send_message(
            chat_id, html_text, message_thread_id=message_thread_id
        )


class FakeSqs:
    def __init__(self) -> None:
        self.deleted: list[str] = []
        self.visibility_calls: list[tuple[str, int]] = []

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        self.deleted.append(ReceiptHandle)

    def change_message_visibility(
        self, *, QueueUrl: str, ReceiptHandle: str, VisibilityTimeout: int
    ) -> None:
        self.visibility_calls.append((ReceiptHandle, VisibilityTimeout))


class FakeHermes:
    def __init__(
        self,
        *,
        reply: str = "ok",
        delay_seconds: float = 0.0,
        error: BaseException | None = None,
    ) -> None:
        self.reply = reply
        self.delay_seconds = delay_seconds
        self.error = error

    def chat(self, text: str, **kwargs: Any) -> str:
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        if self.error is not None:
            raise self.error
        return self.reply


# ── Sticker mapping & MascotStickers unit tests ──────────────────────────────


def test_map_sticker_set_prefers_emoji_even_when_reordered():
    stickers = [
        {"file_id": "fid-err", "emoji": STATE_EMOJI_MAP["error"]},
        {"file_id": "fid-think", "emoji": STATE_EMOJI_MAP["think"]},
        {"file_id": "fid-cel", "emoji": STATE_EMOJI_MAP["celebrate"]},
    ]
    mapped = map_sticker_set(stickers)
    assert mapped["error"] == "fid-err"
    assert mapped["think"] == "fid-think"
    assert mapped["celebrate"] == "fid-cel"


def test_map_sticker_set_falls_back_to_canonical_order_without_emojis():
    stickers = [{"file_id": f"pos-{i}"} for i in range(len(MASCOT_STATES))]
    mapped = map_sticker_set(stickers)
    assert mapped == {state: f"pos-{i}" for i, state in enumerate(MASCOT_STATES)}


def test_mascot_disabled_when_set_name_empty():
    tg = FakeStickerTelegram()
    mascot = MascotStickers(tg, sticker_set_name="")
    assert not mascot.enabled
    assert mascot.notify_error(100) is None
    assert mascot.notify_celebrate(100) is None
    with mascot.think_scope(100):
        pass
    assert tg.get_set_calls == []
    assert tg.sent_stickers == []


def test_mascot_caches_sticker_set_and_respects_cooldown():
    now = [100.0]
    tg = FakeStickerTelegram()
    mascot = MascotStickers(
        tg,
        sticker_set_name="example_mascot_pack",
        cooldown_seconds=30.0,
        clock=lambda: now[0],
    )

    first = mascot.notify_error(111, message_thread_id=7)
    assert first is not None
    assert tg.get_set_calls == ["example_mascot_pack"]
    assert tg.sent_stickers[-1]["sticker"] == "fid-error"
    assert tg.sent_stickers[-1]["message_thread_id"] == 7
    assert tg.sent_stickers[-1]["disable_notification"] is True

    # Suppressed within cooldown for same (chat, thread, state)
    now[0] = 110.0
    assert mascot.notify_error(111, message_thread_id=7) is None
    assert len(tg.sent_stickers) == 1

    # Different state or different thread is not blocked
    assert mascot.notify_celebrate(111, message_thread_id=7) is not None
    assert mascot.notify_error(111, message_thread_id=8) is not None
    assert len(tg.sent_stickers) == 3
    # getStickerSet was still called only once (cached)
    assert len(tg.get_set_calls) == 1

    # Once cooldown passes, same (chat, thread, state) sends again
    now[0] = 131.0
    assert mascot.notify_error(111, message_thread_id=7) is not None
    assert len(tg.sent_stickers) == 4


def test_mascot_resolution_failure_backs_off_then_retries():
    now = [10.0]
    tg = FakeStickerTelegram(fail_get_set=True)
    mascot = MascotStickers(
        tg,
        sticker_set_name="example_mascot_pack",
        resolve_retry_seconds=60.0,
        clock=lambda: now[0],
    )

    assert mascot.notify_error(111) is None
    assert len(tg.get_set_calls) == 1

    # Still inside backoff window -> does not hammer Telegram
    now[0] = 30.0
    assert mascot.notify_error(111) is None
    assert len(tg.get_set_calls) == 1

    # After backoff window -> retries and succeeds
    tg.fail_get_set = False
    now[0] = 75.0
    assert mascot.notify_error(111) is not None
    assert len(tg.get_set_calls) == 2


def test_think_scope_skips_fast_turn_and_deletes_on_slow_turn():
    tg = FakeStickerTelegram()
    mascot = MascotStickers(
        tg,
        sticker_set_name="example_mascot_pack",
        think_delay_seconds=0.05,
        cooldown_seconds=0.0,
    )

    # Fast turn: finishes well before 0.05s
    with mascot.think_scope(200, message_thread_id=9):
        pass
    assert tg.sent_stickers == []
    assert tg.deleted_messages == []

    # Slow turn: waits past 0.05s -> sends think sticker, deletes on exit
    with mascot.think_scope(200, message_thread_id=9):
        time.sleep(0.12)
    assert len(tg.sent_stickers) == 1
    assert tg.sent_stickers[0]["sticker"] == "fid-think"
    assert tg.sent_stickers[0]["message_thread_id"] == 9
    assert tg.sent_stickers[0]["disable_notification"] is True
    assert tg.deleted_messages == [(200, tg.sent_stickers[0]["message_id"])]


def test_think_scope_deletes_sticker_even_on_exception_and_swallows_delete_error():
    tg = FakeStickerTelegram(fail_delete=True)
    mascot = MascotStickers(
        tg,
        sticker_set_name="example_mascot_pack",
        think_delay_seconds=0.02,
        cooldown_seconds=0.0,
    )

    with pytest.raises(RuntimeError, match="boom"):
        with mascot.think_scope(300):
            time.sleep(0.08)
            raise RuntimeError("boom")
    assert len(tg.sent_stickers) == 1


# ── TelegramClient sticker methods ───────────────────────────────────────────


def test_telegram_client_sticker_and_delete_methods():
    recorded: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded.append(request)
        if request.url.path.endswith("/getStickerSet"):
            return httpx.Response(
                200,
                json={"ok": True, "result": _build_full_sticker_set()},
            )
        if request.url.path.endswith("/sendSticker"):
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": 777}},
            )
        if request.url.path.endswith("/deleteMessage"):
            return httpx.Response(200, json={"ok": True, "result": True})
        raise AssertionError(f"unexpected path: {request.url.path}")

    client = TelegramClient(
        "123:TEST-TOKEN",
        api_base="https://telegram.test",
        transport=httpx.MockTransport(handler),
        sleep=lambda _: None,
    )
    try:
        sset = client.get_sticker_set("example_mascot_pack")
        assert len(sset["stickers"]) == 9
        mid = client.send_sticker(
            42,
            "fid-think",
            message_thread_id=12,
            disable_notification=True,
        )
        assert mid == 777
        client.delete_message(42, 777)
    finally:
        client.close()

    assert [r.url.path.rsplit("/", 1)[-1] for r in recorded] == [
        "getStickerSet",
        "sendSticker",
        "deleteMessage",
    ]
    send_body = json.loads(recorded[1].content)
    assert send_body == {
        "chat_id": 42,
        "sticker": "fid-think",
        "disable_notification": True,
        "message_thread_id": 12,
    }
    del_body = json.loads(recorded[2].content)
    assert del_body == {"chat_id": 42, "message_id": 777}


# ── Config, .env.example, and docker-compose.yml ─────────────────────────────


def test_config_mascot_defaults_and_overrides():
    defaults = Settings.from_env(dict(BASE_ENV))
    assert defaults.mascot_sticker_set == ""
    assert defaults.mascot_think_delay_seconds == 8.0
    assert defaults.mascot_cooldown_seconds == 30.0

    env = dict(BASE_ENV)
    env.update(
        {
            "MASCOT_STICKER_SET": "example_mascot_pack",
            "MASCOT_THINK_DELAY_SECONDS": "5.5",
            "MASCOT_COOLDOWN_SECONDS": "45",
        }
    )
    custom = Settings.from_env(env)
    assert custom.mascot_sticker_set == "example_mascot_pack"
    assert custom.mascot_think_delay_seconds == 5.5
    assert custom.mascot_cooldown_seconds == 45.0

    bad_env = dict(BASE_ENV)
    bad_env["MASCOT_THINK_DELAY_SECONDS"] = "-1"
    with pytest.raises(ConfigError, match="MASCOT_THINK_DELAY_SECONDS"):
        Settings.from_env(bad_env)

    bad_env2 = dict(BASE_ENV)
    bad_env2["MASCOT_COOLDOWN_SECONDS"] = "-5"
    with pytest.raises(ConfigError, match="MASCOT_COOLDOWN_SECONDS"):
        Settings.from_env(bad_env2)


def test_compose_and_env_example_expose_mascot_vars_disabled_by_default():
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for var in (
        "MASCOT_STICKER_SET",
        "MASCOT_THINK_DELAY_SECONDS",
        "MASCOT_COOLDOWN_SECONDS",
    ):
        assert var in compose
        assert var in env_example
    assert "MASCOT_STICKER_SET: ${MASCOT_STICKER_SET:-}" in compose
    assert "MASCOT_STICKER_SET=" in env_example


# ── Worker hook integration tests ────────────────────────────────────────────


def test_processor_sends_and_deletes_think_sticker_on_slow_turn(settings: Settings):
    tg = FakeStickerTelegram()
    sqs = FakeSqs()
    hermes = FakeHermes(reply="final answer", delay_seconds=0.12)
    router = ProfileRouter({p: hermes for p in PROFILE_NAMES})
    settings = replace(
        settings,
        mascot_sticker_set="example_mascot_pack",
        mascot_think_delay_seconds=0.03,
        mascot_cooldown_seconds=0.0,
    )
    processor = MessageProcessor(settings, sqs, tg, router)
    payload = make_payload(
        text="take your time",
        chat_id=1234,
        message_thread_id=55,
    )
    outcome = processor.handle_message(make_sqs_message(payload))

    assert outcome == "replied"
    assert [m["text"] for m in tg.sent_messages] == ["final answer"]
    assert len(tg.sent_stickers) == 1
    assert tg.sent_stickers[0]["sticker"] == "fid-think"
    assert tg.sent_stickers[0]["message_thread_id"] == 55
    # Think sticker was sent before reply and deleted after reply
    event_kinds = [e[0] for e in tg.events]
    assert event_kinds.index("sendSticker") < event_kinds.index("sendMessage")
    assert event_kinds.index("sendMessage") < event_kinds.index("deleteMessage")


def test_processor_sticker_failure_never_breaks_reply(settings: Settings):
    tg = FakeStickerTelegram(fail_send_sticker=True)
    sqs = FakeSqs()
    hermes = FakeHermes(reply="still delivered", delay_seconds=0.08)
    router = ProfileRouter({p: hermes for p in PROFILE_NAMES})
    settings = replace(
        settings,
        mascot_sticker_set="example_mascot_pack",
        mascot_think_delay_seconds=0.02,
        mascot_cooldown_seconds=0.0,
    )
    processor = MessageProcessor(settings, sqs, tg, router)
    outcome = processor.handle_message(make_sqs_message(make_payload(text="hi")))

    assert outcome == "replied"
    assert [m["text"] for m in tg.sent_messages] == ["still delivered"]


def test_processor_sends_error_sticker_only_on_final_failure(settings: Settings):
    tg = FakeStickerTelegram()
    sqs = FakeSqs()
    hermes = FakeHermes(error=RuntimeError("hermes down"))
    router = ProfileRouter({p: hermes for p in PROFILE_NAMES})
    settings = replace(
        settings,
        max_message_attempts=2,
        mascot_sticker_set="example_mascot_pack",
        mascot_think_delay_seconds=10.0,
        mascot_cooldown_seconds=0.0,
    )
    processor = MessageProcessor(settings, sqs, tg, router)
    payload = make_payload(text="fail me", chat_id=9001, message_thread_id=33)

    # Attempt 1 -> retry_scheduled, no error sticker yet
    assert processor.handle_message(make_sqs_message(payload, message_id="m1", receive_count=1)) == "retry_scheduled"
    assert tg.sent_stickers == []

    # Attempt 2 -> poison_pill, sends error reply and error sticker
    assert processor.handle_message(make_sqs_message(payload, message_id="m1", receive_count=2)) == "poison_pill"
    assert len(tg.sent_stickers) == 1
    assert tg.sent_stickers[0]["sticker"] == "fid-error"
    assert tg.sent_stickers[0]["chat_id"] == 9001
    assert tg.sent_stickers[0]["message_thread_id"] == 33
    assert tg.sent_stickers[0]["disable_notification"] is True


def _make_mission(*, close_reason: str | None) -> Mission:
    return Mission(
        mission_id="msn_test_1",
        profile="admin",
        channel="whatsapp",
        target_chat_id="5511000000000@s.whatsapp.net",
        target_label="Test Store",
        objective="Confirm availability",
        allowed_facts=(),
        done_criteria="Store confirms item is in stock",
        mode="autonomous",
        status="closed",
        origin_chat_id=7777,
        origin_thread_id=88,
        close_reason=close_reason,
    )


def test_mission_notifier_celebrates_only_on_goal_met():
    tg = FakeStickerTelegram()
    mascot = MascotStickers(
        tg,
        sticker_set_name="example_mascot_pack",
        cooldown_seconds=0.0,
    )
    notifier = MissionTelegramNotifier(tg, mascot=mascot)

    # Non-goal-met close does not celebrate
    notifier(
        MissionNotification(
            event="closed",
            mission=_make_mission(close_reason="declined"),
        )
    )
    assert tg.sent_stickers == []

    # Goal met close celebrates in the originating chat and topic
    notifier(
        MissionNotification(
            event="closed",
            mission=_make_mission(close_reason="goal_met"),
        )
    )
    assert len(tg.sent_stickers) == 1
    assert tg.sent_stickers[0]["sticker"] == "fid-celebrate"
    assert tg.sent_stickers[0]["chat_id"] == 7777
    assert tg.sent_stickers[0]["message_thread_id"] == 88

    # Group completed celebrates when any member met its goal
    notifier(
        MissionNotification(
            event="group_completed",
            mission=_make_mission(close_reason="declined"),
            group_members=(
                _make_mission(close_reason="declined"),
                _make_mission(close_reason="goal_met"),
            ),
        )
    )
    assert len(tg.sent_stickers) == 2
    assert tg.sent_stickers[1]["sticker"] == "fid-celebrate"
