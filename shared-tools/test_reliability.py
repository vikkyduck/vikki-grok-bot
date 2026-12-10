#!/usr/bin/env python3
"""Проверки очереди без Telegram и без сети. Запуск: python3 test_reliability.py
Ключи бокса и токен Google тесты не читают: ни одна проверка не пишет Вике и не трогает настоящую таблицу памяти."""
import io, os, sys, json, stat, shutil, tempfile, contextlib
from datetime import datetime, timedelta
from types import SimpleNamespace

ROOT = tempfile.mkdtemp(prefix="tgfix-")
os.environ["TG_BOT_DATA"] = os.path.join(ROOT, "data")
os.environ["TG_BOT_STATE"] = os.path.join(ROOT, "state")
os.environ["TG_BOT_LOGS"] = os.path.join(ROOT, "logs")
os.environ["TG_BOT_ALLOWLIST"] = os.path.join(ROOT, "allow.json")
os.environ["TG_BOT_NOW"] = "2026-12-04 12:00"
os.environ.pop("TG_EVA_READER_BOT_TOKEN", None)
os.environ.pop("TG_ALERT_CHAT_ID", None)
# С 06.12.2026 инструменты берут ключи из файла секретов бокса, а токен Google с диска. Тестам - пустые пути:
# иначе проверка тревог написала бы Вике, а проверка памяти переписала бы настоящую таблицу.
os.environ["BOX_SECRETS_FILE"] = os.path.join(ROOT, "no-secrets.env")
os.environ["TG_GDRIVE_TOKEN_FILE"] = os.path.join(ROOT, "no-gdrive-token")
os.environ["TG_ALERT_CHAT_FILE"] = os.path.join(ROOT, "no-alert-chat")
os.environ["TG_SECRETS_DIR"] = os.path.join(ROOT, "no-webhook-secrets")
for _k in ("GDRIVE_ACCESS_TOKEN", "BOX_SECRETS_PREFER_FILE", "YANDEX_VU_CALENDAR_APP_PASSWORD", "YANDEX_VU_APP_PASSWORD"):
    os.environ.pop(_k, None)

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

def test_loop_logs_real_exit_code():
    # 09.12.2026: строка цикла 'шаг || echo "$(date ...) шаг rc=$?"' писала rc=0 при любом сбое: $? успевал стать кодом date.
    # Обертка date в tg_poll_loop.sh отдает код шага. Проверка в настоящем bash и тем же разбором строки, что у tg_loop_guard.py.
    import subprocess, tg_loop_guard as G
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "tg_poll_loop.sh"), encoding="utf-8").read()
    wrap = [l for l in src.splitlines() if l.startswith("date() {")]
    script = "\n".join(wrap[:1] + [
        "s3() { return 3; }; s124() { return 124; }",
        "s3 || echo \"$(date '+%F %T') voice rc=$?\"",
        "s124 || echo \"$(date '+%F %T') mail rc=$?\"",
        "TZ=Europe/Moscow date +%z"])
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20).stdout.splitlines()
    parsed = [G.FAIL_LINE.match(l) for l in out[:2]]
    check("poll loop: a failed step is logged with its own code (rc=3, rc=124), not the code of date",
          len(wrap) == 1 and all(parsed) and [(m.group(1), m.group(2)) for m in parsed] == [("voice", "3"), ("mail", "124")])
    check("poll loop: date with TZ= still works through the wrapper", out[2:] == ["+0300"])

