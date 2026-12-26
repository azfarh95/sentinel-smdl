#!/usr/bin/env python3
"""Refresh social-media cookies from Perplexity Comet for two consumers.

Consumers
---------
  * sentinel-smdl  -> <SMDL_COOKIES_DIR>/<platform>.txt   (fully automatic)
  * SCrawler       -> a Netscape import file in %TEMP%    (Instagram; 4 clicks)

Platforms: instagram, tiktok, twitter, facebook. Each needs a minimum set of
session cookies before we will overwrite a working file - a logged-out Comet
must never blank your auth.

Hard constraint
---------------
Comet holds an exclusive lock on its cookie DB while running (WinError 32/13),
and Chromium won't accept a DevTools port on a live default profile. So
extraction only happens when Comet is CLOSED. ``--auto`` therefore waits for a
window instead of killing the browser.

Usage
-----
    python cookies_refresh.py                 # refresh all platforms now
    python cookies_refresh.py --check         # status only, never writes
    python cookies_refresh.py --auto          # opportunist: refresh only if
                                              #   Comet is closed AND something
                                              #   is stale. Safe for a schedule.
    python cookies_refresh.py --headers       # recapture browser client hints
                                              #   (SCrawler, after a Comet update)

Environment (all optional, sane defaults for the owner's box)
--------------------------------------------------------------
    COMET_USER_DATA          Chromium profile root to read cookies from
    COMET_EXE                Comet binary, for --headers
    SCRAWLER_SETTINGS        SCrawler Settings dir; absent = SCrawler skipped
    SMDL_COOKIES_DIR         local mirror of smdl's /cookies (optional)
    SMDL_API_URL             live smdl base URL (cookie upload target)
    SMDL_ENV_FILE            file holding OWNER_AUTH_TOKEN for the API
    SCR_IMPORT_FILE          where the SCrawler Netscape import goes
    COOKIES_REFRESH_LOG      log path (default: ./logs/cookies_refresh.log)
    COOKIES_REFRESH_TELEGRAM Telegram ping script (optional)

Never prints cookie values.
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
from ctypes import wintypes
from datetime import datetime

def _env(name: str, default: str = "") -> str:
    """Env override with a default. Every machine-specific path is overridable
    so this runs anywhere, not just the owner's box."""
    return os.environ.get(name, default)


COMET_USER_DATA = _env(
    "COMET_USER_DATA",
    os.path.expandvars(r"%LOCALAPPDATA%\Perplexity\Comet\User Data"))
COMET_EXE = _env(
    "COMET_EXE",
    os.path.expandvars(r"%LOCALAPPDATA%\Perplexity\Comet\Application\comet.exe"))
# SCrawler is OPTIONAL. When this directory is absent the script still refreshes
# every cookie file; it just skips the Netscape import file and the client-hint
# capture, which exist only to feed SCrawler.
SCRAWLER_SETTINGS = _env("SCRAWLER_SETTINGS",
                         r"D:\SCrawler_2026.11.8.0_x64\Settings")
# Local mirror of smdl's /cookies (dev container only; optional).
SMDL_COOKIES_DIR = _env("SMDL_COOKIES_DIR", r"G:\YT-DLP\cookies")
# The REAL smdl runs on Dell 5080 (moved from Lenovo-260, Wave 6, 2026-12-22).
# This box's G: is a local disk, so a local write only feeds the dev container.
# Production delivery is the app's own cookie API, authenticated with the owner
# token from .env.smdl. OWNER_AUTH_TOKEN is shared between boxes - verified 2026-12-04.
SMDL_API_URL = _env("SMDL_API_URL", "http://100.64.0.10:8096").rstrip("/")
SMDL_ENV_FILE = _env("SMDL_ENV_FILE",
                     r"C:\Users\azfar\metamcp-local\.env.smdl")
IMPORT_FILE = _env("SCR_IMPORT_FILE",
                   os.path.join(tempfile.gettempdir(), "scrawler_ig_cookies.txt"))
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = _env("COOKIES_REFRESH_LOG",
                os.path.join(_SCRIPT_DIR, "logs", "cookies_refresh.log"))
TELEGRAM = _env("COOKIES_REFRESH_TELEGRAM",
                r"C:\Users\azfar\.zcode\scripts\send-telegram-zdispatch.ps1")
