#!/usr/bin/env python3
"""kam_meetings.py - бесплатный (без ИИ) сбор КАМ-встреч Вики на завтра из Яндекс Календаря (сквозной трек "встречи", правило Вики 02.12.2026 21:02).
Запуск: раз в день в 20:00 МСК пн-пт из tg_poll_loop.sh (и догоняющий до 23:00, если бокс проснулся позже). В пятницу берет понедельник.
Берет встречи через yandex_calendar.py list (пароль только из env, здесь не читается и не печатается).
Фильтр и люди проекта: state/kam_meetings_config.json (легко дополнять). Для отбора используются название, имя и email участников. Описание не используется.
Есть КАМ-встречи - один POST на webhook Ники (P.NIKA_HOOK, как tg_mail_poll.py и tg_rushes_poll.py). Нет встреч - тишина.
Не шлет повторно за одну дату: state/kam_meetings_state.json {"sent": {"YYYY-MM-DD": {...}}}; дата пишется только после ответа 2xx.
Использование:
  kam_meetings.py once [--date YYYY-MM-DD] [--dry-run] [--force] [--mark-sent]
  kam_meetings.py scan --from YYYY-MM-DD --to YYYY-MM-DD   (проверка фильтра: что отобрано и что нет, без POST)
  --dry-run: печатает текст, без POST и без записи state. --force: игнорировать state. --mark-sent: записать дату в state без POST."""
import argparse, html, json, os, re, subprocess, sys, time
from datetime import datetime, date, timedelta

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tg_bot as T
import tg_poll as P

BOT = "Ника"
STATE = getattr(T, "STATE", os.path.join(BASE, "state"))
CONFIG = os.path.join(STATE, "kam_meetings_config.json")
SENT = os.path.join(STATE, "kam_meetings_state.json")
MARK = "сигнал kam_meetings: составь Вике список, адженду, подготовку и поставь напоминания за час"
DAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]

def load_json(path, default):
    try:
        return json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return default

def fetch_events(d1, d2):
    r = subprocess.run([os.path.join(BASE, "yandex_calendar.py"), "list", "--from", d1.isoformat(), "--to", d2.isoformat()],
                       capture_output=True, text=True, timeout=90, cwd=BASE)
    if r.returncode != 0:
        raise RuntimeError("yandex_calendar.py list rc=%s: %s" % (r.returncode, (r.stderr or "")[-200:].replace("\n", " ")))
    return json.loads(r.stdout)

def is_all_day(e):
    return "T" not in (e.get("start") or "")

def rx(p): return re.compile(p, re.I)

def classify(e, cfg):
    """-> (matched: bool, reasons: [str])"""
    title = e.get("summary") or ""
    for p in cfg.get("exclude_title_patterns", []):
        if rx(p).search(title):
            return False, ["исключено по названию: " + p]
    if is_all_day(e) and not cfg.get("include_all_day"):
        return False, ["событие на весь день (не встреча)"]
    owner = {x.lower() for x in cfg.get("owner_emails", [])}
    reasons = []
    for p in cfg.get("title_patterns", []):
        m = rx(p).search(title)
        if m:
            reasons.append('в названии "%s"' % m.group(0)); break
    atts = [a for a in (e.get("attendees") or []) if (a.get("email") or "").lower() not in owner]
    for pr in cfg.get("people", []):
        why = None
        for p in pr.get("title", []):
            m = rx(p).search(title)
            if m: why = 'в названии "%s"' % m.group(0); break
        if not why:
            for a in atts:
                em = (a.get("email") or "").lower(); cn = a.get("cn") or ""
                if em in [x.lower() for x in pr.get("emails", [])]:
                    why = "участник %s" % pr["name"]; break
                if any(rx(p).search(cn) for p in pr.get("cn", [])):
                    why = "участник %s" % pr["name"]; break
        if why:
            reasons.append("%s: %s" % (pr["name"], why) if not why.startswith("участник") else why)
    return bool(reasons), reasons

def fmt_time(e):
    if is_all_day(e): return "весь день"
    s = datetime.fromisoformat(e["start"]); en = datetime.fromisoformat(e["end"])
    return "%s-%s МСК" % (s.strftime("%H:%M"), en.strftime("%H:%M"))

URL_RX = re.compile(r"https?://[^\s<>\"']+")
def meeting_link(e):
    cand = []
    for src in (e.get("location") or "", html.unescape(e.get("description") or "")):
        for u in URL_RX.findall(src):
            u = u.rstrip(".,;)")
            if "google.com/url?" in u: continue
            cand.append(u)
    for u in cand:
        VIDEO_HINTS = ("zoom", "meet.google", "telemost", "teams.", "webinar", "mts-link", "jazz")
        if any(h in u.lower() for h in VIDEO_HINTS):
            return u
    return "ссылки на встречу нет"

def people_line(e, cfg):
    owner = {x.lower() for x in cfg.get("owner_emails", [])}
    out = []
    for a in e.get("attendees") or []:
        em = (a.get("email") or "")
        if em.lower() in owner: continue
        name = None
        for pr in cfg.get("people", []):
            if em.lower() in [x.lower() for x in pr.get("emails", [])] or any(rx(p).search(a.get("cn") or "") for p in pr.get("cn", [])):
                name = pr["name"]; break
        out.append("%s <%s>" % (name or (a.get("cn") if a.get("cn") and "@" not in a.get("cn") else em), em))
    return ", ".join(out) if out else "участников в календаре нет"