def test_loop_catches_up_missed_boundary():
    # 10.12.2026: будильник КАМ перезапускал обход сразу после разморозки бокса, и цикл пропущенной границы пропадал.
    # Теперь новый обход догоняет границу, если ее цикл не дошел до конца (state/poll_loop.cycle_done). Настоящий bash
    # и настоящий tg_poll_loop.sh, функциями подменены только шаги (python3), timeout, flock и sleep: первый же sleep
    # останавливает обход. Функции, а не файлы-заглушки: временная папка может быть смонтирована без права запуска.
    import subprocess, time
    here = os.path.dirname(os.path.abspath(__file__))
    stubs = ('timeout() { shift; "$@"; }; flock() { return 0; }; python3() { echo "$1" >> "$LOOP_CALLS"; }; '
             'sleep() { echo sleep >> "$LOOP_CALLS"; kill -TERM $$; }; . "$0"')
    def run(marker):
        for _ in range(3):   # если во время прогона прошла граница 15 минут, прогон повторяется
            d = tempfile.mkdtemp(dir=ROOT)
            os.makedirs(os.path.join(d, "state"))
            shutil.copy(os.path.join(here, "tg_poll_loop.sh"), d)
            b = int(time.time()) // 900 * 900
            if marker is not None:
                with open(os.path.join(d, "state", "poll_loop.cycle_done"), "w") as f:
                    f.write(marker(b))
            try:
                subprocess.run(["bash", "-c", stubs, os.path.join(d, "tg_poll_loop.sh")], capture_output=True, timeout=30,
                               env=dict(os.environ, LOOP_CALLS=os.path.join(d, "calls")))
            except subprocess.TimeoutExpired:
                return None
            if int(time.time()) // 900 * 900 == b:
                break
        read = lambda *p: open(os.path.join(d, *p), encoding="utf-8").read() if os.path.exists(os.path.join(d, *p)) else ""
        return SimpleNamespace(boundary=b, calls=read("calls").split(), log=read("logs", "poll_loop.log"),
                               done=read("state", "poll_loop.cycle_done").strip(), heartbeat=read("state", "poll_loop.heartbeat").strip())
    def one_cycle_at_once(r):
        # ровно один цикл сразу: голосовые первыми, сторож шагов последним, потом обход ушел ждать следующую границу
        return (r is not None and r.calls[:1] == ["tg_voice.py"] and r.calls[-2:] == ["tg_loop_guard.py", "sleep"]
                and r.calls.count("tg_voice.py") == 1 and "CATCH-UP" in r.log and "WAKE-LATE" not in r.log and r.done == str(r.boundary))
    check("poll loop: the cycle of a boundary cut by a restart runs right after the start (CATCH-UP), once, then the loop waits",
          one_cycle_at_once(run(lambda b: str(b - 900))))
    check("poll loop: no marker (first start after the deploy) or a broken one - the loop also catches up",
          one_cycle_at_once(run(None)) and one_cycle_at_once(run(lambda b: "garbage")))
    r = run(lambda b: str(b))
    check("poll loop: the last boundary is done - a restart waits for the next one without an extra cycle",
          r is not None and r.calls == ["sleep"] and "CATCH-UP" not in r.log and r.done == str(r.boundary) and r.heartbeat.isdigit())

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

def test_memory_backup_order_does_not_rely_on_mtime():
    # 08.12.2026 на боксе: на Linux время изменения файла идет шагами ядра, у двух сохранений подряд оно часто одно.
    # Порядок брался по нему, а при равенстве по случайным цифрам в имени, и восстановление брало старую копию.
    note = lambda i, text: {"id": i, "status": "open", "text": text, "scope": "all", "by": "t"}
    first = T.memory_backup([note(1, "старое")], keep=2)
    second = T.memory_backup([note(1, "старое"), note(2, "новое")], keep=2)
    check("backup names follow the write order", first and second and os.path.basename(first[0]) < os.path.basename(second[0]))
    for path in T.memory_backup_files():
        os.utime(path, (1_700_000_000, 1_700_000_000))
    if os.path.exists(T.MEMORY_PATH):
        os.remove(T.MEMORY_PATH)
    T.memory_restore()
    check("restore takes the newest copy when file times are equal", [it["text"] for it in T.memory_load()] == ["старое", "новое"])
    third = T.memory_backup([note(3, "третье")], keep=2)
    names = {os.path.basename(p) for p in T.memory_backup_files()}
    check("trimming keeps the newest copy", third and os.path.basename(third[0]) in names)