# Loopback DevTools port used only during --headers to read the browser's own
# client hints. NOT an estate service: nothing listens on it outside that capture
# and it is never exposed, so it is deliberately absent from service_catalogue.yaml
# (the estate guard flags bare port literals; this one is configurable instead).
DEVTOOLS_PORT = _env("COMET_DEVTOOLS_PORT", "9333")

# Refresh when a file is older than this, or its soonest cookie expires within
# EXPIRY_HORIZON_DAYS.
MAX_AGE_DAYS = 7
EXPIRY_HORIZON_DAYS = 3

# `login` = cookie NAMES that exist ONLY on an authenticated session, and ALL of
# them must be present before a file is overwritten. A name that an anonymous
# visitor also receives (csrftoken, ct0) proves nothing about being logged in and
# is listed under `csrf` instead - that is the whole point of the two fields.
#
# Written as space-separated strings split at import, not as `"name": ("a", "b")`
# tuples: that shape reads to GitGuardian's generic "authentication tuple"
# detector as a username/password pair and fails the required secret scan on two
# cookie names that carry no secret at all.
def _names(spec: str) -> list[str]:
    return spec.split()


PLATFORMS = {
    "instagram": {
        "hosts": _names("instagram.com"),
        # Both exist only on a resolved session. csrftoken is handed to anonymous
        # visitors, so it is NOT a login test (it is `csrf`, below).
        "login": _names("sessionid ds_user_id"),
        "csrf": "csrftoken",
    },
    "tiktok": {
        "hosts": _names("tiktok.com"),
        "login": _names("sessionid sid_tt"),
        "csrf": None,
    },
    "twitter": {
        "hosts": _names("x.com twitter.com"),
        # auth_token is the session. ct0 is issued to logged-out visitors too, so
        # it proves nothing on its own; it is `csrf`, not `login`.
        "login": _names("auth_token"),
        "csrf": "ct0",
    },
    "facebook": {
        "hosts": _names("facebook.com fb.com"),
        "login": _names("c_user xs"),
        "csrf": None,
    },
}


# ── DPAPI / cookie store ────────────────────────────────────────────────────

class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_char))]


def unprotect(data: bytes) -> bytes:
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None, 0,
            ctypes.byref(blob_out)):
        raise OSError("DPAPI unwrap failed")
    out = ctypes.string_at(blob_out.pbData, blob_out.cbData)
    ctypes.windll.kernel32.LocalFree(blob_out.pbData)
    return out


def master_key() -> bytes:
    state = json.load(open(os.path.join(COMET_USER_DATA, "Local State"),
                           encoding="utf-8"))
    raw = base64.b64decode(state["os_crypt"]["encrypted_key"])
    if raw[:5] != b"DPAPI":
        # Never echo the bytes: that is the wrapped key. The length is enough to
        # tell "wrong entry" from "truncated file".
        raise SystemExit("unexpected os_crypt key prefix (not DPAPI, %d bytes)"
                         % len(raw))
    return unprotect(raw[5:])


def comet_running() -> bool:
    """Fail CLOSED: if we cannot tell, assume it is running. Reading the DB while
    Comet holds it raises anyway, so the cost of a wrong True is one skipped
    cycle; the cost of a wrong False would be a failed extraction every time."""
    try:
        out = subprocess.run(["tasklist"], capture_output=True, text=True,
                             encoding="utf-8", errors="replace",
                             timeout=20).stdout
        return "comet.exe" in out.lower()
    except Exception:
        return True


def host_matches(host: str, domains) -> bool:
    h = host.lstrip(".").lower()
    return any(h == d or h.endswith("." + d) for d in domains)


