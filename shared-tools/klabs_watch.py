#!/usr/bin/env python3
"""Бесплатная проверка КЛАБС без ИИ (Соня). Будит рутину Сони через webhook только когда:
- в /updates есть agentUpdates (раз в час, курсор state/klabs_last_check.txt)
- эфир из /schedule начинается через 50-70 минут (проверка каждые 10 минут, повтор не шлет)
Секреты: /workspace/shared-data/secrets/klabs_webhook.{url,secret}, токен КЛАБС читает klabs.py. Ничего не печатает.
Запуск цикла: nohup setsid ./klabs_watch_loop.sh >/dev/null 2>&1 &
"""
import json, os, subprocess, sys, urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = os.path.join(HERE, "state", "klabs_watch_state.json")
SECRETS = "/workspace/shared-data/secrets"
LOG = os.path.join(HERE, "logs", "klabs_watch.log")

def log(msg):
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(datetime.now().strftime("%F %T ") + msg + "\n")

def klabs(*args):
    r = subprocess.run([sys.executable, os.path.join(HERE, "klabs.py"), *args], capture_output=True, text=True, timeout=90)
    if r.returncode != 0:
        raise RuntimeError(f"klabs {args[0]} rc={r.returncode}")
    return json.loads(r.stdout)

def post(payload):
    url = open(os.path.join(SECRETS, "klabs_webhook.url")).read().strip()
    secret = open(os.path.join(SECRETS, "klabs_webhook.secret")).read().strip()
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode(), method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "Authorization": "Bearer " + secret})
    with urllib.request.urlopen(req, timeout=30) as resp:
        log(f"posted {payload.get('kind')} http {resp.status}")

def load_state():
    try:
        return json.load(open(STATE))
    except Exception:
        return {"notified": [], "last_updates_hour": ""}

def parse_dt(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except Exception:
        return None

def check_schedule(st):
    data = klabs("schedule")
    items = data.get("items") or [] if isinstance(data, dict) else []
    now = datetime.now(timezone.utc)
    for it in items:
        if not isinstance(it, dict) or str(it.get("status", "")).lower() == "cancelled":
            continue
        start = None
        for k in ("startsAt", "startAt", "start", "when", "date", "time"):
            if k in it and parse_dt(it[k]):
                start = parse_dt(it[k]); break
        if not start:
            continue
        mins = (start - now).total_seconds() / 60
        sid = str(it.get("id") or it.get("title")) + "|" + start.isoformat()
        if 50 <= mins <= 70 and sid not in st["notified"]:
            post({"kind": "stream", "minutesToStart": round(mins), "item": it})
            st["notified"] = (st["notified"] + [sid])[-50:]

def check_updates(st):
    hour = datetime.now().strftime("%F %H")
    if st.get("last_updates_hour") == hour:
        return
    data = klabs("updates")
    st["last_updates_hour"] = hour
    au = data.get("agentUpdates") if isinstance(data, dict) else None
    if au:
        post({"kind": "agentUpdates", "agentUpdates": au})
    else:
        log("updates: no agentUpdates")

def main():
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    st = load_state()
    for fn in (check_schedule, check_updates):
        try:
            fn(st)
        except Exception as e:
            log(f"{fn.__name__} error {type(e).__name__}")
    json.dump(st, open(STATE, "w"), ensure_ascii=False)

if __name__ == "__main__":
    main()
