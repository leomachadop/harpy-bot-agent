#!/usr/bin/env python3
"""Monitor deterministico dos Harpies (contatos da etiqueta 🦅 Harpies).

Recebe os eventos message.any repassados pela ponte (harpy-whisper-bridge),
filtra somente conversas privadas dos membros gravados em /data/list.json,
junta mensagens seguidas da mesma pessoa, usa as transcricoes que a ponte ja
faz, avisa no topico do Telegram e controla as pendencias de resposta.

Nunca envia mensagem no WhatsApp. Nao usa LLM. Somente biblioteca padrao.
"""
import hmac
import json
import os
import queue
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("HARPIES_PORT", "8080"))
DATA_DIR = os.environ.get("HARPIES_DATA", "/data")
LIST_FILE = os.path.join(DATA_DIR, "list.json")
STATE_FILE = os.path.join(DATA_DIR, "state.json")
TG_CHAT = str(os.environ.get("HARPIES_TG_CHAT", "")).strip()
TG_THREAD = str(os.environ.get("HARPIES_TG_THREAD", "")).strip()
TG_TOKEN = os.environ.get("HARPIES_TG_TOKEN", "").strip()
TG_API = os.environ.get("HARPIES_TG_API", "https://api.telegram.org").rstrip("/")
HOOK_SECRET = os.environ.get("HARPIES_HOOK_SECRET", "").strip()
WAHA_URL = os.environ.get("HARPIES_WAHA_URL", "http://harpy-waha:3000").rstrip("/")
WAHA_KEY = os.environ.get("HARPIES_WAHA_KEY", "").strip()
BRIDGE_URL = os.environ.get("HARPIES_BRIDGE_URL", "http://harpy-whisper-bridge:8080").rstrip("/")
WORKER_WEBHOOK_URL = os.environ.get("HARPIES_WORKER_WEBHOOK_URL", "").strip()
WORKER_WEBHOOK_SECRET = os.environ.get("HARPIES_WORKER_WEBHOOK_SECRET", "").strip()
WORKER_PROFILE = os.environ.get("HARPIES_WORKER_PROFILE", "admin").strip() or "admin"
TZ = timezone(timedelta(hours=float(os.environ.get("HARPIES_TZ_OFFSET", "-3"))))
AGG_IDLE = float(os.environ.get("HARPIES_AGG_IDLE_SECONDS", "45"))
AGG_MAX = float(os.environ.get("HARPIES_AGG_MAX_SECONDS", "180"))
MEDIA_WAIT = float(os.environ.get("HARPIES_MEDIA_WAIT_SECONDS", "240"))
REMIND_HOURS = float(os.environ.get("HARPIES_REMIND_HOURS", "4"))
RETRY_GAP = float(os.environ.get("HARPIES_TG_RETRY_SECONDS", "30"))
SYNC_SETTLE = float(os.environ.get("HARPIES_SYNC_SETTLE_SECONDS", "20"))
TICK = float(os.environ.get("HARPIES_TICK_SECONDS", "5"))
# espera antes de avisar, contada da primeira mensagem sem resposta (0 = na hora)
NOTIFY_DELAY_MIN = max(0.0, float(os.environ.get("HARPIES_NOTIFY_DELAY_MINUTES", "45")))
NOTIFY_DELAY = NOTIFY_DELAY_MIN * 60.0


def env_flag(name, default=True):
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() not in ("0", "false", "no", "off")


# posta a transcricao de cada audio/video assim que ela fica pronta (padrao: ligado)
INSTANT_TRANSCRIPTS = env_flag("HARPIES_INSTANT_TRANSCRIPTS", True)
SEEN_MAX = 4000

LOCK = threading.RLock()
STATE = {"watermark": 0.0, "seen": [], "pending": {}, "buffers": {}, "started_at": 0.0}
SEEN_SET = set()
MEMBERS = []
INDEX = {}
MEMBER_TARGETS = {}
LID_CACHE = {}
_LID_LOCK = threading.Lock()
_LIST_MTIME = 0.0
Q = queue.Queue()


def log(msg):
    print(f"[{time.strftime('%Y-%m-%dT%H:%M:%S')}] {msg}", flush=True)


# --- utilidades ------------------------------------------------------------

def digits(s):
    return re.sub(r"\D", "", str(s or ""))