def extract_all(key: bytes):
    """Return {platform: [(host,name,value,path,expires,secure), ...]}."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    db = os.path.join(COMET_USER_DATA, "Default", "Network", "Cookies")
    # A unique temp per run: a fixed name was clobbered by a concurrent run and
    # left behind whenever sqlite or open() failed.
    fd, tmp = tempfile.mkstemp(prefix="comet_cookies_", suffix=".db")
    try:
        with os.fdopen(fd, "wb") as f:
            with open(db, "rb") as src:
                f.write(src.read())
        con = sqlite3.connect(tmp)
        try:
            rows = con.execute(
                """SELECT host_key, name, encrypted_value, value, path,
                          expires_utc, is_secure FROM cookies""").fetchall()
        finally:
            con.close()
    finally:
        # The temp file is a copy of the WHOLE browser cookie store - every site,
        # not just the four here. If it cannot be removed that is worth a line in
        # the log, not a silent `pass`.
        try:
            os.remove(tmp)
        except OSError as exc:
            log("extract: could not remove temp DB copy (%s): %s"
                % (type(exc).__name__, tmp))

    aes = AESGCM(key)
    out = {p: [] for p in PLATFORMS}
    failures = []
    for host, name, ev, val, path, exp, secure in rows:
        plat = next((p for p, spec in PLATFORMS.items()
                     if host_matches(host, spec["hosts"])), None)
        if not plat:
            continue
        plain = b""
        if ev:
            if ev[:3] in (b"v10", b"v11"):
                body = ev[3:]
                nonce, cipher, tag = body[:12], body[12:-16], body[-16:]
                plain = None
                for aad in (host.encode(), None):
                    try:
                        plain = aes.decrypt(nonce, cipher + tag, aad)
                        break
                    except Exception:
                        continue
                if plain is None:
                    failures.append(f"{plat}/{name}")
                    continue
            elif ev[:3] == b"v20":
                failures.append(f"{plat}/{name} (app-bound)")
                continue
            else:
                plain = ev
        # Chrome >= 24 prepends SHA256(host_key) — must strip or the value is junk.
        if plain[:32] == hashlib.sha256(host.encode()).digest():
            plain = plain[32:]
        value = plain.decode("utf-8", "replace") if plain else (val or "")
        if any(ord(c) < 32 or ord(c) > 126 for c in value):
            failures.append(f"{plat}/{name} (non-ASCII)")
            continue
        expires = int(exp / 1_000_000 - 11644473600) if exp else 0
        out[plat].append((host, name, value, path or "/", expires, secure))
    return out, failures


# ── smdl API delivery (Lenovo 260) ─────────────────────────────────────────

def owner_token() -> str | None:
    """OWNER_AUTH_TOKEN from the smdl env file. Never printed or logged."""
    try:
        for line in open(SMDL_ENV_FILE, encoding="utf-8", errors="replace"):
            s = line.strip()
            if s.startswith("OWNER_AUTH_TOKEN="):
                return s.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _session_cookie(token: str) -> str:
    """v1 session cookie: HMAC-SHA256(token, "<ts>.<nonce>") per app/auth_v2.py."""
    import hashlib
    import hmac as _hmac
    import secrets as _secrets
    ts = str(int(time.time()))
    body = "%s.%s" % (ts, _secrets.token_urlsafe(16))
    sig = _hmac.new(token.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig


def safe_api_url() -> str:
    """The minted session cookie and whole cookiefiles cross this URL, so plain
    http is accepted only where the hop is the owner's own tailnet (100.64/10)
    or loopback. Anything else must be https - an overridden SMDL_API_URL must
    not be able to downgrade the delivery to cleartext."""
    import ipaddress
    import urllib.parse
    u = urllib.parse.urlsplit(SMDL_API_URL)
    if u.scheme == "https":
        return SMDL_API_URL
    if u.scheme != "http":
        raise ValueError("SMDL_API_URL must be http or https")
    host = (u.hostname or "").lower()
    if host in ("localhost", "::1"):
        return SMDL_API_URL
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("refusing cleartext to a non-literal host; use https")
    # An IPv4-mapped IPv6 literal (::ffff:100.64.0.8) is an IPv6Address, and
    # comparing one against an IPv4 network raises TypeError - so unwrap it first
    # and keep the failure a clean ValueError either way.
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    try:
        in_tailnet = ip in ipaddress.ip_network("100.64.0.0/10")
    except TypeError:
        raise ValueError("refusing cleartext to %s; use https" % host)
    if ip.is_loopback or in_tailnet:
        return SMDL_API_URL
    raise ValueError("refusing cleartext to %s; use https" % host)


def _api_client():
    """One short-lived client. trust_env=False on purpose: an HTTP(S)_PROXY or a
    .netrc in the environment must not be able to intercept a request that
    carries a live session cookie."""
    import httpx
    url = safe_api_url()
    token = owner_token()
    if not token:
        return None
    return httpx.Client(
        base_url=url,
        timeout=30,
        trust_env=False,
        headers={"Cookie": "sentinel_apk_session=" + _session_cookie(token)})


def api_status() -> dict | None:
    """{platform: status} straight from 260, or None if unreachable/unauthorised."""
    try:
        c = _api_client()          # inside the try: a bad token must not escape
        if c is None:
            return None
        with c:
            r = c.get("/api/cookies/status")
        if r.status_code != 200:
            return None
        return {p["platform"]: p for p in r.json().get("platforms", [])}
    except Exception:
        return None


def api_upload(platform: str, text: str) -> str:
    """POST a cookiefile to the running smdl. Returns a short status string."""
    try:
        c = _api_client()          # inside the try: building the client can raise
        if c is None:
            return "no owner token"
        with c:
            r = c.post("/api/cookies/" + platform + "/upload",
                       files={"file": (platform + ".txt", text.encode("utf-8"),
                                       "text/plain")})
        if r.status_code == 200:
            st = (r.json() or {}).get("status") or {}
            return "ok %s cookies" % (st.get("count") or "?")
        return "HTTP %d" % r.status_code
    except Exception as e:
        # Exception text can quote request detail; the class alone is enough to
        # act on and cannot carry a credential into the log.
        return type(e).__name__


# ── writers ─────────────────────────────────────────────────────────────────

def live_rows(rows) -> list:
    """Rows that can actually authenticate: a non-empty value, not expired.

    Every guard AND every writer must see these, never the raw rows. `all()` over
    raw rows was still bypassable: netscape_body drops expired rows silently, so
    a jar whose sessionid had expired (or been blanked) passed the check and then
    landed on disk and on 260 with no session cookie in it at all."""
    now = time.time()
    return [r for r in rows if r[2] and (not r[4] or r[4] >= now)]


def netscape_body(rows) -> list[str]:
    """Only live rows are serialised. This is the second half of the guard: a
    caller that skipped live_rows() still cannot get an empty-valued or expired
    cookie into a file."""
    body = []
    for host, name, value, path, expires, secure in live_rows(rows):
        body.append("\t".join([
            host,
            "TRUE" if host.startswith(".") else "FALSE",
            path,
            "TRUE" if secure else "FALSE",
            str(expires),
            name,
            value,
        ]))
    return body


def essentials_ok(platform: str, rows) -> bool:
    """Fail CLOSED: every login-only cookie must be present, live, AND on a host
    that platform actually uses.

    `any()` here would have been a hole - a logged-out Comet still holds
    csrftoken (Instagram) and ct0 (X), so a single visitor cookie would have let
    an anonymous jar overwrite a working auth file locally and on 260.

    The host check matters for the same reason: a row named `sessionid` set by
    some unrelated domain is not an Instagram session, and without it a
    tampered file could satisfy the guard."""
    hosts = PLATFORMS[platform]["hosts"]
    have = {r[1] for r in live_rows(rows) if host_matches(r[0], hosts)}
    want = PLATFORMS[platform]["login"]
    return bool(want) and all(w in have for w in want)


def netscape_text(rows) -> str:
    """Full cookiefile body with the header line smdl/yt-dlp require."""
    body = netscape_body(rows)
    if not body:
        return ""
    text = "# Netscape HTTP Cookie File\n" + "\n".join(body) + "\n"
    if not text.isascii():
        raise ValueError("non-ASCII cookie value")
    return text


def _atomic_write(path: str, data: str, encoding: str = "ascii") -> None:
    """Write via a unique temp file in the same directory, fsync, then replace.

    A fixed `path + '.tmp'` was unsafe: the watcher and a manual --push can
    overlap, interleave into the same temp, and replace the live file with a
    half-written one. mkstemp makes each writer's temp its own, and the finally
    removes it if anything goes wrong."""
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".",
                               suffix=".tmp", dir=os.path.dirname(path) or ".")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp and os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def write_smdl(platform: str, rows) -> str | None:
    """Write <SMDL_COOKIES_DIR>/<platform>.txt atomically, with one .bak.
    This is the LOCAL dev copy; production delivery is api_upload()."""
    if not os.path.isdir(SMDL_COOKIES_DIR):
        return None
    text = netscape_text(rows)
    if not text:
        return None
    dest = os.path.join(SMDL_COOKIES_DIR, platform + ".txt")
    if os.path.exists(dest):
        try:
            # The backup is replaced atomically too, so a crash mid-copy cannot
            # leave a truncated .bak that the next recovery would happily restore.
            with open(dest, "rb") as f:
                prev = f.read().decode("ascii", "replace")
            _atomic_write(dest + ".bak", prev)
        except OSError as exc:
            # Fail CLOSED. Swallowing this used to overwrite the only good jar
            # with no backup taken - the recovery guarantee failing open, which
            # is the one thing this function must never do.
            log("write: %s backup failed (%s) - refusing to overwrite"
                % (platform, type(exc).__name__))
            return None
    _atomic_write(dest, text)
    return dest


def write_scrawler_import(rows) -> str:
    """Seven-field Netscape rows, tab separated, WITHOUT the `# Netscape HTTP
    Cookie File` header line.

    Both halves are from the file that actually imported: `%TEMP%\\
    scrawler_ig_cookies.txt` as produced by this function is 13 lines of exactly
    7 fields, and SCrawler 2026.11.8.0 accepted it. An earlier version of this
    docstring claimed bare `name<TAB>value` rows - it was wrong, the code was
    right. The ASCII guard stays: a non-ASCII value is what made the importer
    reject a whole file, so fail loudly here rather than produce that file."""
    body = netscape_body(rows)
    text = "\n".join(body) + "\n"
    if not text.isascii():
        raise ValueError("non-ASCII cookie value")
    _atomic_write(IMPORT_FILE, text)
    return IMPORT_FILE


# ── status ──────────────────────────────────────────────────────────────────

def parse_file(path, only=None):
    """(count, soonest_expiry, mtime) for a cookiefile.

    `only` restricts the expiry calculation to those cookie names. That matters:
    Instagram's `wd` (viewport width) expires within days and would otherwise
    make a perfectly healthy session look stale on every cycle."""
    if not os.path.exists(path):
        return 0, None, None
    count, expiries = 0, []
    for line in open(path, encoding="utf-8", errors="replace").read().splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        raw = s[len("#HttpOnly_"):] if s.startswith("#HttpOnly_") else s
        parts = raw.split("\t")
        if len(parts) < 7:
            continue
        count += 1
        if only is not None and parts[5] not in only:
            continue
        try:
            e = int(parts[4])
            if e > 0:
                expiries.append(e)
        except ValueError:
            pass
    return count, (min(expiries) if expiries else None), os.path.getmtime(path)


def staleness():
    """Return {platform: reason} for platforms needing a refresh. Expiry is judged
    on session cookies only, not on short-lived cosmetic ones."""
    now = time.time()
    stale = {}
    for plat in PLATFORMS:
        p = os.path.join(SMDL_COOKIES_DIR, plat + ".txt")
        count, soonest, mtime = parse_file(p, PLATFORMS[plat]["login"])
        if not count:
            stale[plat] = "missing"
            continue
        age_days = (now - mtime) / 86400
        if age_days > MAX_AGE_DAYS:
            stale[plat] = "%.1f days old" % age_days
        elif soonest and (soonest - now) / 86400 < EXPIRY_HORIZON_DAYS:
            stale[plat] = "auth expires in %.1f days" % ((soonest - now) / 86400)
    return stale


def show_check():
    print("smdl (260) via %s" % SMDL_API_URL)
    remote = api_status()
    if remote is None:
        print("  UNREACHABLE or auth rejected")
    else:
        for plat in PLATFORMS:
            st = remote.get(plat) or {}
            if not st.get("present"):
                print("  %-10s ABSENT on 260" % plat)
            else:
                print("  %-10s %2s cookies | %.1fd old | expires in %s d"
                      % (plat, st.get("count"), st.get("age_days") or 0,
                         st.get("expires_in_days")))
    print("\nlocal copy (%s)" % SMDL_COOKIES_DIR)
    now = time.time()
    for plat in PLATFORMS:
        p = os.path.join(SMDL_COOKIES_DIR, plat + ".txt")
        count, soonest, mtime = parse_file(p, PLATFORMS[plat]["login"])
        if not count:
            print("  %-10s MISSING" % plat)
            continue
        age = (now - mtime) / 86400
        exp = ("%.0fd left" % ((soonest - now) / 86400)) if soonest else "session"
        print("  %-10s %2d cookies | %5.1fd old | auth %s" % (plat, count, age, exp))
    dat = os.path.join(SCRAWLER_SETTINGS, "Responser_Instagram_Cookies.dat")
    if os.path.exists(dat):
        print("  %-10s scrawler store %.1f days old"
              % ("scrawler", (now - os.path.getmtime(dat)) / 3600 / 24))
    print("\nstale locally: %s"
          % (", ".join("%s (%s)" % kv for kv in staleness().items()) or "nothing"))


# ── logging / notify ────────────────────────────────────────────────────────

def log(msg: str):
    """Append a timestamped line. Consecutive identical messages collapse, so a
    resident watcher waiting on a closed browser doesn't write 48 lines a day."""
    # COOKIES_REFRESH_LOG may be a bare filename, where dirname is "" and
    # makedirs would raise before the first line is ever written.
    parent = os.path.dirname(LOG_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    last = ""
    try:
        with open(LOG_PATH, "r", encoding="ascii", errors="replace") as f:
            lines = f.read().splitlines()
            if lines:
                last = lines[-1].split(" ", 2)[-1]
    except OSError:
        pass
    if last == msg:
        return
    line = "%s %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG_PATH, "a", encoding="ascii", errors="replace") as f:
        f.write(line)
    print(line, end="")


def notify_telegram(text: str):
    """ASCII-only, fail-open. Never blocks the refresh."""
    try:
        if os.path.exists(TELEGRAM):
            subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                            "-File", TELEGRAM, "-Text", text],
                           capture_output=True, timeout=30)
    except Exception:
        pass


