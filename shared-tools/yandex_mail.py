#!/usr/bin/env python3
"""Yandex Mail over IMAP/SMTP. No browser. Credentials come ONLY from env:
   YANDEX_MAIL_USER (required, no default in this public copy), YANDEX_VU_APP_PASSWORD (app password, never printed).
Commands: health | folders | list | read | draft | drafts | send
Sending is refused without --approved-by-vika and only sends a previously saved draft, once."""
import argparse, imaplib, smtplib, ssl, os, sys, json, email, re
from email.message import EmailMessage
from email.header import decode_header, make_header
from email.utils import parseaddr, formatdate, make_msgid
from common import service_lock, log, require_approval, fp, STATE, outgoing_socket


class IMAP4_SSL(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout):
        sock = outgoing_socket(self.host, self.port, timeout)
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)

class SMTP_SSL(smtplib.SMTP_SSL):
    def _get_socket(self, host, port, timeout):
        sock = outgoing_socket(host, port, timeout)
        return self.context.wrap_socket(sock, server_hostname=self._host)

USER = os.environ.get("YANDEX_MAIL_USER", "")
if not USER:
    sys.exit("ERROR: env YANDEX_MAIL_USER is not set.")
PWD_ENV = "YANDEX_VU_APP_PASSWORD"
DRAFTS_DIR = os.path.join(STATE, "mail-drafts"); os.makedirs(DRAFTS_DIR, exist_ok=True)

def pwd():
    p = os.environ.get(PWD_ENV)
    if not p: sys.exit(f"ERROR: env {PWD_ENV} is not set (Vika must add the Yandex app password as a box secret).")
    return p

def imap():
    try:
        c = IMAP4_SSL("imap.yandex.ru", 993, ssl_context=ssl.create_default_context(), timeout=30)
        c.login(USER, pwd())
        return c
    except imaplib.IMAP4.error as e:
        sys.exit(f"AUTH_FAILED: {str(e)[:120]}. Check: IMAP enabled in Yandex Mail settings, app password has 'Mail IMAP/SMTP' scope, not expired.")
    except (OSError, ssl.SSLError, TimeoutError) as e:
        sys.exit(f"CONNECT_FAILED: {type(e).__name__}: {str(e)[:160]}")

def dec(s):
    try: return str(make_header(decode_header(s or "")))
    except Exception: return s or ""

def utf7_decode(s):
    def f(m):
        t = m.group(1)
        if t == "": return "&"
        t = t.replace(",", "/"); t += "=" * (-len(t) % 4)
        import base64
        return base64.b64decode(t).decode("utf-16-be")
    return re.sub(r"&([^-]*)-", f, s)

def utf7_encode(s):
    import base64
    out, buf = "", ""
    def flush():
        nonlocal out, buf
        if buf:
            b = base64.b64encode(buf.encode("utf-16-be")).decode().rstrip("=").replace("/", ",")
            out += "&" + b + "-"; buf = ""
    for ch in s:
        if 0x20 <= ord(ch) <= 0x7e:
            flush(); out += "&-" if ch == "&" else ch
        else: buf += ch
    flush(); return out

def list_folders(c):
    res = []
    typ, data = c.list()
    for line in data:
        l = line.decode()
        m = re.match(r'\((.*?)\) "(.*?)" (.*)$', l)
        if not m: continue
        flags, sep, name = m.groups(); name = name.strip('"')
        res.append((name, utf7_decode(name), flags))
    return res

def find_folder(c, want):
    fl = list_folders(c)
    flagmap = {"drafts": "\\Drafts", "sent": "\\Sent", "inbox": None, "spam": "\\Junk", "trash": "\\Trash"}
    if want.lower() == "inbox": return "INBOX"
    for raw, shown, flags in fl:
        if want.lower() in flagmap and flagmap[want.lower()] and flagmap[want.lower()] in flags: return raw
    for raw, shown, flags in fl:
        if shown.lower() == want.lower(): return raw
    sys.exit(f"ERROR: folder '{want}' not found. Run: yandex_mail.py folders")

def hdr_summary(uid, msg):
    return {"uid": uid, "date": msg.get("Date"), "from": dec(msg.get("From")), "to": dec(msg.get("To")),
            "subject": dec(msg.get("Subject")), "message_id": msg.get("Message-ID")}

def body_text(msg, limit):
    txt, html = None, None
    for part in msg.walk():
        if part.get_content_maintype() == "multipart": continue
        if part.get_filename(): continue
        ct = part.get_content_type()
        try: payload = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        except Exception: continue
        if ct == "text/plain" and txt is None: txt = payload
        elif ct == "text/html" and html is None: html = payload
    if txt is None and html: txt = re.sub(r"<[^>]+>", " ", re.sub(r"(?s)<(script|style).*?</\1>", "", html))
    return (txt or "")[:limit]

def cmd_health(a):
    with service_lock("yandex"):
        c = imap(); n = c.select("INBOX", readonly=True)[1][0].decode(); c.logout()
        s = SMTP_SSL("smtp.yandex.ru", 465, timeout=30); s.login(USER, pwd()); s.quit()
        print(f"OK imap+smtp login for {USER}; INBOX messages={n}"); log("yandex", "health_ok")

def cmd_folders(a):
    with service_lock("yandex"):
        c = imap()
        for raw, shown, flags in list_folders(c): print(f"{shown}\t{flags}")
        c.logout()

