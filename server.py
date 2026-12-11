#!/usr/bin/env python3
"""Daily Tracker - a tiny LAN web app for daily yes/no goals, for several people.

Run:  python3 server.py                     (default port 8080)
      python3 server.py --port 9000
      python3 server.py --credentials /path/to/service_account.json

Data:  ./data/users.json and ./data/users/<id>/{items,entries,sync}.json
       (override the folder with TRACKER_DATA=/path)
Google Sheets sync is optional: pip install -r requirements.txt and add a service
account key (see README). Without it everything else works.
"""
import argparse
import copy
import csv
import io
import json
import logging
import logging.handlers
import os
import random
import re
import shutil
import signal
import socket
import sys
import threading
import time
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import sheets as gsheets
import core
from core import active

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
DATA = os.environ.get("TRACKER_DATA", os.path.join(BASE, "data"))
USERS_F = os.path.join(DATA, "users.json")
LOCK = threading.RLock()
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ID_RE = r"[0-9a-f]{6,32}"
ANSWERS = {"yes", "no", "skip"}
AVATARS = ["🐰", "🐻", "🐱", "🐶", "🦊", "🐼", "🐸", "🐥", "🐨", "🐯", "🦄", "🐙"]
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
}
SHEETS = None  # gsheets.Sheets, set in main()
log = logging.getLogger("daily-tracker")


# ---------- storage ----------
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def store(path, obj):
    """Atomic write: temp file + rename, so a crash never leaves a half-written file."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def udir(uid):
    return os.path.join(DATA, "users", uid)


def ufile(uid, name):
    return os.path.join(udir(uid), name + ".json")


def get_user(uid):
    u = next((u for u in load(USERS_F, []) if u["id"] == uid), None)
    if not u:
        raise LookupError("no such person")
    return u


def public_user(u):
    return {"id": u["id"], "name": u["name"], "avatar": u.get("avatar", ""),
            "sheet": {"key": u["sheet_key"], "title": u.get("sheet_title", ""),
                      "url": gsheets.sheet_url(u["sheet_key"])} if u.get("sheet_key") else None}


def migrate_single_user():
    """v1 stored one person's data in data/items.json + entries.json. Move it into a profile."""
    old_items, old_entries = os.path.join(DATA, "items.json"), os.path.join(DATA, "entries.json")
    if os.path.exists(USERS_F) or not (os.path.exists(old_items) or os.path.exists(old_entries)):
        return
    uid = uuid.uuid4().hex[:10]
    os.makedirs(udir(uid), exist_ok=True)
    for src in (old_items, old_entries):
        if os.path.exists(src):
            shutil.move(src, os.path.join(udir(uid), os.path.basename(src)))
    store(USERS_F, [{"id": uid, "name": "Me", "avatar": "🐰", "created": date.today().isoformat()}])
    log.info("Moved existing data into a profile named 'Me' (%s). Rename it in the app.", uid)


def load_items(uid):
    """Prompts for one person, upgraded from earlier versions if needed."""
    return [core.normalize_item(i) for i in load(ufile(uid, "items"), [])]


def load_entries(uid):
    return core.normalize_entries(load(ufile(uid, "entries"), {}))


def new_id():
    return uuid.uuid4().hex[:10]


def valid_date(s):
    if not isinstance(s, str) or not DATE_RE.match(s):
        raise ValueError("bad date")
    date.fromisoformat(s)
    return s


def streak(entries, item, d):
    """Consecutive done days ending today (or yesterday if today isn't done yet)."""
    done = lambda day: core.is_done(item, entries.get(day, {}).get(item["id"]))  # noqa: E731
    cur = date.fromisoformat(d)
    if not done(d):
        cur -= timedelta(days=1)
    n = 0
    while done(cur.isoformat()):
        n += 1
        cur -= timedelta(days=1)
    return n


def prompt_from_body(b, item_id):
    """Validate a create/edit request into (name, emoji, node, settings)."""
    name = str(b.get("name", "")).strip()[:60]
    if not name:
        raise ValueError("Give it a name.")
    emoji = str(b.get("emoji", "")).strip()[:8]
    raw = b.get("node") or {"type": "yesno"}
    if not isinstance(raw, dict):
        raise ValueError("bad question")
    raw = dict(raw, id=item_id)
    node = core.validate_node(raw)
    return name, emoji, node, core.validate_settings(b, node["type"])


