#!/usr/bin/env python3
"""Yandex Calendar over CalDAV. No browser. Credentials come ONLY from env:
   YANDEX_MAIL_USER (required, no default in this public copy),
   YANDEX_VU_CALENDAR_APP_PASSWORD (app password type 'Календарь'/Calendar, never printed).
   Do not use YANDEX_VU_APP_PASSWORD here — that one is Mail-only and gets 401 on CalDAV.
Commands: health | calendars | list | create | delete
Times default to Europe/Moscow. Delete requires --yes."""
import argparse, base64, os, re, ssl, sys, uuid, json
from datetime import datetime, date, time, timedelta, timezone
from urllib.parse import urlparse, unquote, quote
from xml.etree import ElementTree as ET
from zoneinfo import ZoneInfo
from common import service_lock, log, outgoing_socket

USER = os.environ.get("YANDEX_MAIL_USER", "")
if not USER:
    sys.exit("ERROR: env YANDEX_MAIL_USER is not set.")
PWD_ENV = "YANDEX_VU_CALENDAR_APP_PASSWORD"
CALDAV = "https://caldav.yandex.ru"
DEFAULT_TZ = "Europe/Moscow"
LOCK = "yandex-cal"
PRIMARY_NAME = "Мои события"


def pwd():
    p = os.environ.get(PWD_ENV)
    if not p:
        sys.exit(
            f"ERROR: env {PWD_ENV} is not set. Vika must add a Yandex app password "
            f"of type 'Календарь' (Calendar) as a box secret. The mail password "
            f"YANDEX_VU_APP_PASSWORD does not work for CalDAV."
        )
    return p


def tzinfo(name=None):
    return ZoneInfo(name or DEFAULT_TZ)


def local(tag):
    return tag.split("}", 1)[-1] if "}" in tag else tag


def child(el, name):
    if el is None:
        return None
    for c in list(el):
        if local(c.tag) == name:
            return c
    return None


def children(el, name):
    if el is None:
        return []
    return [c for c in list(el) if local(c.tag) == name]


def text(el):
    return (el.text or "").strip() if el is not None else ""


def _read_chunked(sock, already):
    data = already
    out = b""
    while True:
        while b"\r\n" not in data:
            chunk = sock.recv(4096)
            if not chunk:
                raise OSError("truncated chunked CalDAV body")
            data += chunk
        line, data = data.split(b"\r\n", 1)
        size = int(line.split(b";")[0].strip(), 16)
        if size == 0:
            return out
        while len(data) < size + 2:
            chunk = sock.recv(65536)
            if not chunk:
                raise OSError("truncated chunked CalDAV body")
            data += chunk
        out += data[:size]
        data = data[size + 2:]


def _read_http(sock, timeout=30):
    sock.settimeout(timeout)
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            break
        buf += chunk
        if len(buf) > 1024 * 1024:
            raise OSError("CalDAV HTTP headers too large")
    if b"\r\n\r\n" not in buf:
        raise OSError("empty or truncated CalDAV HTTP response")
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    status_line = lines[0].decode("latin1", "replace")
    parts = status_line.split(" ", 2)
    code = int(parts[1])
    headers = {}
    for line in lines[1:]:
        k, _, v = line.decode("latin1", "replace").partition(":")
        headers[k.strip().lower()] = v.strip()
    body = rest
    te = headers.get("transfer-encoding", "").lower()
    if "chunked" in te:
        body = _read_chunked(sock, body)
    elif "content-length" in headers:
        n = int(headers["content-length"])
        while len(body) < n:
            chunk = sock.recv(min(65536, n - len(body)))
            if not chunk:
                break
            body += chunk
        body = body[:n]
    else:
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            body += chunk
    return code, headers, body