def br_variants(num):
    """Formas com e sem o nono digito de numeros brasileiros."""
    n = digits(num)
    out = {n}
    if n.startswith("55"):
        ddd, rest = n[2:4], n[4:]
        if len(rest) == 9 and rest[0] == "9":
            out.add("55" + ddd + rest[1:])
        elif len(rest) == 8:
            out.add("55" + ddd + "9" + rest)
    return out


def jid_digits(jid):
    j = str(jid or "")
    for suf in ("@c.us", "@s.whatsapp.net"):
        if j.endswith(suf):
            return digits(j[: -len(suf)])
    return ""


def local_dt(ts):
    return datetime.fromtimestamp(float(ts), TZ)


def fmt_when(items):
    first = local_dt(items[0]["ts"])
    last = local_dt(items[-1]["ts"])
    today = local_dt(time.time()).date()
    def one(d):
        return d.strftime("%H:%M") if d.date() == today else d.strftime("%d/%m %H:%M")
    a, b = one(first), one(last)
    return a if a == b else f"{a}–{b}"


# --- estado ----------------------------------------------------------------

def save_state():
    with LOCK:
        STATE["seen"] = STATE["seen"][-SEEN_MAX:]
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(STATE, f, ensure_ascii=False)
        os.replace(tmp, STATE_FILE)


def init_state():
    global SEEN_SET
    first = not os.path.exists(STATE_FILE)
    if first:
        STATE.update({"watermark": time.time(), "seen": [], "pending": {}, "buffers": {}, "started_at": time.time()})
        SEEN_SET = set()
        save_state()
        log("primeira execucao: comecando a contar de agora, sem mensagens antigas")
        return True
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            STATE.update(loaded)
    except Exception as e:
        log(f"estado ilegivel ({type(e).__name__}), comecando do zero")
        STATE.update({"watermark": time.time(), "seen": [], "pending": {}, "buffers": {}, "started_at": time.time()})
        save_state()
    STATE.setdefault("pending", {})
    STATE.setdefault("buffers", {})
    STATE.setdefault("seen", [])
    SEEN_SET = set(STATE["seen"])
    log(f"estado carregado watermark={int(STATE.get('watermark') or 0)} pendentes={len(STATE['pending'])} buffers={len(STATE['buffers'])}")
    return False


# --- lista gravada ---------------------------------------------------------

