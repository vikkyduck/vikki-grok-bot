#!/usr/bin/env python3
"""Проверки очереди без Telegram и без сети. Запуск: python3 test_reliability.py"""
import io, os, sys, tempfile, contextlib
from types import SimpleNamespace

ROOT = tempfile.mkdtemp(prefix="tgfix-")
os.environ["TG_BOT_DATA"] = os.path.join(ROOT, "data")
os.environ["TG_BOT_STATE"] = os.path.join(ROOT, "state")
os.environ["TG_BOT_LOGS"] = os.path.join(ROOT, "logs")
os.environ["TG_BOT_ALLOWLIST"] = os.path.join(ROOT, "allow.json")
os.environ["TG_BOT_NOW"] = "2026-12-04 12:00"
os.environ.pop("TG_EVA_READER_BOT_TOKEN", None)
os.environ.pop("TG_ALERT_CHAT_ID", None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg_bot as T
import tg_poll as P

fails = 0

def check(name, cond):
    global fails
    if cond:
        print("OK", name)
    else:
        fails += 1
        print("FAIL", name)

def test_offset_stops_on_store_error():
    seen = []
    real = T.store_update
    def boom(c, u):
        if u["update_id"] == 2:
            raise RuntimeError("disk")
        seen.append(u["update_id"])
    T.store_update = boom
    try:
        off = T.apply_updates(None, [{"update_id": 1}, {"update_id": 2}, {"update_id": 3}])
    finally:
        T.store_update = real
    check("offset stops before failed update", off == 2 and seen == [1])

def test_offset_none_when_first_fails():
    real = T.store_update
    T.store_update = lambda c, u: (_ for _ in ()).throw(RuntimeError("no"))
    try:
        off = T.apply_updates(None, [{"update_id": 9}])
    finally:
        T.store_update = real
    check("first failure does not ack", off is None)

def test_all_owners_polled():
    allow = {"bots": {"Ника": {}, "Мира": {}, "Варвар": {}, "Тома": {}}}
    names = P.bots_to_poll(allow)
    check("poll includes owners outside the old five", names == ["Ника", "Мира", "Варвар", "Тома"])

def test_ack_does_not_skip():
    P.pending_save({"Мира": {"rowid": 10, "attempts": 1}})
    ok, msg = P.commit_ack("Мира", 11)
    check("ack refuses a row that was not delivered", (not ok) and "REFUSED" in msg)
    ok, msg = P.commit_ack("Мира", 10)
    check("ack closes the delivered row", ok and T.cursor_get("poll-Мира").get("rowid") == 10)
    ok, _ = P.commit_ack("Мира", 10)
    check("second ack is a no-op", ok)

def test_check_keeps_unshown_prefix():
    allow = {"bots": {"Мира": {"chats": [1]}}}
    T._write_json_atomic(os.environ["TG_BOT_ALLOWLIST"], allow)
    c = T.open_db()
    c.execute("INSERT INTO chats(id,type,title) VALUES(1,'group','Чат Миры')")
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,sender_name) VALUES(1,1,'старое',100,'Аня')")
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,sender_name) VALUES(1,2,'новое',200,'Боря')")
    c.commit(); c.close()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        T.cmd_check(SimpleNamespace(bot="Мира", hours="9-20", peek=False, weekends=False, force=True, limit=1))
    out = buf.getvalue()
    first = int(T.cursor_get("check-Мира").get("rowid") or 0)
    check("check shows the older row first and does not jump to the end", "старое" in out and "новое" not in out and first == 1)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        T.cmd_check(SimpleNamespace(bot="Мира", hours="9-20", peek=False, weekends=False, force=True, limit=1))
    out = buf.getvalue()
    check("the next check returns the row that used to be dropped", "новое" in out and int(T.cursor_get("check-Мира").get("rowid") or 0) == 2)

def test_alert_without_chat_is_visible():
    sent, err = T.notify_owner("webhook-409", "тест")
    check("missing alert chat is recorded, not pretended sent", (not sent) and err == "no TG_ALERT_CHAT_ID")

def test_memory_survives_and_stays_scoped():
    it = T.memory_add("Ника", "Ждет да Вики на черновик ролика", "Ника")
    shared = T.memory_add("Клео", "Общее: созвон перенесен", "all")
    check("own note is visible to its bot", any(x["id"] == it["id"] for x in T.memory_open("Ника")))
    check("other bot does not see a scoped note", all(x["id"] != it["id"] for x in T.memory_open("Соня")))
    check("shared note is visible to every bot", any(x["id"] == shared["id"] for x in T.memory_open("Соня")))
    check("done removes it from the open list", T.memory_done(it["id"]) and all(x["id"] != it["id"] for x in T.memory_open("Ника")))
    try:
        T.memory_add("Ника", "api_hash=secret", "Ника")
        check("secret is refused", False)
    except SystemExit:
        check("secret is refused", True)

def test_memory_backup_restores_after_delete():
    T.memory_add("Клео", "первое", "all")
    T.memory_add("Клео", "второе", "all")
    copies = T.memory_backup_files()
    check("backup written in both places", len(copies) >= 2)
    os.remove(T.MEMORY_PATH)
    check("live memory file removed", not os.path.exists(T.MEMORY_PATH))
    src, n = T.memory_restore()
    texts = [it["text"] for it in T.memory_load()]
    check("restore brings both notes back", n >= 2 and "первое" in texts and "второе" in texts and src)
    for i in range(3):
        T.memory_backup([{"id": i, "status": "open", "text": "x", "scope": "all", "by": "t"}], keep=2)
    for folder in T.memory_backup_dirs():
        names = [p for p in os.listdir(folder) if p.startswith("memory-")]
        check("old backups are trimmed", len(names) <= 2)

def test_drive_without_token_leaves_local_memory():
    os.environ.pop("GDRIVE_ACCESS_TOKEN", None)
    T.memory_add("Клео", "локально, пока нет ключа Диска", "all")
    ok, err = T.memory_drive_push(T.memory_load())
    check("sheet is not touched without a token", ok is False and err == "no token")
    check("local note still exists", any(it["text"] == "локально, пока нет ключа Диска" for it in T.memory_load()))

if __name__ == "__main__":
    test_offset_stops_on_store_error()
    test_offset_none_when_first_fails()
    test_all_owners_polled()
    test_ack_does_not_skip()
    test_check_keeps_unshown_prefix()
    test_alert_without_chat_is_visible()
    test_memory_survives_and_stays_scoped()
    test_memory_backup_restores_after_delete()
    test_drive_without_token_leaves_local_memory()
    if fails:
        print(fails, "failed")
        sys.exit(1)
    print("all passed")