def test_drive_without_token_leaves_local_memory():
    os.environ.pop("GDRIVE_ACCESS_TOKEN", None)
    T.memory_add("Клео", "локально, пока нет ключа Диска", "all")
    ok, err = T.memory_drive_push(T.memory_load())
    check("sheet is not touched without a token", ok is False and err == "no token")
    check("local note still exists", any(it["text"] == "локально, пока нет ключа Диска" for it in T.memory_load()))

# ---------------- 06.12.2026 ----------------

class _Resp:
    def __init__(self, body=b"{}"): self.body = body
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def read(self): return self.body

def test_sheet_is_exactly_200_rows():
    items = [{"id": i, "status": "open" if i % 3 == 0 else "done", "text": f"t{i}", "scope": "all", "by": "t"} for i in range(1, 301)]
    rows, dropped = T.memory_sheet_rows(items)
    ids = [r[0] for r in rows[1:] if r[0] != ""]
    check("sheet rows match the A1:G200 range (201 rows were refused by Sheets)", len(rows) == T.MEMORY_SHEET_ROWS == 200 and rows[0] == T.MEMORY_HEADER)
    check("every open note stays in the sheet", all(i in ids for i in range(3, 301, 3)))
    check("overflow is counted, the oldest closed notes go first", dropped == 101 and len(ids) == 199 and 299 in ids and 1 not in ids and ids == sorted(ids))
    sent = {}
    def fake_urlopen(req, timeout=None):
        sent["url"] = req.full_url; sent["method"] = req.get_method(); sent["body"] = json.loads(req.data.decode("utf-8"))
        return _Resp()
    real = T.urllib.request.urlopen
    T.urllib.request.urlopen = fake_urlopen
    os.environ["GDRIVE_ACCESS_TOKEN"] = "test-token-not-real"
    try:
        ok, err = T.memory_drive_push(items)
    finally:
        T.urllib.request.urlopen = real
        os.environ.pop("GDRIVE_ACCESS_TOKEN", None)
    status = T._read_json(os.path.join(T.STATE, "memory-drive-status.json"), {})
    check("push sends as many rows as the range holds", ok and sent.get("method") == "PUT" and len(sent["body"]["values"]) == 200 and sent["url"].count("G200") == 1)
    check("status says how many notes did not fit", status.get("ok") is True and status.get("dropped") == 101)

def test_unowned_ack_alias():
    check("ack command for unowned chats has no space in the bot name", P.ack_name(P.UNOWNED) == "unowned" and P.ack_name("Ника") == "Ника")
    check("an odd bot name is quoted for the shell", P.ack_name("Кто то") == "'Кто то'")
    P.pending_save({P.UNOWNED: {"rowid": 7, "attempts": 1}})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = P.cmd_ack(SimpleNamespace(bot="unowned", rowid=7))
    cur = int(T.cursor_get(P.poll_cursor_name(P.UNOWNED)).get("rowid") or 0)
    check("ack --bot unowned closes the unowned row", rc == 0 and buf.getvalue().startswith("OK") and cur == 7 and P.UNOWNED not in P.pending_load())

def test_memory_fits_in_body():
    for i in range(12):
        T.memory_add("Ника", f"длинная заметка {i} " + "слово " * 60, "Ника")
        T.memory_add("Клео", f"общая заметка {i} " + "слово " * 60, "all")
    body = {"rows": ["x" * 100] * 160}
    P.attach_memory(body, ["Ника", "Соня"])
    check("signal body with memory stays within MAX_BODY", P._size(body) <= P.MAX_BODY)
    check("notes that did not fit are counted, not dropped silently", "memory_more" in body)
    small = {"rows": []}
    P.attach_memory(small, ["Ника", "Соня"])
    mem = small.get("memory") or {}
    check("shared notes go once under all, own notes under the bot",
          len(mem.get("all", [])) == 8 and len(mem.get("Ника", [])) == 8 and "Соня" not in mem
          and all(it["text"].startswith("длинная") for it in mem["Ника"]) and all(not it["text"].startswith("длинная") for it in mem["all"]))

