#!/usr/bin/env python3
"""tg_bot.py - READ-ONLY Telegram access for Vika's bot team via bot @eva_reader_bot (Bot API).
One collector process long-polls getUpdates and stores everything in SQLite. All other commands read that DB.
Sending exists ONLY as a guarded two-step: send-draft (writes a pending draft, sends nothing) and send-approved (run by Клео only, after Vika's explicit "да" on the exact text and chat, once per draft). Token from env TG_EVA_READER_BOT_TOKEN or the box secrets file (box_env.py, chmod 600), never printed, never logged.

Commands: collect (daemon, one instance) | chats [--bot NAME] | read --chat X --since T [--limit N] [--bot NAME] | search TEXT [--chat X] [--bot NAME] | health | allowlist [--bot NAME] | unowned | triage [--since T] [--limit N] [--force]
          | check --bot NAME [--hours 9-20] [--weekends] [--peek] [--force] (new messages in the bot's chats since the last check, prints HIT/NONE, cursor in state/cursors/)
          | bizconn (status of the business connection, rights, no send)
          | send-draft --chat ID|@user --text-file PATH --by BOT (pending draft, sends nothing) | send-approved --draft ID --approval "quote of Vika's да" [--dry-run] (КЛЕО ONLY)
          | digest [--bot NAME] [--since T] [--mark] [--force] (agreements, promises, deadlines, messages from and to Vika, no retelling)
Work hours: check/triage run Mon-Fri 09-20 MSK, digest Mon-Fri 07-22 MSK. Saturday and Sunday: NONE (Vika's decision 02.12.2026), the only exception is check --weekends for the daily evening report to Olga (Соня, 23:30). --force ignores the gate (manual use by Клео only).
Allowlist (optional): state/tg_allowlist.json or env TG_BOT_ALLOWLIST. With --bot, read/search/chats see only that bot's chats. unowned/triage are read-only and never call getUpdates.
Times are Europe/Moscow. Only messages since the bot was connected (02.12.2026) are visible, no history."""
import argparse, fcntl, json, logging, logging.handlers, os, re, sqlite3, sys, time, urllib.parse, urllib.request, urllib.error
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
try:   # ключи из файла секретов (box_env.py): фоновые процессы видят новый ключ без перезапуска бокса. Нет модуля - только env, как раньше
    if BASE not in sys.path: sys.path.insert(0, BASE)
    import box_env; box_env.load()
except Exception:
    pass
DATA = os.environ.get("TG_BOT_DATA", "/workspace/shared-data/tg")
DB = os.path.join(DATA, "tg.db")
STATE = os.environ.get("TG_BOT_STATE") or os.path.join(BASE, "state")
LOGS = os.environ.get("TG_BOT_LOGS") or os.path.join(BASE, "logs")
LOCK = os.path.join(STATE, "tg_collector.lock")
LOGF = os.path.join(LOGS, "tg_bot_collector.log")
MSK = timezone(timedelta(hours=3))
TOKEN_ENV = "TG_EVA_READER_BOT_TOKEN"
ALLOWED = ["message", "edited_message", "business_message", "edited_business_message", "channel_post",
           "edited_channel_post", "my_chat_member", "chat_member", "business_connection", "deleted_business_messages"]
PROXY = os.environ.get("SAND_EGRESS_TUNNEL_PROXY_ADDR") or "127.0.0.1:8791"

def msk(ts): return datetime.fromtimestamp(ts, MSK).strftime("%Y-%m-%d %H:%M:%S") if ts else ""

# ---------------- DB ----------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS chats(id INTEGER PRIMARY KEY, type TEXT, title TEXT, username TEXT, via_business INTEGER DEFAULT 0,
  first_seen INTEGER, last_msg_ts INTEGER, msg_count INTEGER DEFAULT 0, bot_status TEXT);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, name TEXT, is_bot INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS messages(chat_id INTEGER, message_id INTEGER, kind TEXT, business_connection_id TEXT, sender_id INTEGER,
  sender_name TEXT, text TEXT, ts INTEGER, ts_msk TEXT, edit_ts INTEGER, reply_to_id INTEGER, reply_to_snippet TEXT,
  forward_from TEXT, media_type TEXT, media_json TEXT, deleted INTEGER DEFAULT 0, raw TEXT, update_id INTEGER,
  PRIMARY KEY(chat_id, message_id));
