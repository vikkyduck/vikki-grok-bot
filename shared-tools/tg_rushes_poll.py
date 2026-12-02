#!/usr/bin/env python3
"""tg_rushes_poll.py - бесплатная проверка комментариев на rushes.su по публичным ссылкам (без ИИ, без логина).
Вызывается из tg_poll_loop.sh в те же часы, что и обход чатов (пн-пт 9-20 МСК, каждые 15 минут).
Список ссылок: state/rushes_links.json (title + url или token). Новая ссылка - один объект в массив.
Публичный API той же share-страницы: POST /api/share/validate и GET /api/videos/<id>/comments?share_token=...
Пароль rushes.env не читается, логина нет. Токены в лог не пишутся.
Новых комментариев и ответов нет - тишина. Есть новые - один POST на webhook Ники (как почта <PERSON>).
Курсор: state/cursors/rushes.json (id комментариев по каждой ссылке), сдвигается только после ответа 2xx.
Первый запуск и только что добавленная ссылка только запоминают уже существующие id и не будят.
В POST: видео, автор, время, таймкод, текст, ссылка (текст до 300 символов).
Лог logs/poll_loop.log: только счетчики и названия видео, без токенов и текстов.
Использование: tg_rushes_poll.py once [--force] [--dry-run] [--no-commit] [--test]"""
import argparse, json, os, re, sys, time, urllib.error, urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import tg_bot as T
import tg_poll as P

BOT = "Ника"
CURSOR = "rushes"
LINKS_PATH = os.path.join(T.STATE if hasattr(T, "STATE") else os.path.join(BASE, "state"), "rushes_links.json")
API = "https://rushes.su/api"
TEXT_CAP = 300
REQ_TIMEOUT = 20

def links_path():
    st = getattr(T, "STATE", os.path.join(BASE, "state"))
    return os.path.join(st, "rushes_links.json")

def load_links():
    path = links_path()
    try:
        raw = json.load(open(path, encoding="utf-8"))
    except FileNotFoundError:
        return [], f"нет файла {path}"
    except ValueError:
        return None, "rushes_links.json: невалидный json"
    items = raw.get("links", raw) if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        return None, "rushes_links.json: нужен список ссылок"
    out = []
    for it in items:
        if not isinstance(it, dict): continue
        title = (it.get("title") or it.get("name") or "").strip()
        url = (it.get("url") or it.get("link") or "").strip()
        token = (it.get("token") or "").strip()
        if not token and url:
            m = re.search(r"/s/([A-Za-z0-9_-]+)", url)
            token = m.group(1) if m else ""
        if not token:
            continue
        if not url:
            url = f"https://rushes.su/s/{token}"
        if not title:
            title = token[:8] + "…"
        out.append({"title": title, "url": url, "token": token})
    return out, "ok"

def scrub(s):
    s = s or ""
    s = re.sub(r"share_token=[^&\s]+", "share_token=…", s)
    s = re.sub(r"https?://rushes\.su/s/[A-Za-z0-9_-]+", "https://rushes.su/s/…", s)
    return s[:200]

def _open(req, timeout=REQ_TIMEOUT):
    last = "?"
    for use_proxy in (True, False):
        handlers = [urllib.request.ProxyHandler({"https": f"http://{T.PROXY}", "http": f"http://{T.PROXY}"})] if use_proxy else [urllib.request.ProxyHandler({})]
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            body = b""
            try: body = e.read()
            except Exception: pass
            return e.code, body
        except Exception as e:
            last = f"{type(e).__name__}"
    raise OSError(last)

def api_json(method, path, token, body=None):
    url = API + path
    headers = {"Accept": "application/json", "Origin": "https://rushes.su", "Referer": f"https://rushes.su/s/{token}"}
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    status, raw = _open(req)
    try:
        payload = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError:
        payload = {}
    return status, payload

def validate(token):
    st, data = api_json("POST", "/share/validate", token, {"token": token})
    if st != 200 or not isinstance(data, dict) or not data.get("video_id"):
        err = data.get("error") if isinstance(data, dict) else ""
        return None, f"validate http {st}" + (f" {scrub(str(err))}" if err else "")
    return data, "ok"

def fetch_comments(video_id, token):
    st, data = api_json("GET", f"/videos/{video_id}/comments?share_token={token}", token)
    if st != 200:
        err = data.get("error") if isinstance(data, dict) else ""
        return None, f"comments http {st}" + (f" {scrub(str(err))}" if err else "")
    comments = data.get("comments", data) if isinstance(data, dict) else data
    if comments is None:
        comments = []
    if not isinstance(comments, list):
        return None, "comments: unexpected shape"
    return comments, "ok"

