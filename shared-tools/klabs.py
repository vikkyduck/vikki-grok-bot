#!/usr/bin/env python3
"""KLABS agent API helper for the Obuchenie bot.

Reads KLABS_API_BASE and KLABS_TOKEN from
/workspace/shared-data/secrets/klabs.env (or from the environment).
Never prints, logs, or writes the token.
Write commands (complete, companion) require an explicit --confirm flag.
"""
from __future__ import annotations

import argparse
import json
import os
import ssl
import sys
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

from common import STATE, outgoing_socket  # noqa: E402

SECRETS_PATH = "/workspace/shared-data/secrets/klabs.env"
LAST_CHECK_PATH = os.path.join(STATE, "klabs_last_check.txt")
MSK = ZoneInfo("Europe/Moscow")
UTC = timezone.utc
TIMEOUT = 45
COMPANION_MAX_LEN = 500


def die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def redact(s: str) -> str:
    token = os.environ.get("KLABS_TOKEN") or ""
    if token and token in s:
        s = s.replace(token, "<redacted>")
    return s


def load_secrets() -> None:
    if os.path.isfile(SECRETS_PATH):
        with open(SECRETS_PATH, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    if not os.environ.get("KLABS_API_BASE") or not os.environ.get("KLABS_TOKEN"):
        die("KLABS_API_BASE or KLABS_TOKEN is not set (see secrets file path in KLABS_AGENT.md)")


def parse_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=UTC)
    s = str(value).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def to_msk_str(value: Any) -> str | None:
    dt = parse_dt(value)
    if not dt:
        return None
    return dt.astimezone(MSK).strftime("%Y-%m-%d %H:%M %Z")