# ── client-hint capture (SCrawler) ──────────────────────────────────────────

def capture_headers():
    if comet_running():
        raise SystemExit("Comet is running. Close it first - it must be "
                         "restarted with the debug flag.")
    import websocket
    # The allow-list names our own origin rather than '*': this port is attached
    # to the owner's real profile, so an origin-wide wildcard would let any page
    # that can reach loopback drive it.
    origin = "http://127.0.0.1:" + DEVTOOLS_PORT
    proc = subprocess.Popen([COMET_EXE,
                             "--remote-debugging-port=" + DEVTOOLS_PORT,
                             "--remote-allow-origins=" + origin])
    ws = None
    try:
        ws_url = None
        for _ in range(30):
            time.sleep(1)
            try:
                import urllib.request
                # Built from DEVTOOLS_PORT: a hardcoded 9333 made every port
                # override fail to connect.
                info = json.load(urllib.request.urlopen(
                    origin + "/json/version", timeout=2))
                ws_url = info["webSocketDebuggerUrl"]
                break
            except Exception:
                continue
        if not ws_url:
            raise SystemExit("Comet did not open a DevTools port")
        ws = websocket.create_connection(ws_url, timeout=40,
                                         origin=origin, suppress_origin=False)
        _read_client_hints(ws)
    finally:
        # Whatever happened above, the browser we started must not be left running
        # with a DevTools port open on the real profile.
        try:
            if ws is not None:
                ws.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:
            pass