def fetch_video(video_id, token):
    try:
        st, data = api_json("GET", f"/videos/{video_id}?share_token={token}", token)
        if st == 200 and isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}

def pick(d, *keys):
    for k in keys:
        if isinstance(d, dict) and d.get(k) not in (None, ""):
            return d[k]
    return None

def flatten(items, parent=None):
    out = []
    for c in items or []:
        if not isinstance(c, dict): continue
        cid = pick(c, "id", "comment_id", "_id")
        out.append((c, parent, cid))
        for key in ("replies", "children", "comments", "thread"):
            if isinstance(c.get(key), list) and c[key]:
                out.extend(flatten(c[key], cid))
    return out

def author_of(c):
    for key in ("guest_name", "author_name", "user_name", "uploader_name", "sender_name", "author", "user", "name", "created_by_name"):
        v = c.get(key)
        if isinstance(v, dict):
            v = pick(v, "name", "display_name", "full_name", "title")
        if v not in (None, ""):
            return str(v)
    return "гость"

def created_of(c):
    v = pick(c, "created_at", "created", "date", "inserted_at")
    if v is None:
        ts = c.get("timestamp")
        if isinstance(ts, str) and "T" in ts:
            v = ts
    if not v:
        return "?"
    try:
        s = str(v).replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(T.MSK).strftime("%d.%m %H:%M")
    except Exception:
        return str(v)[:16]

def _as_seconds(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        if v != v or v < 0 or v > 24 * 3600:
            return None
        return float(v)
    if isinstance(v, str):
        t = v.strip()
        if re.fullmatch(r"\d+(\.\d+)?", t):
            return _as_seconds(float(t))
        m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})(?:\.(\d+))?", t)
        if m:
            h = int(m.group(1) or 0); mm = int(m.group(2)); ss = int(m.group(3))
            return h * 3600 + mm * 60 + ss
    return None

def timecode_of(c):
    for key in ("timecode", "time_code", "tc", "position", "seconds", "time_sec", "start", "t", "time", "timestamp"):
        if key not in c:
            continue
        v = c[key]
        if key == "timestamp" and isinstance(v, str) and "T" in v:
            continue
        if key == "time" and isinstance(v, str) and "T" in v:
            continue
        sec = _as_seconds(v)
        if sec is not None:
            return sec
        if isinstance(v, str) and v.strip():
            return v.strip()
    return None