def test_api_survives_html_from_proxy():
    api = T.Api("0:test-not-real")
    api.opener = SimpleNamespace(open=lambda req, timeout=None: _Resp(b"<html>502 Bad Gateway</html>"))
    try:
        api.call("getMe"); msg = ""
    except RuntimeError as e:
        msg = str(e)
    check("HTML from the proxy is a clear error, not a crash", "not JSON" in msg)
    api.opener = SimpleNamespace(open=lambda req, timeout=None: _Resp(b'{"ok": false, "error_code": 401, "description": "Unauthorized"}'))
    try:
        api.call("getMe"); code = None
    except T.ApiError as e:
        code = e.code
    check("a revoked token is reported as 401 and treated as dead", code == 401 and code in T.TOKEN_DEAD)

def test_owner_name_is_not_trusted_after_business():
    c = T.open_db()
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,sender_id,sender_name) VALUES(50,1,'привет',300,777,'Vicky Duck')")
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,sender_id,business_connection_id) VALUES(52,1,'клиент',310,42,'bc-learn')")
    c.commit()
    before = T.owners(c)
    os.environ["TG_ALERT_CHAT_ID"] = "555"
    by_alert = T.owners(c)
    os.environ.pop("TG_ALERT_CHAT_ID", None)
    calls = []
    class FakeApi:
        def call(self, method, params=None, timeout=70):
            calls.append((method, (params or {}).get("business_connection_id")))
            return {"id": params["business_connection_id"], "user": {"id": 555, "first_name": "owner"}, "user_chat_id": 555,
                    "date": 1, "is_enabled": True, "rights": {"can_reply": True}}
    lg = SimpleNamespace(info=lambda *a: None, error=lambda *a: None)
    tried = set()
    T.learn_business_connections(FakeApi(), c, lg, tried)
    T.learn_business_connections(FakeApi(), c, lg, tried, T.batch_business_ids([{"business_message": {"business_connection_id": "bc-learn"}}]))
    after = T.owners(c)
    c.execute("DELETE FROM business_connections"); c.execute("DELETE FROM messages WHERE chat_id IN (50, 52)"); c.commit(); c.close()
    check("before anything is known the name fallback still works", 777 in before)
    check("the owner's private alert chat beats a matching name", by_alert == {555})
    check("the owner is asked from Telegram once per unknown connection", calls == [("getBusinessConnection", "bc-learn")])
    check("once the owner id is known, a stranger with the same name is not the owner", after == {555})

def test_biz_id_prefers_live_connection():
    c = T.open_db()
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,business_connection_id) VALUES(51,1,'старое',500,'bc-from-message')")
    c.commit()
    only_msg = T._biz_id(c)
    c.execute("INSERT INTO business_connections(id,owner_user_id,is_enabled,updated) VALUES('bc-old',555,0,900)")
    c.execute("INSERT INTO business_connections(id,owner_user_id,is_enabled,updated) VALUES('bc-new',555,1,800)")
    c.commit()
    live = T._biz_id(c)
    c.execute("DELETE FROM business_connections"); c.execute("DELETE FROM messages WHERE chat_id=51"); c.commit(); c.close()
    check("without connections the last message's id is used", only_msg == "bc-from-message")
    check("the enabled connection wins over an old one and over message history", live == "bc-new")

