"""Shared helpers: file lock (one process at a time per service), approval-gated send log."""
import fcntl, json, os, sys, time, hashlib, contextlib, socket, ssl, re

BASE = os.path.dirname(os.path.abspath(__file__))
try:   # ключи из файла секретов (box_env.py) до того, как инструменты прочитают env. Нет модуля - только env, как раньше
    if BASE not in sys.path: sys.path.insert(0, BASE)
    import box_env; box_env.load()
except Exception:
    pass
STATE = os.path.join(BASE, "state")
LOGS = os.path.join(BASE, "logs")
os.makedirs(STATE, exist_ok=True); os.makedirs(LOGS, exist_ok=True)

# Box DNS answers 198.18.0.1 (fake-ip) for every name. Direct TLS to that address
# works for HTTPS :443 (SNI intercept) but EOF-fails for IMAP/SMTP (993/465/587).
# Chrome already uses this HTTP CONNECT proxy; our CLIs must do the same.
DEFAULT_EGRESS_PROXY = os.environ.get("SAND_EGRESS_TUNNEL_PROXY_ADDR") or "127.0.0.1:8791"

def egress_proxy_hostport():
    """host, port of the box CONNECT proxy, or (None, None) to dial direct (tests only)."""
    if os.environ.get("SHARED_TOOLS_DIRECT") == "1":
        return None, None
    for k in ("ALL_PROXY", "all_proxy", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        v = (os.environ.get(k) or "").strip()
        if v:
            m = re.match(r"^(?:https?://)?([^:/]+):(\d+)", v)
            if m:
                return m.group(1), int(m.group(2))
    hp = DEFAULT_EGRESS_PROXY
    host, port = hp.rsplit(":", 1)
    return host, int(port)

def egress_proxy_dict():
    """Telethon / python-socks proxy dict, or None if direct."""
    host, port = egress_proxy_hostport()
    if not host:
        return None
    return {"proxy_type": "http", "addr": host, "port": port, "rdns": True}

def outgoing_socket(host, port, timeout=30):
    """TCP socket to host:port, tunneled through the box egress CONNECT proxy."""
    ph, pp = egress_proxy_hostport()
    if not ph:
        return socket.create_connection((host, port), timeout)
    s = socket.create_connection((ph, pp), timeout)
    try:
        target = f"{host}:{int(port)}"
        if ":" in str(host) and not str(host).startswith("["):
            target = f"[{host}]:{int(port)}"
        s.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
        s.settimeout(timeout)
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            chunk = s.recv(1024)
            if not chunk:
                break
            buf += chunk
        status = buf.split(b"\r\n", 1)[0].decode("latin1", "replace").strip()
        if not re.search(r"HTTP/1\.[01] 200\b", status):
            s.close()
            raise OSError(f"egress proxy CONNECT {host}:{port} failed: {status or 'empty response'}")
        s.settimeout(timeout)
        return s
    except Exception:
        try:
            s.close()
        except Exception:
            pass
        raise

@contextlib.contextmanager
def service_lock(name, timeout=120):
    """Only ONE agent at a time talks to a service (avoids Telegram session conflicts)."""
    path = os.path.join(STATE, f"{name}.lock")
    f = open(path, "w")
    t0 = time.time()
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); break
        except BlockingIOError:
            if time.time() - t0 > timeout:
                sys.exit(f"ERROR: {name} is busy (another agent is using it). Retry in a minute.")
            time.sleep(1)
    try:
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN); f.close()

def log(service, event, **kw):
    kw.update(ts=time.strftime("%Y-%m-%d %H:%M:%S %z"), event=event)
    with open(os.path.join(LOGS, f"{service}.jsonl"), "a") as f:
        f.write(json.dumps(kw, ensure_ascii=False) + "\n")

def require_approval(args):
    """Sending needs the exact approval phrase from Vika. The tool refuses without it."""
    if not getattr(args, "approved_by_vika", None) or len(args.approved_by_vika.strip()) < 2:
        sys.exit("REFUSED: sending requires --approved-by-vika '<Vika's literal 'да' quote>'. "
                 "Show Vika the exact draft first.")
    return args.approved_by_vika.strip()

def fp(*parts):
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]