def add_msk_fields(obj: Any) -> Any:
    """Copy of obj with *Msk siblings next to ISO datetime fields."""
    if isinstance(obj, list):
        return [add_msk_fields(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out: dict[str, Any] = {}
    for k, v in obj.items():
        out[k] = add_msk_fields(v)
        if isinstance(v, str) and parse_dt(v) and (
            k.endswith("At") or k.endswith("at") or "time" in k.lower()
            or k in {"from", "to", "start", "end", "when", "publishedAt", "lastActiveAt", "since"}
        ):
            msk = to_msk_str(v)
            if msk:
                out[k + "Msk"] = msk
    return out


def iso_now_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def read_last_check() -> str | None:
    if not os.path.isfile(LAST_CHECK_PATH):
        return None
    s = open(LAST_CHECK_PATH, encoding="utf-8").read().strip()
    return s or None


def write_last_check(iso: str) -> None:
    os.makedirs(STATE, exist_ok=True)
    tmp = LAST_CHECK_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(iso + "\n")
    os.replace(tmp, LAST_CHECK_PATH)


def api(method: str, path: str, body: dict | None = None) -> Any:
    load_secrets()
    base = os.environ["KLABS_API_BASE"].rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    url = base + path
    parsed = urlparse(url)
    host = parsed.hostname
    if not host:
        die("KLABS_API_BASE is not a valid URL")
    port = parsed.port or (443 if parsed.scheme != "http" else 80)
    target = parsed.path or "/"
    if parsed.query:
        target += "?" + parsed.query

    payload = None
    headers = [
        f"Host: {host}",
        f"Authorization: Bearer {os.environ['KLABS_TOKEN']}",
        "Accept: application/json",
        "Connection: close",
        "User-Agent: klabs-helper/1.0",
    ]
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers.append("Content-Type: application/json; charset=utf-8")
        headers.append(f"Content-Length: {len(payload)}")
    elif method in {"POST", "PUT", "PATCH"}:
        payload = b""
        headers.append("Content-Length: 0")

    req = f"{method} {target} HTTP/1.1\r\n" + "\r\n".join(headers) + "\r\n\r\n"
    raw = outgoing_socket(host, port, timeout=TIMEOUT)
    try:
        if parsed.scheme != "http":
            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(raw, server_hostname=host)
        else:
            sock = raw
        try:
            sock.settimeout(TIMEOUT)
            sock.sendall(req.encode("utf-8"))
            if payload:
                sock.sendall(payload)
            buf = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > 20_000_000:
                    die("response too large")
        finally:
            try:
                sock.close()
            except Exception:
                pass
    finally:
        try:
            raw.close()
        except Exception:
            pass

    if b"\r\n\r\n" not in buf:
        die("empty or truncated HTTP response")
    head, data = buf.split(b"\r\n\r\n", 1)
    # unwrap one hop of chunked encoding if present
    header_text = head.decode("latin1", "replace")
    status_line = header_text.split("\r\n", 1)[0]
    parts = status_line.split(" ", 2)
    try:
        status = int(parts[1])
    except (IndexError, ValueError):
        die(f"bad status line: {redact(status_line)}")

    headers_lower = header_text.lower()
    if "transfer-encoding: chunked" in headers_lower:
        data = decode_chunked(data)
    elif "content-encoding: gzip" in headers_lower:
        import gzip
        data = gzip.decompress(data)

    text = data.decode("utf-8", "replace")
    text = redact(text)
    if status < 200 or status >= 300:
        snippet = text.strip().replace("\n", " ")[:500]
        die(f"HTTP {status} on {method} {path}: {snippet or 'no body'}")
    if not text.strip():
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        die("response is not JSON")


def decode_chunked(data: bytes) -> bytes:
    out = b""
    i = 0
    while i < len(data):
        nl = data.find(b"\r\n", i)
        if nl < 0:
            break
        size_s = data[i:nl].split(b";", 1)[0].strip()
        try:
            size = int(size_s, 16)
        except ValueError:
            break
        i = nl + 2
        if size == 0:
            break
        out += data[i:i + size]
        i += size
        if data[i:i + 2] == b"\r\n":
            i += 2
    return out


def dump(obj: Any) -> None:
    print(json.dumps(add_msk_fields(obj), ensure_ascii=False, indent=2))


def cmd_me(_: argparse.Namespace) -> None:
    dump(api("GET", "/me"))


def cmd_catalog(_: argparse.Namespace) -> None:
    dump(api("GET", "/catalog"))


def cmd_catalog_item(ns: argparse.Namespace) -> None:
    dump(api("GET", f"/catalog/{quote(ns.id, safe='')}"))


def cmd_step(ns: argparse.Namespace) -> None:
    dump(api("GET", f"/catalog/{quote(ns.id, safe='')}/steps/{quote(ns.key, safe='')}"))


def cmd_schedule(_: argparse.Namespace) -> None:
    dump(api("GET", "/schedule"))


def cmd_materials(_: argparse.Namespace) -> None:
    data = api("GET", "/materials")
    # list view: drop heavy / temporary fields
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        slim = dict(data)
        items = []
        for it in data["items"]:
            if not isinstance(it, dict):
                items.append(it)
                continue
            row = {k: v for k, v in it.items() if k not in {"body", "media", "transcript"}}
            items.append(row)
        slim["items"] = items
        data = slim
    dump(data)


def cmd_material(ns: argparse.Namespace) -> None:
    dump(api("GET", f"/materials/{quote(ns.id, safe='')}"))


def cmd_updates(ns: argparse.Namespace) -> None:
    since = (ns.since or "").strip() or read_last_check()
    if not since:
        since = (datetime.now(UTC) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = "/updates?" + urlencode({"since": since})
    checked_at = iso_now_utc()
    data = api("GET", path)
    write_last_check(checked_at)
    if isinstance(data, dict):
        data = dict(data)
        data["savedLastCheck"] = checked_at
        data["savedLastCheckFile"] = "state/klabs_last_check.txt"
    dump(data)


def cmd_complete(ns: argparse.Namespace) -> None:
    path = f"/catalog/{quote(ns.id, safe='')}/steps/{quote(ns.key, safe='')}/complete"
    if not ns.confirm:
        print(
            "Refusing write: POST "
            f"{path} needs --confirm. Nothing was sent.",
            file=sys.stderr,
        )
        sys.exit(2)
    dump(api("POST", path, {}))


def cmd_companion(ns: argparse.Namespace) -> None:
    text = ns.text
    if ns.text_file:
        if text:
            die("pass either --text or --text-file, not both")
        with open(ns.text_file, encoding="utf-8") as f:
            text = f.read()
    if text is None:
        die("companion needs --text or --text-file")
    text = text.strip()
    if not text:
        die("companion text is empty")
    if len(text) > COMPANION_MAX_LEN:
        die(f"companion text is {len(text)} chars, max is {COMPANION_MAX_LEN}")
    body = {"text": text}
    if not ns.confirm:
        print(
            "Refusing write: PUT /companion-message needs --confirm. "
            "Nothing was sent. Draft follows:",
            file=sys.stderr,
        )
        print(json.dumps(body, ensure_ascii=False, indent=2))
        sys.exit(2)
    dump(api("PUT", "/companion-message", body))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="klabs.py",
        description="Read-only KLABS helper. Write commands require --confirm.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("me", help="GET /me").set_defaults(func=cmd_me)
    sub.add_parser("catalog", help="GET /catalog").set_defaults(func=cmd_catalog)

    ci = sub.add_parser("catalog-item", help="GET /catalog/{id}")
    ci.add_argument("id")
    ci.set_defaults(func=cmd_catalog_item)

    st = sub.add_parser("step", help="GET /catalog/{id}/steps/{key} (one step)")
    st.add_argument("id")
    st.add_argument("key")
    st.set_defaults(func=cmd_step)

    sub.add_parser("schedule", help="GET /schedule, times also in MSK").set_defaults(func=cmd_schedule)
    sub.add_parser("materials", help="GET /materials (list, without body/media)").set_defaults(func=cmd_materials)

    mi = sub.add_parser("material", help="GET /materials/{id}")
    mi.add_argument("id")
    mi.set_defaults(func=cmd_material)

    up = sub.add_parser(
        "updates",
        help="GET /updates?since=... and save the cursor to state/klabs_last_check.txt",
    )
    up.add_argument(
        "--since",
        default="",
        help="ISO datetime of the previous check (default: state/klabs_last_check.txt, else 7 days ago)",
    )
    up.set_defaults(func=cmd_updates)

    co = sub.add_parser("complete", help="POST .../complete (write, needs --confirm)")
    co.add_argument("id")
    co.add_argument("key")
    co.add_argument("--confirm", action="store_true", help="required to actually POST")
    co.set_defaults(func=cmd_complete)

    cm = sub.add_parser("companion", help="PUT /companion-message (write, needs --confirm)")
    cm.add_argument("--text", help="message text, max 500 chars")
    cm.add_argument("--text-file", help="read the text from a file")
    cm.add_argument("--confirm", action="store_true", help="required to actually PUT")
    cm.set_defaults(func=cmd_companion)
    return p


def main() -> None:
    ns = build_parser().parse_args()
    ns.func(ns)


if __name__ == "__main__":
    main()