def load_list():
    global MEMBERS, INDEX, MEMBER_TARGETS, _LIST_MTIME
    try:
        with open(LIST_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        log("lista ainda nao gravada (rode a sincronizacao)")
        return False
    except Exception as e:
        log(f"lista ilegivel: {type(e).__name__}")
        return False
    members = data.get("members") or []
    idx = {}
    targets = {}
    for m in members:
        name = m.get("name") or ""
        if not name:
            continue
        for num in m.get("numbers") or []:
            d = digits(num)
            if d and name not in targets:
                targets[name] = f"{d}@c.us"
            for v in br_variants(num):
                idx[v] = name
    with LOCK:
        MEMBERS = members
        INDEX = idx
        MEMBER_TARGETS = targets
        try:
            _LIST_MTIME = os.path.getmtime(LIST_FILE)
        except Exception:
            _LIST_MTIME = 0.0
    log(f"lista carregada: {len(members)} pessoas, {len(idx)} formas de numero")
    return True


def reload_list_if_changed():
    try:
        mt = os.path.getmtime(LIST_FILE)
    except Exception:
        return
    if mt and mt != _LIST_MTIME:
        log("lista mudou no disco, recarregando")
        load_list()


# --- WAHA ------------------------------------------------------------------

def waha_get(path, timeout=15):
    req = urllib.request.Request(
        WAHA_URL + path,
        headers={"X-Api-Key": WAHA_KEY, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace") or "null")


def resolve_lid(lid):
    if not lid or not str(lid).endswith("@lid"):
        return ""
    with _LID_LOCK:
        cached = LID_CACHE.get(lid)
    if cached:
        return cached
    try:
        data = waha_get("/api/default/lids/" + urllib.parse.quote(lid, safe=""), timeout=8)
    except urllib.error.HTTPError as e:
        log(f"lid lookup falhou lid de {len(str(lid))} chars status={e.code}")
        return ""
    except Exception as e:
        log(f"lid lookup falhou erro={type(e).__name__}")
        return ""
    pn = str((data or {}).get("pn") or "").strip() if isinstance(data, dict) else ""
    if pn.isdigit():
        pn = pn + "@c.us"
    if pn.endswith("@c.us") or pn.endswith("@s.whatsapp.net"):
        with _LID_LOCK:
            LID_CACHE[lid] = pn
        return pn
    return ""


def chat_numbers(p):
    """Numeros candidatos do chat, lids encontrados e se e grupo."""
    key = ((p.get("_data") or {}).get("key") or {})
    raws = [p.get("from"), p.get("to"), key.get("remoteJid"), key.get("remoteJidAlt")]
    nums, lids = [], []
    is_group = False
    for raw in raws:
        j = str(raw or "").strip()
        if not j:
            continue
        if j.endswith("@g.us") or j.endswith("@broadcast") or j.startswith("status@"):
            is_group = True
            continue
        d = jid_digits(j)
        if d:
            if d not in nums:
                nums.append(d)
        elif j.endswith("@lid") and j not in lids:
            lids.append(j)
    return nums, lids, is_group


def find_member(p):
    nums, lids, is_group = chat_numbers(p)
    if is_group:
        return None
    with LOCK:
        index = dict(INDEX)
    for d in nums:
        for v in br_variants(d):
            if v in index:
                return index[v]
    for lid in lids:
        pn = resolve_lid(lid)
        if pn:
            d = digits(pn.split("@")[0])
            for v in br_variants(d):
                if v in index:
                    return index[v]
    return None


def normalize_ts(v):
    try:
        ts = float(v)
    except (TypeError, ValueError):
        return time.time()
    if ts > 1e11:  # milissegundos
        ts = ts / 1000.0
    if ts <= 0:
        return time.time()
    return ts


# --- classificacao da mensagem ---------------------------------------------

def unwrap(msg):
    cur = msg if isinstance(msg, dict) else {}
    for _ in range(3):
        nxt = None
        for w in ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "documentWithCaptionMessage", "editedMessage"):
            inner = cur.get(w)
            if isinstance(inner, dict) and isinstance(inner.get("message"), dict):
                nxt = inner["message"]
                break
        if nxt is None:
            break
        cur = nxt
    return cur


def classify(p):
    """(kind, caption, pending_ok) ou None quando deve ser ignorado."""
    data = p.get("_data") or {}
    raw_msg = data.get("message")
    msg = unwrap(raw_msg) if isinstance(raw_msg, dict) else {}
    keys = set(msg.keys())
    body = str(p.get("body") or "").strip()
    if "reactionMessage" in keys:
        return None
    if "protocolMessage" in keys:
        return None
    if str(p.get("type") or "").lower() in ("system", "reaction", "e2e_notification"):
        return None
    if "stickerMessage" in keys:
        return ("sticker", "", False)
    if "audioMessage" in keys:
        return ("audio", body, True)
    if "videoMessage" in keys:
        cap = (msg.get("videoMessage") or {}).get("caption") or body
        return ("video", str(cap or "").strip(), True)
    if "imageMessage" in keys:
        cap = (msg.get("imageMessage") or {}).get("caption") or body
        return ("image", str(cap or "").strip(), True)
    if "documentMessage" in keys:
        dm = msg.get("documentMessage") or {}
        name = str(dm.get("fileName") or "").strip()
        cap = str(dm.get("caption") or body or "").strip()
        label = "arquivo"
        if name:
            label = f"arquivo {name}"
        if cap:
            label += f": {cap}"
        return ("document", label, True)
    if "locationMessage" in keys or "liveLocationMessage" in keys:
        return ("location", "", True)
    if "contactMessage" in keys or "contactsArrayMessage" in keys or p.get("vCards"):
        return ("contact", "", True)
    if body:
        return ("text", body, True)
    return None


# --- telegram --------------------------------------------------------------

def tg_send(text):
    if not TG_TOKEN or not TG_CHAT:
        log("aviso: telegram sem token/chat configurado")
        return False
    payload = {"chat_id": TG_CHAT, "text": text[:4000], "disable_web_page_preview": True}
    if TG_THREAD:
        try:
            payload["message_thread_id"] = int(TG_THREAD)
        except ValueError:
            pass
    req = urllib.request.Request(
        f"{TG_API}/bot{TG_TOKEN}/sendMessage",
        data=json.dumps(payload).encode("utf-8"),
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            ok = json.loads(r.read().decode("utf-8", "replace") or "{}").get("ok")
        return bool(ok)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        log(f"telegram recusou status={e.code} {detail}")
        return False
    except Exception as e:
        log(f"telegram falhou erro={type(e).__name__}")
        return False


def member_target_chat_id(member):
    with LOCK:
        return MEMBER_TARGETS.get(member, "")


def worker_post(payload, timeout=30):
    if not WORKER_WEBHOOK_URL:
        return False
    headers = {"content-type": "application/json"}
    if WORKER_WEBHOOK_SECRET:
        headers["X-Contact-Notice-Webhook-Secret"] = WORKER_WEBHOOK_SECRET
    req = urllib.request.Request(
        WORKER_WEBHOOK_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200 <= getattr(r, "status", 200) < 300
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        log(f"worker webhook recusou status={e.code} {detail}")
        return False
    except Exception as e:
        log(f"worker webhook falhou erro={type(e).__name__}")
        return False


def send_notice(member, notice_text, received_text="", idempotency_key=""):
    if not WORKER_WEBHOOK_URL:
        return tg_send(notice_text)
    target = member_target_chat_id(member)
    if not target or not TG_CHAT or not TG_THREAD:
        return tg_send(notice_text)
    try:
        chat_id = int(TG_CHAT)
        thread_id = int(TG_THREAD)
    except ValueError:
        return tg_send(notice_text)
    payload = {
        "event": "notice",
        "profile": WORKER_PROFILE,
        "telegram_chat_id": chat_id,
        "telegram_thread_id": thread_id,
        "contact_label": member,
        "channel": "whatsapp",
        "target_chat_id": target,
        "notice_text": notice_text[:4000],
        "received_text": (received_text or notice_text)[:4000],
    }
    if idempotency_key:
        payload["idempotency_key"] = str(idempotency_key)[:256]
    return worker_post(payload, timeout=30)


def send_info(member, text, idempotency_key=""):
    """Post informativo (sem rascunho de resposta) pelo webhook do worker."""
    if not WORKER_WEBHOOK_URL:
        return tg_send(text)
    target = member_target_chat_id(member)
    if not target or not TG_CHAT or not TG_THREAD:
        return tg_send(text)
    try:
        chat_id = int(TG_CHAT)
        thread_id = int(TG_THREAD)
    except ValueError:
        return tg_send(text)
    payload = {
        "event": "info",
        "profile": WORKER_PROFILE,
        "telegram_chat_id": chat_id,
        "telegram_thread_id": thread_id,
        "contact_label": member,
        "channel": "whatsapp",
        "target_chat_id": target,
        "notice_text": text[:4000],
        "received_text": text[:4000],
    }
    if idempotency_key:
        payload["idempotency_key"] = str(idempotency_key)[:256]
    return worker_post(payload, timeout=30)


def notify_owner_answered(member):
    if not WORKER_WEBHOOK_URL:
        return
    target = member_target_chat_id(member)
    if not target:
        return
    worker_post(
        {
            "event": "owner_answered",
            "profile": WORKER_PROFILE,
            "channel": "whatsapp",
            "target_chat_id": target,
        },
        timeout=10,
    )


def media_icon(kind):
    return "🎬" if kind == "video" else "🎧"


def format_instant_transcript(member, item):
    icon = media_icon(item.get("kind"))
    when = local_dt(item.get("ts") or time.time()).strftime("%H:%M")
    tx = (item.get("transcript") or "").strip()
    cap = (item.get("caption") or "").strip()
    text = f"{icon} {member} · {when}: {tx}"
    if cap:
        text += f" (legenda: {cap})"
    return text[:4000]


def format_batch_parts(member, items):
    header = f"🦅 {member} · {fmt_when(items)}"
    body_lines = []
    for it in items:
        k = it.get("kind")
        cap = (it.get("caption") or "").strip()
        tx = (it.get("transcript") or "").strip()
        if k in ("audio", "video"):
            label = "vídeo" if k == "video" else "áudio"
            s = f"{media_icon(k)} {label}"
            if it.get("instant_posted") and tx:
                if cap:
                    s += ": " + cap
                s += " (transcrição já enviada)"
            else:
                if cap:
                    s += ": " + cap
                if tx:
                    s += (" — " if cap else ": ") + tx
                elif it.get("media_state") == "none":
                    s += " (sem transcrição)"
            body_lines.append(s)
        elif k == "image":
            body_lines.append("📷 foto" + (": " + cap if cap else ""))
        elif k == "document":
            body_lines.append("📄 " + (cap or "arquivo"))
        elif k == "sticker":
            body_lines.append("[figurinha]")
        elif k == "location":
            body_lines.append("📍 localização")
        elif k == "contact":
            body_lines.append("👤 contato")
        else:
            if cap:
                body_lines.append(cap)
    notice_text = "\n".join([header] + body_lines)[:4000]
    received_text = "\n".join(body_lines)[:4000] or notice_text
    return notice_text, received_text


def format_batch(member, items):
    return format_batch_parts(member, items)[0]


def short_text(item):
    if item.get("instant_posted") and (item.get("transcript") or "").strip():
        label = "vídeo" if item.get("kind") == "video" else "áudio"
        return f"{media_icon(item.get('kind'))} {label} (transcrição já enviada)"
    tx = (item.get("transcript") or item.get("caption") or "").strip()
    if not tx:
        tx = {"audio": "áudio", "video": "vídeo", "image": "foto", "sticker": "figurinha"}.get(item.get("kind"), "mensagem")
    return tx[:200]


# --- ingestao --------------------------------------------------------------

def set_watermark(ts):
    if ts > float(STATE.get("watermark") or 0):
        STATE["watermark"] = ts


def ingest(p, recovered=False):
    if not isinstance(p, dict):
        return
    mid = str(p.get("id") or "")
    if not mid:
        return
    with LOCK:
        if mid in SEEN_SET:
            return
        SEEN_SET.add(mid)
        STATE["seen"].append(mid)
    ts = normalize_ts(p.get("timestamp"))
    member = find_member(p)
    if not member:
        with LOCK:
            set_watermark(ts)
        return
    if p.get("fromMe"):
        with LOCK:
            pend = STATE["pending"].get(member)
            if pend and ts >= float(pend.get("since_ts") or pend.get("created_at") or 0) - 5:
                STATE["pending"].pop(member, None)
                log(f"pendencia resolvida por resposta (nome={member})")
                save_state()
            buf = STATE["buffers"].get(member)
            if buf:
                dropped = len(buf.get("items") or [])
                STATE["buffers"].pop(member, None)
                save_state()
                log(f"resposta antes do aviso: aviso descartado com {dropped} mensagem(ns) (nome={member})")
            set_watermark(ts)
        if WORKER_WEBHOOK_URL:
            threading.Thread(target=notify_owner_answered, args=(member,), daemon=True).start()
        return
    cls = classify(p)
    if not cls:
        with LOCK:
            set_watermark(ts)
        return
    kind, caption, pending_ok = cls
    item = {
        "mid": mid,
        "ts": ts,
        "kind": kind,
        "caption": caption,
        "transcript": "",
        "media_state": "wait" if kind in ("audio", "video") else "ok",
        "pending_ok": bool(pending_ok),
        "tries": 0,
    }
    if kind in ("audio", "video"):
        item["deadline"] = time.time() + MEDIA_WAIT
    with LOCK:
        buf = STATE["buffers"].setdefault(member, {"items": [], "first_ts": ts, "last_ts": ts})
        buf["items"].append(item)
        buf["first_ts"] = min(float(buf.get("first_ts") or ts), ts)
        buf["last_ts"] = max(float(buf.get("last_ts") or ts), ts)
        set_watermark(ts)
    save_state()
    log(f"mensagem recebida nome={member} kind={kind} ts={int(ts)}")
    if recovered and kind in ("audio", "video"):
        # recuperada do WAHA: pede a transcricao a ponte (sem disparar missoes)
        threading.Thread(target=request_transcription, args=(p,), daemon=True).start()


def request_transcription(p):
    mid = str(p.get("id") or "")
    payload = p
    try:
        key = p.get("_data", {}).get("key") if isinstance(p.get("_data"), dict) else {}
        chat = str((key or {}).get("remoteJid") or p.get("from") or "")
        if chat and mid:
            detail = waha_get(
                "/api/default/chats/%s/messages/%s"
                % (urllib.parse.quote(chat, safe=""), urllib.parse.quote(mid, safe="")),
                timeout=30,
            )
            if isinstance(detail, dict) and detail.get("id"):
                payload = detail
    except Exception as e:  # noqa: BLE001
        log(f"detalhe da mensagem falhou (id={mid}): {type(e).__name__}")
    try:
        body = dict(payload)
        body.pop("body", None)
        data = json.dumps({"payload": body}, ensure_ascii=False).encode()
        req = urllib.request.Request(
            f"{BRIDGE_URL}/transcribe",
            data=data,
            headers={"content-type": "application/json", "X-Harpies-Secret": HOOK_SECRET},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            log(f"transcricao pedida (id={p.get('id')}) status={r.status}")
    except Exception as e:  # noqa: BLE001
        log(f"falha ao pedir transcricao (id={p.get('id')}): {type(e).__name__}")


def worker():
    while True:
        item = Q.get()
        try:
            ingest(item)
        except Exception as e:  # noqa: BLE001
            log(f"erro na ingestao: {type(e).__name__}")
        finally:
            Q.task_done()


# --- transcricoes (ponte) --------------------------------------------------

def fetch_transcripts():
    try:
        req = urllib.request.Request(f"{BRIDGE_URL}/transcripts?limit=200", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8", "replace") or "{}")
    except Exception as e:
        log(f"ponte indisponivel para transcricoes: {type(e).__name__}")
        return {}
    out = {}
    for rec in data.get("transcripts") or []:
        if isinstance(rec, dict) and rec.get("id"):
            out[str(rec["id"])] = str(rec.get("text") or "").strip()
    return out


def post_instant_transcripts(member, buf, now):
    """Posta cada transcricao pronta ainda nao enviada. Chamado com LOCK."""
    if not INSTANT_TRANSCRIPTS:
        return
    for it in buf.get("items") or []:
        if it.get("kind") not in ("audio", "video"):
            continue
        if it.get("media_state") != "ok" or not (it.get("transcript") or "").strip():
            continue
        if it.get("instant_posted"):
            continue
        if now < float(it.get("instant_next_try") or 0):
            continue
        text = format_instant_transcript(member, it)
        key = f"harpies:transcript:{it.get('mid') or ''}"
        if send_info(member, text, idempotency_key=key):
            it["instant_posted"] = True
            log(f"transcricao na hora enviada nome={member} kind={it.get('kind')}")
        else:
            it["instant_tries"] = int(it.get("instant_tries") or 0) + 1
            it["instant_next_try"] = time.time() + RETRY_GAP
            log(f"transcricao na hora nao enviada, tento de novo depois (nome={member} tentativa={it['instant_tries']})")
    save_state()


# --- flush / lembretes -----------------------------------------------------

def flush_buffer(member, buf):
    items = buf.get("items") or []
    if not items:
        STATE["buffers"].pop(member, None)
        return
    notice_text, received_text = format_batch_parts(member, items)
    first_mid = str(items[0].get("mid") or "")
    last_mid = str(items[-1].get("mid") or "")
    idem_key = f"harpies:notice:{member}:{first_mid}:{last_mid}"
    if not send_notice(member, notice_text, received_text=received_text, idempotency_key=idem_key):
        buf["items"] = items
        buf["tries"] = int(buf.get("tries") or 0) + 1
        buf["next_try"] = time.time() + RETRY_GAP
        save_state()
        log(f"aviso nao enviado, tento de novo depois (nome={member} tentativa={buf['tries']})")
        return
    ok_items = [it for it in items if it.get("pending_ok")]
    if ok_items:
        pend = STATE["pending"].get(member)
        last = ok_items[-1]
        if pend is None:
            STATE["pending"][member] = {
                "name": member,
                "created_at": time.time(),
                "since_ts": float(ok_items[0]["ts"]),
                "last_at": float(last["ts"]),
                "last_text": short_text(last),
                "reminded": False,
            }
            log(f"pendencia aberta nome={member}")
        else:
            pend["last_at"] = max(float(pend.get("last_at") or 0), float(last["ts"]))
            pend["last_text"] = short_text(last)
    STATE["buffers"].pop(member, None)
    save_state()
    log(f"aviso enviado nome={member} itens={len(items)}")


def check_reminders(now):
    for name, pend in list(STATE["pending"].items()):
        if pend.get("reminded"):
            continue
        if now < float(pend.get("next_remind_try") or 0):
            continue
        due = float(pend.get("created_at") or 0) + REMIND_HOURS * 3600
        if now < due:
            continue
        label = f"{REMIND_HOURS:g}h sem resposta" if REMIND_HOURS >= 1 else "sem resposta"
        txt = f"⏰ {label}: {name} — {pend.get('last_text', '')}"
        idem_key = f"harpies:reminder:{name}:{int(float(pend.get('created_at') or 0))}"
        if send_notice(name, txt, received_text=(pend.get("last_text") or txt), idempotency_key=idem_key):
            pend["reminded"] = True
            save_state()
            log(f"lembrete enviado nome={name}")
        else:
            pend["next_remind_try"] = time.time() + RETRY_GAP
            save_state()
            log(f"lembrete nao enviado, tento de novo depois (nome={name})")


def tick():
    reload_list_if_changed()
    now = time.time()
    with LOCK:
        need_tx = any(
            it.get("media_state") == "wait"
            for buf in STATE["buffers"].values()
            for it in (buf.get("items") or [])
        )
    tx = fetch_transcripts() if need_tx else {}
    with LOCK:
        for member, buf in list(STATE["buffers"].items()):
            items = buf.get("items") or []
            for it in items:
                if it.get("media_state") == "wait":
                    t = tx.get(it.get("mid") or "")
                    if t:
                        it["transcript"] = t
                        it["media_state"] = "ok"
                    elif now >= float(it.get("deadline") or 0):
                        it["media_state"] = "none"
            post_instant_transcripts(member, buf, now)
            waiting = any(it.get("media_state") == "wait" for it in items)
            idle = now - float(buf.get("last_ts") or 0) >= AGG_IDLE
            aged = now - float(buf.get("first_ts") or 0) >= AGG_MAX
            ready = now >= float(buf.get("next_try") or 0)
            if NOTIFY_DELAY > 0:
                # espera configuravel desde a 1a mensagem sem resposta
                due = now - float(buf.get("first_ts") or 0) >= NOTIFY_DELAY
            else:
                due = idle or aged
            if items and not waiting and ready and due:
                flush_buffer(member, buf)
    check_reminders(now)


def tick_loop():
    while True:
        try:
            tick()
        except Exception as e:  # noqa: BLE001
            log(f"erro no tick: {type(e).__name__}")
        time.sleep(TICK)


# --- recuperacao apos desligar ---------------------------------------------

def waha_chat_messages(chat, limit=50):
    path = "/api/default/chats/%s/messages?limit=%d&downloadMedia=false" % (urllib.parse.quote(chat, safe=""), limit)
    data = waha_get(path, timeout=30)
    if not isinstance(data, list):
        raise ValueError("resposta inesperada do WAHA")
    return data


def waha_ready():
    """Sessao WORKING, com identidade carregada e chats sincronizados."""
    try:
        st = waha_get("/api/sessions/default", timeout=10)
    except Exception:
        return False, 0.0
    if not isinstance(st, dict):
        return False, 0.0
    if str(st.get("status") or "").upper() != "WORKING" or not st.get("me"):
        return False, 0.0
    return True, time.time()


def wait_waha_ready(max_wait=900):
    start = time.time()
    working_since = 0.0
    chats_ok = False
    while time.time() - start < max_wait:
        ok, at = waha_ready()
        if not ok:
            working_since = 0.0
            chats_ok = False
            time.sleep(5)
            continue
        if not working_since:
            working_since = at
            log("recuperacao: sessao WORKING, aguardando sincronizar")
        if not chats_ok:
            try:
                probe = waha_get("/api/default/chats?limit=5", timeout=15)
                chats_ok = isinstance(probe, list) and len(probe) > 0
            except Exception:
                chats_ok = False
        if chats_ok and time.time() - working_since >= SYNC_SETTLE:
            log(f"recuperacao: sessao sincronizada (esperei {int(time.time() - start)}s)")
            return True
        time.sleep(5)
    log("recuperacao: WAHA nao ficou pronto a tempo, tento de novo depois")
    return False


def catch_up():
    with LOCK:
        since = float(STATE.get("watermark") or 0)
        members = list(MEMBERS)
    if since <= 0:
        return True
    if not wait_waha_ready():
        return False
    processed = 0
    max_ts = since
    failures = []
    for m in members:
        chats = []
        for num in m.get("numbers") or []:
            for v in sorted(br_variants(num)):
                chat = v + "@c.us"
                if chat not in chats:
                    chats.append(chat)
        seen_chats = set()
        for chat in chats:
            if chat in seen_chats:
                continue
            try:
                msgs = waha_chat_messages(chat, 50)
            except Exception as e:  # noqa: BLE001
                log(f"recuperacao: falha ao ler {chat} ({type(e).__name__})")
                failures.append(chat)
                continue
            if not msgs:
                continue
            seen_chats.add(chat)
            for msg in sorted(msgs, key=lambda x: float((x or {}).get("timestamp") or 0)):
                try:
                    ts = normalize_ts(msg.get("timestamp"))
                except Exception:
                    continue
                if ts <= since or ts > time.time() + 300:
                    continue
                if ts > max_ts:
                    max_ts = ts
                before = len(SEEN_SET)
                try:
                    ingest(msg, recovered=True)
                except Exception as e:  # noqa: BLE001
                    log(f"recuperacao: erro ao ingerir ({type(e).__name__})")
                    continue
                if len(SEEN_SET) > before:
                    processed += 1
    if failures:
        log(f"recuperacao: {len(failures)} conversa(s) falharam, cursor nao avancou")
        return False
    with LOCK:
        STATE["watermark"] = max(since, max_ts)
        save_state()
    log(f"recuperacao concluida mensagens_novas={processed}")
    return True


def recovery_loop():
    while True:
        try:
            if catch_up():
                return
        except Exception as e:  # noqa: BLE001
            log(f"recuperacao erro: {type(e).__name__}")
        time.sleep(max(10.0, RETRY_GAP))


# --- HTTP ------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "HarpyHarpies/1.0"

    def log_message(self, fmt, *args):
        return

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("content-type", "application/json; charset=utf-8")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _auth(self):
        provided = (self.headers.get("X-Harpies-Secret") or "").strip()
        if not HOOK_SECRET or not provided:
            return False
        return hmac.compare_digest(provided.encode("utf-8"), HOOK_SECRET.encode("utf-8"))

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if path == "/health":
            with LOCK:
                return self._send(200, {
                    "ok": True,
                    "members": len(MEMBERS),
                    "pending": len(STATE["pending"]),
                    "buffers": len(STATE["buffers"]),
                    "notify_delay_minutes": NOTIFY_DELAY_MIN,
                    "instant_transcripts": INSTANT_TRANSCRIPTS,
                    "worker_webhook": bool(WORKER_WEBHOOK_URL),
                })
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        if path == "/pending":
            with LOCK:
                out = []
                for name, pend in STATE["pending"].items():
                    out.append({
                        "name": name,
                        "since": int(float(pend.get("since_ts") or pend.get("created_at") or 0)),
                        "since_local": local_dt(pend.get("since_ts") or pend.get("created_at") or 0).strftime("%d/%m %H:%M"),
                        "last_at_local": local_dt(pend.get("last_at") or 0).strftime("%d/%m %H:%M"),
                        "last_text": pend.get("last_text") or "",
                        "reminded": bool(pend.get("reminded")),
                    })
            out.sort(key=lambda x: x["since"])
            return self._send(200, {"pending": out})
        if path == "/list":
            with LOCK:
                return self._send(200, {"members": [{"name": m.get("name"), "numbers": m.get("numbers") or [],
                                                     "unreadable": bool(m.get("unreadable"))} for m in MEMBERS]})
        if path == "/state":
            with LOCK:
                return self._send(200, {
                    "watermark": STATE.get("watermark"),
                    "buffers": {k: len(v.get("items") or []) for k, v in STATE["buffers"].items()},
                    "pending": list(STATE["pending"].keys()),
                    "seen": len(STATE["seen"]),
                })
        return self._send(404, {"error": "not_found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        if not self._auth():
            return self._send(401, {"error": "unauthorized"})
        try:
            n = int(self.headers.get("content-length") or 0)
            raw = self.rfile.read(n) if n else b""
            body = json.loads(raw.decode("utf-8", "replace") or "{}")
        except Exception:
            return self._send(400, {"error": "bad_json"})
        if path == "/hook":
            if not isinstance(body, dict) or body.get("event") != "message.any":
                return self._send(202, {"ignored": "event"})
            payload = body.get("payload")
            if not isinstance(payload, dict):
                return self._send(202, {"ignored": "payload"})
            Q.put(payload)
            return self._send(200, {"ok": True})
        if path == "/pending/resolve":
            name = str((body or {}).get("name") or "").strip()
            if not name:
                return self._send(400, {"error": "name_required"})
            with LOCK:
                removed = None
                for key in list(STATE["pending"].keys()):
                    if key.lower() == name.lower():
                        removed = key
                        STATE["pending"].pop(key, None)
                if removed:
                    save_state()
                remaining = sorted(STATE["pending"].keys())
            if not removed:
                return self._send(404, {"ok": False, "error": "not_found", "pending": remaining})
            log(f"pendencia marcada como resolvida nome={removed}")
            return self._send(200, {"ok": True, "resolved": removed, "pending": remaining})
        if path == "/reload":
            ok = load_list()
            return self._send(200, {"ok": ok, "members": len(MEMBERS)})
        return self._send(404, {"error": "not_found"})


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    first = init_state()
    load_list()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=tick_loop, daemon=True).start()
    if not first:
        threading.Thread(target=recovery_loop, daemon=True).start()
    log(f"ouvindo na porta {PORT} chat={TG_CHAT} topico={TG_THREAD} membros={len(MEMBERS)}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