def clean_name(s):
    n = str(s or "").strip()[:40]
    if not n:
        raise ValueError("name required")
    return n


# ---------- Google Sheets sync (background, one at a time per person) ----------
SYNC_META = threading.Lock()
RUNNING, AGAIN = set(), set()


def sync_status(uid):
    u = get_user(uid)
    with LOCK:
        items = load_items(uid)
        entries = load_entries(uid)
        state = load(ufile(uid, "sync"), {})
    with SYNC_META:
        running = uid in RUNNING
    return {
        "available": SHEETS.available, "reason": SHEETS.reason, "email": SHEETS.email,
        "sheet": public_user(u)["sheet"], "running": running,
        "unsent": len(gsheets.unsent_dates(gsheets.sheet_rows(items, entries), state)) if u.get("sheet_key") else 0,
        "last": state.get("last"),
    }


def _sync_once(uid):
    u = get_user(uid)
    key = u.get("sheet_key")
    if not key or not SHEETS.available:
        return
    with LOCK:
        items = load_items(uid)
        entries = load_entries(uid)
        state = load(ufile(uid, "sync"), {})
    if state.get("key") != key:  # new sheet: send everything
        state = {"key": key}
    work = copy.deepcopy(state)
    now = datetime.now().isoformat(timespec="seconds")
    try:
        sh, ws = SHEETS.worksheet(key)
        appended, updated = gsheets.sync_worksheet(ws, items, entries, work)
        msg, ok = _sent_msg(appended, updated), True
        try:  # charts are a bonus: a chart problem never blocks the data
            note = gsheets.sync_charts(sh, items, entries, work)
            if note:
                msg = f"{msg} {note}"
        except Exception as e:  # noqa: BLE001
            log.warning("chart error for %s: %r", uid, e)
            msg, ok = f"{msg} Charts couldn't be updated: {SHEETS.friendly(e)}", False
        work["last"] = {"ok": ok, "at": now, "appended": appended, "updated": updated, "message": msg}
        log.info("sync %s: %s", uid, msg)
        new_state = work
    except Exception as e:  # noqa: BLE001
        log.warning("sync error for %s: %r", uid, e)
        new_state = state
        new_state["last"] = {"ok": False, "at": now, "message": SHEETS.friendly(e)}
    with LOCK:
        # A newer save may have changed entries meanwhile; AGAIN handles that.
        store(ufile(uid, "sync"), new_state)


def _sent_msg(a, u):
    if not a and not u:
        return "Already up to date."
    parts = []
    if a:
        parts.append(f"{a} new day{'s' if a != 1 else ''}")
    if u:
        parts.append(f"{u} updated")
    return "Sent " + ", ".join(parts) + "."


def _sync_loop(uid):
    try:
        while True:
            with SYNC_META:
                AGAIN.discard(uid)
            _sync_once(uid)
            with SYNC_META:
                if uid not in AGAIN:
                    RUNNING.discard(uid)
                    return
    except Exception as e:  # noqa: BLE001
        log.exception("sync loop error: %r", e)
        with SYNC_META:
            RUNNING.discard(uid)