def test_box_env_file_and_precedence():
    import box_env as B
    path = os.path.join(ROOT, "secrets", "tools.env")
    keep = {k: os.environ.pop(k) for k in list(B.KEYS) + ["BOX_SECRETS_FILE", "BOX_SECRETS_PREFER_FILE"] if k in os.environ}
    try:
        os.environ["BOX_SECRETS_FILE"] = path
        os.environ["TG_API_ID"] = "111"
        saved, changed = B.save()
        mode = stat.S_IMODE(os.stat(path).st_mode)
        check("save writes session keys to a private file", saved == ["TG_API_ID"] and changed == ["TG_API_ID"] and mode == 0o600 and B.read_file(path).get("TG_API_ID") == "111")
        os.environ["TG_API_ID"] = ""
        B.save()
        check("an empty env value does not erase the saved key", B.read_file(path).get("TG_API_ID") == "111" and B.has("TG_API_ID"))
        with open(path, "a", encoding="utf-8") as f:
            f.write("KLABS_API_BASE=https://file.example\nNOT_A_KEY=x\n")
        os.environ["TG_API_ID"] = "222"
        B.load()
        check("in a session env wins, the file only fills gaps", os.environ["TG_API_ID"] == "222" and os.environ.get("KLABS_API_BASE") == "https://file.example" and "NOT_A_KEY" not in os.environ)
        os.environ["BOX_SECRETS_PREFER_FILE"] = "1"
        B.load()
        check("in background processes the file wins over stale env", os.environ["TG_API_ID"] == "111")
        check("a background process never overwrites the file", B.save() == (None, None) and B.read_file(path).get("TG_API_ID") == "111")
        os.environ.pop("BOX_SECRETS_PREFER_FILE")
        os.environ["TG_API_ID"] = "bad\nvalue"
        B.save()
        check("a value with a line break is not saved", B.read_file(path).get("TG_API_ID") == "111")
    finally:
        for k in list(B.KEYS) + ["BOX_SECRETS_FILE", "BOX_SECRETS_PREFER_FILE"]:
            os.environ.pop(k, None)
        os.environ.update(keep)
        shutil.rmtree(os.path.dirname(path), ignore_errors=True)

def test_alert_can_be_cleared():
    T.notify_owner("test-clear", "проверка")
    check("alert is recorded as open", "test-clear" in T._read_json(T.OWNER_ALERT, {}).get("open", {}))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        T.cmd_alert_owner(SimpleNamespace(reason="test-clear", detail=None, clear=True))
    check("alert-owner --clear removes it", buf.getvalue().strip() == "CLEARED" and "test-clear" not in T._read_json(T.OWNER_ALERT, {}).get("open", {}))
    check("clearing twice is harmless", T.clear_owner_alert("test-clear") is False)

def test_voice_without_package_keeps_queue():
    import tg_voice as V
    c = T.open_db()
    c.execute("INSERT INTO messages(chat_id,message_id,text,ts,media_type,media_json) VALUES(60,1,'',700,'voice',?)", (json.dumps({"file_id": "f1", "duration": 5}),))
    c.commit(); c.close()
    had = "faster_whisper" in sys.modules
    saved = sys.modules.get("faster_whisper")
    sys.modules["faster_whisper"] = None   # import дает ImportError, как на боксе после обновления
    code = None
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            V.run(SimpleNamespace(chat=None, max_audio=900, dry_run=False, budget=60, model="small", beam=1))
    except SystemExit as e:
        code = e.code
    finally:
        if had: sys.modules["faster_whisper"] = saved
        else: sys.modules.pop("faster_whisper", None)
    c = T.open_db()
    row = c.execute("SELECT attempts FROM transcripts WHERE chat_id=60 AND message_id=1").fetchone()
    c.execute("UPDATE messages SET deleted=1 WHERE chat_id=60"); c.commit(); c.close()
    check("no faster-whisper: exit code 3 and no attempt spent", code == 3 and (row is None or row["attempts"] == 0))
    check("no faster-whisper: an alert is recorded", "voice-package" in T._read_json(T.OWNER_ALERT, {}).get("open", {}))

