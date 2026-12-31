
import importlib.util, json, os, tempfile, time, threading

tmp = tempfile.mkdtemp(prefix="harpies_test_")
list_path = os.path.join(tmp, "list.json")
with open(list_path, "w", encoding="utf-8") as f:
    json.dump({
        "members": [
            {"name": "Contact A", "numbers": ["15550000001", "15550000002"]},
            {"name": "Contact B", "numbers": ["15550000003"]},
        ]
    }, f)

os.environ["HARPIES_DATA"] = tmp
os.environ["HARPIES_TG_CHAT"] = "-1001000000001"
os.environ["HARPIES_TG_THREAD"] = "77"
os.environ["HARPIES_TG_TOKEN"] = "000:dummy"
os.environ["HARPIES_WORKER_WEBHOOK_URL"] = "http://worker:8787/webhooks/contact-notices"
os.environ["HARPIES_WORKER_WEBHOOK_SECRET"] = "test-secret-123"
os.environ["HARPIES_NOTIFY_DELAY_MINUTES"] = "45"

spec = importlib.util.spec_from_file_location("watcher", os.path.join(os.path.dirname(os.path.abspath(__file__)), "watcher.py"))
w = importlib.util.module_from_spec(spec)
spec.loader.exec_module(w)

assert w.load_list() is True
assert w.member_target_chat_id("Contact A") == "15550000001@c.us"
assert w.member_target_chat_id("Contact B") == "15550000003@c.us"

# Mock urlopen to capture webhook calls
calls = []
should_fail = [False]
class FakeResp:
    status = 200
    def __enter__(self): return self
    def __exit__(self, *a): pass
    def read(self): return b'{"status":"ok","notice_id":"cn_test"}'

def fake_urlopen(req, timeout=30):
    calls.append({
        "url": req.full_url,
        "headers": {k.lower(): v for k, v in req.header_items()},
        "body": json.loads(req.data.decode("utf-8")),
    })
    if should_fail[0]:
        raise w.urllib.error.HTTPError(req.full_url, 502, "Bad Gateway", {}, None)
    return FakeResp()

w.urllib.request.urlopen = fake_urlopen

# 1. Test flush_buffer failure keeps buffer and increments tries
should_fail[0] = True
buf = {
    "items": [
        {"mid": "m1", "ts": 1700000000, "kind": "text", "caption": "Oi", "transcript": "", "media_state": "ok", "pending_ok": True},
        {"mid": "m2", "ts": 1700000060, "kind": "audio", "caption": "", "transcript": "tudo bem?", "media_state": "ok", "pending_ok": True},
    ],
    "first_ts": 1700000000,
    "last_ts": 1700000060,
}
w.STATE["buffers"]["Contact A"] = buf
w.flush_buffer("Contact A", buf)
assert "Contact A" in w.STATE["buffers"]
assert w.STATE["buffers"]["Contact A"]["tries"] == 1
assert "Contact A" not in w.STATE["pending"]

# 2. Test flush_buffer success posts exact payload and opens pending
should_fail[0] = False
w.flush_buffer("Contact A", w.STATE["buffers"]["Contact A"])
assert "Contact A" not in w.STATE["buffers"]
assert "Contact A" in w.STATE["pending"]
last_call = calls[-1]
assert last_call["url"] == "http://worker:8787/webhooks/contact-notices"
assert last_call["headers"]["x-contact-notice-webhook-secret"] == "test-secret-123"
b = last_call["body"]
assert b["event"] == "notice"
assert b["profile"] == "admin"
assert b["telegram_chat_id"] == -1001000000001
assert b["telegram_thread_id"] == 77
assert b["contact_label"] == "Contact A"
assert b["channel"] == "whatsapp"
assert b["target_chat_id"] == "15550000001@c.us"
assert b["notice_text"].startswith("🦅 Contact A · ")
assert "Oi" in b["received_text"] and "🎧 áudio: tudo bem?" in b["received_text"]
assert not b["received_text"].startswith("🦅 ")
assert b["idempotency_key"] == "harpies:notice:Contact A:m1:m2"
# Verify idempotency key was identical between failed attempt and retry
assert calls[-2]["body"]["idempotency_key"] == b["idempotency_key"]

# 3. Test reminder goes through webhook with same target_chat_id
w.STATE["pending"]["Contact A"]["created_at"] = time.time() - 5 * 3600
w.check_reminders(time.time())
assert w.STATE["pending"]["Contact A"]["reminded"] is True
rem_call = calls[-1]["body"]
assert rem_call["event"] == "notice"
assert rem_call["target_chat_id"] == "15550000001@c.us"
assert rem_call["notice_text"].startswith("⏰ 4h sem resposta: Contact A")
assert rem_call["idempotency_key"].startswith("harpies:reminder:Contact A:")

# 4. Test fromMe fires owner_answered with identical target_chat_id and closes pending
prev_len = len(calls)
w.ingest({"id": "me1", "fromMe": True, "to": "15550000002@c.us", "timestamp": time.time()})
time.sleep(0.2)
assert "Contact A" not in w.STATE["pending"]
assert len(calls) == prev_len + 1
oa = calls[-1]["body"]
assert oa == {"event": "owner_answered", "profile": "admin", "channel": "whatsapp", "target_chat_id": "15550000001@c.us"}

# 5. Test fallback to tg_send when WORKER_WEBHOOK_URL is empty
w.WORKER_WEBHOOK_URL = ""
tg_sent = []
w.tg_send = lambda t: (tg_sent.append(t) or True)
assert w.send_notice("Contact A", "fallback text", "fallback text", "k1") is True
assert tg_sent == ["fallback text"]

# 6. Verify 45-min delay preserved
assert w.NOTIFY_DELAY_MIN == 45.0
assert w.NOTIFY_DELAY == 2700.0

print("ALL UNIT TESTS PASSED! Total webhook calls verified:", len(calls))
