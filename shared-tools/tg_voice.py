#!/usr/bin/env python3
"""tg_voice.py - бесплатная расшифровка голосовых (voice), кружков (video_note) и аудио (audio) локально, faster-whisper (CPU, int8, ru).
Шаги: берет из базы сообщения с таким media_type без расшифровки -> getFile -> скачивает во временный файл (state/voice_tmp) ->
расшифровывает -> пишет текст в таблицу transcripts и в messages.text в виде "[голосовое 0:42] текст" (только если у сообщения нет своего текста) -> удаляет аудио.
Коллектор getUpdates не трогает и не блокирует (отдельный процесс, своя блокировка state/tg_voice.lock). Токен только из env, не печатается и не логируется.
Использование: tg_voice.py once [--budget SEC] [--model medium|small|base] [--max-audio SEC] [--chat ID] [--dry-run]   (лог: logs/voice.log, только счетчики и время, без текстов)
               tg_voice.py retry-failed   вернуть в очередь голосовые, которые не расшифровались (например, пока не было пакета)
Нет пакета faster-whisper (после обновления бокса): очередь не трогается, попытки не тратятся, код выхода 3 и тревога Вике. Лечится ./setup.sh."""
import argparse, fcntl, json, os, sys, time, tempfile
BASE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, BASE)
import tg_bot as T

MODEL_DIR = os.environ.get("TG_WHISPER_DIR", "/workspace/shared-data/whisper-models")
TMP = os.path.join(T.STATE, "voice_tmp"); LOCKF = os.path.join(T.STATE, "tg_voice.lock"); VLOG = os.path.join(T.LOGS, "voice.log")
LABEL = {"voice": "голосовое", "video_note": "кружок", "audio": "аудио"}
MAX_TRIES = 2

def log(msg):
    os.makedirs(T.LOGS, exist_ok=True)
    with open(VLOG, "a", encoding="utf-8") as f: f.write(f"{time.strftime('%F %T')} {msg}\n")

def dur_fmt(sec): return f"{int(sec)//60}:{int(sec)%60:02d}"

def pending(c, only_chat=None, max_audio=900):
    q = ("SELECT m.chat_id, m.message_id, m.media_type, m.media_json, m.text, COALESCE(t.attempts,0) att FROM messages m "
         "LEFT JOIN transcripts t ON t.chat_id=m.chat_id AND t.message_id=m.message_id "
         "WHERE m.media_type IN ('voice','video_note','audio') AND m.deleted=0 "
         "AND (t.status IS NULL OR (t.status IN ('failed','running') AND t.attempts<?)) ")
    args = [MAX_TRIES]
    if only_chat is not None: q += "AND m.chat_id=? "; args.append(int(only_chat))
    q += "ORDER BY m.ts"
    out = []
    for r in c.execute(q, args):
        meta = json.loads(r["media_json"] or "{}")
        if not meta.get("file_id"): continue
        out.append((r, meta))
    return out


def sweep_killed(c):
    """Если процесс убили (timeout цикла) на уже начатой попытке, строка остается status=running.
    После MAX_TRIES неудачных попыток помечаем skipped_killed и больше не берем."""
    rows = c.execute("SELECT chat_id, message_id, attempts FROM transcripts WHERE status='running' AND attempts>=?", (MAX_TRIES,)).fetchall()
    for r in rows:
        c.execute("UPDATE transcripts SET status='skipped_killed', updated=? WHERE chat_id=? AND message_id=?",
                  (int(time.time()), r["chat_id"], r["message_id"]))
        log(f"skip chat={r['chat_id']} msg={r['message_id']} after {r['attempts']} killed/failed attempts")
    if rows: c.commit()

def set_tr(c, r, status, **kw):
    now = int(time.time())
    c.execute("INSERT INTO transcripts(chat_id,message_id,status,attempts,duration,model,transcript,proc_sec,updated) VALUES(?,?,?,?,?,?,?,?,?) "
              "ON CONFLICT(chat_id,message_id) DO UPDATE SET status=excluded.status,attempts=excluded.attempts,duration=excluded.duration,model=excluded.model,transcript=excluded.transcript,proc_sec=excluded.proc_sec,updated=excluded.updated",
              (r["chat_id"], r["message_id"], status, kw.get("attempts", r["att"]), kw.get("duration"), kw.get("model"), kw.get("transcript"), kw.get("proc_sec"), now))

