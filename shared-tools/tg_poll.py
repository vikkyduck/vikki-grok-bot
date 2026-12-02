#!/usr/bin/env python3
"""tg_poll.py - один цикл обхода чатов без ИИ. Вызывается из tg_poll_loop.sh каждые 15 минут пн-пт 9:00-20:00 МСК.
Только читает базу сборщика (getUpdates не вызывает, в Telegram ничего не пишет). Собирает новое по чатам Ники, Варвара, Сони, Зои, Веры
и по чатам без хозяина (без двойного учета: у чата с хозяином учет только у хозяина). Нового нет - тишина.
Есть новое - один POST JSON на URL из /workspace/shared-data/secrets/tg_webhook.url с Bearer-секретом из tg_webhook.secret.
Секрет и URL читаются из файлов внутри скрипта, нигде не печатаются и не логируются. Лог: logs/poll_loop.log, только счетчики, без текстов.
Курсоры (state/cursors/) сдвигаются только после ответа 2xx. Правило пробуждения: хотя бы одно входящее сообщение (не от Вики).
Сообщения только от Вики остаются в очереди и уходят вместе со следующим входящим как контекст.
Использование: tg_poll.py once [--force] [--test] [--per-bot N] [--no-commit] [--dry-run]"""
import argparse, fcntl, json, os, re, sys, time, urllib.request, urllib.error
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

MAX_ROUNDS = 3   # максимум POST на один webhook за цикл, остаток переносится на следующий цикл (курсор встает за последним отправленным)

def build(groups, cmap, own, ure, mre, private, per_bot=0):
    """Ничего не выбрасываем (правка Ники 02.12.2026): все новые сообщения бота режутся на части по размеру тела (MAX_BODY), каждая часть - отдельный POST.
    Не больше MAX_ROUNDS частей за цикл, остаток остается за курсором и придет в следующем цикле. per_bot>0 - только для ручных тестов (обрезка по числу).
    Возвращает plan[имя] = chunks (списки записей), last_rids (последний rowid каждой части), count, carried, cursor, maxrow."""
    active = {}
    for name, g in groups.items():
        rows = g["rows"]
        if not rows: continue
        if all(bool(r["sender_id"] and r["sender_id"] in own) for r in rows):
            continue   # только свои сообщения Вики: не будим, курсор стоит, они уйдут контекстом со следующим входящим
        active[name] = g
    plan = {}
    if not active: return plan
    ng = len([n for n in active if n not in OWN_HOOKS]) or 1
    def size_of_one(x): return len(json.dumps(x, ensure_ascii=False).encode("utf-8")) + 2
    for name, g in active.items():
        share = (MAX_BODY - 800) if name in OWN_HOOKS else (MAX_BODY - 600 - 200 * ng) // ng
        rows = g["rows"][-per_bot:] if per_bot else g["rows"]
        chunks, cur, size = [], [], 0
        for r in rows:
            rec = record(r, g, cmap, own, ure, mre, private)[0]; sz = size_of_one(rec)
            if cur and size + sz > share:
                chunks.append(cur); cur, size = [], 0
            cur.append((r["rid"], rec)); size += sz
        if cur: chunks.append(cur)
        sent = chunks[:MAX_ROUNDS]
        carried = sum(len(c) for c in chunks[MAX_ROUNDS:])
        plan[name] = {"chunks": [[rec for _, rec in c] for c in sent], "last_rids": [c[-1][0] for c in sent], "count": len(g["rows"]),
                      "carried": carried, "cursor": g["cursor"], "maxrow": g["maxrow"]}
    return plan

NIKA_HOOK = "tg_webhook_nika"   # Ника будится своим webhook (решение Вики 02.12.2026), остальные - общим tg_webhook
OWN_HOOKS = {"Ника": NIKA_HOOK, "Варвар": "tg_webhook_varya"}   # Варвар - свой webhook с 02.12.2026 18:xx (просьба Вики)

def post(body, hook="tg_webhook"):
    try:
        url = open(os.path.join(SECRETS, hook + ".url"), encoding="utf-8").read().strip()
        secret = open(os.path.join(SECRETS, hook + ".secret"), encoding="utf-8").read().strip()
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

def _is2xx(st): return st is not None and 200 <= st < 300


ALERT_FILE = "poll_alert.json"
ALERT_AFTER = 3   # подряд не-2xx на один hook -> файл state/poll_alert.json и строка ALERT в лог (без пробуждения агентов)

def once_lock_path():
    return os.path.join(T.STATE, "tg_poll_once.lock")

def alert_path():
    return os.path.join(T.STATE, ALERT_FILE)

def alert_load():
    try:
        return json.load(open(alert_path(), encoding="utf-8"))
    except (OSError, ValueError):
        return {"hooks": {}}

def alert_save(data):
    os.makedirs(T.STATE, exist_ok=True)
    path = alert_path(); tmp = path + ".tmp"
    json.dump(data, open(tmp, "w", encoding="utf-8"), ensure_ascii=False)
    os.replace(tmp, path)