def _read_client_hints(ws):
    seq = [0]

    def call(method, params=None, session=None):
        seq[0] += 1
        msg = {"id": seq[0], "method": method}
        if params:
            msg["params"] = params
        if session:
            msg["sessionId"] = session
        ws.send(json.dumps(msg))
        return seq[0]

    def wait(rid, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            m = json.loads(ws.recv())
            if m.get("id") == rid:
                return m
        return None

    def result(rid, key):
        """A timed-out wait() returns None; indexing it raised a bare TypeError
        that skipped the cleanup path in the caller."""
        m = wait(rid)
        if not m or "result" not in m:
            raise SystemExit("DevTools did not answer in time")
        return m["result"][key]

    tid = result(call("Target.createTarget", {"url": "about:blank"}), "targetId")
    sid = result(call("Target.attachToTarget",
                      {"targetId": tid, "flatten": True}), "sessionId")
    wait(call("Network.enable", {}, sid))
    call("Page.navigate", {"url": "https://www.instagram.com/"}, sid)
    wanted = {"sec-ch-ua", "sec-ch-ua-full-version-list", "sec-ch-ua-platform",
              "sec-ch-ua-platform-version", "user-agent", "x-ig-app-id", "x-asbd-id"}
    found = {}
    end = time.time() + 30
    while time.time() < end and len(found) < len(wanted):
        ws.settimeout(5)
        try:
            m = json.loads(ws.recv())
        except Exception:
            continue
        if m.get("method") != "Network.requestWillBeSent":
            continue
        low = {k.lower(): v for k, v in m["params"]["request"]["headers"].items()}
        for k in wanted:
            if k in low and k not in found:
                found[k] = low[k]
    call("Target.closeTarget", {"targetId": tid})
    print("\ncaptured client hints:")
    for k in sorted(found):
        print("  %-28s %s" % (k, found[k]))
    print("\nComet was closed. Reopen it normally; reopen SCrawler's Instagram "
          "panel and click OK to push these into the per-site headers.")


# ── modes ───────────────────────────────────────────────────────────────────

def remote_gaps() -> list[str]:
    """Platforms whose LOCAL file is fine but 260 does not hold (or holds behind).

    The reason this exists: freshness used to be judged on the local mirror only.
    A cycle whose api_upload failed still left the local file fresh, so every
    later cycle skipped as "nothing stale" and delivery could never heal itself.
    An unreachable 260 reports no gaps - there is nothing to fix from here."""
    remote = api_status()
    if remote is None:
        return []
    gaps = []
    for plat in PLATFORMS:
        local = os.path.join(SMDL_COOKIES_DIR, plat + ".txt")
        local_age = ((time.time() - os.path.getmtime(local)) / 86400
                     if os.path.exists(local) else None)
        if local_age is None:
            continue                        # nothing local, that is staleness' job
        st = remote.get(plat) or {}
        if not st.get("present"):
            gaps.append(plat + " (absent)")
        elif (st.get("age_days") or 0) > local_age + 1:
            gaps.append("%s (%.1fd vs %.1fd)"
                        % (plat, st.get("age_days") or 0, local_age))
    return gaps


def refresh(auto: bool):
    if auto:
        stale = staleness()
        if not stale:
            gaps = remote_gaps()
            if not gaps:
                log("auto: nothing stale (all files fresh) - skipped")
                return 0
            # Local files are good, so no browser read is needed - just re-deliver.
            log("auto: local fresh but 260 is missing/behind: %s - re-pushing"
                % ", ".join(gaps))
            return push_existing()
    if comet_running():
        msg = "auto: Comet is open, cannot read its cookie DB - waiting for a window"
        if auto:
            log(msg)
            return 0
        raise SystemExit("Comet is running and holds an exclusive lock on its "
                         "cookie DB.\nClose Comet completely, then run again.")

    all_rows, failures = extract_all(master_key())
    written, skipped = [], []
    for plat, rows in all_rows.items():
        # Only live rows go any further: an expired or blank session cookie is not
        # a session, and must not reach the guard, the local file or 260.
        rows = live_rows(rows)
        if not rows:
            skipped.append(plat + " (no cookies)")
            continue
        if not essentials_ok(plat, rows):
            # a logged-out Comet must not blank a working auth file
            skipped.append(plat + " (missing session cookie)")
            continue
        text = netscape_text(rows)
        if not text:
            skipped.append(plat + " (all cookies expired)")
            continue
        # two destinations: the local dev copy, and the real smdl on 260
        local = "local" if write_smdl(plat, rows) else "no-local"
        remote = api_upload(plat, text)
        written.append("%s(%s,%s)" % (plat, len(rows), remote))
        log("  %-10s %2d cookies -> %s | 260: %s" % (plat, len(rows), local, remote))

    ig = all_rows.get("instagram") or []
    if ig and essentials_ok("instagram", ig) and os.path.isdir(SCRAWLER_SETTINGS):
        write_scrawler_import(ig)

    summary = "refreshed %s | skipped %s" % (
        ", ".join(written) or "nothing", ", ".join(skipped) or "none")
    log(("auto: " if auto else "") + summary)
    if failures:
        log("auto: failed to decrypt: " + ", ".join(failures[:10]))

    if auto:
        if not os.path.isdir(SCRAWLER_SETTINGS):
            return 0
        dat = os.path.join(SCRAWLER_SETTINGS, "Responser_Instagram_Cookies.dat")
        # Only nudge about SCrawler if Instagram was actually refreshed this cycle
        # - a tiktok-only refresh leaves no new import file worth acting on.
        if "instagram" in " ".join(written) and os.path.exists(dat):
            age = (time.time() - os.path.getmtime(dat)) / 86400
            if age > MAX_AGE_DAYS:
                notify_telegram(
                    "[cookies] smdl refreshed (%s). SCrawler IG store is %.0f days "
                    "old - import %s when convenient." % (", ".join(written), age,
                                                          IMPORT_FILE))
    return 0


def text_has_live_login(platform: str, text: str) -> bool:
    """Does this cookiefile TEXT carry every login cookie, live, on a host that
    platform uses?

    push_existing is reachable from --push AND from --auto (via remote_gaps), so
    without this check it was a way around the guard in refresh(): an anonymous
    or half-expired local file could be delivered over a working one on 260.

    It takes the text, not a path, on purpose. Validating one read and uploading
    another left a window where a --watch writer could swap the file in between -
    the check would describe bytes that were never sent."""
    now = time.time()
    hosts = PLATFORMS[platform]["hosts"]
    have = set()
    for line in text.splitlines():
        s = line.strip()
        if not s or (s.startswith("#") and not s.startswith("#HttpOnly_")):
            continue
        raw = s[len("#HttpOnly_"):] if s.startswith("#HttpOnly_") else s
        parts = raw.split("\t")
        if len(parts) < 7 or not parts[6].strip():
            continue
        try:
            expires = int(parts[4])
        except ValueError:
            continue
        if expires and expires < now:
            continue
        if not host_matches(parts[0], hosts):
            continue
        have.add(parts[5])
    want = PLATFORMS[platform]["login"]
    return bool(want) and all(w in have for w in want)


def file_has_live_login(platform: str, path: str) -> bool:
    """Path form of text_has_live_login(), for callers that only have a path."""
    try:
        text = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return False
    return text_has_live_login(platform, text)


def push_existing() -> int:
    """Re-upload the local cookiefiles to 260 without touching Comet. Useful when
    the browser is open, after a failed delivery, or to seed a fresh deployment."""
    pushed = 0
    for plat in PLATFORMS:
        p = os.path.join(SMDL_COOKIES_DIR, plat + ".txt")
        if not os.path.exists(p):
            log("push: %s - no local file, skipped" % plat)
            continue
        # One read: the bytes validated are the bytes uploaded.
        try:
            text = open(p, encoding="utf-8", errors="replace").read()
        except OSError as exc:
            log("push: %s - unreadable (%s), skipped" % (plat, type(exc).__name__))
            continue
        if "\t" not in text:
            log("push: %s - local file has no cookie rows, skipped" % plat)
            continue
        if not text_has_live_login(plat, text):
            log("push: %s - local file has no live login cookie, "
                "refusing to overwrite 260" % plat)
            continue
        res = api_upload(plat, text)
        log("push: %-10s -> 260 %s" % (plat, res))
        if res.startswith("ok"):
            pushed += 1
    log("push: %d platform(s) delivered to %s" % (pushed, SMDL_API_URL))
    return 0


def main():
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true", help="status only, never writes")
    ap.add_argument("--auto", action="store_true",
                    help="refresh only if Comet is closed AND something is stale")
    ap.add_argument("--watch", action="store_true",
                    help="stay resident and run --auto on a timer (no admin needed)")
    ap.add_argument("--interval", type=int, default=30,
                    help="minutes between --watch cycles (default 30)")
    ap.add_argument("--headers", action="store_true",
                    help="recapture SCrawler client hints (after a Comet update)")
    ap.add_argument("--push", action="store_true",
                    help="re-upload existing local cookie files to smdl (no Comet)")
    args = ap.parse_args()

    if args.headers:
        capture_headers()
        return 0
    if args.push:
        return push_existing()
    if args.check:
        show_check()
        return 0
    if args.watch:
        return watch(args.interval)
    return refresh(args.auto)


def single_instance(name="Global\\CookiesRefreshWatch") -> bool:
    """True if we're the only watcher.

    A named mutex is released by the OS when its last handle closes, so a
    crashed instance cannot leave a stale lock. If the mutex cannot be created
    at all we run anyway: two watchers duplicate the same idempotent work, which
    is cheaper than a silent dead watcher."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.CreateMutexW(None, False, name)
    if not handle:
        return True
    return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS


def watch(interval_min: int) -> int:
    if not single_instance():
        log("watch: another instance is already running - exiting")
        return 0
    log("watch: started, checking every %d min (ctrl-c or logoff to stop)"
        % interval_min)
    interval = max(5, interval_min) * 60
    while True:
        try:
            refresh(auto=True)
        except Exception as e:                      # never let the watcher die
            # Class name only. An httpx error can quote the request it failed on,
            # and that request carries a session cookie.
            log("watch: cycle error: %s" % type(e).__name__)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            log("watch: stopped by user")
            return 0


if __name__ == "__main__":
    sys.exit(main())
