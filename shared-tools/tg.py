#!/usr/bin/env python3
"""Telegram via the official user API (Telethon) - NO browser. One shared session, one process at a time.
Secrets only from env: TG_API_ID, TG_API_HASH (my.telegram.org). Session file: /home/box/.secrets/tg_vika.session
Read commands never mark chats as read and never send. Sending = saved draft + --approved-by-vika, once.
Commands: status | login-qr | login-code-request | login-code-submit | dialogs | unanswered | read | draft | drafts | send"""
import argparse, asyncio, json, os, sys, getpass
from datetime import datetime, timezone, timedelta
from common import service_lock, log, require_approval, fp, STATE, egress_proxy_dict
from telethon import TelegramClient, errors, utils

SESSION = os.environ.get("TG_SESSION", "/home/box/.secrets/tg_vika")
DRAFTS = os.path.join(STATE, "tg-drafts"); os.makedirs(DRAFTS, exist_ok=True)
MSK = timezone(timedelta(hours=3))

def client():
    try: aid, ah = int(os.environ["TG_API_ID"]), os.environ["TG_API_HASH"]
    except KeyError: sys.exit("ERROR: TG_API_ID / TG_API_HASH env not set (Vika: my.telegram.org -> API development tools).")
    os.makedirs(os.path.dirname(SESSION), mode=0o700, exist_ok=True)
    kw = dict(device_model="Box Shared Reader", app_version="1.0")
    proxy = egress_proxy_dict()
    if proxy:
        kw["proxy"] = proxy
    return TelegramClient(SESSION, aid, ah, **kw)

def short(m, n=300):
    t = (m.message or "").replace("\n", " ")
    if not t and m.media: t = "[" + type(m.media).__name__.replace("MessageMedia", "") + "]"
    return t[:n]

def ts(d): return d.astimezone(MSK).strftime("%Y-%m-%d %H:%M")

async def need_auth(c):
    await c.connect()
    if not await c.is_user_authorized():
        sys.exit("NOT_LOGGED_IN: ask Vika to complete login (login-qr or login-code-request). Do NOT start a browser login.")

