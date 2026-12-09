#!/usr/bin/env python3
"""tg_loop_guard.py - тревога Вике, если шаг цикла обхода (tg_poll_loop.sh) падает несколько циклов подряд. Без ИИ.
Зачем (09.12.2026): сбой шага оставался строкой "<шаг> rc=N" в logs/poll_loop.log. Проверка почты падала с 08.12 больше суток,
и никто об этом не знал.
Вызывает tg_poll_loop.sh в конце каждого цикла: tg_loop_guard.py --ran "voice poll mail rushes" (шаги, которые были в этом цикле).
Читает logs/poll_loop.log с места, где остановился в прошлый раз (state/loop_guard.json), и ищет строки "<шаг> rc=N" этого цикла.
Шаг упал ALERT_AFTER циклов подряд - тревога через tg_bot.notify_owner (причина loop-<шаг>, одно сообщение на сбой).
Шаг был в цикле и не упал - счетчик обнулен, тревога снята. Шаг, которого в цикле не было (вне своих часов), счетчик не трогает.
Коды, о которых шаг пишет Вике сам, не считаются: tg_voice.py 3 (нет faster-whisper), tg_poll.py 3 (webhook не принял сигнал).
В тревогу идут только имя шага, время, число циклов и код: строки лога не пересылаются, в них могут быть адреса и ответы сервисов.
Первый запуск только запоминает конец лога: старые сбои не считаются.
Использование: tg_loop_guard.py --ran "voice poll mail rushes" [--dry-run]"""
import argparse, os, re, sys

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tg_bot as T
import tg_poll as P

STATE_FILE = os.path.join(T.STATE, "loop_guard.json")
ALERT_AFTER = 3          # 3 цикла подряд = 45 минут
READ_MAX = 1 << 20       # за раз читаем не больше 1 МБ хвоста лога
STEPS = {   # шаг в логе цикла: (скрипт, что делает, что не работает, пока шаг падает)
    "voice": ("tg_voice.py", "расшифровка голосовых", "Голосовые не расшифровываются."),
    "poll": ("tg_poll.py", "обход чатов", "Боты не узнают о новых сообщениях в чатах."),
    "mail": ("tg_mail_poll.py", "проверка почты", "Новые письма не доходят до Ники."),
    "rushes": ("tg_rushes_poll.py", "комментарии Rushes", "Новые комментарии Rushes не доходят до Ники."),
    "kam_meetings": ("kam_meetings.py", "встречи КАМ на завтра", "Список встреч на завтра не ушел Нике."),
}
SELF_REPORTED = {("voice", 3), ("poll", 3)}
FAIL_LINE = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (\w+) rc=(\d+)\s*$")

def load():
    st = T._read_json(STATE_FILE, {})
    if not isinstance(st, dict):
        st = {}
    if not isinstance(st.get("steps"), dict):
        st["steps"] = {}
    return st

def read_new(offset):
    """Целые строки лога после offset и новое смещение. offset None (первый запуск) - только запомнить конец лога."""
    try:
        size = os.path.getsize(P.POLL_LOG)
    except OSError:
        return [], 0
    if not isinstance(offset, int) or offset < 0:
        return [], size
    start = offset if offset <= size else 0          # лог стал короче: его пересоздали, читаем с начала
    start = max(start, size - READ_MAX)
    with open(P.POLL_LOG, "rb") as f:
        f.seek(start)
        data = f.read(size - start)
    cut = data.rfind(b"\n") + 1                      # недописанную строку оставляем до следующего раза
    return data[:cut].decode("utf-8", "replace").splitlines(), start + cut

def failed_steps(lines):
    out = {}
    for line in lines:
        m = FAIL_LINE.match(line)
        if not m or m.group(1) not in STEPS:
            continue
        name, rc = m.group(1), int(m.group(2))
        if (name, rc) not in SELF_REPORTED:
            out[name] = rc
    return out

def detail(name, rec):
    script, what, effect = STEPS[name]
    code = str(rec["rc"]) + (" (не уложился во время)" if rec["rc"] == 124 else "")
    return (f"Шаг цикла обхода «{what}» ({script}) падает с {rec['since_msk']} МСК, циклов подряд: {rec['count']}, "
            f"последний код {code}. {effect} Лог на боксе: logs/poll_loop.log.")

def _count(rec):
    try:
        return int(rec.get("count") or 0)
    except (TypeError, ValueError):
        return 0

def run(ran, dry_run=False):
    st = load()
    lines, offset = read_new(st.get("offset"))
    failed = failed_steps(lines)
    steps = st["steps"]
    now = T.now_msk().strftime("%d.%m %H:%M")
    events = []
    for name in STEPS:
        if name not in ran and name not in failed:
            continue
        rec = steps.get(name)
        rec = rec if isinstance(rec, dict) else {}
        if name in failed:
            rec = {"count": _count(rec) + 1, "since_msk": rec.get("since_msk") or now,
                   "rc": failed[name], "updated_msk": now, "sent": bool(rec.get("sent"))}
            if rec["count"] >= ALERT_AFTER and not rec["sent"]:
                if dry_run:
                    events.append(f"would ALERT loop-{name} x{rec['count']} rc={rec['rc']}")
                else:
                    sent, err = T.notify_owner("loop-" + name, detail(name, rec))
                    rec["sent"] = sent
                    events.append(f"ALERT loop-{name} x{rec['count']} rc={rec['rc']} {'sent' if sent else 'not sent: ' + str(err)}")
            steps[name] = rec
        elif name in steps:
            steps.pop(name, None)
            if _count(rec) >= ALERT_AFTER:
                if not dry_run:
                    T.clear_owner_alert("loop-" + name)
                events.append(f"cleared loop-{name}")
    if not dry_run:
        T._write_json_atomic(STATE_FILE, {"offset": offset, "steps": steps})
        for e in events:
            P.log("guard: " + e)
    return events

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--ran", required=True, help='шаги этого цикла через пробел, например "voice poll mail rushes"')
    p.add_argument("--dry-run", action="store_true", help="ничего не писать и не слать, только показать")
    a = p.parse_args()
    events = run(a.ran.split(), a.dry_run)
    print("; ".join(events) if events else "OK: шагов, упавших подряд, нет")

if __name__ == "__main__":
    main()