def dav(method, url, body=None, headers=None, depth=None, timeout=30):
    """HTTP request to CalDAV via the box CONNECT proxy. Never logs Authorization."""
    if not url.startswith("http"):
        if not url.startswith("/"):
            url = "/" + url
        url = CALDAV + url
    parsed = urlparse(url)
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme != "http" else 80)
    path = parsed.path or "/"
    if parsed.query:
        path += "?" + parsed.query
    hdrs = {
        "Host": host,
        "Authorization": "Basic " + base64.b64encode(f"{USER}:{pwd()}".encode()).decode(),
        "User-Agent": "vika-shared-tools/yandex-calendar",
        "Connection": "close",
        "Accept": "application/xml, text/xml, text/calendar, */*",
    }
    raw = None
    if body is not None:
        raw = body if isinstance(body, (bytes, bytearray)) else body.encode("utf-8")
        hdrs["Content-Length"] = str(len(raw))
        hdrs.setdefault("Content-Type", "application/xml; charset=utf-8")
    if depth is not None:
        hdrs["Depth"] = str(depth)
    if headers:
        hdrs.update(headers)
    sock = outgoing_socket(host, port, timeout)
    try:
        if parsed.scheme != "http":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        req = f"{method} {path} HTTP/1.1\r\n"
        for k, v in hdrs.items():
            req += f"{k}: {v}\r\n"
        req += "\r\n"
        sock.sendall(req.encode("ascii") + (raw or b""))
        return _read_http(sock, timeout)
    finally:
        try:
            sock.close()
        except Exception:
            pass


def dav_ok(method, url, **kw):
    code, headers, body = dav(method, url, **kw)
    if code in (401, 403):
        sys.exit(
            f"AUTH_FAILED: CalDAV {method} {urlparse(url).path} -> {code}. "
            f"Check {PWD_ENV} is an app password of type 'Календарь' (Calendar), not Mail."
        )
    if code >= 400:
        snippet = body.decode("utf-8", "replace")[:300]
        secret = os.environ.get(PWD_ENV) or ""
        if secret:
            snippet = snippet.replace(secret, "[REDACTED]")
        sys.exit(f"CALDAV_ERROR: {method} {urlparse(url).path} -> {code}. {snippet}")
    return code, headers, body


def propfind(url, body, depth=1):
    code, headers, data = dav_ok("PROPFIND", url, body=body, depth=depth)
    return ET.fromstring(data)


def calendar_home():
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><d:current-user-principal/></d:prop>
</d:propfind>'''
    root = propfind(CALDAV + "/", xml, depth=0)
    href = None
    for resp in children(root, "response"):
        for ps in children(resp, "propstat"):
            princ = child(child(ps, "prop"), "current-user-principal")
            if princ is not None:
                href = text(child(princ, "href")) or href
    if not href:
        href = f"/principals/users/{quote(USER, safe='')}/"
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop><c:calendar-home-set/><d:displayname/></d:prop>
</d:propfind>'''
    root = propfind(href, xml, depth=0)
    home = None
    for resp in children(root, "response"):
        for ps in children(resp, "propstat"):
            hs = child(child(ps, "prop"), "calendar-home-set")
            if hs is not None:
                home = text(child(hs, "href")) or home
    if not home:
        sys.exit("ERROR: calendar-home-set not found for this account")
    return home


def list_calendar_cols(home=None):
    home = home or calendar_home()
    xml = '''<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav" xmlns:cs="http://calendarserver.org/ns/">
  <d:prop>
    <d:displayname/>
    <d:resourcetype/>
    <d:current-user-privilege-set/>
    <c:supported-calendar-component-set/>
    <cs:getctag/>
  </d:prop>
</d:propfind>'''
    root = propfind(home, xml, depth=1)
    out = []
    for resp in children(root, "response"):
        href = text(child(resp, "href"))
        info = {"href": href, "name": "", "components": [], "privileges": [], "is_calendar": False}
        for ps in children(resp, "propstat"):
            st = text(child(ps, "status"))
            if st and "200" not in st:
                continue
            prop = child(ps, "prop")
            if prop is None:
                continue
            dn = child(prop, "displayname")
            if dn is not None and text(dn):
                info["name"] = text(dn)
            rt = child(prop, "resourcetype")
            if rt is not None:
                info["is_calendar"] = any(local(c.tag) == "calendar" for c in list(rt))
            priv = child(prop, "current-user-privilege-set")
            if priv is not None:
                for p in priv.iter():
                    if local(p.tag) == "privilege":
                        info["privileges"].extend(local(c.tag) for c in list(p))
            comps = child(prop, "supported-calendar-component-set")
            if comps is not None:
                for c in list(comps):
                    info["components"].append(c.get("name") or local(c.tag))
        if info["is_calendar"]:
            out.append(info)
    return out