def cmd_list(a):
    with service_lock("yandex"):
        c = imap(); c.select(find_folder(c, a.folder), readonly=True)
        crit = []
        if a.since: crit += ["SINCE", a.since]            # format 01-Dec-2026
        if a.unseen: crit += ["UNSEEN"]
        if a.sender: crit += ["FROM", a.sender]
        typ, d = c.uid("SEARCH", None, *(crit or ["ALL"]))
        uids = d[0].split()[-a.limit:][::-1]
        out = []
        for u in uids:
            typ, md = c.uid("FETCH", u, "(BODY.PEEK[HEADER.FIELDS (DATE FROM TO SUBJECT MESSAGE-ID)])")  # PEEK: does not mark as read
            msg = email.message_from_bytes(md[0][1]); h = hdr_summary(u.decode(), msg)
            if a.query and a.query.lower() not in (h["subject"] + h["from"]).lower(): continue
            out.append(h)
        c.logout()
        print(json.dumps(out, ensure_ascii=False, indent=1))

def cmd_read(a):
    with service_lock("yandex"):
        c = imap(); c.select(find_folder(c, a.folder), readonly=True)
        typ, md = c.uid("FETCH", a.uid, "(BODY.PEEK[])")
        msg = email.message_from_bytes(md[0][1])
        h = hdr_summary(a.uid, msg); h["attachments"] = [dec(p.get_filename()) for p in msg.walk() if p.get_filename()]
        h["body"] = body_text(msg, a.max_chars); c.logout()
        print(json.dumps(h, ensure_ascii=False, indent=1))

def cmd_draft(a):
    """Save a draft: into local queue AND IMAP Drafts folder so Vika can see it in Yandex. Sends nothing."""
    m = EmailMessage(); m["From"] = USER; m["To"] = a.to; m["Subject"] = a.subject
    if a.cc: m["Cc"] = a.cc
    if a.in_reply_to: m["In-Reply-To"] = a.in_reply_to; m["References"] = a.in_reply_to
    m["Date"] = formatdate(localtime=True); m["Message-ID"] = make_msgid(domain="yandex.ru")
    body = open(a.body_file).read() if a.body_file else a.body
    m.set_content(body)
    did = fp(a.to, a.subject, body)
    with service_lock("yandex"):
        c = imap(); folder = find_folder(c, "drafts")
        c.append(folder, "\\Draft", None, m.as_bytes()); c.logout()
    json.dump({"to": a.to, "cc": a.cc, "subject": a.subject, "body": body, "in_reply_to": a.in_reply_to,
               "message_id": m["Message-ID"], "sent": False}, open(os.path.join(DRAFTS_DIR, did + ".json"), "w"), ensure_ascii=False)
    log("yandex", "draft_saved", draft=did, to=a.to, subject=a.subject)
    print(f"DRAFT_ID={did} saved (also in Yandex Drafts). NOT sent. Show Vika the exact text and get her 'да'.")

def cmd_drafts(a):
    for f in sorted(os.listdir(DRAFTS_DIR)):
        d = json.load(open(os.path.join(DRAFTS_DIR, f)))
        print(f[:-5], "SENT" if d["sent"] else "pending", d["to"], "|", d["subject"])

def cmd_send(a):
    quote = require_approval(a)
    path = os.path.join(DRAFTS_DIR, a.draft_id + ".json")
    if not os.path.exists(path): sys.exit("ERROR: no such draft id")
    d = json.load(open(path))
    if d["sent"]: sys.exit("REFUSED: this draft was already sent (once only).")
    m = EmailMessage(); m["From"] = USER; m["To"] = d["to"]; m["Subject"] = d["subject"]
    if d.get("cc"): m["Cc"] = d["cc"]
    if d.get("in_reply_to"): m["In-Reply-To"] = d["in_reply_to"]; m["References"] = d["in_reply_to"]
    m["Date"] = formatdate(localtime=True); m["Message-ID"] = make_msgid(domain="yandex.ru"); m.set_content(d["body"])
    rcpt = [x for x in re.split(r"[,;]", d["to"] + "," + (d.get("cc") or "")) if x.strip()]
    with service_lock("yandex"):
        s = SMTP_SSL("smtp.yandex.ru", 465, timeout=30); s.login(USER, pwd())
        s.send_message(m, to_addrs=[parseaddr(x)[1] for x in rcpt]); s.quit()
    d["sent"] = True; json.dump(d, open(path, "w"), ensure_ascii=False)
    log("yandex", "sent", draft=a.draft_id, to=d["to"], subject=d["subject"], approval=quote)
    print("SENT once. Verify in Sent folder: yandex_mail.py list --folder sent --limit 3")

p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
sp.add_parser("health").set_defaults(f=cmd_health)
sp.add_parser("folders").set_defaults(f=cmd_folders)
x = sp.add_parser("list"); x.set_defaults(f=cmd_list)
x.add_argument("--folder", default="inbox"); x.add_argument("--limit", type=int, default=20)
x.add_argument("--since"); x.add_argument("--unseen", action="store_true"); x.add_argument("--sender"); x.add_argument("--query")
x = sp.add_parser("read"); x.set_defaults(f=cmd_read)
x.add_argument("uid"); x.add_argument("--folder", default="inbox"); x.add_argument("--max-chars", type=int, default=6000)
x = sp.add_parser("draft"); x.set_defaults(f=cmd_draft)
x.add_argument("--to", required=True); x.add_argument("--cc"); x.add_argument("--subject", required=True)
x.add_argument("--body"); x.add_argument("--body-file"); x.add_argument("--in-reply-to")
sp.add_parser("drafts").set_defaults(f=cmd_drafts)
x = sp.add_parser("send"); x.set_defaults(f=cmd_send); x.add_argument("draft_id"); x.add_argument("--approved-by-vika")
a = p.parse_args()
if a.cmd == "draft" and not (a.body or a.body_file): sys.exit("need --body or --body-file")
a.f(a)
