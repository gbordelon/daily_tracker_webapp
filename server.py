#!/usr/bin/env python3
"""Daily Tracker - a tiny LAN web app for daily yes/no goals.

Run:  python3 server.py            (default port 8080)
      python3 server.py --port 9000
Data: ./data/items.json and ./data/entries.json  (override with TRACKER_DATA=/path)
No third-party dependencies. Python 3.8+.
"""
import argparse
import csv
import io
import json
import os
import re
import socket
import threading
import uuid
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
DATA = os.environ.get("TRACKER_DATA", os.path.join(BASE, "data"))
ITEMS_F = os.path.join(DATA, "items.json")
ENTRIES_F = os.path.join(DATA, "entries.json")
LOCK = threading.Lock()
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ANSWERS = {"yes", "no", "skip"}
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/icon.svg": ("icon.svg", "image/svg+xml"),
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
}


# ---------- storage ----------
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def store(path, obj):
    """Atomic write: temp file + rename, so a crash never leaves a half-written file."""
    os.makedirs(DATA, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def active(item, d):
    """Item applies to date d if it started on/before d and was not retired on/before d."""
    return item["start"] <= d and (not item.get("end") or d < item["end"])


def valid_date(s):
    if not isinstance(s, str) or not DATE_RE.match(s):
        raise ValueError("bad date")
    date.fromisoformat(s)
    return s


def streak(entries, item_id, d):
    """Consecutive 'yes' days ending today (or yesterday if today isn't yes yet)."""
    cur = date.fromisoformat(d)
    if entries.get(d, {}).get(item_id) != "yes":
        cur -= timedelta(days=1)
    n = 0
    while entries.get(cur.isoformat(), {}).get(item_id) == "yes":
        n += 1
        cur -= timedelta(days=1)
    return n


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "DailyTracker/1.0"

    def log_message(self, fmt, *args):
        pass  # keep the console quiet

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
        except (ValueError, KeyError, TypeError) as e:
            self.json({"error": str(e) or "bad request"}, 400)
        except Exception as e:  # noqa: BLE001
            print("error:", repr(e))
            self.json({"error": "server error"}, 500)

    def do_GET(self):
        self.handle_safely(self._get)

    def do_POST(self):
        self.handle_safely(self._post)

    # ----- GET -----
    def _get(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path

        if p in STATIC_FILES:
            name, ctype = STATIC_FILES[p]
            with open(os.path.join(STATIC, name), "rb") as f:
                return self.send(200, f.read(), ctype)

        if p == "/api/state":
            d = valid_date(q.get("date", [""])[0])
            with LOCK:
                items = load(ITEMS_F, [])
                entries = load(ENTRIES_F, {})
            return self.json({
                "items": [i for i in items if active(i, d)],
                "saved": entries.get(d, {}),
            })

        if p == "/api/items":
            d = valid_date(q.get("date", [""])[0])
            with LOCK:
                items = load(ITEMS_F, [])
                entries = load(ENTRIES_F, {})
            out = []
            for i in items:
                i = dict(i)
                i["active"] = active(i, d) or i["start"] > d
                i["streak"] = streak(entries, i["id"], d)
                out.append(i)
            counts = {a: 0 for a in ANSWERS}
            for day in entries.values():
                for a in day.values():
                    counts[a] = counts.get(a, 0) + 1
            return self.json({"items": out, "stats": {"days": len(entries), **counts}})

        if p == "/export.csv":
            numeric = q.get("numeric", ["0"])[0] == "1"
            with LOCK:
                items = load(ITEMS_F, [])
                entries = load(ENTRIES_F, {})
            buf = io.StringIO()
            w = csv.writer(buf)
            # Unique column names even if two goals share a name.
            seen, header = {}, ["date"]
            for i in items:
                n = i["name"]
                seen[n] = seen.get(n, 0) + 1
                header.append(n if seen[n] == 1 else f"{n} ({seen[n]})")
            w.writerow(header)
            conv = {"yes": "1", "no": "0", "skip": ""} if numeric else {"yes": "yes", "no": "no", "skip": "skip"}
            for d in sorted(entries):
                day = entries[d]
                w.writerow([d] + [conv.get(day.get(i["id"], ""), "") for i in items])
            fname = f"daily-tracker{'-numeric' if numeric else ''}-{date.today().isoformat()}.csv"
            return self.send(200, buf.getvalue().encode("utf-8"), "text/csv; charset=utf-8",
                             {"Content-Disposition": f'attachment; filename="{fname}"'})

        self.json({"error": "not found"}, 404)

    # ----- POST -----
    def _post(self):
        p = urlparse(self.path).path
        b = self.body()

        if p == "/api/items":
            name = str(b.get("name", "")).strip()[:60]
            emoji = str(b.get("emoji", "")).strip()[:8]
            d = valid_date(b.get("date"))
            if not name:
                raise ValueError("name required")
            with LOCK:
                items = load(ITEMS_F, [])
                item = {"id": uuid.uuid4().hex[:10], "name": name, "emoji": emoji, "start": d, "end": None}
                items.append(item)
                store(ITEMS_F, items)
            return self.json(item)

        m = re.match(r"^/api/items/([0-9a-f]+)/(archive|restore|move|rename)$", p)
        if m:
            iid, action = m.groups()
            with LOCK:
                items = load(ITEMS_F, [])
                idx = next((k for k, i in enumerate(items) if i["id"] == iid), None)
                if idx is None:
                    return self.json({"error": "no such item"}, 404)
                it = items[idx]
                if action == "archive":
                    it["end"] = valid_date(b.get("date"))
                elif action == "restore":
                    it["end"] = None
                elif action == "rename":
                    name = str(b.get("name", "")).strip()[:60]
                    if not name:
                        raise ValueError("name required")
                    it["name"] = name
                    if "emoji" in b:
                        it["emoji"] = str(b["emoji"]).strip()[:8]
                elif action == "move":
                    step = -1 if int(b.get("dir", 1)) < 0 else 1
                    j = idx + step
                    while 0 <= j < len(items) and items[j].get("end"):
                        j += step  # hop over retired items
                    if 0 <= j < len(items):
                        items[idx], items[j] = items[j], items[idx]
                store(ITEMS_F, items)
            return self.json({"ok": True})

        if p == "/api/save":
            d = valid_date(b.get("date"))
            answers = b.get("answers") or {}
            if not isinstance(answers, dict):
                raise ValueError("answers must be an object")
            with LOCK:
                items = load(ITEMS_F, [])
                ok_ids = {i["id"] for i in items if active(i, d)}
                clean = {k: v for k, v in answers.items() if k in ok_ids and v in ANSWERS}
                entries = load(ENTRIES_F, {})
                day = entries.setdefault(d, {})
                for k, v in clean.items():
                    if day.get(k) != "yes":  # a saved "yes" is final for the day
                        day[k] = v
                store(ENTRIES_F, entries)
            return self.json({"ok": True, "saved": day})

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


def main():
    ap = argparse.ArgumentParser(description="Daily Tracker LAN server")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    a = ap.parse_args()
    os.makedirs(DATA, exist_ok=True)
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Daily Tracker running.\n  On this computer: http://localhost:{a.port}\n"
          f"  On your phone:    http://{lan_ip()}:{a.port}\n  Data folder:      {DATA}\nCtrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nBye!")


if __name__ == "__main__":
    main()