def start_sync(uid):
    """Kick off a background sync; if one is running, it repeats once when done."""
    if not SHEETS.available or not get_user(uid).get("sheet_key"):
        return False
    with SYNC_META:
        if uid in RUNNING:
            AGAIN.add(uid)
            return True
        RUNNING.add(uid)
    threading.Thread(target=_sync_loop, args=(uid,), daemon=True).start()
    return True


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "DailyTracker/2.0"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)  # access log, only with --verbose

    def send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 200_000:
            raise ValueError("body too large")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw or b"{}")

    def handle_safely(self, fn):
        try:
            fn()
        except LookupError as e:
            self.json({"error": str(e)}, 404)
        except (ValueError, TypeError) as e:
            self.json({"error": str(e) or "bad request"}, 400)
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s %s", self.command, self.path)
            try:
                self.json({"error": "server error"}, 500)
            except Exception:  # noqa: BLE001 - client may have gone away
                pass

    def do_GET(self):
        self.handle_safely(self._get)

    def do_POST(self):
        self.handle_safely(self._post)

    # ----- GET -----
    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path

        if p == "/healthz":
            return self.send(200, b"ok", "text/plain")

        if p in STATIC_FILES:
            name, ctype = STATIC_FILES[p]
            with open(os.path.join(STATIC, name), "rb") as f:
                return self.send(200, f.read(), ctype)

        if p == "/api/users":
            return self.json({"users": [public_user(x) for x in load(USERS_F, [])],
                              "avatars": AVATARS,
                              "sheets": {"available": SHEETS.available, "reason": SHEETS.reason,
                                         "email": SHEETS.email}})

        m = re.match(rf"^/api/u/({ID_RE})/(state|items|export\.csv|sync)$", p)
        if not m:
            return self.json({"error": "not found"}, 404)
        uid, what = m.groups()
        get_user(uid)
        with LOCK:
            items = load_items(uid)
            entries = load_entries(uid)

        if what == "state":
            d = valid_date(q.get("date", [""])[0])
            saved = entries.get(d, {})
            act = [i for i in items if active(i, d)]
            return self.json({"items": act, "saved": saved,
                              "locked": [i["id"] for i in act if core.is_locked(i, saved.get(i["id"]))]})

        if what == "items":
            d = valid_date(q.get("date", [""])[0])
            out = []
            for i in items:
                i = dict(i)
                i["active"] = active(i, d) or i["start"] > d
                i["streak"] = streak(entries, i, d)
                out.append(i)
            counts = {"yes": 0, "no": 0, "skip": 0, "answered": 0}
            by_id = {i["id"]: i for i in items}
            for day in entries.values():
                for iid, ans in day.items():
                    o = core.outcome(by_id[iid], ans) if iid in by_id else None
                    if o:
                        counts[o] += 1
            return self.json({"items": out, "stats": {"days": len(entries), **counts}})

        if what == "sync":
            return self.json(sync_status(uid))

        # export.csv
        numeric = q.get("numeric", ["0"])[0] == "1"
        buf = io.StringIO()
        w = csv.writer(buf)
        cols = gsheets.all_columns(items)
        w.writerow(["date"] + core.unique_names([c[1] for c in cols]))
        rows = gsheets.sheet_rows(items, entries, numeric=numeric)
        for d in sorted(rows):
            w.writerow([d] + [rows[d].get(c[0], "") for c in cols])
        who = re.sub(r"[^A-Za-z0-9_-]+", "-", get_user(uid)["name"]).strip("-").lower() or "me"
        fname = f"daily-tracker-{who}{'-numeric' if numeric else ''}-{date.today().isoformat()}.csv"
        return self.send(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                         {"Content-Disposition": f'attachment; filename="{fname}"'})

    # ----- POST -----
    def _post(self):
        p = urlparse(self.path).path
        b = self.body()

        # people
        if p == "/api/users":
            with LOCK:
                users = load(USERS_F, [])
                av = str(b.get("avatar") or "").strip()[:8] or random.choice(AVATARS)
                user = {"id": uuid.uuid4().hex[:10], "name": clean_name(b.get("name")), "avatar": av,
                        "created": date.today().isoformat()}
                users.append(user)
                os.makedirs(udir(user["id"]), exist_ok=True)
                store(USERS_F, users)
            return self.json(public_user(user))

        m = re.match(rf"^/api/users/({ID_RE})$", p)
        if m:
            with LOCK:
                users = load(USERS_F, [])
                user = next((x for x in users if x["id"] == m.group(1)), None)
                if not user:
                    raise LookupError("no such person")
                if "name" in b:
                    user["name"] = clean_name(b["name"])
                if "avatar" in b:
                    user["avatar"] = str(b["avatar"]).strip()[:8] or user.get("avatar", "")
                store(USERS_F, users)
            return self.json(public_user(user))

        m = re.match(rf"^/api/u/({ID_RE})/(.+)$", p)
        if not m:
            return self.json({"error": "not found"}, 404)
        uid, rest = m.groups()
        get_user(uid)
        items_f, entries_f = ufile(uid, "items"), ufile(uid, "entries")

        if rest == "items":
            d = valid_date(b.get("date"))
            iid = new_id()
            name, emoji, node, settings = prompt_from_body(b, iid)
            with LOCK:
                items = load_items(uid)
                item = {"id": iid, "name": name, "emoji": emoji, "start": d, "end": None, "paused": [],
                        "node": node, "retired": [], **settings}
                items.append(item)
                store(items_f, items)
            start_sync(uid)
            return self.json(item)

        m = re.match(rf"^items/({ID_RE})/(archive|restore|move|rename|edit)$", rest)
        if m:
            iid, action = m.groups()
            with LOCK:
                items = load_items(uid)
                idx = next((k for k, i in enumerate(items) if i["id"] == iid), None)
                if idx is None:
                    raise LookupError("no such prompt")
                it = items[idx]
                if action == "archive":
                    it["end"] = valid_date(b.get("date"))
                elif action == "restore":
                    # Remember the gap so days while it was retired stay "not tracked".
                    back = valid_date(b["date"]) if b.get("date") else date.today().isoformat()
                    if it.get("end") and back > it["end"]:
                        it.setdefault("paused", []).append([it["end"], back])
                    it["end"] = None
                elif action == "rename":
                    name = str(b.get("name", "")).strip()[:60]
                    if not name:
                        raise ValueError("name required")
                    it["name"] = name
                    if "emoji" in b:
                        it["emoji"] = str(b["emoji"]).strip()[:8]
                elif action == "edit":
                    # Changes apply from now on; answers already saved keep their columns.
                    name, emoji, node, settings = prompt_from_body(b, iid)
                    it["retired"] = core.retire_removed(dict(it, name=name), node)
                    it.update(name=name, emoji=emoji, node=node, **settings)
                elif action == "move":
                    step = -1 if int(b.get("dir", 1)) < 0 else 1
                    j = idx + step
                    while 0 <= j < len(items) and items[j].get("end"):
                        j += step  # hop over retired goals
                    if 0 <= j < len(items):
                        items[idx], items[j] = items[j], items[idx]
                store(items_f, items)
            if action in ("rename", "edit"):
                start_sync(uid)  # refresh the sheet's header
            return self.json({"ok": True, "item": it})

        if rest == "save":
            d = valid_date(b.get("date"))
            answers = b.get("answers") or {}
            if not isinstance(answers, dict):
                raise ValueError("answers must be an object")
            with LOCK:
                items = {i["id"]: i for i in load_items(uid) if active(i, d)}
                entries = load_entries(uid)
                day = entries.setdefault(d, {})
                clean = {}
                for iid, raw in answers.items():
                    it = items.get(iid)
                    if not it or core.is_locked(it, day.get(iid)):
                        continue  # not asked today, or already final for today
                    if isinstance(raw, str):  # plain "yes"/"no"/"skip" for a simple goal
                        raw = {iid: raw}
                    ans = core.clean_answers(it, raw)
                    if ans:
                        clean[iid] = day[iid] = ans
                store(entries_f, entries)
            syncing = start_sync(uid)
            log.info("saved %s for %s (%d answers)", d, uid, len(clean))
            return self.json({"ok": True, "saved": day, "syncing": syncing,
                              "locked": [i for i in day if i in items and core.is_locked(items[i], day[i])]})

        if rest == "sheet":
            if not SHEETS.available:
                raise ValueError("Google Sheets isn't set up on the server: " + SHEETS.reason)
            url = str(b.get("url") or "").strip()
            if not url:  # disconnect
                with LOCK:
                    users = load(USERS_F, [])
                    for x in users:
                        if x["id"] == uid:
                            x.pop("sheet_key", None)
                            x.pop("sheet_title", None)
                    store(USERS_F, users)
                return self.json({"ok": True, "sheet": None})
            key = gsheets.parse_key(url)
            try:
                sh, _ = SHEETS.worksheet(key)  # proves access, creates the tab
            except Exception as e:  # noqa: BLE001
                return self.json({"error": SHEETS.friendly(e)}, 400)
            with LOCK:
                users = load(USERS_F, [])
                for x in users:
                    if x["id"] == uid:
                        x["sheet_key"], x["sheet_title"] = key, sh.title
                store(USERS_F, users)
            start_sync(uid)
            return self.json({"ok": True, "sheet": public_user(get_user(uid))["sheet"]})

        if rest == "sync":
            started = start_sync(uid)
            if not started:
                raise ValueError("No Google Sheet connected.")
            return self.json(sync_status(uid))

        self.json({"error": "not found"}, 404)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))  # no packets sent; just picks the LAN interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def setup_logging(log_file, verbose):
    """Log to stderr (journald captures it under systemd) and optionally a rotating file."""
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    h = logging.StreamHandler(sys.stderr)
    # journald adds its own timestamps
    h.setFormatter(logging.Formatter("%(levelname)s %(message)s") if os.environ.get("INVOCATION_ID") else fmt)
    root.addHandler(h)
    if log_file:
        os.makedirs(os.path.dirname(os.path.abspath(log_file)), exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)

    def excepthook(t, v, tb):  # crashes end up in the log, then systemd restarts us
        log.critical("crash", exc_info=(t, v, tb))
    sys.excepthook = excepthook
    threading.excepthook = lambda a: log.error("thread %s crashed", a.thread and a.thread.name,
                                               exc_info=(a.exc_type, a.exc_value, a.exc_traceback))


