#!/usr/bin/env python3
"""tg_poll.py - один цикл обхода чатов без ИИ. Вызывается из tg_poll_loop.sh каждые 15 минут пн-пт 9:00-20:00 МСК.
Только читает базу сборщика (getUpdates не вызывает, в Telegram ничего не пишет). Собирает новое по чатам Ники, Варвара, Сони, Зои, Веры
и по чатам без хозяина (без двойного учета: у чата с хозяином учет только у хозяина). Нового нет - тишина.
Есть новое - один POST JSON на URL из /workspace/shared-data/secrets/tg_webhook.url с Bearer-секретом из tg_webhook.secret.
Секрет и URL читаются из файлов внутри скрипта, нигде не печатаются и не логируются. Лог: logs/poll_loop.log, только счетчики, без текстов.
Курсоры (state/cursors/) сдвигаются только после ответа 2xx. Правило пробуждения: хотя бы одно входящее сообщение (не от Вики).
Сообщения только от Вики остаются в очереди и уходят вместе со следующим входящим как контекст.
Использование: tg_poll.py once [--force] [--test] [--per-bot N] [--no-commit] [--dry-run]"""
import argparse, json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime
from types import SimpleNamespace

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tg_bot as T

SECRETS = os.environ.get("TG_SECRETS_DIR", "/workspace/shared-data/secrets")
POLL_LOG = os.path.join(T.LOGS, "poll_loop.log")
BOTS = ["Ника", "Варвар", "Соня", "Зоя", "Вера"]
UNOWNED = "без хозяина"
MAX_BODY = 20000
TEXT_CAP = 300

def log(msg):
    os.makedirs(T.LOGS, exist_ok=True)
    with open(POLL_LOG, "a", encoding="utf-8") as f:
        f.write(f"{T.now_msk():%F %T} {msg}\n")

def collect(c):
    allow = T.load_allowlist()
    chats = c.execute("SELECT * FROM chats").fetchall()
    cmap = {r["id"]: r for r in chats}
    own = T.owners(c)
    owned = T.owners_by_chat(chats, allow)
    ure, mre = T.compile_patterns(allow)
    private = {int(k) for k in (allow.get("private_ids_never_share") or {}) if re.fullmatch(r"-?\d+", str(k))}
    maxrow = c.execute("SELECT COALESCE(MAX(rowid),0) m FROM messages").fetchone()["m"]
    groups = {}
    def fetch(ids, last):
        if not ids: return []
        q = f"SELECT rowid AS rid, * FROM messages WHERE rowid>? AND rowid<=? AND chat_id IN ({','.join('?'*len(ids))}) ORDER BY rowid"
        return c.execute(q, [last, maxrow] + list(ids)).fetchall()
    for bot in BOTS:
        if bot not in (allow.get("bots") or {}): continue
        specs, notes = T._entry_chats(allow["bots"][bot])
        matched, _missing = T.resolve_specs(chats, specs)
        ids = [r["id"] for r in matched]
        cname = "check-" + bot
        last = int(T.cursor_get(cname).get("rowid", 0))
        groups[bot] = {"rows": fetch(ids, last), "cursor": cname, "notes": notes, "maxrow": maxrow}
    free_ids = [r["id"] for r in chats if r["id"] not in owned]
    cname = "poll-triage"
    last = int(T.cursor_get(cname).get("rowid", 0))
    groups[UNOWNED] = {"rows": fetch(free_ids, last), "cursor": cname, "notes": {}, "maxrow": maxrow}
    return groups, cmap, own, ure, mre, private

def record(r, g, cmap, own, ure, mre, private):
    ch = cmap.get(r["chat_id"])
    is_own = bool(r["sender_id"] and r["sender_id"] in own)
    text = (r["text"] or "").strip()
    if r["chat_id"] in private:
        shown = "[личное, текст не передан]"
    elif text:
        shown = T._snip(text, TEXT_CAP)
    else:
        shown = f"[{r['media_type']}]" if r["media_type"] else "[без текста]"
    flags = []
    if text and not is_own:
        if ure.search(text): flags.append("срочное слово")
        if mre.search(text): flags.append("упоминание Вики")
    rec = {"chat": (ch["title"] if ch else str(r["chat_id"])), "chat_id": r["chat_id"], "author": "ВИКА" if is_own else (r["sender_name"] or "?"),
           "time": datetime.fromtimestamp(r["ts"], T.MSK).strftime("%d.%m %H:%M"), "text": shown, "visible": T.visible_note(g["notes"], ch) if ch is not None else ""}
    if flags: rec["flags"] = flags
    return rec, is_own