def primary_calendar(cols=None):
    cols = cols if cols is not None else list_calendar_cols()
    vevents = [c for c in cols if "VEVENT" in (c["components"] or ["VEVENT"]) or not c["components"]]
    vevents = vevents or [c for c in cols if "VTODO" not in c["components"]]
    for c in vevents:
        if c["name"] == PRIMARY_NAME:
            return c
    writable = [c for c in vevents if "write" in c["privileges"] or not c["privileges"]]
    if writable:
        return writable[0]
    if vevents:
        return vevents[0]
    sys.exit("ERROR: no VEVENT calendar found")


def unfold_ics(s):
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    return re.sub(r"\n[ \t]", "", s)


def ics_unescape(s):
    return s.replace("\\\\", "\x00").replace("\\n", "\n").replace("\\N", "\n").replace("\\,", ",").replace("\\;", ";").replace("\x00", "\\")


def ics_escape(s):
    return (s or "").replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r\n", "\\n").replace("\n", "\\n")


def parse_ics_dt(value, params, default_tz=DEFAULT_TZ):
    params = {k.upper(): v for k, v in params.items()}
    if params.get("VALUE") == "DATE" or (len(value) == 8 and "T" not in value):
        d = datetime.strptime(value[:8], "%Y%m%d").date()
        return d
    if value.endswith("Z"):
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    raw = value
    if len(raw) == 15 and raw[8] == "T":
        dt = datetime.strptime(raw, "%Y%m%dT%H%M%S")
    elif len(raw) == 13 and raw[8] == "T":
        dt = datetime.strptime(raw, "%Y%m%dT%H%M")
    else:
        dt = datetime.strptime(raw[:15], "%Y%m%dT%H%M%S")
    return dt.replace(tzinfo=tzinfo(params.get("TZID") or default_tz))


def _mailto(value):
    v = ics_unescape((value or "").strip())
    if v.lower().startswith("mailto:"):
        v = v[7:]
    return v.strip()


def _param_unquote(v):
    v = ics_unescape(v or "")
    if len(v) >= 2 and v[0] == v[-1] == '"':
        v = v[1:-1]
    return v


def _person(value, params):
    return {
        "email": _mailto(value),
        "cn": _param_unquote(params.get("CN", "")),
        "partstat": (params.get("PARTSTAT") or "").upper(),
        "role": (params.get("ROLE") or "").upper(),
        "rsvp": (params.get("RSVP") or "").upper(),
    }


EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
ORGANIZER_CN = "Виктория Уткина"


def normalize_attendees(emails):
    out, seen = [], set()
    for raw in emails or []:
        e = (raw or "").strip()
        if e.lower().startswith("mailto:"):
            e = e[7:].strip()
        if not EMAIL_RE.match(e):
            sys.exit(f"ERROR: invalid --attendee email {raw!r}")
        key = e.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(e)
    return out