CAL_ICS = "\r\n".join([
    "BEGIN:VCALENDAR", "VERSION:2.0",
    "BEGIN:VEVENT", "UID:weekly-1", "SUMMARY:Планерка",
    "DTSTART;TZID=Europe/Moscow:20261201T100000", "DTEND;TZID=Europe/Moscow:20261201T110000",
    "RRULE:FREQ=WEEKLY;BYDAY=TU,TH", "EXDATE;TZID=Europe/Moscow:20261208T100000", "END:VEVENT",
    "BEGIN:VEVENT", "UID:weekly-1", "RECURRENCE-ID;TZID=Europe/Moscow:20261210T100000", "SUMMARY:Планерка (перенос)",
    "DTSTART;TZID=Europe/Moscow:20261210T150000", "DTEND;TZID=Europe/Moscow:20261210T160000", "END:VEVENT",
    "BEGIN:VEVENT", "UID:lastfri", "SUMMARY:Итоги месяца",
    "DTSTART;TZID=Europe/Moscow:20261127T170000", "DURATION:PT1H", "RRULE:FREQ=MONTHLY;BYDAY=-1FR",
    "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Напоминание", "TRIGGER:-PT15M", "END:VALARM", "END:VEVENT",
    "BEGIN:VEVENT", "UID:outlook", "SUMMARY:Outlook",
    'DTSTART;TZID="(UTC+03:00) Moscow, St. Petersburg":20261209T120000',
    'DTEND;TZID="(UTC+03:00) Moscow, St. Petersburg":20261209T123000', "END:VEVENT",
    "BEGIN:VEVENT", "UID:hourly", "SUMMARY:Каждый час", "DTSTART;TZID=Europe/Moscow:20261101T090000",
    "DTEND;TZID=Europe/Moscow:20261101T091000", "RRULE:FREQ=HOURLY", "END:VEVENT",
    "END:VCALENDAR", ""])

def test_calendar_recurring_meetings():
    os.environ["YANDEX_MAIL_USER"] = "test@example.invalid"   # модуль календаря без него не загружается; в сеть тест не ходит
    from zoneinfo import ZoneInfo
    import yandex_calendar as Y
    msk = ZoneInfo("Europe/Moscow")
    evs = Y.parse_vevents(CAL_ICS)
    def window(a, b):
        qs, qe = datetime(*a, tzinfo=msk), datetime(*b, tzinfo=msk)
        with contextlib.redirect_stderr(io.StringIO()):
            out = Y.expand_events(evs, qs, qe)
        return sorted((e["start"].strftime("%m-%d %H:%M"), e["summary"], bool(e.get("recurrence_unsupported")))
                      for e in out if e.get("recurrence_unsupported") or Y._overlaps(e, qs, qe))
    week = window((2026, 12, 7), (2026, 12, 14))
    check("weekly meeting: the cancelled day is gone, the moved one is at its new time",
          [w[:2] for w in week if not w[2]] == [("12-09 12:00", "Outlook"), ("12-10 15:00", "Планерка (перенос)")])
    check("an unsupported rule is shown with a flag, not silently dropped", any(w[1] == "Каждый час" and w[2] for w in week))
    late = [w[:2] for w in window((2026, 12, 20), (2027, 1, 1)) if not w[2]]
    check("series that started last month show up this month", late == [("12-22 10:00", "Планерка"), ("12-24 10:00", "Планерка"), ("12-25 17:00", "Итоги месяца"),
                                                                          ("12-29 10:00", "Планерка"), ("12-31 10:00", "Планерка")])
    lastfri = [e for e in evs if e["uid"] == "lastfri"][0]
    outlook = [e for e in evs if e["uid"] == "outlook"][0]
    check("a reminder inside the event does not replace its fields", lastfri["description"] == "" and lastfri["summary"] == "Итоги месяца")
    check("Outlook time zone names are understood", outlook["start"].utcoffset() == timedelta(hours=3) and outlook["start"].hour == 12)

def test_mail_poll_is_off_without_flag():
    import tg_mail_poll as M
    calls = []
    saved = M.fetch
    M.fetch = lambda: (calls.append(1), ([], "ok"))[1]   # в сеть тест не ходит
    flag = os.path.join(T.STATE, M.MAIL_ON_FLAG)
    a = SimpleNamespace(force=True, dry_run=True, no_commit=True, test=False)
    try:
        with contextlib.redirect_stdout(io.StringIO()) as out_off:
            rc_off = M.once(a)
        os.makedirs(T.STATE, exist_ok=True)
        open(flag, "w").close()
        with contextlib.redirect_stdout(io.StringIO()):
            rc_on = M.once(a)
    finally:
        M.fetch = saved
        if os.path.exists(flag):
            os.remove(flag)
    tail = open(P.POLL_LOG, encoding="utf-8").read().splitlines()[-2:]
    check("mail poll without state/mail_watch.on: IMAP is not touched, 'mail: OFF' in the log",
          rc_off == 0 and out_off.getvalue().startswith("OFF") and any(line.endswith("mail: OFF") for line in tail))
    check("mail poll with state/mail_watch.on: IMAP is checked again", rc_on == 0 and calls == [1])

