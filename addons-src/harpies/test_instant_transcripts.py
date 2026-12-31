"""Tests for instant Harpies audio/video transcripts.

Run: python3 -m pytest addons-src/harpies
"""
import importlib.util
import json
import os
import tempfile
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
CHAT = -1001000000001
THREAD = 77


def load_watcher(monkeypatch, instant=None):
    tmp = tempfile.mkdtemp(prefix="harpies_instant_test_")
    with open(os.path.join(tmp, "list.json"), "w", encoding="utf-8") as f:
        json.dump({"members": [{"name": "Contact A", "numbers": ["15550000001"]}]}, f)
    monkeypatch.setenv("HARPIES_DATA", tmp)
    monkeypatch.setenv("HARPIES_TG_CHAT", str(CHAT))
    monkeypatch.setenv("HARPIES_TG_THREAD", str(THREAD))
    monkeypatch.setenv("HARPIES_TG_TOKEN", "000:dummy")
    monkeypatch.setenv("HARPIES_WORKER_WEBHOOK_URL", "http://worker:8787/webhooks/contact-notices")
    monkeypatch.setenv("HARPIES_WORKER_WEBHOOK_SECRET", "test-secret")
    monkeypatch.setenv("HARPIES_NOTIFY_DELAY_MINUTES", "45")
    if instant is None:
        monkeypatch.delenv("HARPIES_INSTANT_TRANSCRIPTS", raising=False)
    else:
        monkeypatch.setenv("HARPIES_INSTANT_TRANSCRIPTS", instant)
    spec = importlib.util.spec_from_file_location("harpies_watcher_under_test", os.path.join(HERE, "watcher.py"))
    w = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(w)
    assert w.load_list() is True
    w.STATE.update({"watermark": 0.0, "seen": [], "pending": {}, "buffers": {}})
    w.SEEN_SET = set()
    w.calls = []
    w.fail = {"on": False}
    w.transcripts = {}

    class FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b'{"status":"ok"}'

    def fake_urlopen(req, timeout=30):
        w.calls.append(json.loads(req.data.decode("utf-8")))
        if w.fail["on"]:
            raise w.urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
        return FakeResp()

    monkeypatch.setattr(w.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(w, "fetch_transcripts", lambda: dict(w.transcripts))
    w.tg_direct = []
    monkeypatch.setattr(w, "tg_send", lambda t: (w.tg_direct.append(t) or True))
    return w


def audio_event(mid, ts, kind="audio"):
    key = "audioMessage" if kind == "audio" else "videoMessage"
    return {
        "id": mid,
        "from": "15550000001@c.us",
        "timestamp": ts,
        "fromMe": False,
        "_data": {"message": {key: {}}},
    }


def infos(w):
    return [c for c in w.calls if c.get("event") == "info"]


def notices(w):
    return [c for c in w.calls if c.get("event") == "notice"]


def age_buffer(w, seconds):
    buf = w.STATE["buffers"]["Contact A"]
    buf["first_ts"] -= seconds
    buf["last_ts"] -= seconds
    for it in buf["items"]:
        it["ts"] -= seconds


def test_default_toggle_is_on(monkeypatch):
    w = load_watcher(monkeypatch)
    assert w.INSTANT_TRANSCRIPTS is True


@pytest.mark.parametrize("value", ["false", "0", "off", "no", "FALSE"])
def test_toggle_off_values(monkeypatch, value):
    w = load_watcher(monkeypatch, instant=value)
    assert w.INSTANT_TRANSCRIPTS is False


def test_instant_post_when_transcript_ready_and_no_duplicate_later(monkeypatch):
    w = load_watcher(monkeypatch)
    now = time.time()
    w.ingest(audio_event("a1", now))
    w.tick()
    assert infos(w) == []  # transcript not ready yet

    w.transcripts["a1"] = "oi, tudo bem?"
    w.tick()
    posted = infos(w)
    assert len(posted) == 1
    body = posted[0]
    assert body["telegram_chat_id"] == CHAT and body["telegram_thread_id"] == THREAD
    assert body["contact_label"] == "Contact A"
    assert body["target_chat_id"] == "15550000001@c.us"
    assert body["notice_text"].startswith("\U0001f3a7 Contact A \u00b7 ")
    assert body["notice_text"].endswith(": oi, tudo bem?")
    assert body["idempotency_key"] == "harpies:transcript:a1"
    assert notices(w) == []  # delayed notice not due yet

    w.tick()
    assert len(infos(w)) == 1  # not posted twice

    age_buffer(w, 46 * 60)
    w.tick()
    late = notices(w)
    assert len(late) == 1
    assert "\U0001f3a7 \u00e1udio (transcri\u00e7\u00e3o j\u00e1 enviada)" in late[0]["notice_text"]
    assert "oi, tudo bem?" not in late[0]["notice_text"]
    assert "oi, tudo bem?" not in late[0]["received_text"]
    assert "Contact A" in w.STATE["pending"]
    assert "j\u00e1 enviada" in w.STATE["pending"]["Contact A"]["last_text"]


def test_video_uses_video_icon(monkeypatch):
    w = load_watcher(monkeypatch)
    w.ingest(audio_event("v1", time.time(), kind="video"))
    w.transcripts["v1"] = "olha isso"
    w.tick()
    assert infos(w)[0]["notice_text"].startswith("\U0001f3ac Contact A \u00b7 ")


def test_toggle_off_keeps_old_behavior(monkeypatch):
    w = load_watcher(monkeypatch, instant="false")
    w.ingest(audio_event("a1", time.time()))
    w.transcripts["a1"] = "mensagem de voz"
    w.tick()
    assert infos(w) == []
    age_buffer(w, 46 * 60)
    w.tick()
    assert infos(w) == []
    assert len(notices(w)) == 1
    assert "\U0001f3a7 \u00e1udio: mensagem de voz" in notices(w)[0]["notice_text"]


def test_failed_transcription_posts_nothing_instantly(monkeypatch):
    w = load_watcher(monkeypatch)
    w.ingest(audio_event("a1", time.time()))
    buf = w.STATE["buffers"]["Contact A"]
    buf["items"][0]["deadline"] = time.time() - 1
    w.tick()
    assert infos(w) == []
    assert buf["items"][0]["media_state"] == "none"
    age_buffer(w, 46 * 60)
    w.tick()
    assert infos(w) == []
    assert "\U0001f3a7 \u00e1udio (sem transcri\u00e7\u00e3o)" in notices(w)[0]["notice_text"]


def test_owner_reply_discards_delayed_notice_but_keeps_instant(monkeypatch):
    w = load_watcher(monkeypatch)
    w.ingest(audio_event("a1", time.time()))
    w.transcripts["a1"] = "me liga depois"
    w.tick()
    assert len(infos(w)) == 1
    w.ingest({"id": "me1", "fromMe": True, "to": "15550000001@c.us", "timestamp": time.time()})
    assert "Contact A" not in w.STATE["buffers"]
    age_now = time.time() + 46 * 60
    monkeypatch.setattr(w.time, "time", lambda: age_now)
    w.tick()
    assert notices(w) == []
    assert len(infos(w)) == 1
    assert any(c.get("event") == "owner_answered" for c in w.calls)


def test_instant_delivery_failure_retries_and_delayed_notice_keeps_text(monkeypatch):
    w = load_watcher(monkeypatch)
    w.ingest(audio_event("a1", time.time()))
    w.transcripts["a1"] = "texto do audio"
    w.fail["on"] = True
    w.tick()
    item = w.STATE["buffers"]["Contact A"]["items"][0]
    assert not item.get("instant_posted")
    assert item["instant_tries"] == 1
    age_buffer(w, 46 * 60)
    w.tick()
    # instant post still failing: the delayed notice carries the transcript itself
    assert len(notices(w)) == 1
    assert "texto do audio" in notices(w)[0]["notice_text"]


def test_instant_falls_back_to_direct_telegram_without_webhook(monkeypatch):
    w = load_watcher(monkeypatch)
    w.WORKER_WEBHOOK_URL = ""
    w.ingest(audio_event("a1", time.time()))
    w.transcripts["a1"] = "oi"
    w.tick()
    assert len(w.tg_direct) == 1
    assert w.tg_direct[0].startswith("\U0001f3a7 Contact A \u00b7 ")