def parse_vevents(ics):
    text_ics = unfold_ics(ics)
    events = []
    parts = re.split(r"\nBEGIN:VEVENT\n", "\n" + text_ics + "\n")
    for part in parts[1:]:
        body, _, _ = (part + "\nEND:VEVENT\n").partition("\nEND:VEVENT")
        props = {}
        params = {}
        attendees = []
        organizer = None
        for line in body.split("\n"):
            if not line or ":" not in line:
                continue
            left, _, right = line.partition(":")
            name, *prest = left.split(";")
            name = name.upper()
            p = {}
            for item in prest:
                if "=" in item:
                    k, _, v = item.partition("=")
                    p[k.upper()] = v
            if name == "ATTENDEE":
                attendees.append(_person(right, p))
                continue
            if name == "ORGANIZER":
                organizer = _person(right, p)
                continue
            props[name] = right
            params[name] = p
        ev = {
            "uid": props.get("UID", ""),
            "summary": ics_unescape(props.get("SUMMARY", "")),
            "description": ics_unescape(props.get("DESCRIPTION", "")),
            "location": ics_unescape(props.get("LOCATION", "")),
            "start": None,
            "end": None,
            "organizer": organizer,
            "attendees": attendees,
        }
        if "DTSTART" in props:
            ev["start"] = parse_ics_dt(props["DTSTART"], params.get("DTSTART") or {})
        if "DTEND" in props:
            ev["end"] = parse_ics_dt(props["DTEND"], params.get("DTEND") or {})
        elif ev["start"] is not None and "DURATION" in props:
            ev["end"] = ev["start"]  # duration rarely needed; list still shows start
        events.append(ev)
    return events


def fmt_dt(v, as_tz=DEFAULT_TZ):
    if v is None:
        return None
    if isinstance(v, date) and not isinstance(v, datetime):
        return v.isoformat()
    if v.tzinfo is None:
        v = v.replace(tzinfo=tzinfo(as_tz))
    return v.astimezone(tzinfo(as_tz)).isoformat()


def parse_user_dt(s, tzname=DEFAULT_TZ):
    s = (s or "").strip()
    z = tzinfo(tzname)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=z)
        except ValueError:
            pass
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return datetime.strptime(s, "%Y-%m-%d").date()
    sys.exit(f"ERROR: cannot parse datetime '{s}'. Use 'YYYY-MM-DD HH:MM' or 'YYYY-MM-DD'.")


def to_utc_z(dt):
    if isinstance(dt, date) and not isinstance(dt, datetime):
        dt = datetime.combine(dt, time.min, tzinfo=tzinfo())
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tzinfo())
    return dt.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def to_local_ics(dt, tzname=DEFAULT_TZ):
    if isinstance(dt, date) and not isinstance(dt, datetime):
        return "DATE", dt.strftime("%Y%m%d"), None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=tzinfo(tzname))
    local_dt = dt.astimezone(tzinfo(tzname))
    return "DATETIME", local_dt.strftime("%Y%m%dT%H%M%S"), tzname