def sd_notify(msg):
    """Tell systemd about our state (Type=notify / WatchdogSec). No-op outside systemd."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(addr)
            s.sendall(msg.encode())
    except OSError as e:
        log.warning("sd_notify failed: %r", e)


def start_watchdog(host, port):
    """If systemd set WatchdogSec, ping it only while /healthz answers, so a hung server is restarted."""
    usec = int(os.environ.get("WATCHDOG_USEC", "0") or 0)
    if not usec:
        return
    interval = usec / 1e6 / 3
    url = f"http://{'127.0.0.1' if host in ('0.0.0.0', '') else host}:{port}/healthz"

    def loop():
        while True:
            try:
                with urllib.request.urlopen(url, timeout=max(2, interval)) as r:
                    if r.status == 200:
                        sd_notify("WATCHDOG=1")
            except Exception as e:  # noqa: BLE001
                log.warning("health check failed: %r", e)
            time.sleep(interval)
    threading.Thread(target=loop, name="watchdog", daemon=True).start()


def main():
    global SHEETS
    ap = argparse.ArgumentParser(description="Daily Tracker LAN server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--credentials", default=os.environ.get(
        "GOOGLE_APPLICATION_CREDENTIALS", os.path.join(DATA, "service_account.json")),
        help="service account key JSON for Google Sheets sync")
    ap.add_argument("--log-file", default=os.environ.get("TRACKER_LOG_FILE"),
                    help="also log to this file (rotated at 1 MB, 5 kept)")
    ap.add_argument("--verbose", action="store_true", help="log every request")
    a = ap.parse_args()
    setup_logging(a.log_file, a.verbose)
    os.makedirs(DATA, exist_ok=True)
    migrate_single_user()
    SHEETS = gsheets.Sheets(a.credentials)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True

    def stop(signum, _frame):
        log.info("received %s, shutting down", signal.Signals(signum).name)
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, stop)

    sync_line = (f"on; share sheets with {SHEETS.email}" if SHEETS.available else f"off ({SHEETS.reason})")
    log.info("Daily Tracker running. On this computer: http://localhost:%d  On your phone: http://%s:%d",
             a.port, lan_ip(), a.port)
    log.info("Data folder: %s  Google Sheets: %s", DATA, sync_line)
    sd_notify("READY=1")
    start_watchdog(a.host, a.port)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log.info("stopped (Ctrl+C)")
    finally:
        sd_notify("STOPPING=1")
        srv.server_close()


if __name__ == "__main__":
    main()