def build(groups, cmap, own, ure, mre, private, per_bot=10):
    """Каждый бот с новым получает последние per_bot сообщений с текстом (до 300 символов). Бюджет тела делится поровну между ботами.
    Пропущенные более старые сообщения считаются по каждому чату (skipped), читать их можно командой read --bot ИМЯ.
    После успешного POST курсор сдвигается за все сообщения группы."""
    active = {}
    for name, g in groups.items():
        rows = g["rows"]
        if not rows: continue
        if all(bool(r["sender_id"] and r["sender_id"] in own) for r in rows):
            continue   # только свои сообщения Вики: не будим, курсор стоит, они уйдут контекстом со следующим входящим
        active[name] = g
    hits, counts, skipped, commits = {}, {}, {}, {}
    if not active: return hits, counts, skipped, commits
    share = (MAX_BODY - 600 - 200 * len(active)) // len(active)
    for name, g in active.items():
        rows = g["rows"]
        cand = rows[-per_bot:] if per_bot else []
        recs = [record(r, g, cmap, own, ure, mre, private)[0] for r in cand]
        def size_of(lst): return sum(len(json.dumps(x, ensure_ascii=False).encode("utf-8")) + 2 for x in lst)
        while recs and size_of(recs) > share:
            recs.pop(0); cand = cand[1:]   # выбрасываем самые старые из выбранных
        kept_ids = {r["rid"] for r in cand}
        sk = {}
        for r in rows:
            if r["rid"] in kept_ids: continue
            ch = cmap.get(r["chat_id"]); t = ch["title"] if ch else str(r["chat_id"])
            sk[t] = sk.get(t, 0) + 1
        hits[name] = recs; counts[name] = len(rows)
        if sk: skipped[name] = sk
        commits[g["cursor"]] = g["maxrow"]
    return hits, counts, skipped, commits

def post(body):
    try:
        url = open(os.path.join(SECRETS, "tg_webhook.url"), encoding="utf-8").read().strip()
        secret = open(os.path.join(SECRETS, "tg_webhook.secret"), encoding="utf-8").read().strip()
    except OSError:
        return None, "no secret files"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_err = "?"
    for use_proxy in (True, False):
        handlers = [urllib.request.ProxyHandler({"https": f"http://{T.PROXY}", "http": f"http://{T.PROXY}"})] if use_proxy else [urllib.request.ProxyHandler({})]
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + secret})
        try:
            with opener.open(req, timeout=25) as r:
                return r.status, "ok"
        except urllib.error.HTTPError as e:
            return e.code, "http error"
        except Exception as e:
            last_err = f"network error {type(e).__name__} via {'proxy' if use_proxy else 'direct'}"
    return None, last_err

def once(a):
    gate_args = SimpleNamespace(force=a.force, hours="9-20", weekends=False)
    reason = T.gate(gate_args, (9, 20))
    if reason:
        log(f"skip: {reason}"); return 0
    c = T.open_db(True)
    groups, cmap, own, ure, mre, private = collect(c)
    hits, counts, trunc, commits = build(groups, cmap, own, ure, mre, private, a.per_bot)
    pending = {k: len(g["rows"]) for k, g in groups.items() if g["rows"]}
    if not hits:
        log("cycle: NONE" + (f" (только свои сообщения Вики в очереди: {sum(pending.values())})" if pending else "")); return 0
    body = {"ts": T.now_msk().isoformat(timespec="seconds"), "hits": hits, "counts": counts}
    if trunc: body["skipped"] = trunc
    if a.test: body["test"] = True; body["note"] = "тест: проверка канала, курсоры не сдвигались" if a.no_commit else "тест"
    summary = " ".join(f"{k}={len(v)}/{counts[k]}" for k, v in hits.items()) + (" | пропущено: " + " ".join(f"{k}={sum(v.values())}" for k, v in trunc.items()) if trunc else "")
    if a.dry_run:
        print(f"DRY: {summary} bytes={len(json.dumps(body, ensure_ascii=False).encode('utf-8'))}"); return 0
    status, info = post(body)
    ok = status is not None and 200 <= status < 300
    if ok and not a.no_commit:
        for name, rid in commits.items(): T.cursor_forward(name, rid)
    log(f"cycle: HIT {summary} post={status if status is not None else info} " + ("committed" if ok and not a.no_commit else ("not committed (no-commit)" if ok else "NOT committed, retry next cycle")) + (" test" if a.test else ""))
    print(f"{'OK' if ok else 'FAIL'}: {summary} post={status if status is not None else info}")
    return 0 if ok else 3

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--force", action="store_true"); x.add_argument("--test", action="store_true")
    x.add_argument("--per-bot", type=int, default=10, help="сколько последних сообщений с текстом отдавать каждому боту"); x.add_argument("--no-commit", action="store_true"); x.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    sys.exit(once(a))
if __name__ == "__main__": main()