def report_events(cal_href, start, end):
    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <c:calendar-data/>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:time-range start="{to_utc_z(start)}" end="{to_utc_z(end)}"/>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>'''
    code, headers, data = dav_ok(
        "REPORT", cal_href, body=xml, depth=1,
        headers={"Content-Type": "application/xml; charset=utf-8"},
    )
    root = ET.fromstring(data)
    out = []
    for resp in children(root, "response"):
        href = text(child(resp, "href"))
        ics = ""
        etag = ""
        for ps in children(resp, "propstat"):
            prop = child(ps, "prop")
            if prop is None:
                continue
            cd = child(prop, "calendar-data")
            if cd is not None:
                ics = cd.text or ""
            ge = child(prop, "getetag")
            if ge is not None:
                etag = text(ge)
        for ev in parse_vevents(ics):
            ev["href"] = href
            ev["etag"] = etag
            out.append(ev)
    def sort_key(e):
        s = e.get("start")
        if s is None:
            return datetime.min.replace(tzinfo=timezone.utc)
        if isinstance(s, date) and not isinstance(s, datetime):
            return datetime.combine(s, time.min, tzinfo=tzinfo())
        if s.tzinfo is None:
            return s.replace(tzinfo=tzinfo())
        return s.astimezone(timezone.utc)
    out.sort(key=sort_key)
    return [e for e in out if _overlaps(e, start, end)]


def _as_aware(v, end=False):
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.replace(tzinfo=tzinfo()) if v.tzinfo is None else v
    # date (all-day): start is midnight, end is next midnight if used as end
    d = v
    if end:
        d = d  # already exclusive or actual end date; treat as midnight of that date
    return datetime.combine(d, time.min, tzinfo=tzinfo())


def _overlaps(ev, start, end):
    es = _as_aware(ev.get("start"))
    ee = _as_aware(ev.get("end"), end=True)
    if es is None:
        return False
    if ee is None:
        ee = es
    qs = start if isinstance(start, datetime) else datetime.combine(start, time.min, tzinfo=tzinfo())
    qe = end if isinstance(end, datetime) else datetime.combine(end, time.min, tzinfo=tzinfo())
    if qs.tzinfo is None:
        qs = qs.replace(tzinfo=tzinfo())
    if qe.tzinfo is None:
        qe = qe.replace(tzinfo=tzinfo())
    return es < qe and ee > qs


def event_json(ev):
    return {
        "uid": ev.get("uid"),
        "href": ev.get("href"),
        "summary": ev.get("summary"),
        "start": fmt_dt(ev.get("start")),
        "end": fmt_dt(ev.get("end")),
        "description": ev.get("description") or "",
        "location": ev.get("location") or "",
        "organizer": ev.get("organizer") or None,
        "attendees": ev.get("attendees") or [],
    }


def cmd_health(a):
    with service_lock(LOCK):
        cols = list_calendar_cols()
        prim = primary_calendar(cols)
        names = ", ".join(f"{c['name'] or '(unnamed)'} ({'+'.join(c['components']) or 'cal'})" for c in cols)
        print(f"OK caldav login for {USER}; calendars={len(cols)}; primary={prim['name']}; {names}")
        log("yandex-cal", "health_ok", calendars=len(cols), primary=prim["name"])


def cmd_calendars(a):
    with service_lock(LOCK):
        cols = list_calendar_cols()
        print(json.dumps([{k: c[k] for k in ("href", "name", "components", "privileges")} for c in cols],
                         ensure_ascii=False, indent=1))


def cmd_list(a):
    start = parse_user_dt(a.from_date)
    end = parse_user_dt(a.to_date)
    if isinstance(start, date) and not isinstance(start, datetime):
        start = datetime.combine(start, time.min, tzinfo=tzinfo())
    if isinstance(end, date) and not isinstance(end, datetime):
        end = datetime.combine(end + timedelta(days=1), time.min, tzinfo=tzinfo())
    elif isinstance(end, datetime):
        # inclusive end instant: bump a second so a same-minute event is included
        pass
    with service_lock(LOCK):
        cal = primary_calendar()
        evs = report_events(cal["href"], start, end)
        print(json.dumps([event_json(e) for e in evs], ensure_ascii=False, indent=1))


def build_ics(uid, summary, start, end, description="", location="", tzname=DEFAULT_TZ, attendees=None):
    now = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    def dtline(name, dt):
        kind, val, tzn = to_local_ics(dt, tzname)
        if kind == "DATE":
            return f"{name};VALUE=DATE:{val}"
        return f"{name};TZID={tzn}:{val}"
    # Moscow has no DST; emit a simple VTIMEZONE so clients keep TZID.
    people = []
    if attendees:
        people.append(f"ORGANIZER;CN={ics_escape(ORGANIZER_CN)}:mailto:{USER}")
        for email in attendees:
            people.append(
                f"ATTENDEE;RSVP=TRUE;PARTSTAT=NEEDS-ACTION;ROLE=REQ-PARTICIPANT:mailto:{email}"
            )
    ics = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Vika shared-tools//yandex_calendar//RU",
        "CALSCALE:GREGORIAN",
        "BEGIN:VTIMEZONE",
        f"TZID:{tzname}",
        f"X-LIC-LOCATION:{tzname}",
        "BEGIN:STANDARD",
        "TZOFFSETFROM:+0300",
        "TZOFFSETTO:+0300",
        "TZNAME:MSK",
        "DTSTART:19700101T000000",
        "END:STANDARD",
        "END:VTIMEZONE",
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTAMP:{now}",
        dtline("DTSTART", start),
        dtline("DTEND", end),
        f"SUMMARY:{ics_escape(summary)}",
        f"DESCRIPTION:{ics_escape(description)}" if description else "",
        f"LOCATION:{ics_escape(location)}" if location else "",
        *people,
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ])
    ics = "\r\n".join(line for line in ics.split("\r\n") if line != "") + "\r\n"
    return ics


def cmd_create(a):
    start = parse_user_dt(a.start, a.tz)
    end = parse_user_dt(a.end, a.tz)
    if isinstance(start, date) and not isinstance(start, datetime):
        if not (isinstance(end, date) and not isinstance(end, datetime)):
            sys.exit("ERROR: all-day start needs all-day end (YYYY-MM-DD)")
        end = end  # exclusive? users pass the last day; for all-day DTEND is exclusive next day
        # If they pass end as the same day, DTEND should be next day.
        if end <= start:
            sys.exit("ERROR: end must be after start")
    else:
        if not isinstance(start, datetime) or not isinstance(end, datetime):
            sys.exit("ERROR: timed event needs start and end as 'YYYY-MM-DD HH:MM'")
        if end <= start:
            sys.exit("ERROR: end must be after start")
    uid = a.uid or (str(uuid.uuid4()) + "@calendar.local")
    attendees = normalize_attendees(a.attendee)
    ics = build_ics(uid, a.title, start, end, a.description or "", a.location or "", a.tz, attendees)
    with service_lock(LOCK):
        cal = primary_calendar()
        href = cal["href"]
        if not href.endswith("/"):
            href += "/"
        ev_href = href + quote(uid + ".ics", safe="")
        code, headers, body = dav(
            "PUT", ev_href, body=ics,
            headers={
                "Content-Type": "text/calendar; charset=utf-8",
                "If-None-Match": "*",
            },
        )
        if code in (401, 403):
            sys.exit(
                f"AUTH_FAILED: CalDAV PUT -> {code}. "
                f"Check {PWD_ENV} is an app password of type 'Календарь'."
            )
        if code == 412:
            sys.exit(f"ERROR: event with uid {uid} already exists")
        if code >= 400:
            snippet = body.decode("utf-8", "replace")[:300]
            sys.exit(f"CALDAV_ERROR: PUT -> {code}. {snippet}")
        # Read back: GET the resource, or query the window around the event.
        gcode, gheaders, gbody = dav("GET", ev_href)
        if gcode >= 400:
            # fallback: report around the start
            win_start = start if isinstance(start, datetime) else datetime.combine(start, time.min, tzinfo=tzinfo(a.tz))
            win_end = end if isinstance(end, datetime) else datetime.combine(end, time.min, tzinfo=tzinfo(a.tz))
            evs = [e for e in report_events(cal["href"], win_start, win_end + timedelta(days=1) if not isinstance(end, datetime) else win_end) if e.get("uid") == uid]
            if not evs:
                sys.exit(f"ERROR: created (HTTP {code}) but could not read event back, uid={uid}")
            ev = evs[0]
        else:
            evs = parse_vevents(gbody.decode("utf-8", "replace"))
            ev = evs[0] if evs else {"uid": uid, "start": start, "end": end, "summary": a.title, "description": a.description or "", "location": a.location or ""}
            ev["href"] = ev_href
        log("yandex-cal", "created", uid=uid, summary=a.title)
        print(json.dumps({"created": True, "http": code, **event_json(ev)}, ensure_ascii=False, indent=1))


def find_href_by_uid(cal_href, uid, window_start=None, window_end=None):
    # Prefer a wide window if none given: from yesterday to +2 years is too big.
    # Use calendar-query with a UID text-match if supported; else PROPFIND href guess; else REPORT year window.
    xml = f'''<?xml version="1.0" encoding="UTF-8"?>