def alert_note(res):
    """Учет исхода POST по каждому hook за цикл. 2xx сбрасывает счетчик. Не-2xx подряд ALERT_AFTER раз - сигнал в файл и лог."""
    if not res:
        return
    data = alert_load()
    hooks = data.setdefault("hooks", {})
    now = T.now_msk().strftime("%F %T")
    for hook, (st, inf) in res.items():
        if _is2xx(st):
            prev = hooks.pop(hook, None)
            if prev and int(prev.get("count") or 0) >= ALERT_AFTER:
                log(f"ALERT cleared hook={hook}")
            continue
        code = str(st if st is not None else inf)
        prev = hooks.get(hook) or {}
        n = int(prev.get("count") or 0) + 1
        rec = {"since_msk": prev.get("since_msk") or now, "count": n, "code": code, "updated_msk": now,
               "alert": n >= ALERT_AFTER}
        hooks[hook] = rec
        if n >= ALERT_AFTER:
            log(f"ALERT hook={hook} fail={n} code={code} since={rec['since_msk']}")
    alert_save(data)

def once(a):
    os.makedirs(T.STATE, exist_ok=True)
    lk = open(once_lock_path(), "a+")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log("skip: another once already running")
        return 0
    gate_args = SimpleNamespace(force=a.force, hours="9-20", weekends=False)
    reason = T.gate(gate_args, (9, 20))
    if reason:
        log(f"skip: {reason}"); return 0
    c = T.open_db(True)
    groups, cmap, own, ure, mre, private = collect(c)
    plan = build(groups, cmap, own, ure, mre, private, a.per_bot)
    pending = {k: len(g["rows"]) for k, g in groups.items() if g["rows"]}
    if not plan:
        log("cycle: NONE" + (f" (только свои сообщения Вики в очереди: {sum(pending.values())})" if pending else "")); return 0
    sentn = lambda p: sum(len(ch) for ch in p["chunks"])
    summary = " ".join(f"{k}={sentn(p)}/{p['count']}" for k, p in plan.items())
    carry = {k: p["carried"] for k, p in plan.items() if p["carried"]}
    if carry: summary += " | перенос на след. цикл: " + " ".join(f"{k}={v}" for k, v in carry.items())
    if a.dry_run:
        for k, p in plan.items():
            print(f"DRY {k}: частей={len(p['chunks'])} байт={[len(json.dumps(ch, ensure_ascii=False).encode('utf-8')) for ch in p['chunks']]} перенос={p['carried']}")
        print(f"DRY: {summary}"); return 0
    ts = T.now_msk().isoformat(timespec="seconds")
    done = {k: 0 for k in plan}      # сколько частей бота реально ушло 2xx
    res = {}                         # hook -> последний (status, info)
    failed = set()                   # hook, на котором была ошибка: дальше части ему не шлем в этом цикле
    rounds = max(len(p["chunks"]) for p in plan.values())
    for rnd in range(rounds):
        # свои webhook: Ника и Варвар (решения Вики 02.12.2026), остальные - общим tg_webhook
        batches = []
        for bname, hook in OWN_HOOKS.items():
            if bname in plan and rnd < len(plan[bname]["chunks"]): batches.append((hook, [bname]))
        gen = [n for n in plan if n not in OWN_HOOKS and rnd < len(plan[n]["chunks"])]
        if gen: batches.append(("tg_webhook", gen))
        for hook, names in batches:
            if hook in failed: continue
            body = {"ts": ts, "hits": {n: plan[n]["chunks"][rnd] for n in names}, "counts": {n: plan[n]["count"] for n in names}}
            tot = max(len(plan[n]["chunks"]) for n in names)
            if tot > 1 or any(plan[n]["carried"] for n in names):
                body["part"] = f"{rnd + 1}/{tot}"
                cr = {n: plan[n]["carried"] for n in names if plan[n]["carried"] and rnd + 1 == len(plan[n]["chunks"])}
                if cr: body["carried"] = cr; body["note"] = "остаток сообщений придет следующим циклом, ничего не потеряно"
            if a.test: body["test"] = True
            st, inf = post(body, hook)
            res[hook] = (st, inf)
            if _is2xx(st):
                for n in names: done[n] = rnd + 1
            else:
                failed.add(hook)
        if rnd + 1 < rounds: time.sleep(1)
    if not a.no_commit:
        for name, p in plan.items():
            d = done[name]
            if d == 0: continue
            if d == len(p["chunks"]) and not p["carried"]: T.cursor_forward(p["cursor"], p["maxrow"])
            else: T.cursor_forward(p["cursor"], p["last_rids"][d - 1])
    ok = not failed
    alert_note(res)
    posts = " ".join(f"{h}={(v[0] if v[0] is not None else v[1])}" for h, v in res.items())
    log(f"cycle: HIT {summary} post={posts} " + ("committed" if ok and not a.no_commit else ("not committed (no-commit)" if ok else "NOT committed fully, retry next cycle")) + (" test" if a.test else ""))
    print(f"{'OK' if ok else 'FAIL'}: {summary} post={posts}")
    return 0 if ok else 3

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--force", action="store_true"); x.add_argument("--test", action="store_true")
    x.add_argument("--per-bot", type=int, default=0, help="только для тестов: ограничить число последних сообщений на бота (0 = без ограничения)"); x.add_argument("--no-commit", action="store_true"); x.add_argument("--dry-run", action="store_true")
    a = p.parse_args()
    sys.exit(once(a))
if __name__ == "__main__": main()