def test_loop_guard_alerts_after_three_failed_cycles():
    import tg_loop_guard as G
    os.makedirs(T.LOGS, exist_ok=True)
    def append(lines):
        with open(P.POLL_LOG, "a", encoding="utf-8") as f:
            for line in lines:
                f.write(line + "\n")
    def cycle(lines, ran=("voice", "poll", "mail", "rushes")):
        append(lines)
        return G.run(list(ran))
    opened = lambda: T._read_json(T.OWNER_ALERT, {}).get("open", {})
    steps = lambda: G.load()["steps"]
    append(["2026-12-01 10:00:01 rushes rc=2"] * 5)
    cycle([])
    check("loop guard: the first run does not count old failures", steps() == {})
    bad = "2026-12-04 12:00:01 rushes rc=2"
    cycle([bad]); cycle([bad, bad])
    check("loop guard: two failed cycles do not alert yet", steps()["rushes"]["count"] == 2 and "loop-rushes" not in opened())
    ev = cycle([bad])
    check("loop guard: the third failed cycle in a row alerts", "loop-rushes" in opened() and any(e.startswith("ALERT loop-rushes x3") for e in ev))
    check("loop guard: the alert carries no log lines", "rc=" not in opened()["loop-rushes"]["detail"] and "tg_rushes_poll.py" in opened()["loop-rushes"]["detail"])
    ev = cycle(["2026-12-04 13:00:00 cycle: NONE"])
    check("loop guard: a good cycle clears the alert and the counter", "loop-rushes" not in opened() and "rushes" not in steps() and "cleared loop-rushes" in ev)
    eve = "2026-12-04 20:00:02 kam_meetings rc=2"
    cycle([eve], ("voice", "kam_meetings")); cycle([eve], ("voice", "kam_meetings"))
    cycle([], ("voice", "poll", "mail", "rushes"))   # утро: встреч в этом цикле нет, их счетчик не трогаем
    ev = cycle([eve], ("voice", "kam_meetings"))
    check("loop guard: a step outside its hours keeps its counter", any(e.startswith("ALERT loop-kam_meetings x3") for e in ev))
    for _ in range(4):
        cycle(["2026-12-04 21:00:00 voice rc=3", "2026-12-04 21:00:05 poll rc=3"])
    check("loop guard: codes the step reports itself are not counted", "voice" not in steps() and "poll" not in steps())
    open(P.POLL_LOG, "w").close()
    cycle(["2026-12-04 22:00:00 mail rc=2"])
    check("loop guard: a recreated log is read from the start", steps().get("mail", {}).get("count") == 1)

if __name__ == "__main__":
    try:
        test_loop_logs_real_exit_code()
        test_loop_catches_up_missed_boundary()
        test_offset_stops_on_store_error()
        test_offset_none_when_first_fails()
        test_all_owners_polled()
        test_ack_does_not_skip()
        test_check_keeps_unshown_prefix()
        test_alert_without_chat_is_visible()
        test_memory_survives_and_stays_scoped()
        test_memory_backup_restores_after_delete()
        test_memory_backup_order_does_not_rely_on_mtime()
        test_drive_without_token_leaves_local_memory()
        test_sheet_is_exactly_200_rows()
        test_unowned_ack_alias()
        test_memory_fits_in_body()
        test_api_survives_html_from_proxy()
        test_owner_name_is_not_trusted_after_business()
        test_biz_id_prefers_live_connection()
        test_box_env_file_and_precedence()
        test_alert_can_be_cleared()
        test_voice_without_package_keeps_queue()
        test_calendar_recurring_meetings()
        test_mail_poll_is_off_without_flag()
        test_loop_guard_alerts_after_three_failed_cycles()
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    if fails:
        print(fails, "failed")
        sys.exit(1)
    print("all passed")