<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:prop>
    <d:getetag/>
    <c:calendar-data/>
  </d:prop>
  <c:filter>
    <c:comp-filter name="VCALENDAR">
      <c:comp-filter name="VEVENT">
        <c:prop-filter name="UID">
          <c:text-match collation="i;octet">{uid}</c:text-match>
        </c:prop-filter>
      </c:comp-filter>
    </c:comp-filter>
  </c:filter>
</c:calendar-query>'''
    code, headers, data = dav("REPORT", cal_href, body=xml, depth=1,
                              headers={"Content-Type": "application/xml; charset=utf-8"})
    if code < 400:
        root = ET.fromstring(data)
        for resp in children(root, "response"):
            href = text(child(resp, "href"))
            ics = ""
            for ps in children(resp, "propstat"):
                prop = child(ps, "prop")
                cd = child(prop, "calendar-data") if prop is not None else None
                if cd is not None:
                    ics = cd.text or ""
            for ev in parse_vevents(ics):
                if ev.get("uid") == uid:
                    ev["href"] = href
                    return ev
    # Guess conventional path
    base = cal_href if cal_href.endswith("/") else cal_href + "/"
    guess = base + quote(uid + ".ics", safe="")
    gcode, _, gbody = dav("GET", guess)
    if gcode < 400:
        evs = parse_vevents(gbody.decode("utf-8", "replace"))
        ev = evs[0] if evs else {"uid": uid}
        ev["href"] = guess
        return ev
    return None


def cmd_delete(a):
    if not a.yes:
        sys.exit("REFUSED: delete requires --yes after you have shown Vika the uid and she confirmed.")
    with service_lock(LOCK):
        cal = primary_calendar()
        ev = find_href_by_uid(cal["href"], a.uid)
        if not ev or not ev.get("href"):
            sys.exit(f"ERROR: event uid {a.uid} not found")
        code, headers, body = dav("DELETE", ev["href"])
        if code in (401, 403):
            sys.exit(f"AUTH_FAILED: CalDAV DELETE -> {code}.")
        if code == 404:
            sys.exit(f"ERROR: event already gone, uid={a.uid}")
        if code >= 400:
            snippet = body.decode("utf-8", "replace")[:300]
            sys.exit(f"CALDAV_ERROR: DELETE -> {code}. {snippet}")
        log("yandex-cal", "deleted", uid=a.uid, href=ev["href"])
        print(json.dumps({"deleted": True, "http": code, "uid": a.uid, "href": ev["href"]}, ensure_ascii=False, indent=1))


p = argparse.ArgumentParser(description=__doc__)
sp = p.add_subparsers(dest="cmd", required=True)
sp.add_parser("health").set_defaults(f=cmd_health)
sp.add_parser("calendars").set_defaults(f=cmd_calendars)
x = sp.add_parser("list"); x.set_defaults(f=cmd_list)
x.add_argument("--from", dest="from_date", required=True, help="YYYY-MM-DD or 'YYYY-MM-DD HH:MM' (Europe/Moscow)")
x.add_argument("--to", dest="to_date", required=True, help="YYYY-MM-DD inclusive, or datetime")
x = sp.add_parser("create"); x.set_defaults(f=cmd_create)
x.add_argument("--title", required=True)
x.add_argument("--start", required=True, help="YYYY-MM-DD HH:MM or YYYY-MM-DD")
x.add_argument("--end", required=True, help="YYYY-MM-DD HH:MM or YYYY-MM-DD (all-day: exclusive end date, pass next day if same-day)")
x.add_argument("--description", default="")
x.add_argument("--location", default="")
x.add_argument("--tz", default=DEFAULT_TZ)
x.add_argument("--uid", help="optional; default is a new uuid")
x.add_argument("--attendee", action="append", default=[], metavar="EMAIL",
               help="guest email, repeatable; writes ORGANIZER and ATTENDEE (RSVP/PARTSTAT/ROLE)")
x = sp.add_parser("delete"); x.set_defaults(f=cmd_delete)
x.add_argument("uid")
x.add_argument("--yes", action="store_true", help="required; delete is not undoable")
a = p.parse_args()
a.f(a)