def clean(s, n=400):
    s = html.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    s = re.sub(r"-::~.*?::-", " ", s, flags=re.S)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:n]

def target_date(today, override):
    if override: return date.fromisoformat(override)
    return today + timedelta(days=3 if today.weekday() == 4 else 1)   # пятница -> понедельник

def collect_for(d, cfg):
    evs = fetch_events(d, d)
    evs = [e for e in evs if (e.get("start") or "")[:10] == d.isoformat() or (is_all_day(e) and (e.get("start") or "")[:10] == d.isoformat())]
    seen, picked = set(), []
    for e in sorted(evs, key=lambda x: x.get("start") or ""):
        ok, why = classify(e, cfg)
        if not ok: continue
        key = (e.get("summary"), e.get("start"))
        if key in seen: continue
        seen.add(key); picked.append((e, why))
    return picked

def build_text(d, picked, cfg):
    lines = ["КАМ-встречи на %s (%s)" % (d.strftime("%d.%m.%Y"), DAYS_RU[d.weekday()])]
    for i, (e, why) in enumerate(picked, 1):
        lines.append("%d) %s | %s" % (i, fmt_time(e), e.get("summary") or "(без названия)"))
        lines.append("   участники: " + people_line(e, cfg))
        lines.append("   ссылка: " + meeting_link(e))
        desc = clean(e.get("description"))
        if desc: lines.append("   описание в календаре: " + desc)
        lines.append("   отобрана: " + "; ".join(why))
    lines.append(MARK)
    return "\n".join(lines)

def cmd_once(a):
    cfg = load_json(CONFIG, None)
    if cfg is None:
        P.log("kam_meetings ERROR: нет конфига"); print("FAIL: нет %s" % CONFIG); return 2
    now = T.now_msk()
    d = target_date(now.date(), a.date)
    ds = d.isoformat()
    st = load_json(SENT, {"sent": {}})
    if ds in st.get("sent", {}) and not a.force:
        P.log("kam_meetings: %s уже отправлена, пропуск" % ds); print("SKIP: %s уже в state" % ds); return 0
    if a.mark_sent:
        st.setdefault("sent", {})[ds] = {"at": now.isoformat(timespec="seconds"), "note": "отмечена вручную без POST"}
        json.dump(st, open(SENT, "w", encoding="utf-8"), ensure_ascii=False, indent=1); print("MARKED %s" % ds); return 0
    try:
        picked = collect_for(d, cfg)
    except Exception as ex:
        P.log("kam_meetings ERROR: %s" % str(ex)[:200]); print("FAIL: %s" % str(ex)[:200]); return 2
    if not picked:
        if not a.dry_run:
            st.setdefault("sent", {})[ds] = {"at": now.isoformat(timespec="seconds"), "count": 0, "note": "встреч нет, тишина"}
            json.dump(st, open(SENT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        P.log("kam_meetings: NONE на %s" % ds); print("NONE на %s" % ds); return 0
    text = build_text(d, picked, cfg)
    rec = {"chat": "Календарь Вики: КАМ-встречи", "chat_id": "calendar:kam_meetings", "author": "kam_meetings.py",
           "time": now.strftime("%d.%m %H:%M"), "text": text, "visible": "календарь, только Вика", "flags": ["kam_meetings"]}
    body = {"ts": now.isoformat(timespec="seconds"), "hits": {BOT: [rec]}, "counts": {BOT: len(picked)}, "source": "kam_meetings"}
    if a.dry_run:
        print(text); print("\nDRY: встреч=%d bytes=%d (POST не отправлен, state не изменен)" % (len(picked), len(json.dumps(body, ensure_ascii=False).encode("utf-8")))); return 0
    status, pinfo = P.post(body, P.NIKA_HOOK)
    ok = status is not None and 200 <= status < 300
    if ok:
        st.setdefault("sent", {})[ds] = {"at": now.isoformat(timespec="seconds"), "count": len(picked)}
        json.dump(st, open(SENT, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    P.log("kam_meetings: HIT %s встреч=%d post=%s %s" % (ds, len(picked), status if status is not None else pinfo, "committed" if ok else "NOT committed, retry"))
    print("%s: %s встреч=%d post=%s" % ("OK" if ok else "FAIL", ds, len(picked), status if status is not None else pinfo))
    return 0 if ok else 3

def cmd_scan(a):
    cfg = load_json(CONFIG, None)
    evs = fetch_events(date.fromisoformat(a.from_date), date.fromisoformat(a.to_date))
    n = 0
    for e in sorted(evs, key=lambda x: x.get("start") or ""):
        ok, why = classify(e, cfg)
        n += ok
        print("%s %s | %-6s | %s | %s" % ((e.get("start") or "")[:16], fmt_time(e).split(" ")[0], "ВЗЯТА" if ok else "нет", (e.get("summary") or "")[:60], "; ".join(why)))
    print("всего %d, отобрано %d" % (len(evs), n)); return 0

def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--date"); x.add_argument("--dry-run", action="store_true"); x.add_argument("--force", action="store_true"); x.add_argument("--mark-sent", action="store_true")
    y = sp.add_parser("scan"); y.add_argument("--from", dest="from_date", required=True); y.add_argument("--to", dest="to_date", required=True)
    a = p.parse_args()
    sys.exit(cmd_once(a) if a.cmd == "once" else cmd_scan(a))
if __name__ == "__main__": main()