def run(a):
    os.makedirs(T.STATE, exist_ok=True); os.makedirs(TMP, exist_ok=True)
    try: os.chmod(TMP, 0o700)
    except OSError: pass
    lk = open(LOCKF, "w")
    try: fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: print("voice worker already running"); return
    c = T.open_db()
    sweep_killed(c)
    items = pending(c, a.chat, a.max_audio)
    if not items: return
    if a.dry_run:
        for r, m in items: print(f"would transcribe chat={r['chat_id']} msg={r['message_id']} {r['media_type']} {m.get('duration')}s")
        return
    try:   # до первой попытки: без пакета расшифровка невозможна, и это не вина голосового, попытки не тратим
        from faster_whisper import WhisperModel
    except ImportError as e:
        log(f"faster-whisper missing ({type(e).__name__}), queue kept: {len(items)}. Run ./setup.sh")
        T.notify_owner("voice-package", "Голосовые не расшифровываются: на боксе нет пакета faster-whisper (обычно после обновления бокса). "
                       "Нужно выполнить cd /workspace/shared-tools && ./setup.sh. Очередь сохранена, после установки голосовые расшифруются.")
        print(f"ERROR: faster-whisper не установлен, голосовые в очереди: {len(items)}. Запусти ./setup.sh", file=sys.stderr)
        sys.exit(3)
    T.clear_owner_alert("voice-package")
    token = os.environ.get(T.TOKEN_ENV)
    if not token: sys.exit(f"ERROR: env {T.TOKEN_ENV} is not set")
    api = T.Api(token); started = time.time(); model = None; done = 0; failed = 0
    for r, meta in items:
        if time.time() - started > a.budget: log(f"budget {a.budget}s reached, left {len(items) - done - failed}"); break
        dur = int(meta.get("duration") or 0); att = r["att"] + 1
        if dur > a.max_audio:
            set_tr(c, r, "skipped_long", duration=dur, attempts=att); c.commit(); continue
        # помечаем попытку до скачивания и расшифровки: если timeout убьет процесс, попытка не потеряется
        set_tr(c, r, "running", duration=dur, attempts=att); c.commit()
        path = os.path.join(TMP, f"{r['chat_id']}_{r['message_id']}.bin")
        try:
            t0 = time.time()
            fi = api.call("getFile", {"file_id": meta["file_id"]}, timeout=30)
            if not fi.get("file_path"): raise RuntimeError("no file_path")
            api.download(fi["file_path"], path)
            if model is None:
                model = WhisperModel(a.model, device="cpu", compute_type="int8", cpu_threads=4, download_root=MODEL_DIR)
            t1 = time.time()
            segs, info = model.transcribe(path, language="ru", beam_size=a.beam, vad_filter=True, condition_on_previous_text=False)
            text = " ".join(s.text.strip() for s in segs).strip()
            proc = time.time() - t1
            dshow = dur_fmt(dur or info.duration)
            if not text: text = "(речи не слышно)"
            with c:
                set_tr(c, r, "done", duration=dur or int(info.duration), model=a.model, transcript=text, proc_sec=round(proc, 1), attempts=att)
                if not (r["text"] or "").strip():
                    c.execute("UPDATE messages SET text=? WHERE chat_id=? AND message_id=?", (f"[{LABEL.get(r['media_type'], 'голосовое')} {dshow}] {text}", r["chat_id"], r["message_id"]))
            done += 1; log(f"done chat={r['chat_id']} msg={r['message_id']} audio={dur}s transcribe={proc:.1f}s total={time.time()-t0:.1f}s chars={len(text)}")
        except Exception as e:
            failed += 1; set_tr(c, r, "failed", attempts=att); c.commit()
            log(f"fail chat={r['chat_id']} msg={r['message_id']} try={att}: {type(e).__name__}: {str(e)[:120]}")
        finally:
            try: os.remove(path)
            except OSError: pass
    if done or failed: print(f"voice: done={done} failed={failed}")

def retry_failed():
    """Вернуть в очередь голосовые, которые не расшифровались: failed и skipped_killed получают attempts=0."""
    c = T.open_db()
    n = c.execute("UPDATE transcripts SET status='failed', attempts=0, updated=? WHERE status IN ('failed','skipped_killed')", (int(time.time()),)).rowcount
    c.commit()
    log(f"retry-failed: {n} back in queue")
    print(f"OK: в очередь возвращено {n}")

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--budget", type=int, default=240); x.add_argument("--model", default="medium")
    x.add_argument("--max-audio", type=int, default=900); x.add_argument("--chat"); x.add_argument("--dry-run", action="store_true"); x.add_argument("--beam", type=int, default=5)
    sp.add_parser("retry-failed")
    a = p.parse_args()
    if a.cmd == "retry-failed":
        return retry_failed()
    run(a)
if __name__ == "__main__": main()