async def run(args):
    c = client()
    if args.cmd == "status":
        await c.connect()
        if await c.is_user_authorized():
            me = await c.get_me(); print(f"OK logged in as id={me.id} username={me.username}")
            sess = await c(__import__("telethon").functions.account.GetAuthorizationsRequest())
            print("active sessions:", len(sess.authorizations), "(ours = 'Box Shared Reader')")
        else: print("NOT_LOGGED_IN")
        await c.disconnect(); return

    if args.cmd == "login-qr":     # Vika scans with phone: Settings > Devices > Link Desktop Device
        await c.connect()
        import qrcode
        qr = await c.qr_login(); deadline = datetime.now() + timedelta(minutes=args.wait)
        while datetime.now() < deadline:
            qrcode.make(qr.url).save(args.png); print("QR_PNG", args.png, "(valid ~30s; send the file to Vika, scan immediately)", flush=True)
            try: await qr.wait(30); break
            except asyncio.TimeoutError: await qr.recreate()
            except errors.SessionPasswordNeededError:
                pw = os.environ.get("TG_2FA_PASSWORD") or getpass.getpass("2FA: "); await c.sign_in(password=pw); break
        print("LOGGED_IN" if await c.is_user_authorized() else "TIMEOUT"); log("tg", "login_qr", ok=await c.is_user_authorized())
        await c.disconnect(); return

    if args.cmd == "login-code-request":
        await c.connect(); r = await c.send_code_request(args.phone)
        json.dump({"phone": args.phone, "hash": r.phone_code_hash}, open(os.path.join(STATE, "tg_login.json"), "w"))
        os.chmod(os.path.join(STATE, "tg_login.json"), 0o600); print("CODE_SENT to Telegram app. Vika types the code only in the secure form; then run login-code-submit.")
        await c.disconnect(); return
    if args.cmd == "login-code-submit":
        st = json.load(open(os.path.join(STATE, "tg_login.json"))); await c.connect()
        try: await c.sign_in(st["phone"], args.code, phone_code_hash=st["hash"])
        except errors.SessionPasswordNeededError:
            pw = os.environ.get("TG_2FA_PASSWORD") or getpass.getpass("2FA: "); await c.sign_in(password=pw)
        os.remove(os.path.join(STATE, "tg_login.json")); print("LOGGED_IN"); log("tg", "login_code_ok"); await c.disconnect(); return

    await need_auth(c)
    try:
        if args.cmd == "dialogs":
            n = 0
            async for d in c.iter_dialogs(limit=args.limit):       # includes Archive (folder=1)
                if args.archived_only and d.folder_id != 1: continue
                m = d.message
                print(json.dumps({"id": d.id, "name": d.name, "type": "user" if d.is_user else "group" if d.is_group else "channel",
                    "archived": d.folder_id == 1, "unread": d.unread_count, "last": ts(m.date) if m else None,
                    "last_from_me": bool(m and m.out), "text": short(m, 120) if m else ""}, ensure_ascii=False))
        elif args.cmd == "unanswered":
            since = datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0) if args.today else datetime.now(MSK) - timedelta(hours=args.hours)
            rows = []
            async for d in c.iter_dialogs():
                m = d.message
                if not m or m.date.astimezone(MSK) < since: continue
                if d.is_channel and not d.is_group: continue            # broadcast channels
                ent = d.entity
                if getattr(ent, "bot", False) and not args.bots: continue
                if m.out: continue                                       # my message is last -> answered
                msgs = await c.get_messages(d.entity, limit=args.context)
                incoming = [x for x in msgs if not x.out and x.date.astimezone(MSK) >= since]
                if not incoming: continue
                rows.append({"chat": d.name, "id": d.id, "type": "user" if d.is_user else "group", "archived": d.folder_id == 1,
                    "unread": d.unread_count, "last_incoming": ts(incoming[0].date), "from": (incoming[0].sender.first_name if incoming[0].sender and hasattr(incoming[0].sender, "first_name") else None),
                    "text": short(incoming[0], 250)})
            rows.sort(key=lambda r: r["last_incoming"], reverse=True)
            print(json.dumps(rows, ensure_ascii=False, indent=1))
        elif args.cmd == "read":
            ent = await c.get_entity(int(args.chat)) if args.chat.lstrip("-").isdigit() else await c.get_entity(args.chat) if args.chat.startswith("@") else None
            if ent is None:
                async for d in c.iter_dialogs():
                    if args.chat.lower() in d.name.lower(): ent = d.entity; break
            if ent is None: sys.exit("ERROR: chat not found")
            out = []
            async for m in c.iter_messages(ent, limit=args.limit):
                who = "ВИКА(я)" if m.out else (getattr(m.sender, "first_name", None) or getattr(m.sender, "title", None) or "?")
                out.append({"time": ts(m.date), "from": who, "text": short(m, 1500)})
            print(json.dumps(out[::-1], ensure_ascii=False, indent=1))     # 'from' makes Vika's own messages explicit
        elif args.cmd == "draft":
            did = fp(args.chat, args.text)
            json.dump({"chat": args.chat, "text": args.text, "sent": False}, open(os.path.join(DRAFTS, did + ".json"), "w"), ensure_ascii=False)
            log("tg", "draft_saved", draft=did, chat=args.chat); print(f"DRAFT_ID={did}. NOT sent. Show Vika exact text, get her 'да'.")
        elif args.cmd == "drafts":
            for f in sorted(os.listdir(DRAFTS)):
                d = json.load(open(os.path.join(DRAFTS, f))); print(f[:-5], "SENT" if d["sent"] else "pending", d["chat"], "|", d["text"][:80])
        elif args.cmd == "send":
            quote = require_approval(args); path = os.path.join(DRAFTS, args.draft_id + ".json")
            d = json.load(open(path))
            if d["sent"]: sys.exit("REFUSED: already sent (once only).")
            ent = await c.get_entity(int(d["chat"])) if d["chat"].lstrip("-").isdigit() else await c.get_entity(d["chat"])
            await c.send_message(ent, d["text"]); d["sent"] = True; json.dump(d, open(path, "w"), ensure_ascii=False)
            log("tg", "sent", draft=args.draft_id, chat=d["chat"], approval=quote); print("SENT once.")
    finally:
        await c.disconnect()

p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
sp.add_parser("status")
x = sp.add_parser("login-qr"); x.add_argument("--png", default="/tmp/tg_qr.png"); x.add_argument("--wait", type=int, default=5)
x = sp.add_parser("login-code-request"); x.add_argument("phone")
x = sp.add_parser("login-code-submit"); x.add_argument("code")
x = sp.add_parser("dialogs"); x.add_argument("--limit", type=int, default=50); x.add_argument("--archived-only", action="store_true")
x = sp.add_parser("unanswered"); x.add_argument("--today", action="store_true"); x.add_argument("--hours", type=int, default=24)
x.add_argument("--context", type=int, default=5); x.add_argument("--bots", action="store_true")
x = sp.add_parser("read"); x.add_argument("chat", help="numeric id, @username or part of the chat title"); x.add_argument("--limit", type=int, default=30)
x = sp.add_parser("draft"); x.add_argument("--chat", required=True); x.add_argument("--text", required=True)
sp.add_parser("drafts")
x = sp.add_parser("send"); x.add_argument("draft_id"); x.add_argument("--approved-by-vika")
a = p.parse_args()
with service_lock("telegram"):
    asyncio.run(run(a))
