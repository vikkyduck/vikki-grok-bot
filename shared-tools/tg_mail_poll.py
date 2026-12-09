#!/usr/bin/env python3
"""tg_mail_poll.py - бесплатная проверка почты Вики на новые письма от <PERSON> (без ИИ).
Вызывается из tg_poll_loop.sh в те же часы, что и обход чатов (пн-пт 9-20 МСК, каждые 15 минут).
Читает INBOX через yandex_mail.py list --sender (письма не помечаются прочитанными). Новых писем нет - тишина.
Есть новое - один POST на тот же webhook Ники (формат как у tg_poll.py: hits.Ника), Bearer-секрет читает tg_poll.post.
Курсор: state/cursors/mail-watch.json (последний виденный uid), сдвигается только после ответа 2xx.
Первый запуск только запоминает текущий последний uid и не будит (старые письма не считаются новыми).
В POST уходят только отправитель, время, тема (до 300 символов), uid. Текст письма не передается: читать `yandex_mail.py read UID`.
Лог logs/poll_loop.log: только счетчики, без тем и адресов. Секреты не печатаются.
Использование: tg_mail_poll.py once [--force] [--dry-run] [--no-commit] [--test]"""
import argparse, json, os, subprocess, sys
from datetime import datetime
from email.utils import parsedate_to_datetime
from types import SimpleNamespace

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tg_bot as T
import tg_poll as P

SENDER = os.environ.get("MAIL_WATCH_SENDER", "<EMAIL>")
BOT = "Ника"
CURSOR = "mail-watch"
PY = os.path.join(BASE, "pyenv", "bin", "python")
if not os.access(PY, os.X_OK): PY = sys.executable

def _fetch_once():
    r = subprocess.run([PY, os.path.join(BASE, "yandex_mail.py"), "list", "--folder", "inbox", "--sender", SENDER, "--limit", "20"],
                       capture_output=True, text=True, timeout=100)
    if r.returncode != 0:
        # причина (последняя строка stderr, до 160 символов, пароль в ней не бывает) - в лог, раньше терялась
        err = (r.stderr or "").strip().splitlines()
        why = (err[-1][:160] if err else "no stderr")
        return None, f"yandex_mail rc={r.returncode}: {why}"
    try:
        items = json.loads(r.stdout)
    except ValueError:
        return None, "bad json"
    out = []
    for h in items:
        try: out.append((int(h["uid"]), h))
        except (KeyError, ValueError): continue
    return sorted(out), "ok"

def fetch():
    """Сбой IMAP через прокси бывает разовым (CONNECT_FAILED, обрыв, занят lock yandex у другого бота): одна повторная попытка через 20 сек."""
    import time
    try: items, info = _fetch_once()
    except subprocess.TimeoutExpired: items, info = None, "timeout 100s"
    if items is None:
        P.log(f"mail retry after: {info}")
        time.sleep(20)
        try: items, info2 = _fetch_once()
        except subprocess.TimeoutExpired: items, info2 = None, "timeout 100s"
        info = info2 if items is None else "ok (after retry)"
    return items, info

MAIL_ON_FLAG = "mail_watch.on"   # файл в state/: есть - проверка по IMAP работает, нет - выключена

def once(a):
    # 09.12.2026: с 08.12 прокси Grok обрывает IMAP (SSLEOFError на порту 993), и проверка каждые 15 минут только падала.
    # Письма теперь пересылает сама Яндекс Почта на адрес ботов в Grok, и письмо запускает рутину Ники. Поэтому IMAP выключен.
    # Включить снова: создать файл state/mail_watch.on. Пересылку тогда убрать, иначе Ника узнает о письме дважды.
    if not os.path.exists(os.path.join(T.STATE, MAIL_ON_FLAG)):
        P.log("mail: OFF"); print("OFF: проверка почты по IMAP выключена, нет state/" + MAIL_ON_FLAG); return 0
    reason = T.gate(SimpleNamespace(force=a.force, hours="9-20", weekends=False), (9, 20))
    if reason:
        P.log(f"mail skip: {reason}"); return 0
    items, info = fetch()
    if items is None:
        P.log(f"mail ERROR: {info}"); print(f"FAIL: {info}"); return 2
    cur = T.cursor_get(CURSOR)
    if "uid" not in cur:
        last = items[-1][0] if items else 0
        if not a.dry_run:
            T.cursor_set(CURSOR, {"uid": last, "checked_msk": T.msk(int(__import__("time").time())), "note": "init, без пробуждения"})
        P.log(f"mail: cursor init uid={last}"); print(f"INIT: cursor uid={last}"); return 0
    last = int(cur["uid"])
    new = [(u, h) for u, h in items if u > last]
    if not new:
        P.log("mail: NONE"); return 0
    recs = []
    for u, h in new[-10:]:
        try: tm = parsedate_to_datetime(h.get("date")).astimezone(T.MSK).strftime("%d.%m %H:%M")
        except Exception: tm = "?"
        recs.append({"chat": "Почта Вики: письмо от <PERSON>", "chat_id": f"mail:{SENDER}", "author": h.get("from") or SENDER,
                     "time": tm, "text": "Тема: " + T._snip(h.get("subject") or "(без темы)", 300) + f" | uid {u} | прочитать: yandex_mail.py read {u}",
                     "visible": "почта, только Вика", "flags": ["новое письмо"]})
    body = {"ts": T.now_msk().isoformat(timespec="seconds"), "hits": {BOT: recs}, "counts": {BOT: len(new)}, "source": "mail"}
    if a.test: body["test"] = True; body["note"] = "тест: проверка канала почты"
    if a.dry_run:
        print(f"DRY: {BOT}={len(recs)}/{len(new)} uids={[u for u,_ in new]} bytes={len(json.dumps(body, ensure_ascii=False).encode('utf-8'))}"); return 0
    status, pinfo = P.post(body, P.NIKA_HOOK)
    ok = status is not None and 200 <= status < 300
    if ok and not a.no_commit:
        T.cursor_set(CURSOR, {"uid": new[-1][0], "checked_msk": T.msk(int(__import__("time").time()))})
    P.log(f"mail: HIT {BOT}={len(recs)}/{len(new)} post={status if status is not None else pinfo} " + ("committed" if ok and not a.no_commit else ("not committed (no-commit)" if ok else "NOT committed, retry next cycle")) + (" test" if a.test else ""))
    print(f"{'OK' if ok else 'FAIL'}: {BOT}={len(recs)}/{len(new)} post={status if status is not None else pinfo}")
    return 0 if ok else 3

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--force", action="store_true"); x.add_argument("--dry-run", action="store_true")
    x.add_argument("--no-commit", action="store_true"); x.add_argument("--test", action="store_true")
    sys.exit(once(p.parse_args()))
if __name__ == "__main__": main()