def fmt_tc(v):
    if v is None:
        return "без таймкода"
    if isinstance(v, str) and not re.fullmatch(r"\d+(\.\d+)?", v.strip()):
        return v
    try:
        s = int(round(float(v)))
    except (TypeError, ValueError):
        return str(v)
    if s < 0:
        return "без таймкода"
    h, s = divmod(s, 3600); m, s = divmod(s, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def text_of(c):
    v = pick(c, "text", "body", "content", "comment", "message", "note")
    if v is None:
        return "[без текста]"
    return str(v).strip() or "[без текста]"

def record(c, parent, link):
    is_reply = parent is not None
    tc = fmt_tc(timecode_of(c))
    text = text_of(c)
    prefix = "Ответ" if is_reply else "Комментарий"
    shown = f"{prefix} | {link['title']} | таймкод {tc}: {text} | {link['url']}"
    rec = {
        "chat": f"Rushes: {link['title']}",
        "chat_id": f"rushes:{link['title']}",
        "author": author_of(c),
        "time": created_of(c),
        "text": T._snip(shown, TEXT_CAP),
        "visible": "rushes, ссылка на просмотр и комментарии",
        "flags": ["ответ"] if is_reply else ["новый комментарий"],
    }
    return rec

def poll_one(link):
    """Возвращает (flat list of (c, parent, cid), info)."""
    last = None
    for attempt in range(2):
        try:
            meta, info = validate(link["token"])
            if meta is None:
                last = info
            else:
                vid = meta["video_id"]
                comments, info = fetch_comments(vid, link["token"])
                if comments is None:
                    last = info
                else:
                    if (not link.get("title")) or link["title"].endswith("…"):
                        v = fetch_video(vid, link["token"])
                        if v.get("title"):
                            link["title"] = v["title"]
                    return flatten(comments), "ok", vid
        except Exception as e:
            last = scrub(f"{type(e).__name__}: {e}")
        if attempt == 0:
            time.sleep(5)
    return None, last or "unknown error", None

def once(a):
    reason = T.gate(SimpleNamespace(force=a.force, hours="9-20", weekends=False), (9, 20))
    if reason:
        P.log(f"rushes skip: {reason}"); return 0
    links, info = load_links()
    if links is None:
        P.log(f"rushes ERROR: {info}"); print(f"FAIL: {info}"); return 2
    if not links:
        P.log("rushes: NONE (нет ссылок в rushes_links.json)"); print("NONE: нет ссылок"); return 0
    cur = T.cursor_get(CURSOR)
    videos = dict(cur.get("videos") or {})
    new_recs = []
    new_ids = {}       # token -> list of new ids in this cycle (to commit after 2xx)
    init_tokens = []
    errors = []
    totals = 0
    for link in links:
        token = link["token"]
        flat, info, vid = poll_one(link)
        if flat is None:
            errors.append(link["title"] + ": " + (info or "?"))
            continue
        totals += len(flat)
        prev = videos.get(token) or {}
        seen = set(prev.get("seen") or [])
        first = "seen" not in prev
        ids = []
        fresh = []
        for c, parent, cid in flat:
            if not cid:
                continue
            sid = str(cid)
            ids.append(sid)
            if not first and sid not in seen:
                fresh.append((c, parent, cid))
        new_ids[token] = {
            "title": link["title"],
            "video_id": vid or prev.get("video_id"),
            "seen": ids if first else sorted(seen.union(ids)),
            "init": first,
        }
        if first:
            init_tokens.append(link["title"])
        else:
            for c, parent, cid in fresh:
                new_recs.append(record(c, parent, link))
    if errors:
        P.log("rushes ERROR: " + "; ".join(errors) + (f" (успешно {len(links) - len(errors)}/{len(links)})" if len(errors) < len(links) else ""))
    # первый проход / новые ссылки: запомнить id, не будить
    only_init = bool(init_tokens) and not new_recs
    if only_init or (not new_recs and init_tokens and not errors):
        if not a.dry_run and not a.no_commit:
            for token, v in new_ids.items():
                videos[token] = {"title": v["title"], "video_id": v["video_id"], "seen": v["seen"]}
            T.cursor_set(CURSOR, {"checked_msk": T.msk(int(time.time())), "note": "init, без пробуждения", "videos": videos})
        P.log(f"rushes: cursor init videos={len(init_tokens)} comments={totals}")
        print(f"INIT: videos={len(init_tokens)} comments={totals} titles={', '.join(init_tokens)}")
        if not new_recs:
            return 0 if len(errors) < len(links) or not links else 2
    if not new_recs:
        if errors and len(errors) == len(links):
            print("FAIL: " + "; ".join(errors)); return 2
        # даже без новых всё равно обновим checked_msk и seen (на случай удаленных? не обязательно)
        if not a.dry_run and not a.no_commit and new_ids:
            for token, v in new_ids.items():
                videos[token] = {"title": v["title"], "video_id": v["video_id"], "seen": v["seen"]}
            T.cursor_set(CURSOR, {"checked_msk": T.msk(int(time.time())), "videos": videos})
        P.log("rushes: NONE" + (f" | ошибки: {len(errors)}" if errors else ""))
        print("NONE" + (f" errors={len(errors)}" if errors else ""))
        return 0
    body = {"ts": T.now_msk().isoformat(timespec="seconds"), "hits": {BOT: new_recs}, "counts": {BOT: len(new_recs)}, "source": "rushes"}
    if a.test:
        body["test"] = True; body["note"] = "тест: проверка канала rushes"
    if a.dry_run:
        print(f"DRY: {BOT}={len(new_recs)} videos={len(links)} bytes={len(json.dumps(body, ensure_ascii=False).encode('utf-8'))}")
        return 0
    status, pinfo = P.post(body, P.NIKA_HOOK)
    ok = status is not None and 200 <= status < 300
    if ok and not a.no_commit:
        for token, v in new_ids.items():
            videos[token] = {"title": v["title"], "video_id": v["video_id"], "seen": v["seen"]}
        T.cursor_set(CURSOR, {"checked_msk": T.msk(int(time.time())), "videos": videos})
    P.log(f"rushes: HIT {BOT}={len(new_recs)}/{len(new_recs)} post={status if status is not None else pinfo} " +
          ("committed" if ok and not a.no_commit else ("not committed (no-commit)" if ok else "NOT committed, retry next cycle")) +
          (" test" if a.test else ""))
    print(f"{'OK' if ok else 'FAIL'}: {BOT}={len(new_recs)} post={status if status is not None else pinfo}")
    return 0 if ok else 3

def main():
    p = argparse.ArgumentParser(description=__doc__); sp = p.add_subparsers(dest="cmd", required=True)
    x = sp.add_parser("once"); x.add_argument("--force", action="store_true"); x.add_argument("--dry-run", action="store_true")
    x.add_argument("--no-commit", action="store_true"); x.add_argument("--test", action="store_true")
    sys.exit(once(p.parse_args()))
if __name__ == "__main__":
    main()