CREATE INDEX IF NOT EXISTS ix_msg_ts ON messages(ts);
CREATE TABLE IF NOT EXISTS message_edits(chat_id INTEGER, message_id INTEGER, old_text TEXT, edited_at INTEGER);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, ts_msk TEXT, kind TEXT, chat_id INTEGER, summary TEXT, raw TEXT);
CREATE TABLE IF NOT EXISTS transcripts(chat_id INTEGER, message_id INTEGER, status TEXT, attempts INTEGER DEFAULT 0, duration INTEGER, model TEXT, transcript TEXT, proc_sec REAL, updated INTEGER, PRIMARY KEY(chat_id, message_id));
CREATE TABLE IF NOT EXISTS business_connections(id TEXT PRIMARY KEY, owner_user_id INTEGER, owner_name TEXT, can_reply INTEGER, is_enabled INTEGER, rights TEXT, updated INTEGER);
"""

def open_db(readonly=False):
    os.makedirs(DATA, exist_ok=True)
    try: os.chmod(DATA, 0o700)
    except OSError: pass
    if readonly and not os.path.exists(DB):
        sys.exit("NO_DB: collector has never run. Ask Клео to start it: ./tg_bot_run.sh start")
    c = sqlite3.connect(DB, timeout=30)
    c.row_factory = sqlite3.Row
    if readonly: c.execute("PRAGMA query_only=ON")
    else:
        c.execute("PRAGMA journal_mode=WAL"); c.executescript(SCHEMA)
        try: os.chmod(DB, 0o600)
        except OSError: pass
    return c

def meta_get(c, k, d=None):
    r = c.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone(); return r["v"] if r else d
def meta_set(c, k, v): c.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))

# ---------------- logging with token redaction ----------------
class Redact(logging.Filter):
    def filter(self, rec):
        t = os.environ.get(TOKEN_ENV, "")
        msg = rec.getMessage()
        if t: msg = msg.replace(t, "***")
        msg = re.sub(r"bot\d{6,}:[A-Za-z0-9_-]{20,}", "bot***", msg)
        rec.msg, rec.args = msg, ()
        return True

def setup_log():
    os.makedirs(LOGS, exist_ok=True)
    lg = logging.getLogger("tg_bot"); lg.setLevel(logging.INFO)
    h = logging.handlers.RotatingFileHandler(LOGF, maxBytes=2_000_000, backupCount=3)
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s")); h.addFilter(Redact()); lg.addHandler(h)
    return lg

# ---------------- Bot API (read-only methods only) ----------------
class Api:
    ALLOWED_METHODS = {"getMe", "getUpdates", "getWebhookInfo", "deleteWebhook", "getBusinessConnection", "getFile", "getChat", "getChatMember"}   # read-only, deleteWebhook only to unblock long polling
    SEND_METHODS = {"sendMessage"}   # only via Api(token, allow_send=True), used solely by cmd_send_approved
    def __init__(self, token, allow_send=False):
        self.token = token; self.allow_send = allow_send
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({"https": f"http://{PROXY}", "http": f"http://{PROXY}"}))
    def call(self, method, params=None, timeout=70):
        if method not in self.ALLOWED_METHODS and not (self.allow_send and method in self.SEND_METHODS):
            raise RuntimeError("method not allowed")
        data = json.dumps(params or {}).encode()
        req = urllib.request.Request(f"https://api.telegram.org/bot{self.token}/{method}", data=data, headers={"Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as r: body = r.read()
        except urllib.error.HTTPError as e:
            body = e.read()
        except Exception as e:
            raise RuntimeError(f"network error: {type(e).__name__}")   # never include the URL
        try:
            j = json.loads(body)
        except ValueError:   # прокси или шлюз вернул HTML вместо ответа Telegram: исход запроса неизвестен
            raise RuntimeError(f"bad response, not JSON ({len(body or b'')} bytes), probably the proxy")
        if not isinstance(j, dict):
            raise RuntimeError("bad response, not a JSON object")
        if not j.get("ok"): raise ApiError(j.get("error_code"), j.get("description", ""), (j.get("parameters") or {}).get("retry_after"))
        return j["result"]
def _api_download(self, file_path, dest, timeout=120, max_bytes=25_000_000):
    """Download a file by getFile path to dest. The URL contains the token and is never printed or logged."""
    req = urllib.request.Request(f"https://api.telegram.org/file/bot{self.token}/{file_path}")
    try:
        with self.opener.open(req, timeout=timeout) as r, open(dest, "wb") as f:
            n = 0
            while True:
                b = r.read(65536)
                if not b: break
                n += len(b)
                if n > max_bytes: raise RuntimeError("file too big")
                f.write(b)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"download http {e.code}")
    except RuntimeError: raise
    except Exception as e:
        raise RuntimeError(f"download network error: {type(e).__name__}")
Api.download = _api_download
class ApiError(Exception):
    def __init__(self, code, desc, retry=None): super().__init__(f"{code} {desc}"); self.code, self.desc, self.retry = code, desc, retry

# ---------------- storing updates ----------------
def uname(u):
    if not u: return ""
    n = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
    return n or u.get("username") or str(u.get("id", ""))
def chat_title(ch):
    return ch.get("title") or " ".join(x for x in (ch.get("first_name"), ch.get("last_name")) if x) or ch.get("username") or str(ch["id"])
MEDIA = ["photo", "video", "document", "audio", "voice", "video_note", "sticker", "animation", "contact", "location", "poll", "venue"]

def media_of(m):
    for k in MEDIA:
        if k in m:
            v = m[k]; meta = {"type": k}
            if k == "photo": v = max(v, key=lambda p: p.get("file_size", 0)); meta.update(w=v.get("width"), h=v.get("height"))
            if isinstance(v, dict):
                for f in ("file_id", "file_unique_id", "file_name", "mime_type", "file_size", "duration", "title", "emoji", "phone_number", "latitude", "longitude", "question"):
                    if f in v: meta[f] = v[f]
            return k, json.dumps(meta, ensure_ascii=False)
    return None, None

def upsert_user(c, u, ts):
    if u and u.get("id"):
        c.execute("INSERT INTO users(id,username,name,is_bot,last_seen) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET username=excluded.username,name=excluded.name,last_seen=excluded.last_seen",
                  (u["id"], u.get("username"), uname(u), int(bool(u.get("is_bot"))), ts))

def upsert_chat(c, ch, ts, business=0, bot_status=None):
    c.execute("INSERT INTO chats(id,type,title,username,via_business,first_seen,last_msg_ts) VALUES(?,?,?,?,?,?,?) "
              "ON CONFLICT(id) DO UPDATE SET type=excluded.type,title=excluded.title,username=excluded.username,"
              "via_business=MAX(via_business,excluded.via_business)", (ch["id"], ch.get("type"), chat_title(ch), ch.get("username"), business, ts, None))
    if bot_status: c.execute("UPDATE chats SET bot_status=? WHERE id=?", (bot_status, ch["id"]))

def store_message(c, m, kind, upd_id, edited):
    ch = m["chat"]; ts = m.get("date", int(time.time())); business = 1 if kind.endswith("business_message") else 0
    sender = m.get("from") or {}
    sender_name = uname(sender) or (m.get("sender_chat") or {}).get("title") or (m.get("author_signature") or "")
    upsert_user(c, sender, ts); upsert_chat(c, ch, ts, business)
    text = m.get("text") if m.get("text") is not None else m.get("caption")
    mt, mj = media_of(m)
    rep = m.get("reply_to_message") or {}
    snip = (rep.get("text") or rep.get("caption") or "")[:120] if rep else None
    fwd = None
    if m.get("forward_origin"):
        o = m["forward_origin"]; fwd = uname(o.get("sender_user")) or o.get("sender_user_name") or (o.get("chat") or {}).get("title") or o.get("type")
    row = c.execute("SELECT text FROM messages WHERE chat_id=? AND message_id=?", (ch["id"], m["message_id"])).fetchone()
    if row is not None and edited:
        c.execute("INSERT INTO message_edits(chat_id,message_id,old_text,edited_at) VALUES(?,?,?,?)", (ch["id"], m["message_id"], row["text"], m.get("edit_date") or int(time.time())))
        c.execute("UPDATE messages SET text=?,edit_ts=?,media_type=COALESCE(?,media_type),media_json=COALESCE(?,media_json),raw=? WHERE chat_id=? AND message_id=?",
                  (text, m.get("edit_date") or int(time.time()), mt, mj, json.dumps(m, ensure_ascii=False), ch["id"], m["message_id"]))
    elif row is None:
        c.execute("INSERT INTO messages(chat_id,message_id,kind,business_connection_id,sender_id,sender_name,text,ts,ts_msk,edit_ts,reply_to_id,reply_to_snippet,forward_from,media_type,media_json,raw,update_id) "
                  "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                  (ch["id"], m["message_id"], kind, m.get("business_connection_id"), sender.get("id"), sender_name, text, ts, msk(ts),
                   m.get("edit_date"), rep.get("message_id"), snip, fwd, mt, mj, json.dumps(m, ensure_ascii=False), upd_id))
    c.execute("UPDATE chats SET last_msg_ts=MAX(COALESCE(last_msg_ts,0),?), msg_count=(SELECT COUNT(*) FROM messages WHERE chat_id=?) WHERE id=?", (ts, ch["id"], ch["id"]))

def apply_updates(c, ups, lg=None):
    """Store a getUpdates batch. Returns the next offset, or None if the first update failed.
    A failed store does not acknowledge that update_id or anything after it: Telegram will resend it."""
    new_offset = None
    for u in ups:
        try:
            store_update(c, u)
        except Exception as e:
            if lg is not None:
                lg.exception("store failed update_id=%s: %s", u.get("update_id"), e)
            return new_offset
        new_offset = int(u["update_id"]) + 1
    return new_offset

OWNER_ALERT = os.path.join(STATE, "owner_alert.json")
ALERT_MIN_GAP = 6 * 3600

def _read_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        return default

def _write_json_atomic(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, path)

def alert_chat_id():
    """Owner alert chat. Env TG_ALERT_CHAT_ID, or one numeric id in the secrets file. Not a client chat."""
    v = (os.environ.get("TG_ALERT_CHAT_ID") or "").strip()
    if not v:
        path = os.environ.get("TG_ALERT_CHAT_FILE") or "/workspace/shared-data/secrets/tg_alert.chat"
        try:
            v = open(path, encoding="utf-8").read().strip()
        except OSError:
            return None
    return int(v) if re.fullmatch(r"-?\d+", v) else None

def _alert_lock():
    os.makedirs(STATE, exist_ok=True)
    f = open(OWNER_ALERT + ".lock", "a+")
    fcntl.flock(f, fcntl.LOCK_EX)
    return f

def notify_owner(reason, detail):
    """One short status line from the bot to Vika. Deduped per reason. Never prints the token.
    This is an ops alert, not a client message, so it does not go through send-approved.
    Without a chat id the alert stays in state/owner_alert.json and health prints it.
    When the cause is gone, clear_owner_alert(reason) removes it from the open list."""
    lk = _alert_lock()
    try:
        data = _read_json(OWNER_ALERT, {"sent": {}, "open": {}})
        now = int(time.time())
        data.setdefault("sent", {}); data.setdefault("open", {})
        data["open"][reason] = {"detail": detail, "ts": now, "msk": msk(now)}
        prev = data["sent"].get(reason) or {}
        gap_ok = now - int(prev.get("ts") or 0) >= ALERT_MIN_GAP
        chat = alert_chat_id()
        token = os.environ.get(TOKEN_ENV) or ""
        sent, err = False, None
        if not gap_ok:
            err = "dedup"
        elif not chat:
            err = "no TG_ALERT_CHAT_ID"
        elif not token:
            err = "no token"
        else:
            text = ("Сбой на боксе ботов. " + detail)[:3500]
            try:
                Api(token, allow_send=True).call("sendMessage", {"chat_id": chat, "text": text}, timeout=30)
                sent = True
                data["sent"][reason] = {"ts": now, "msk": msk(now)}
            except Exception as e:
                err = type(e).__name__
        data["open"][reason]["last_try"] = "sent" if sent else err
        _write_json_atomic(OWNER_ALERT, data)
        return sent, err
    finally:
        lk.close()

def clear_owner_alert(reason):
    """Причина прошла: убрать тревогу из открытых, чтобы health не показывал старое. Дедуп отправки (6 ч) остается."""
    if not os.path.exists(OWNER_ALERT):
        return False
    lk = _alert_lock()
    try:
        data = _read_json(OWNER_ALERT, None)
        if not isinstance(data, dict) or reason not in (data.get("open") or {}):
            return False
        data["open"].pop(reason, None)
        _write_json_atomic(OWNER_ALERT, data)
        return True
    finally:
        lk.close()

# Тревоги, найденные при записи апдейтов. Шлем после commit, чтобы не держать базу на время сетевого запроса.
PENDING_ALERTS = []   # (reason, detail) или (reason, None) = снять тревогу

def flush_pending_alerts():
    while PENDING_ALERTS:
        reason, detail = PENDING_ALERTS.pop(0)
        try:
            if detail is None: clear_owner_alert(reason)
            else: notify_owner(reason, detail)
        except Exception:
            pass

def drop_conflicting_webhook(api, lg):
    """Long polling cannot run while a webhook is set (409). Drop it, keep pending updates, tell Vika once."""
    try:
        wh = api.call("getWebhookInfo")
    except Exception as e:
        if lg is not None:
            lg.warning("getWebhookInfo failed: %s", e)
        return False
    if not wh.get("url"):
        return False
    try:
        api.call("deleteWebhook", {"drop_pending_updates": False})
    except Exception as e:
        if lg is not None:
            lg.error("deleteWebhook failed: %s", e)
        notify_owner("webhook-409", "На боте включён webhook, из-за него сборщик не читает чаты. Снять его не удалось.")
        return False
    if lg is not None:
        lg.error("deleted webhook so long polling can run")
    notify_owner("webhook-409", "На боте был webhook, из-за него сборщик не читал чаты. Webhook снят, непрочитанные апдейты сохранены, чтение продолжается.")
    return True

def store_update(c, u):
    now = int(time.time()); uid = u["update_id"]
    for kind in ("message", "business_message", "channel_post"):
        if kind in u: return store_message(c, u[kind], kind, uid, False)
    for kind in ("edited_message", "edited_business_message", "edited_channel_post"):
        if kind in u: return store_message(c, u[kind], kind.replace("edited_", ""), uid, True)
    if "my_chat_member" in u or "chat_member" in u:
        k = "my_chat_member" if "my_chat_member" in u else "chat_member"; e = u[k]; ch = e["chat"]
        st = (e.get("new_chat_member") or {}).get("status")
        upsert_chat(c, ch, e.get("date", now), 0, st if k == "my_chat_member" else None)
        c.execute("INSERT INTO events(ts,ts_msk,kind,chat_id,summary,raw) VALUES(?,?,?,?,?,?)",
                  (e.get("date", now), msk(e.get("date", now)), k, ch["id"], f"{uname(e.get('from'))}: {(e.get('old_chat_member') or {}).get('status')} -> {st} ({uname((e.get('new_chat_member') or {}).get('user'))})", json.dumps(e, ensure_ascii=False)))
    elif "business_connection" in u:
        b = u["business_connection"]; own = b.get("user") or {}; upsert_user(c, own, b.get("date", now))
        rights = upsert_business_connection(c, b, now)
        c.execute("INSERT INTO events(ts,ts_msk,kind,chat_id,summary,raw) VALUES(?,?,?,?,?,?)",
                  (now, msk(now), "business_connection", b.get("user_chat_id"), f"owner={uname(own)} enabled={b.get('is_enabled')} rights={json.dumps(rights)}", json.dumps(b, ensure_ascii=False)))
        if b.get("is_enabled"):
            PENDING_ALERTS.append(("business-off", None))
        else:
            PENDING_ALERTS.append(("business-off", "Бот-читатель отключен от Telegram Business (Chat automation). Личные чаты больше не собираются, отправка от имени Вики не работает. Подключи бота снова в настройках Telegram: Telegram для бизнеса, чат-боты."))
    elif "deleted_business_messages" in u:
        d = u["deleted_business_messages"]; ch = d["chat"]; upsert_chat(c, ch, now, 1)
        for mid in d.get("message_ids", []): c.execute("UPDATE messages SET deleted=1 WHERE chat_id=? AND message_id=?", (ch["id"], mid))
        c.execute("INSERT INTO events(ts,ts_msk,kind,chat_id,summary,raw) VALUES(?,?,?,?,?,?)", (now, msk(now), "deleted_business_messages", ch["id"], f"ids={d.get('message_ids')}", json.dumps(d, ensure_ascii=False)))

def upsert_business_connection(c, b, now):
    """Строка подключения из события business_connection или из ответа getBusinessConnection. Возвращает rights."""
    own = b.get("user") or {}
    rights = b.get("rights") or ({"can_reply": b.get("can_reply")} if "can_reply" in b else {})
    c.execute("INSERT INTO business_connections(id,owner_user_id,owner_name,can_reply,is_enabled,rights,updated) VALUES(?,?,?,?,?,?,?) "
              "ON CONFLICT(id) DO UPDATE SET owner_user_id=excluded.owner_user_id,owner_name=excluded.owner_name,can_reply=excluded.can_reply,is_enabled=excluded.is_enabled,rights=excluded.rights,updated=excluded.updated",
              (b["id"], own.get("id"), uname(own), int(bool(b.get("can_reply") or rights.get("can_reply"))), int(bool(b.get("is_enabled"))), json.dumps(rights), now))
    return rights

def batch_business_ids(ups):
    out = set()
    for u in ups:
        for k in ("business_message", "edited_business_message"):
            m = u.get(k)
            if isinstance(m, dict) and m.get("business_connection_id"):
                out.add(m["business_connection_id"])
    return out

def learn_business_connections(api, c, lg, tried, ids=None):
    """Владелец business-подключения, если события business_connection в базе нет: бота подключили до сборщика,
    или событие забрал другой читатель (409). Без этой строки owners() узнает Вику только по имени, а имя может
    взять кто угодно. Только чтение (getBusinessConnection), один запрос на каждый новый id за жизнь процесса."""
    if ids is None:
        ids = {r["b"] for r in c.execute("SELECT DISTINCT business_connection_id b FROM messages WHERE business_connection_id IS NOT NULL")}
    known = {r["id"] for r in c.execute("SELECT id FROM business_connections")}
    for bid in sorted(set(ids) - known - tried)[:5]:
        tried.add(bid)
        try:
            b = api.call("getBusinessConnection", {"business_connection_id": bid}, timeout=30)
        except Exception as e:   # ApiError или сеть: попробуем снова после перезапуска сборщика
            lg.info("getBusinessConnection failed: %s", e)
            continue
        if not isinstance(b, dict) or not b.get("id"):
            continue
        now = int(time.time())
        with c:
            upsert_user(c, b.get("user") or {}, now)
            upsert_business_connection(c, b, now)
        lg.info("business connection learned via getBusinessConnection, enabled=%s", b.get("is_enabled"))

# ---------------- collector ----------------
TOKEN_DEAD = (401, 404)        # Telegram не принимает токен: отозван, перевыпущен или испорчен
CONFLICT_ALERT_AFTER = 600     # 409 дольше 10 минут: бота опрашивает кто-то еще, сообщения делятся и теряются

def token_rejected(lg, e):
    """Старым токеном дальше ходить бессмысленно. Выходим с кодом 3: супервизор перезапустит сборщик с паузой,
    новый процесс прочитает ключ заново (env или файл секретов box_env.py)."""
    lg.error("token rejected by Telegram (%s), exit so the supervisor restarts with a fresh token", e.code)
    notify_owner("token-401", f"Telegram не принимает токен бота-читателя (код {e.code}), чаты не собираются. "
                 "Скорее всего токен перевыпущен в BotFather. Положи новый токен в секреты Grok и выполни в любой сессии агента "
                 "bash /workspace/shared-tools/tg_ensure.sh, сборщик подхватит его сам.")
    sys.exit(3)

def collector():
    token = os.environ.get(TOKEN_ENV)
    if not token: sys.exit(f"ERROR: env {TOKEN_ENV} is not set")
    os.makedirs(STATE, exist_ok=True)
    lockf = open(LOCK, "w")
    try: fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: sys.exit("ALREADY_RUNNING: another collector holds the lock")
    lockf.write(str(os.getpid())); lockf.flush()
    lg = setup_log(); api = Api(token); c = open_db()
    try:
        me = api.call("getMe")
    except ApiError as e:
        lg.error("getMe failed: %s", e)
        if e.code in TOKEN_DEAD: token_rejected(lg, e)
        sys.exit(4)
    except Exception as e:   # сеть или прокси: выходим, супервизор повторит с паузой
        lg.error("getMe failed: %s", e); sys.exit(4)
    lg.info("collector started pid=%s bot=@%s", os.getpid(), me.get("username"))
    clear_owner_alert("token-401")
    meta_set(c, "bot_username", me.get("username")); meta_set(c, "collector_started", int(time.time())); meta_set(c, "collector_pid", os.getpid()); c.commit()
    drop_conflicting_webhook(api, lg)
    biz_tried = set()
    try: learn_business_connections(api, c, lg, biz_tried)
    except Exception as e: lg.error("learn business connections failed: %s", e)
    offset = int(meta_get(c, "offset", 0) or 0); fails = 0; first = True
    conflict_since, conflict_alerted = None, False
    while True:
        try:
            params = {"timeout": 0 if first else 50, "allowed_updates": ALLOWED}; first = False
            if offset: params["offset"] = offset
            ups = api.call("getUpdates", params, timeout=70); fails = 0
            if conflict_since is not None:
                lg.info("409 conflict is over after %ss", int(time.time() - conflict_since))
                conflict_since, conflict_alerted = None, False
                clear_owner_alert("conflict-409")
            now = int(time.time())
            if ups:
                with c:
                    advanced = apply_updates(c, ups, lg)
                    if advanced is not None:
                        offset = advanced
                        meta_set(c, "offset", offset); meta_set(c, "last_update_ts", now); meta_set(c, "last_poll_ts", now)
                        stored_n = sum(1 for u in ups if int(u["update_id"]) < offset)
                        meta_set(c, "updates_total", int(meta_get(c, "updates_total", 0) or 0) + stored_n)
                    else:
                        meta_set(c, "last_error", f"{msk(now)} store failed, offset not moved"); meta_set(c, "last_error_ts", now)
                incomplete = advanced is None or advanced != int(ups[-1]["update_id"]) + 1
                lg.info("stored batch offset=%s incomplete=%s", offset, incomplete)
                flush_pending_alerts()
                new_biz = batch_business_ids(ups)
                if new_biz:
                    try: learn_business_connections(api, c, lg, biz_tried, new_biz)
                    except Exception as e: lg.error("learn business connections failed: %s", e)
                if incomplete:
                    fails += 1
                    time.sleep(min(5 * fails, 60))
            else:
                meta_set(c, "last_poll_ts", now); c.commit()
        except ApiError as e:
            fails += 1; lg.error("api error %s", e)
            meta_set(c, "last_error", f"{msk(int(time.time()))} {e}"); meta_set(c, "last_error_ts", int(time.time())); c.commit()
            if e.code in TOKEN_DEAD:
                token_rejected(lg, e)
            if e.code == 409:
                drop_conflicting_webhook(api, lg)
                if conflict_since is None:
                    conflict_since = time.time()
                elif not conflict_alerted and time.time() - conflict_since >= CONFLICT_ALERT_AFTER:
                    conflict_alerted = True
                    notify_owner("conflict-409", f"Бота-читателя опрашивает кто-то еще (409 Conflict) уже {int((time.time() - conflict_since) // 60)} мин. "
                                 "Сообщения делятся между двумя читателями, часть не попадает в базу. Вероятно, работает старый читатель Евы "
                                 "(tg_business_reader.py) с тем же токеном. Надежное решение: перевыпустить токен в BotFather и положить новый только на бокс.")
            time.sleep(min(e.retry or (5 * fails), 60) if e.code != 409 else 5)
        except Exception as e:
            fails += 1; lg.error("poll failed: %s", e); time.sleep(min(5 * fails, 60))

# ---------------- reader commands ----------------
def parse_since(s):
    now = datetime.now(MSK); s = s.strip().lower()
    m = re.fullmatch(r"(\d+)\s*([hmd])", s)
    if m: return int((now - timedelta(**{{"h": "hours", "m": "minutes", "d": "days"}[m.group(2)]: int(m.group(1))})).timestamp())
    if s == "today": return int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp())
    if s == "yesterday": return int((now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)).timestamp())
    for f in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try: return int(datetime.strptime(s, f).replace(tzinfo=MSK).timestamp())
        except ValueError: pass
    sys.exit("ERROR: --since: use 2h, 1d, today, yesterday, 'YYYY-MM-DD HH:MM' or 'DD.MM.YYYY HH:MM' (МСК)")

def find_chats(c, q):
    rows = c.execute("SELECT * FROM chats").fetchall()
    if re.fullmatch(r"-?\d+", q.strip()): return [r for r in rows if r["id"] == int(q)]
    ql = q.strip().lstrip("@").lower()
    exact = [r for r in rows if (r["title"] or "").lower() == ql or (r["username"] or "").lower() == ql]
    return exact or [r for r in rows if ql in (r["title"] or "").lower() or ql in (r["username"] or "").lower()]

def owners(c):
    """Telegram id Вики. Надежно: владелец business-подключения, затем личный чат для тревог (TG_ALERT_CHAT_ID:
    у личного чата id совпадает с id человека). Имя - только если нет ни того, ни другого: имя может взять кто угодно."""
    ids = {r["owner_user_id"] for r in c.execute("SELECT owner_user_id FROM business_connections") if r["owner_user_id"]}
    if ids:
        return ids
    chat = alert_chat_id()
    if chat and chat > 0:
        return {chat}
    for r in c.execute("SELECT DISTINCT sender_id FROM messages WHERE sender_id IS NOT NULL AND (sender_name LIKE '%Виктория Уткина%' OR sender_name LIKE '%Vicky Duck%' OR sender_name LIKE '%Vikky Duck%')"):
        ids.add(r["sender_id"])
    return ids

def fmt(r, own, cname=None):
    who = ("ВИКА(я)" if r["sender_id"] in own and r["sender_id"] else (r["sender_name"] or "?"))
    t = datetime.fromtimestamp(r["ts"], MSK).strftime("%d.%m %H:%M")
    extra = ""
    if r["media_type"] and not (r["text"] or "").startswith(("[голосовое", "[кружок", "[аудио")): extra += f" [{r['media_type']}]"
    if r["reply_to_id"]: extra += f" (ответ на #{r['reply_to_id']}" + (f": \"{r['reply_to_snippet']}\"" if r["reply_to_snippet"] else "") + ")"
    if r["forward_from"]: extra += f" (переслано от {r['forward_from']})"
    if r["edit_ts"]: extra += " (изм.)"
    if r["deleted"]: extra += " (удалено)"
    pre = f"[{cname}] " if cname else ""
    return f"{pre}[{t}] #{r['message_id']} {who}: {(r['text'] or '').strip()}{extra}"

def cmd_chats(a):
    c = open_db(True)
    rows = c.execute("SELECT * FROM chats ORDER BY COALESCE(last_msg_ts,0) DESC").fetchall()
    notes = {}
    if getattr(a, "bot", None):
        allowed, notes = filter_chats_for_bot(a, c)
        allow_ids = {r["id"] for r in (allowed or [])}
        rows = [r for r in rows if r["id"] in allow_ids]
        print(f"# чаты бота {a.bot}, в базе сейчас: {len(rows)}")
    if not rows:
        print("Чатов пока нет: сообщений с момента подключения не приходило (или сборщик не запущен: health, либо чаты бота еще не встречались).")
        return
    print("id | тип | название | сообщений | последнее (МСК) | через Chat automation | статус бота | пометка")
    for r in rows:
        note = (notes or {}).get(str(r["id"])) or (notes or {}).get(r["title"] or "") or ""
        print(f"{r['id']} | {r['type']} | {r['title']} | {r['msg_count']} | {msk(r['last_msg_ts']) or '-'} | {'да' if r['via_business'] else 'нет'} | {r['bot_status'] or '-'} | {note or '-'}")

def cmd_read(a):
    c = open_db(True); chs = find_chats(c, a.chat)
    if not chs: sys.exit(f"NOT_FOUND: чат \"{a.chat}\" не найден среди известных. Список: chats")
    if len(chs) > 1: sys.exit("AMBIGUOUS: найдено несколько чатов, укажи id:\n" + "\n".join(f"{r['id']} | {r['title']}" for r in chs))
    ch = chs[0]
    if getattr(a, "bot", None):
        allowed, notes = filter_chats_for_bot(a, c)
        allow_ids = {r["id"] for r in (allowed or [])}
        if ch["id"] not in allow_ids:
            sys.exit(f"REFUSED: чат \"{ch['title']}\" (id {ch['id']}) не в allowlist бота {a.bot}")
        note = (notes or {}).get(str(ch["id"])) or (notes or {}).get(ch["title"] or "") or ""
        if note:
            print(f"# пометка allowlist: {note}")
    since = parse_since(a.since) if a.since else 0
    rows = c.execute("SELECT * FROM (SELECT * FROM messages WHERE chat_id=? AND ts>=? ORDER BY ts DESC, message_id DESC LIMIT ?) ORDER BY ts, message_id", (ch["id"], since, a.limit)).fetchall()
    own = owners(c)
    print(f"# {ch['title']} (id {ch['id']}), сообщений: {len(rows)}. Истории до подключения бота нет.")
    for r in rows: print(fmt(r, own))

def cmd_search(a):
    c = open_db(True); q = a.text.lower(); own = owners(c); out = []
    names = {r["id"]: r["title"] for r in c.execute("SELECT id,title FROM chats")}
    where, args = "", []
    allowed_ids = None
    if getattr(a, "bot", None):
        allowed, _notes = filter_chats_for_bot(a, c)
        allowed_ids = {r["id"] for r in (allowed or [])}
    if a.chat:
        chs = find_chats(c, a.chat)
        if not chs: sys.exit("NOT_FOUND: чат не найден")
        if allowed_ids is not None:
            chs = [r for r in chs if r["id"] in allowed_ids]
            if not chs: sys.exit(f"REFUSED: чат не в allowlist бота {a.bot}")
        where = f"WHERE chat_id IN ({','.join('?'*len(chs))})"; args = [r["id"] for r in chs]
    elif allowed_ids is not None:
        if not allowed_ids:
            print("# найдено: 0")
            return
        where = f"WHERE chat_id IN ({','.join('?'*len(allowed_ids))})"; args = list(allowed_ids)
    for r in c.execute(f"SELECT * FROM messages {where} ORDER BY ts DESC", args):
        if q in (r["text"] or "").lower(): out.append(r)
        if len(out) >= a.limit: break
    print(f"# найдено: {len(out)}")
    for r in reversed(out): print(fmt(r, own, names.get(r["chat_id"])))

def cmd_health(a):
    lock_held = False
    try:
        f = open(LOCK, "a+"); 
        try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); fcntl.flock(f, fcntl.LOCK_UN)
        except BlockingIOError: lock_held = True
    except OSError: pass
    if not os.path.exists(DB): print("FAIL: нет базы, сборщик не запускался. Старт: ./tg_bot_run.sh start"); sys.exit(2)
    c = open_db(True); now = int(time.time())
    lp = int(meta_get(c, "last_poll_ts", 0) or 0); lu = int(meta_get(c, "last_update_ts", 0) or 0)
    nm = c.execute("SELECT COUNT(*) n FROM messages").fetchone()["n"]; nc = c.execute("SELECT COUNT(*) n FROM chats").fetchone()["n"]
    age = now - lp if lp else None
    ok = lock_held and age is not None and age <= 180
    print(f"{'OK' if ok else 'FAIL'}: collector={'жив' if lock_held else 'НЕ ЗАПУЩЕН'} бот=@{meta_get(c,'bot_username','?')} "
          f"последний опрос={msk(lp) or 'никогда'} ({age if age is not None else '-'} с назад) последний апдейт={msk(lu) or 'пока не было'} "
          f"чатов={nc} сообщений={nm} апдейтов всего={meta_get(c,'updates_total',0)}")
    if meta_get(c, "last_error") and int(meta_get(c, "last_error_ts", 0) or 0) > now - 3600: print("последняя ошибка:", meta_get(c, "last_error"))
    _print_poll_alert()
    if not ok: print("Если НЕ ЗАПУЩЕН или опрос старый: сообщи Клео (старт: ./tg_bot_run.sh start)")
    sys.exit(0 if ok else 2)

def _print_poll_alert():
    """Статус сигнала tg_poll.py (state/poll_alert.json). Не влияет на код выхода health и не будит агентов."""
    path = os.path.join(STATE, "poll_alert.json")
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError):
        print("poll_alert: нет")
        return
    alerts = []
    for hook, rec in (data.get("hooks") or {}).items():
        if not isinstance(rec, dict):
            continue
        n = int(rec.get("count") or 0)
        if n >= 3 or rec.get("alert"):
            alerts.append(f"hook={hook} fail={n} code={rec.get('code','?')} since={rec.get('since_msk','?')}")
    if alerts:
        for a in alerts:
            print("ALERT: poll", a)
    else:
        print("poll_alert: нет")
    data = _read_json(os.path.join(STATE, "owner_alert.json"), {})
    opened = []
    for reason, rec in (data.get("open") or {}).items():
        if isinstance(rec, dict):
            opened.append(f"{reason}: {rec.get('detail','')} ({rec.get('last_try','?')} {rec.get('msk','')})")
    if opened:
        for line in opened:
            print("ALERT owner:", line)
    else:
        print("owner_alert: нет")
    st = _read_json(os.path.join(STATE, "memory-drive-status.json"), {})
    if st.get("ok") is True:
        print(f"memory-drive: OK {st.get('ts', '')}" + (f", не влезло в таблицу: {st['dropped']}" if st.get("dropped") else ""))
    elif st.get("error") == "no token":
        print("memory-drive: нет ключа Google, таблица памяти не обновляется")
    elif st:
        print(f"ALERT memory-drive: таблица памяти не обновляется: {str(st.get('error'))[:160]}")

# ---------------- allowlist and triage (read-only, no getUpdates) ----------------
ALLOWLIST_PATH = os.environ.get("TG_BOT_ALLOWLIST") or os.path.join(STATE, "tg_allowlist.json")
DEFAULT_URGENT_RE = re.compile(
    r"срочно|asap|дедлайн|deadline|горит\b|не успе|блокир|претенз|исков\b|суду\b|\bсуд\b|"
    r"не опла|не запла|сегодня до|до конца дня|где вика|ждем тебя",
    re.I,
)
DEFAULT_MENTION_RE = re.compile(r"\bвик(?:а|и|е|у|ой|ки)\b|\bвиктори[яиею]\b|\bуткин[аойу]?\b", re.I)

def load_allowlist():
    path = ALLOWLIST_PATH
    if not os.path.exists(path):
        return {"bots": {}, "path": path, "exists": False}
    try:
        data = json.load(open(path, encoding="utf-8"))
    except Exception as e:
        sys.exit(f"ERROR: cannot read allowlist {path}: {e}")
    if not isinstance(data, dict) or not isinstance(data.get("bots", {}), dict):
        sys.exit(f"ERROR: allowlist {path} must be a JSON object with a \"bots\" object")
    data["path"] = path
    data["exists"] = True
    return data

def _entry_chats(entry):
    if entry is None:
        return [], {}
    if isinstance(entry, list):
        return entry, {}
    if isinstance(entry, dict):
        return list(entry.get("chats") or []), dict(entry.get("notes") or {})
    return [], {}

def _norm(s):
    return (s or "").strip().lstrip("@").lower()

def chat_matches_spec(ch, spec):
    if spec is None or spec == "":
        return False
    if isinstance(spec, int) or (isinstance(spec, str) and re.fullmatch(r"-?\d+", str(spec).strip())):
        return int(ch["id"]) == int(spec)
    s = _norm(str(spec))
    title, user = _norm(ch["title"]), _norm(ch["username"])
    if title == s or user == s:
        return True
    # prefix: "ВНУТР_KAM" matches "ВНУТР_KAM Fundamental"
    if title.startswith(s) and (len(title) == len(s) or title[len(s)] in " _-|("):
        return True
    return False

def resolve_specs(chats, specs):
    matched, missing = [], []
    for spec in specs:
        found = [ch for ch in chats if chat_matches_spec(ch, spec)]
        if found:
            matched.extend(found)
        else:
            missing.append(spec)
    # unique by id, keep order
    seen, out = set(), []
    for ch in matched:
        if ch["id"] not in seen:
            seen.add(ch["id"])
            out.append(ch)
    return out, missing

def owners_by_chat(chats, allow):
    m = {}
    for bot, entry in (allow.get("bots") or {}).items():
        specs, _notes = _entry_chats(entry)
        matched, _miss = resolve_specs(chats, specs)
        for ch in matched:
            m.setdefault(ch["id"], []).append(bot)
    return m

def require_bot_chats(c, bot, action="read"):
    allow = load_allowlist()
    if bot not in (allow.get("bots") or {}):
        sys.exit(f"ERROR: бот \"{bot}\" не найден в allowlist ({allow['path']})" + ("" if allow["exists"] else " - файла пока нет"))
    chats = c.execute("SELECT * FROM chats").fetchall()
    specs, notes = _entry_chats(allow["bots"][bot])
    matched, missing = resolve_specs(chats, specs)
    return allow, matched, missing, notes

def compile_patterns(allow):
    urg = allow.get("urgent_re")
    men = allow.get("mention_re")
    try:
        ure = re.compile(urg, re.I) if urg else DEFAULT_URGENT_RE
        mre = re.compile(men, re.I) if men else DEFAULT_MENTION_RE
    except re.error as e:
        sys.exit(f"ERROR: invalid regex in allowlist: {e}")
    return ure, mre

def filter_chats_for_bot(a, c, chats_or_query=None):
    """If --bot is set, restrict to allowlist. Returns allowed chat rows (or exits)."""
    bot = getattr(a, "bot", None)
    if not bot:
        return None, None
    allow, matched, missing, notes = require_bot_chats(c, bot)
    if missing:
        print(f"# предупреждение: в allowlist у {bot} пока нет в базе: " + ", ".join(str(x) for x in missing), file=sys.stderr)
    return matched, notes

def cmd_allowlist(a):
    allow = load_allowlist()
    print(f"# allowlist: {allow['path']} ({'есть' if allow['exists'] else 'файла нет, карта пустая'})")
    bots = allow.get("bots") or {}
    names = [a.bot] if a.bot else list(bots)
    if a.bot and a.bot not in bots:
        sys.exit(f"ERROR: бот \"{a.bot}\" не найден в allowlist")
    if not names:
        print("Боты еще не назначены. Образец: /workspace/notes/org-0212/tg_chat_allowlist.example.json")
        return
    # if DB exists, resolve. if not, just print specs
    chats = []
    if os.path.exists(DB):
        c = open_db(True)
        chats = c.execute("SELECT * FROM chats").fetchall()
    for name in names:
        specs, notes = _entry_chats(bots[name])
        print(f"## {name} ({len(specs)})")
        if chats:
            matched, missing = resolve_specs(chats, specs)
            for ch in matched:
                note = notes.get(str(ch["id"])) or notes.get(ch["title"] or "") or ""
                extra = f" | {note}" if note else ""
                print(f"{ch['id']} | {ch['type']} | {ch['title']}{extra}")
            for spec in missing:
                note = notes.get(str(spec)) or ""
                extra = f" | {note}" if note else ""
                print(f"- | не в базе | {spec}{extra}")
        else:
            for spec in specs:
                note = notes.get(str(spec)) or ""
                extra = f" | {note}" if note else ""
                print(f"- | (сборщик еще не писал базу) | {spec}{extra}")

def cmd_unowned(a):
    c = open_db(True)
    allow = load_allowlist()
    rows = c.execute("SELECT * FROM chats ORDER BY COALESCE(last_msg_ts,0) DESC").fetchall()
    owned = owners_by_chat(rows, allow)
    free = [r for r in rows if r["id"] not in owned]
    print(f"# чатов без хозяина: {len(free)} из {len(rows)}. allowlist: {allow['path']} ({'есть' if allow['exists'] else 'нет, все чаты без хозяина'})")
    print("id | тип | название | сообщений | последнее (МСК) | через Chat automation")
    for r in free:
        print(f"{r['id']} | {r['type']} | {r['title']} | {r['msg_count']} | {msk(r['last_msg_ts']) or '-'} | {'да' if r['via_business'] else 'нет'}")

def _snip(s, n=180):
    s = re.sub(r"\s+", " ", (s or "").strip())
    return s if len(s) <= n else s[: n - 1] + "…"

def cmd_triage(a):
    reason = gate(a, (9, 20))
    if reason:
        print(f"NONE: {reason}. Бота будить не нужно"); return
    c = open_db(True)
    allow = load_allowlist()
    ure, mre = compile_patterns(allow)
    since = parse_since(a.since)
    chats = c.execute("SELECT * FROM chats").fetchall()
    names = {r["id"]: r["title"] for r in chats}
    owned = owners_by_chat(chats, allow)
    own = owners(c)
    rows = c.execute("SELECT * FROM messages WHERE ts>=? ORDER BY ts, message_id", (since,)).fetchall()
    unowned_hits, flag_hits = [], []
    for r in rows:
        reasons = []
        if r["chat_id"] not in owned:
            reasons.append("без хозяина")
        text = r["text"] or ""
        if ure.search(text):
            reasons.append("срочное слово")
        if mre.search(text):
            reasons.append("упоминание Вики")
        if not reasons:
            continue
        rec = (reasons, r)
        if "без хозяина" in reasons:
            unowned_hits.append(rec)
        if "срочное слово" in reasons or "упоминание Вики" in reasons:
            flag_hits.append(rec)
    def show(title, items):
        print(f"## {title}: {len(items)}")
        # cap printed lines, keep newest if over limit? already chronological; apply --limit from the end
        view = items[-a.limit:] if len(items) > a.limit else items
        if len(items) > a.limit:
            print(f"# показаны последние {a.limit} из {len(items)}")
        for reasons, r in view:
            why = ", ".join(reasons)
            line = fmt(r, own, names.get(r["chat_id"]))
            # keep triage short: one line, truncated, so a hourly hit does not dump full threads
            print(f"{_snip(line, 240)}  [{why}]")
    print(f"# triage с {msk(since)} МСК, чатов в базе {len(chats)}, с хозяином {len(owned)}, allowlist: {allow['path']} ({'есть' if allow['exists'] else 'нет'})")
    show("Новые сообщения в чатах без хозяина", unowned_hits)
    show("Срочные слова или упоминание Вики", flag_hits)
    if not unowned_hits and not flag_hits:
        print("NONE: новых совпадений нет. Бота будить не нужно.")
    else:
        print(f"HIT: да. без хозяина={len(unowned_hits)}, флаги={len(flag_hits)}. Разбуди Клео короткой сводкой, полные тексты не рассылай.")

# ---------------- work hours gate, check, digest (read-only, no getUpdates) ----------------
CURSORS = os.path.join(STATE, "cursors")

def now_msk():
    t = os.environ.get("TG_BOT_NOW")   # test hook only: "YYYY-MM-DD HH:MM" MSK
    if t:
        return datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    return datetime.now(MSK)

def parse_hours(s, default):
    m = re.fullmatch(r"\s*(\d{1,2})\s*-\s*(\d{1,2})\s*", s or "")
    if not m: return default
    lo, hi = int(m.group(1)), int(m.group(2))
    return (lo, hi) if 0 <= lo < hi <= 24 else default

def gate(a, default_hours):
    """Returns None if allowed, or a reason string. Sat/Sun are always closed, --force ignores the gate."""
    if getattr(a, "force", False): return None
    n = now_msk(); lo, hi = parse_hours(getattr(a, "hours", None), default_hours)
    if n.weekday() >= 5 and not getattr(a, "weekends", False):
        return f"сб-вс тишина, пробуждений нет ({n:%d.%m %H:%M} МСК)"
    if not (lo <= n.hour < hi):
        return f"вне рабочих часов {lo:02d}-{hi:02d} МСК, пн-пт ({n:%d.%m %H:%M} МСК)"
    return None

def cursor_path(name):
    safe = re.sub(r"[^\w-]", "_", name, flags=re.U)
    return os.path.join(CURSORS, safe + ".json")

def cursor_get(name):
    try: return json.load(open(cursor_path(name), encoding="utf-8"))
    except (OSError, ValueError): return {}

def cursor_forward(name, rowid):
    cur = cursor_get(name)
    if int(rowid) > int(cur.get("rowid", 0)):
        cur.update({"rowid": int(rowid), "checked_msk": msk(int(time.time()))})
        cursor_set(name, cur)

def cursor_set(name, data):
    os.makedirs(CURSORS, exist_ok=True)
    tmp = cursor_path(name) + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, cursor_path(name))

MEMORY_PATH = os.path.join(STATE, "memory.jsonl")
MEMORY_TEXT_MAX = 400
MEMORY_SHEET_ID = "1jkuAnTj9mkPovlegRj2ME0COzCEQx9Ow2OD18q5Mo4Y"
MEMORY_SHEET_URL = "https://docs.google.com/spreadsheets/d/1jkuAnTj9mkPovlegRj2ME0COzCEQx9Ow2OD18q5Mo4Y/edit"
MEMORY_SHEET_TAB = "память"
MEMORY_SHEET_ROWS = 200   # диапазон A1:G200 вместе с заголовком. Sheets отклоняет запись, если строк больше диапазона
MEMORY_HEADER = ["id", "ts", "by", "scope", "status", "text", "done_ts"]

def memory_drive_token():
    env = (os.environ.get("GDRIVE_ACCESS_TOKEN") or "").strip()
    if env:
        return env
    for path in (os.environ.get("TG_GDRIVE_TOKEN_FILE") or "/home/box/.secrets/gdrive_token", os.path.join(STATE, "gdrive_token")):
        try:
            token = open(path, encoding="utf-8").read().strip()
        except OSError:
            continue
        if token:
            return token
    return ""

def memory_drive_push(items):
    """Rewrite the private Google Sheet from the local memory. No token means the sheet is left untouched."""
    token = memory_drive_token()
    status_path = os.path.join(STATE, "memory-drive-status.json")
    if not token:
        try:
            json.dump({"ok": False, "error": "no token", "url": MEMORY_SHEET_URL}, open(status_path, "w", encoding="utf-8"))
        except OSError:
            pass
        return False, "no token"
    rows, dropped = memory_sheet_rows(items)
    range_ = urllib.parse.quote(f"'{MEMORY_SHEET_TAB}'!A1:G{MEMORY_SHEET_ROWS}")
    url = f"https://sheets.googleapis.com/v4/spreadsheets/{MEMORY_SHEET_ID}/values/{range_}?valueInputOption=RAW"
    req = urllib.request.Request(url, data=json.dumps({"values": rows, "majorDimension": "ROWS"}).encode("utf-8"), method="PUT",
                                 headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            resp.read()
    except Exception as e:
        err = str(e)[:200]
        try:
            json.dump({"ok": False, "error": err, "url": MEMORY_SHEET_URL}, open(status_path, "w", encoding="utf-8"))
        except OSError:
            pass
        return False, err
    try:
        json.dump({"ok": True, "rows": len(items) - dropped, "dropped": dropped, "url": MEMORY_SHEET_URL, "ts": msk(int(time.time()))}, open(status_path, "w", encoding="utf-8"))
    except OSError:
        pass
    return True, ""

def memory_sheet_rows(items):
    """Ровно MEMORY_SHEET_ROWS строк: заголовок, записи, пустые строки до конца (затирают старое).
    Если записей больше, чем влезает: все открытые (при переполнении - самые новые), остаток места - самым новым закрытым.
    Возвращает (rows, сколько записей не попало в таблицу). Локальный файл памяти не меняется."""
    cap = MEMORY_SHEET_ROWS - 1
    def num(it):
        try: return int(it.get("id") or 0)
        except (TypeError, ValueError): return 0
    opened = [it for it in items if it.get("status") == "open"]
    closed = [it for it in items if it.get("status") != "open"]
    keep = opened[-cap:]
    room = cap - len(keep)
    if room > 0:
        keep += closed[-room:]
    keep.sort(key=num)
    rows = [list(MEMORY_HEADER)]
    for it in keep:
        rows.append([it.get("id"), it.get("ts") or "", it.get("by") or "", it.get("scope") or "", it.get("status") or "", it.get("text") or "", it.get("done_ts") or ""])
    while len(rows) < MEMORY_SHEET_ROWS:
        rows.append([""] * len(MEMORY_HEADER))
    return rows, len(items) - len(keep)

def memory_load():
    items = []
    try:
        lines = open(MEMORY_PATH, encoding="utf-8")
    except OSError:
        return items
    with lines:
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except ValueError:
                continue
    return items

def memory_save(items):
    os.makedirs(STATE, exist_ok=True)
    tmp = MEMORY_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    os.replace(tmp, MEMORY_PATH)
    memory_backup(items)
    try:
        memory_drive_push(items)
    except Exception:
        pass

def memory_backup_dirs():
    return [os.path.join(STATE, "memory-backup"), os.path.join(DATA, "memory-backup")]

def memory_backup(items, keep=30):
    """Two local copies of the memory file. Not git: the repo is public.
    The name carries the write time to the microsecond, so names sort in write order.
    Restore and trimming go by name: on Linux a file's mtime only moves with the kernel
    tick, and two saves in a row often share it."""
    if not items:
        return []
    stamp = datetime.now(MSK).strftime("%Y%m%d-%H%M%S-%f")
    payload = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
    written = []
    for folder in memory_backup_dirs():
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            path = os.path.join(folder, f"memory-{stamp}.jsonl")
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.write(payload)
            os.replace(tmp, path)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            names = sorted(p for p in os.listdir(folder) if p.startswith("memory-") and p.endswith(".jsonl"))
            for old in names[:-keep]:
                try:
                    os.remove(os.path.join(folder, old))
                except OSError:
                    pass
            written.append(path)
        except OSError:
            continue
    return written

def memory_backup_files():
    """Oldest first, by name (see memory_backup). Copies made before 08.12.2026 end in
    three random digits; they keep their place by date and second."""
    found = []
    for folder in memory_backup_dirs():
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            if name.startswith("memory-") and name.endswith(".jsonl"):
                found.append((name, os.path.join(folder, name)))
    found.sort()
    return [p for _, p in found]

def memory_restore(stamp=None, force=False):
    files = memory_backup_files()
    if stamp:
        files = [p for p in files if stamp in os.path.basename(p)]
    if not files:
        return None
    if memory_load() and not force:
        sys.exit("REFUSED: память не пустая, для замены нужен --force")
    src = files[-1]
    items = []
    for line in open(src, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        try:
            items.append(json.loads(line))
        except ValueError:
            continue
    memory_save(items)
    return src, len(items)

def memory_mutate(fn):
    os.makedirs(STATE, exist_ok=True)
    lockf = open(MEMORY_PATH + ".lock", "a+")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX)
        items = memory_load()
        result = fn(items)
        memory_save(items)
        return result
    finally:
        fcntl.flock(lockf, fcntl.LOCK_UN)
        lockf.close()

def memory_open(bot=None, limit=8):
    rows = []
    for it in memory_load():
        if it.get("status") != "open":
            continue
        scope = it.get("scope") or "all"
        if bot and scope not in ("all", bot):
            continue
        rows.append(it)
    return rows[-limit:]

def memory_add(by, text, scope):
    text = " ".join((text or "").split())
    if not text:
        sys.exit("REFUSED: пустой текст")
    if len(text) > MEMORY_TEXT_MAX:
        sys.exit(f"REFUSED: длиннее {MEMORY_TEXT_MAX} символов")
    if re.search(r"api_hash|api_id|bot\d{6,}:|TG_[A-Z0-9_]*TOKEN|парол|session", text, re.I):
        sys.exit("REFUSED: в память не пишем секреты и токены")
    def add(items):
        nxt = 1 + max((int(it.get("id") or 0) for it in items), default=0)
        it = {"id": nxt, "ts": msk(int(time.time())), "by": by, "scope": scope, "text": text, "status": "open"}
        items.append(it)
        return it
    return memory_mutate(add)

def memory_done(item_id):
    found = {"ok": False}
    def close(items):
        for it in items:
            if int(it.get("id") or 0) == int(item_id) and it.get("status") == "open":
                it["status"] = "done"
                it["done_ts"] = msk(int(time.time()))
                found["ok"] = True
                return True
        return False
    memory_mutate(close)
    return found["ok"]

def print_memory(bot=None, limit=8):
    rows = memory_open(bot, limit)
    if not rows:
        return
    print("# память, открыто:")
    for it in rows:
        print(f"# {it['id']} | {it.get('scope')} | {it.get('by')} | {it.get('text')}")
    print("# записать: tg_bot.py memory add --by ИМЯ --text \"...\". закрыть: tg_bot.py memory done --id N")

def cmd_memory(a):
    if a.mem_cmd == "add":
        scope = "all" if a.all else (a.scope or a.by)
        it = memory_add(a.by, a.text, scope)
        print(f"OK id={it['id']} scope={it['scope']}")
    elif a.mem_cmd == "done":
        print("OK" if memory_done(a.id) else "NO_SUCH")
    elif a.mem_cmd == "backups":
        files = memory_backup_files()
        if not files:
            print("NONE")
            return
        seen = []
        for p in files:
            name = os.path.basename(p)
            if name in seen:
                continue
            seen.append(name)
        for name in seen[-20:]:
            print(name)
    elif a.mem_cmd == "restore":
        got = memory_restore(getattr(a, "stamp", None), getattr(a, "force", False))
        print("NONE" if not got else f"OK restored {got[1]} from {os.path.basename(got[0])}")
    elif a.mem_cmd == "drive":
        ok, err = memory_drive_push(memory_load())
        print(MEMORY_SHEET_URL)
        print("OK" if ok else f"NOT_SENT: {err}")
    else:
        rows = memory_open(a.bot, 40)
        if not rows:
            print("NONE")
            return
        for it in rows:
            print(f"{it['id']} | {it.get('scope')} | {it.get('by')} | {it.get('text')}")

def visible_note(notes, ch):
    note = (notes or {}).get(str(ch["id"])) or (notes or {}).get(ch["title"] or "") or ""
    m = re.search(r"ВИДИТ:\s*([^.]+)", note)
    return m.group(1).strip() if m else ""

def cmd_check(a):
    reason = gate(a, (9, 20))
    if reason:
        print(f"NONE: {reason}. Курсор не сдвинут, накопленное выдаст первая проверка в рабочее время"); return
    c = open_db(True)
    allow, matched, missing, notes = require_bot_chats(c, a.bot)
    ids = [r["id"] for r in matched]
    if not ids:
        print(f"NONE: у бота {a.bot} в базе пока нет чатов из allowlist" + (f" (ждем: {', '.join(str(x) for x in missing)})" if missing else "")); return
    cur = cursor_get("check-" + a.bot)
    last_rowid = int(cur.get("rowid", 0))
    q = f"SELECT rowid AS rid, * FROM messages WHERE rowid>? AND chat_id IN ({','.join('?'*len(ids))}) ORDER BY rowid"
    rows = c.execute(q, [last_rowid] + ids).fetchall()
    cmap = {r["id"]: r for r in matched}
    own = owners(c)
    if not rows:
        print_memory(a.bot)
        print(f"NONE: новых сообщений в чатах {a.bot} нет (чатов в базе {len(ids)})"); return
    view = rows[:a.limit]
    left = len(rows) - len(view)
    if not a.peek:
        last = int(view[-1]["rid"])
        cursor_set("check-" + a.bot, {"rowid": last, "checked_msk": msk(int(time.time())), "bot": a.bot})
        # Same rows are closed for the poll queue. Only the prefix actually printed, never the global max.
        cursor_forward("poll-" + a.bot, last)
    print(f"HIT: {len(rows)} новых в {len({r['chat_id'] for r in rows})} чатах бота {a.bot}, показано {len(view)}" + (" (курсор не сдвинут, режим peek)" if a.peek else ""))
    print_memory(a.bot)
    if left:
        print(f"# ещё {left} не показаны. Курсор стоит на последней показанной строке, следующая проверка доберёт. Ничего не выброшено.")
    shown = sorted(view, key=lambda r: (r["ts"], r["message_id"]))
    for r in shown:
        ch = cmap[r["chat_id"]]
        who = "ВИКА" if (r["sender_id"] in own and r["sender_id"]) else (r["sender_name"] or "?")
        t = datetime.fromtimestamp(r["ts"], MSK).strftime("%d.%m %H:%M")
        txt = _snip(r["text"], 200) if (r["text"] or "").strip() else (f"[{r['media_type']}]" if r["media_type"] else "[без текста]")
        v = visible_note(notes, ch)
        print(f"{ch['title']} | {who} | {t} | {txt}" + (f"  [ВИДИТ: {v}]" if v else ""))
    vis = sorted({visible_note(notes, cmap[r["chat_id"]]) for r in rows if visible_note(notes, cmap[r["chat_id"]])})
    if vis: print("# напоминание: эти чаты видят: " + ", ".join(vis) + ". Людям писать только после да Вики, внутренние договоренности туда не писать")

PROMISE_RE = re.compile(
    r"пришлю|пришл[её]м|отправлю|отправим|подготовлю|подготовим|сделаю|сделаем|скину|скинем|верну(?:сь|)|посмотрю|"
    r"созвон|встретимся|договорил|договорён|договорен|обещ|завтра|послезавтра|на этой неделе|на следующей неделе|"
    r"в (?:пн|вт|ср|чт|пт|понедельник|вторник|среду|четверг|пятницу)\b|до конца (?:дня|недели)|после обеда|вечером|утром", re.I)
DEADLINE_RE = re.compile(
    r"срок|дедлайн|deadline|не позднее|\bдо\s+\d{1,2}[.:]\d{2}|\bдо\s+\d{1,2}\s*(?:янв|фев|мар|апр|мая|июн|июл|авг|сен|окт|ноя|дек)|"
    r"\b\d{1,2}\.\d{1,2}(?:\.\d{2,4})?\b|\b\d{1,2}:\d{2}\b|\bк\s+\d{1,2}\b|договорил|договорён|договорен|созвон|встреч", re.I)

def digest_since(a, name):
    if a.since: return parse_since(a.since), False
    cur = cursor_get(name)
    if cur.get("until"): return int(cur["until"]), True
    return int((now_msk() - timedelta(hours=24)).timestamp()), True

def voice_catch_up(budget):
    """Перед выжимкой добирает нерасшифрованные голосовые (отдельный процесс, не трогает сборщик). Ошибки молча пропускает."""
    try:
        import subprocess
        subprocess.run([sys.executable, os.path.join(BASE, "tg_voice.py"), "once", "--budget", str(budget)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=budget + 90)
    except Exception: pass

def cmd_digest(a):
    reason = gate(a, (7, 22))
    if reason:
        print(f"NONE: {reason}. Выжимка не строилась, окно не сдвинуто"); return
    voice_catch_up(100)
    c = open_db(True)
    allow = load_allowlist()
    ure, mre = compile_patterns(allow)
    private = {int(k) for k in (allow.get("private_ids_never_share") or {}) if re.fullmatch(r"-?\d+", str(k))}
    name = "digest-" + (a.bot or "all")
    since, use_cursor = digest_since(a, name)
    until = int(time.time())
    chats = c.execute("SELECT * FROM chats").fetchall()
    names = {r["id"]: r for r in chats}
    own = owners(c)
    notes = {}
    if a.bot:
        _allow, matched, missing, notes = require_bot_chats(c, a.bot)
        ids = {r["id"] for r in matched}
    else:
        ids = {r["id"] for r in chats}
    rows = [r for r in c.execute("SELECT * FROM messages WHERE ts>=? AND ts<? ORDER BY ts, message_id", (since, until + 1)).fetchall() if r["chat_id"] in ids]
    sec = {"Обещания Вики": [], "Обещали Вике": [], "Сроки и договоренности": [], "Адресовано Вике": []}
    silent = 0
    for r in rows:
        text = (r["text"] or "").strip()
        if not text:
            silent += 1; continue
        ch = names.get(r["chat_id"]); is_vika = bool(r["sender_id"] and r["sender_id"] in own)
        incoming_to_her = (ch is not None and ch["type"] == "private") or bool(mre.search(text))
        if is_vika and PROMISE_RE.search(text): k = "Обещания Вики"
        elif (not is_vika) and incoming_to_her and PROMISE_RE.search(text): k = "Обещали Вике"
        elif DEADLINE_RE.search(text): k = "Сроки и договоренности"
        elif (not is_vika) and (mre.search(text) or ure.search(text)): k = "Адресовано Вике"
        else: continue
        sec[k].append(r)
    total = sum(len(v) for v in sec.values())
    window = f"{msk(since)} - {msk(until)} МСК"
    if a.mark or (use_cursor and not a.peek):
        cursor_set(name, {"until": until, "built_msk": msk(until), "scope": a.bot or "all"})
    if not total:
        print_memory(a.bot)
        print(f"NONE: за окно {window} договоренностей, обещаний и сроков нет (сообщений в окне {len(rows)}, без текста {silent})"); return
    print(f"HIT: за окно {window}: {total} строк из {len(rows)} сообщений. Без пересказа, только договоренности. Источник у каждой строки: чат, время, автор")
    print_memory(a.bot)
    for title, items in sec.items():
        if not items: continue
        print(f"## {title}: {len(items)}")
        view = items[-a.limit:] if len(items) > a.limit else items
        if len(items) > a.limit: print(f"# показаны последние {a.limit} из {len(items)}")
        for r in view:
            ch = names.get(r["chat_id"])
            who = "ВИКА" if (r["sender_id"] and r["sender_id"] in own) else (r["sender_name"] or "?")
            t = datetime.fromtimestamp(r["ts"], MSK).strftime("%d.%m %H:%M")
            tag = " [ЛИЧНОЕ, не пересылать в зоны]" if r["chat_id"] in private else ""
            v = visible_note(notes, ch) if (ch is not None and notes) else ""
            print(f"{(ch['title'] if ch else r['chat_id'])} | {t} | {who}: {_snip(r['text'], 200)}" + (f"  [ВИДИТ: {v}]" if v else "") + tag)
    if silent: print(f"# сообщений без текста (голосовые, файлы, фото) в окне: {silent}. Не расшифрованы, при необходимости читать командой read")

# ---------------- guarded send (two steps, Клео only for step 2) ----------------
OUTBOX = os.path.join(STATE, "tg_outbox"); SENT_LOG = os.path.join(LOGS, "tg_sent.log")
def _sha(t): 
    import hashlib; return hashlib.sha256(t.encode("utf-8")).hexdigest()
def _biz_id(c):
    """Действующее business-подключение. После переподключения бота у него новый id, а старые сообщения хранят старый,
    поэтому сначала таблица подключений (включенное и самое свежее), и только если она пуста - последнее сообщение."""
    r = c.execute("SELECT id FROM business_connections ORDER BY is_enabled DESC, updated DESC LIMIT 1").fetchone()
    if r and r["id"]:
        return r["id"]
    r = c.execute("SELECT business_connection_id b, MAX(ts) t FROM messages WHERE business_connection_id IS NOT NULL").fetchone()
    return r["b"] if r and r["b"] else None
def _resolve_send_chat(c, spec):
    spec = str(spec).strip()
    if re.fullmatch(r"-?\d+", spec):
        row = c.execute("SELECT id,title,username,type FROM chats WHERE id=?", (int(spec),)).fetchone()
        return int(spec), (dict(row) if row else None)
    u = spec.lstrip("@").lower()
    rows = c.execute("SELECT id,title,username,type FROM chats WHERE lower(username)=?", (u,)).fetchall()
    if len(rows) == 1: return int(rows[0]["id"]), dict(rows[0])
    sys.exit(f"ERROR: username {spec} is not found in the collected chats (or ambiguous). Use a numeric chat id.")
def _draft_path(did):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", did or ""): sys.exit("ERROR: bad draft id")
    return os.path.join(OUTBOX, did + ".json")
def _write_json(path, d):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f: json.dump(d, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)

def cmd_bizconn(a):
    token = os.environ.get(TOKEN_ENV)
    if not token: sys.exit(f"ERROR: env {TOKEN_ENV} is not set")
    c = open_db(readonly=True); bid = _biz_id(c)
    if not bid: sys.exit("ERROR: no business_connection_id in collected messages yet")
    try: r = Api(token).call("getBusinessConnection", {"business_connection_id": bid}, timeout=30)
    except (ApiError, RuntimeError) as e: sys.exit(f"ERROR: {e}")
    rights = r.get("rights") or {}
    print(f"business_connection: enabled={r.get('is_enabled')} can_reply={bool(r.get('can_reply') or rights.get('can_reply'))} owner=@{(r.get('user') or {}).get('username')} rights={json.dumps(rights)}")

BOT_ID = int(os.environ.get("TG_EVA_READER_BOT_ID", "0"))  # numeric id of @eva_reader_bot, set locally
BOT_NAME = "@eva_reader_bot"
def _mode_for(chat_id): return "bot_group" if int(chat_id) < 0 else "business_private"
def _full_sha(mode, chat_id, text): return _sha(f"{mode}|{int(chat_id)}|{text}")
def _who_line(mode):
    return (f"ОТ ИМЕНИ БОТА {BOT_NAME} (в группе сообщение будет подписано ботом, не Викой)" if mode == "bot_group"
            else "ОТ ИМЕНИ ВИКИ (личный чат через business-подключение)")
def _group_check(api, chat_id):
    """Read-only: бот состоит в группе и может писать. Возвращает (ok, причина, title, type)."""
    try: ch = api.call("getChat", {"chat_id": int(chat_id)}, timeout=30)
    except ApiError as e: return False, f"getChat: {e}", None, None
    ctype, title = ch.get("type"), ch.get("title")
    if ctype not in ("group", "supergroup"): return False, f"тип чата {ctype}, отправка ботом только в group/supergroup", title, ctype
    try: m = api.call("getChatMember", {"chat_id": int(chat_id), "user_id": BOT_ID}, timeout=30)
    except ApiError as e: return False, f"getChatMember: {e}", title, ctype
    st = m.get("status")
    if st in ("left", "kicked"): return False, f"бот не в группе (status={st})", title, ctype
    if st == "restricted" and not m.get("can_send_messages"): return False, "бот ограничен в группе (can_send_messages=false)", title, ctype
    if st == "member" and (ch.get("permissions") or {}).get("can_send_messages") is False: return False, "в группе запрещено писать участникам", title, ctype
    return True, f"status={st}", title, ctype

def cmd_send_draft(a):
    if not os.path.exists(a.text_file): sys.exit(f"ERROR: no file {a.text_file}")
    text = open(a.text_file, encoding="utf-8").read().rstrip("\n")
    if not text.strip(): sys.exit("ERROR: empty text")
    if len(text) > 4096: sys.exit("ERROR: text longer than 4096 chars")
    c = open_db(readonly=True)
    spec = str(a.chat).strip()
    if re.fullmatch(r"-?\d+", spec): chat_id = int(spec); info = None
    else: chat_id, info = _resolve_send_chat(c, spec)
    row = c.execute("SELECT id,title,username,type FROM chats WHERE id=?", (chat_id,)).fetchone()
    info = dict(row) if row else None
    mode = _mode_for(chat_id); warn = []
    if mode == "bot_group":
        tok = os.environ.get(TOKEN_ENV)
        if tok:
            ok, why, title, ctype = _group_check(Api(tok), chat_id)
            if title and not info: info = {"title": title, "username": None, "type": ctype}
            if not ok: warn.append(f"группа не проходит проверку: {why}. send-approved откажет")
        else: warn.append("токен недоступен, проверка группы будет при send-approved")
    elif not info or info.get("type") != "private":
        warn.append("business-подключение шлет только в личные чаты, собранные ботом. Для этого чата отправка, скорее всего, не пройдет")
    os.makedirs(OUTBOX, exist_ok=True)
    did = datetime.now(MSK).strftime("%Y%m%d-%H%M%S") + "-" + _sha(text + str(chat_id) + str(time.time()))[:6]
    d = {"draft_id": did, "chat_id": chat_id, "chat_title": (info or {}).get("title"), "chat_username": (info or {}).get("username"),
         "chat_type": (info or {}).get("type"), "mode": mode, "text": text, "sha256": _sha(text), "sha256_full": _full_sha(mode, chat_id, text), "author": a.by,
         "created_at": datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S MSK"), "status": "pending"}
    _write_json(_draft_path(did), d)
    print(f"DRAFT {did} status=pending (nothing sent)\n{_who_line(mode)}\nchat: {chat_id} {(info or {}).get('title') or '(not in collected chats)'} {('@' + info['username']) if info and info.get('username') else ''} type={(info or {}).get('type')}\nby: {a.by}\n--- text ---\n{text}\n--- end ---")
    for w in warn: print("WARNING: " + w)

def cmd_send_approved(a):
    path = _draft_path(a.draft)
    if not os.path.exists(path): sys.exit("ERROR: draft not found")
    if not (a.approval or "").strip(): sys.exit("ERROR: --approval is required (quote of Vika's explicit да)")
    lockf = open(path + ".lock", "w"); fcntl.flock(lockf, fcntl.LOCK_EX)
    d = json.load(open(path, encoding="utf-8"))
    if d.get("status") != "pending": sys.exit(f"REFUSED: draft status is {d.get('status')}, only pending drafts can be sent")
    mode = d.get("mode") or _mode_for(d["chat_id"])
    if mode != _mode_for(d["chat_id"]): sys.exit("REFUSED: mode does not match the chat id")
    if _sha(d["text"]) != d.get("sha256"): sys.exit("REFUSED: text does not match the sha256 of the draft (changed after drafting)")
    if d.get("sha256_full") and _full_sha(mode, d["chat_id"], d["text"]) != d["sha256_full"]: sys.exit("REFUSED: chat or mode or text changed after drafting (sha256_full)")
    c = open_db(readonly=True); bid = _biz_id(c) if mode == "business_private" else None
    if mode == "business_private" and not bid: sys.exit("ERROR: no business_connection_id")
    token = os.environ.get(TOKEN_ENV)
    if not token: sys.exit(f"ERROR: env {TOKEN_ENV} is not set")
    api = Api(token, allow_send=True)
    try:
        if mode == "bot_group":
            ok, why, title, _ct = _group_check(api, d["chat_id"])
            if not ok: sys.exit(f"REFUSED: {why}")
            note = f"group check ok ({why}, {title})"
        else:
            bc = api.call("getBusinessConnection", {"business_connection_id": bid}, timeout=30)
            if not bc.get("is_enabled") or not (bc.get("can_reply") or (bc.get("rights") or {}).get("can_reply")):
                sys.exit("REFUSED: business connection is disabled or has no can_reply right")
            note = "business connection ok"
    except (ApiError, RuntimeError) as e: sys.exit(f"ERROR before sending (nothing sent): {e}")
    if a.dry_run:
        print(f"DRY-RUN OK: {_who_line(mode)}. Would send draft {d['draft_id']} to chat {d['chat_id']} ({d.get('chat_title')}), {len(d['text'])} chars, sha256 {d['sha256'][:12]}..., {note}, approval: {a.approval[:120]}. Nothing sent.")
        return
    params = {"chat_id": d["chat_id"], "text": d["text"]}
    if mode == "business_private": params["business_connection_id"] = bid
    # mark first: a crash after the API call must never lead to a second send
    d["status"] = "sending"; d["approval"] = a.approval; _write_json(path, d)
    try: r = api.call("sendMessage", params, timeout=30)
    except ApiError as e:
        d["status"] = "failed"; d["error"] = f"{e}"; _write_json(path, d); sys.exit(f"FAILED (not sent): {e}")
    except RuntimeError as e:
        d["status"] = "unknown"; d["error"] = str(e); _write_json(path, d); sys.exit(f"UNKNOWN (network error, check the chat before retrying, draft is blocked): {e}")
    now = datetime.now(MSK).strftime("%Y-%m-%d %H:%M:%S MSK")
    d.update(status="sent", message_id=r.get("message_id"), sent_at=now); _write_json(path, d)
    os.makedirs(LOGS, exist_ok=True)
    with open(SENT_LOG, "a", encoding="utf-8") as f:
        f.write(f"{now} draft={d['draft_id']} mode={mode} chat={d['chat_id']} by={d.get('author')} message_id={d['message_id']} sha256={d['sha256']} approval={json.dumps(a.approval, ensure_ascii=False)}\n")
    print(f"SENT ({_who_line(mode)}) draft {d['draft_id']} to chat {d['chat_id']} message_id={d['message_id']} at {now}")

def cmd_alert_owner(a):
    if a.clear:
        print("CLEARED" if clear_owner_alert(a.reason) else "NONE")
        return
    if not a.detail: sys.exit("ERROR: --detail is required (or --clear)")
    sent, err = notify_owner(a.reason, a.detail)
    print(f"{'SENT' if sent else 'NOT_SENT'}: {err or 'ok'}")

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    sp.add_parser("collect"); sp.add_parser("health")
    x = sp.add_parser("chats"); x.add_argument("--bot")
    x = sp.add_parser("read"); x.add_argument("--chat", required=True); x.add_argument("--since"); x.add_argument("--limit", type=int, default=100); x.add_argument("--bot")
    x = sp.add_parser("search"); x.add_argument("text"); x.add_argument("--chat"); x.add_argument("--limit", type=int, default=50); x.add_argument("--bot")
    x = sp.add_parser("allowlist"); x.add_argument("--bot")
    sp.add_parser("unowned")
    x = sp.add_parser("triage"); x.add_argument("--since", default="1h", help="как у read: 2h, 1d, today, YYYY-MM-DD HH:MM (МСК)")
    x.add_argument("--limit", type=int, default=50); x.add_argument("--force", action="store_true", help="игнорировать рабочие часы (только ручной запуск Клео)"); x.add_argument("--hours", help="окно часов, по умолчанию 9-20")
    x = sp.add_parser("check"); x.add_argument("--bot", required=True); x.add_argument("--hours", help="окно часов МСК, по умолчанию 9-20, например 7-24"); x.add_argument("--peek", action="store_true", help="не сдвигать курсор"); x.add_argument("--weekends", action="store_true", help="разрешить сб-вс (только отчет <PERSON> у Сони)")
    x.add_argument("--force", action="store_true", help="игнорировать рабочие часы (только ручной запуск Клео)"); x.add_argument("--limit", type=int, default=30)
    x = sp.add_parser("digest"); x.add_argument("--bot"); x.add_argument("--since", help="2h, 1d, today, YYYY-MM-DD HH:MM. Без него окно идет от прошлой выжимки"); x.add_argument("--mark", action="store_true", help="сдвинуть окно и при явном --since")
    x.add_argument("--peek", action="store_true", help="не сдвигать окно"); x.add_argument("--force", action="store_true", help="игнорировать рабочие часы"); x.add_argument("--hours", help="окно часов, по умолчанию 7-22"); x.add_argument("--limit", type=int, default=40)
    sp.add_parser("bizconn")
    x = sp.add_parser("send-draft"); x.add_argument("--chat", required=True); x.add_argument("--text-file", required=True); x.add_argument("--by", required=True)
    x = sp.add_parser("send-approved", help="ТОЛЬКО КЛЕО после явного да Вики"); x.add_argument("--draft", required=True); x.add_argument("--approval", required=True); x.add_argument("--dry-run", action="store_true")
    x = sp.add_parser("alert-owner", help="служебный сигнал Вике, не клиентское сообщение"); x.add_argument("--reason", required=True); x.add_argument("--detail")
    x.add_argument("--clear", action="store_true", help="причина прошла: убрать тревогу из открытых")
    x = sp.add_parser("memory"); ms = x.add_subparsers(dest="mem_cmd", required=True)
    a1 = ms.add_parser("add"); a1.add_argument("--by", required=True); a1.add_argument("--text", required=True); a1.add_argument("--scope", help="кому видно, по умолчанию автор"); a1.add_argument("--all", action="store_true", help="видно всем ботам")
    d1 = ms.add_parser("done"); d1.add_argument("--id", required=True, type=int)
    l1 = ms.add_parser("list"); l1.add_argument("--bot")
    ms.add_parser("backups")
    r1 = ms.add_parser("restore"); r1.add_argument("--stamp"); r1.add_argument("--force", action="store_true")
    ms.add_parser("drive")
    a = p.parse_args()
    if getattr(a, "bot", None) in ("Варя", "варя", "varya", "Varya"): a.bot = "Варвар"  # переименование 02.12.2026: старое имя в --bot принимаем как алиас
    {"bizconn": lambda a: cmd_bizconn(a), "send-draft": lambda a: cmd_send_draft(a), "send-approved": lambda a: cmd_send_approved(a), "collect": lambda a: collector(), "chats": cmd_chats, "read": cmd_read, "search": cmd_search, "health": cmd_health,
     "allowlist": cmd_allowlist, "unowned": cmd_unowned, "triage": cmd_triage, "check": cmd_check, "digest": cmd_digest, "alert-owner": cmd_alert_owner, "memory": cmd_memory}[a.cmd](a)
if __name__ == "__main__": main()
