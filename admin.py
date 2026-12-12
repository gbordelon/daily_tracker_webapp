#!/usr/bin/env python3
"""Daily Tracker admin: a tiny HTTPS page to reload systemd, restart the tracker and read its log.

    python3 admin.py --cert tls/cert.pem --key tls/key.pem          (port 8081)

Installed and started by `sudo ./setup.sh` as daily-tracker-admin.service.

What it can do (nothing else, and nothing typed in the page reaches a command line):
  1. one button: sudo -n systemctl daemon-reload, then sudo -n systemctl restart daily-tracker.service
  2. Update button: sudo -n systemctl start --no-block daily-tracker-update.service, a root-owned
     one-off unit installed by setup.sh that runs git pull and then setup.sh (it refuses unless
     the checkout matches GitHub). It runs outside this service, so it survives this page
     being restarted by setup.sh.
  3. journalctl -u daily-tracker.service   (read access via the systemd-journal group)
  4. systemctl show daily-tracker.service  (status; needs no privileges)

There is no password. Instead:
  1. Only clients from --allow networks may connect (default: private LAN ranges + localhost).
  2. Actions need a POST with a custom header from this page's own origin, so other
     websites open in your browser cannot trigger them.
  3. One action at a time, with a short cool-down.
"""
import argparse
import ipaddress
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("daily-tracker-admin")
DEFAULT_ALLOW = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fe80::/10,fc00::/7"
UNIT_RE = re.compile(r"^[A-Za-z0-9@._-]+\.service$")
COOLDOWN = 3.0
CFG = None  # argparse namespace, set in main()
ACTION_LOCK = threading.Lock()
LAST_ACTION = {"at": 0.0, "result": None}


# ---------- commands (fixed argument lists only) ----------
def run(argv, timeout=30):
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                           env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
                                "SYSTEMD_PAGER": "", "PAGER": "cat", "HOME": os.path.expanduser("~"),
                                "GIT_TERMINAL_PROMPT": "0"})
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    except OSError as e:
        return 127, str(e)


def sudo(*args):
    return run([CFG.sudo, "-n", *args])


def status():
    code, out = run([CFG.systemctl, "show", CFG.unit, "--no-pager", "--property",
                     "ActiveState,SubState,MainPID,ExecMainStartTimestamp,ActiveEnterTimestamp,NRestarts,Result,LoadState"])
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if code == 0 else {}
    healthy = False
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CFG.tracker_port}/healthz", timeout=2) as r:
            healthy = r.status == 200
    except Exception:  # noqa: BLE001
        pass
    return {
        "unit": CFG.unit,
        "ok": code == 0,
        "error": None if code == 0 else out[-400:],
        "active": props.get("ActiveState", "unknown"),
        "sub": props.get("SubState", ""),
        "pid": int(props.get("MainPID") or 0),
        "since": props.get("ExecMainStartTimestamp") or props.get("ActiveEnterTimestamp") or "",
        "restarts": int(props.get("NRestarts") or 0) if (props.get("NRestarts") or "0").isdigit() else 0,
        "result": props.get("Result", ""),
        "loaded": props.get("LoadState", ""),
        "healthy": healthy,
        "tracker_port": CFG.tracker_port,
        "last_action": LAST_ACTION["result"],
        "version": version(),
        "can_update": bool(CFG.update_unit),
        "now": time.time(),
    }


def version():
    """The checked-out commit, read as this service's own user (who owns the checkout)."""
    if not CFG.app_dir:
        return None
    code, out = run([CFG.git, "-C", CFG.app_dir, "log", "-1", "--format=%h\x1f%s\x1f%cr\x1f%D"], timeout=10)
    if code != 0 or "\x1f" not in out:
        return None
    h, subj, when, refs = (out.split("\x1f") + ["", "", "", ""])[:4]
    branch = next((r.split("-> ")[-1] for r in refs.split(", ") if r.startswith("HEAD -> ")), "")
    return {"commit": h, "subject": subj[:90], "when": when, "branch": branch}


def update_status():
    if not CFG.update_unit:
        return {"available": False}
    code, out = run([CFG.systemctl, "show", CFG.update_unit, "--no-pager", "--property",
                     "ActiveState,SubState,Result,ExecMainStatus,InvocationID,ExecMainStartTimestamp,ExecMainExitTimestamp"])
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line) if code == 0 else {}
    inv = props.get("InvocationID", "")
    lines = []
    if inv:
        _, text = run([CFG.journalctl, "-u", CFG.update_unit, f"_SYSTEMD_INVOCATION_ID={inv}",
                       "--no-pager", "-o", "cat", "-n", "400"], timeout=15)
        lines = text.splitlines()
    active = props.get("ActiveState", "unknown")
    return {
        "available": True,
        "running": active in ("activating", "active", "reloading", "deactivating"),
        "active": active,
        "result": props.get("Result", ""),
        "exit": props.get("ExecMainStatus", ""),
        "started": props.get("ExecMainStartTimestamp", ""),
        "finished": props.get("ExecMainExitTimestamp", ""),
        "ran": bool(inv),
        "lines": lines[-400:],
        "version": version(),
    }


def logs(lines, since=None):
    argv = [CFG.journalctl, "-u", CFG.unit, "--no-pager", "-o", "short-iso", "-n", str(lines)]
    if since:
        argv += ["--since", f"@{int(since)}"]
    code, out = run(argv, timeout=15)
    hint = None
    if code != 0 or "No journal files were opened" in out or "insufficient permissions" in out.lower():
        hint = ("The admin service can't read the journal. Re-run sudo ./setup.sh, which gives it the "
                "systemd-journal group.")
    return {"lines": out.splitlines()[-lines:], "code": code, "hint": hint}


# One action: reload systemd's unit files, then restart the tracker.
ACTIONS = {
    "reload-restart": [("daemon-reload",), ("restart", "UNIT")],
}


def do_action(name):
    steps = ACTIONS[name]
    with ACTION_LOCK:
        wait = COOLDOWN - (time.time() - LAST_ACTION["at"])
        if wait > 0:
            return 429, {"error": f"Easy! Try again in {wait:.0f}s."}
        before = status()
        outputs, ok = [], True
        for step in steps:
            args = [CFG.unit if a == "UNIT" else a for a in step]
            code, out = sudo(CFG.systemctl, *args)
            cmd = "systemctl " + " ".join(args)
            outputs.append({"cmd": cmd, "code": code, "output": out[-2000:]})
            log.info("%s -> exit %s %s", cmd, code, out[-300:])
            if code != 0:
                ok = False
                break
        LAST_ACTION["at"] = time.time()
        result = {"action": name, "ok": ok, "steps": outputs, "at": LAST_ACTION["at"],
                  "before": {"pid": before["pid"], "since": before["since"]}}
        if not ok and any("password is required" in s["output"] or "not allowed" in s["output"]
                          or "a terminal is required" in s["output"] for s in outputs):
            result["hint"] = "sudo refused. Re-run sudo ./setup.sh to install the sudoers rule."
        LAST_ACTION["result"] = result
        return 200, result


def do_update():
    with ACTION_LOCK:
        wait = COOLDOWN - (time.time() - LAST_ACTION["at"])
        if wait > 0:
            return 429, {"error": f"Easy! Try again in {wait:.0f}s."}
        if update_status().get("running"):
            return 409, {"error": "An update is already running."}
        code, out = sudo(CFG.systemctl, "start", "--no-block", CFG.update_unit)
        LAST_ACTION["at"] = time.time()
        log.info("update requested -> exit %s %s", code, out[-300:])
        if code != 0:
            hint = ("sudo refused. Re-run sudo ./setup.sh to install the sudoers rule."
                    if any(w in out for w in ("password is required", "not allowed", "a terminal is required")) else None)
            return 200, {"ok": False, "error": out[-500:] or f"exit {code}", "hint": hint}
        return 200, {"ok": True, "before": version()}


# ---------- HTTP ----------
class Handler(BaseHTTPRequestHandler):
    server_version = "DailyTrackerAdmin/1.0"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)

    def allowed(self):
        ip = ipaddress.ip_address(self.client_address[0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip in net for net in CFG.allow_nets)

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self' 'unsafe-inline'; style-src 'unsafe-inline'; "
                         "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def json(self, obj, code=200):
        self.send(code, json.dumps(obj).encode(), "application/json")

    def guard(self):
        if not self.allowed():
            log.warning("refused %s (not in --allow)", self.client_address[0])
            self.json({"error": "not allowed from this network"}, 403)
            return False
        return True

    def do_GET(self):
        if not self.guard():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
        if u.path == "/api/status":
            return self.json(status())
        if u.path == "/api/update":
            return self.json(update_status())
        if u.path == "/api/logs":
            try:
                lines = max(10, min(int(q.get("lines", ["200"])[0]), 2000))
                since = q.get("since", [None])[0]
                since = float(since) if since else None
            except ValueError:
                return self.json({"error": "bad query"}, 400)
            return self.json(logs(lines, since))
        self.json({"error": "not found"}, 404)

    def do_POST(self):
        if not self.guard():
            return
        # CSRF: a custom header forces a CORS preflight (which we never approve), and the
        # Origin, when the browser sends one, must be this very host.
        origin = self.headers.get("Origin")
        host = self.headers.get("Host", "")
        if self.headers.get("X-Admin") != "1" or (origin and urlparse(origin).netloc != host):
            log.warning("refused cross-site POST from %s (origin %s)", self.client_address[0], origin)
            return self.json({"error": "refused"}, 403)
        m = re.match(r"^/api/action/([a-z-]+)$", urlparse(self.path).path)
        if m and m.group(1) == "update" and CFG.update_unit:
            code, body = do_update()
            return self.json(body, code)
        if not m or m.group(1) not in ACTIONS:
            return self.json({"error": "unknown action"}, 404)
        code, body = do_action(m.group(1))
        self.json(body, code)


class TLSServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, handler, ctx):
        self.ctx = ctx
        if ":" in addr[0]:
            self.address_family = socket.AF_INET6
        super().__init__(addr, handler)

    def finish_request(self, request, client_address):
        # TLS handshake in the worker thread, so a slow client can't block the others.
        request.settimeout(15)
        try:
            tls = self.ctx.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError) as e:
            log.debug("TLS handshake failed from %s: %s", client_address[0], e)  # e.g. cert not trusted yet
            return
        try:
            super().finish_request(tls, client_address)
        finally:
            try:
                tls.close()
            except OSError:
                pass

    def handle_error(self, request, client_address):
        log.debug("connection error from %s", client_address[0], exc_info=True)


# ---------- page ----------
PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#efe9ff"><title>Tracker admin</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 100 100'%3E%3Ctext y='.9em' font-size='90'%3E%F0%9F%94%A7%3C/text%3E%3C/svg%3E">
<style>
:root{--ink:#4a3f5c;--muted:#9a8fae;--yes:#8fe3c0;--yes-d:#3fae85;--no:#ffb3c4;--no-d:#e2718f;--skip:#ffe39a;--skip-d:#d4a72c;--accent:#c3b2ff;--accent-d:#8c74e8;
  --font:ui-rounded,"SF Pro Rounded","Nunito",system-ui,-apple-system,"Segoe UI",sans-serif}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font-family:var(--font);color:var(--ink);background:linear-gradient(160deg,#f1ecff,#fff1f5 60%,#eef4ff) fixed;min-height:100dvh}
main{max-width:720px;margin:0 auto;padding:calc(16px + env(safe-area-inset-top)) 16px 40px}
h1{font-size:26px;margin:4px 0 2px;display:flex;align-items:center;gap:10px}
h1 .w{display:inline-block;animation:wob 3s ease-in-out infinite}
@keyframes wob{0%,100%{transform:rotate(-12deg)}50%{transform:rotate(12deg)}}
.sub{color:var(--muted);font-weight:700;margin:0 0 16px}
.card{background:rgba(255,255,255,.9);border-radius:24px;padding:18px;box-shadow:0 12px 36px rgba(140,116,232,.16);margin-bottom:16px}
.status{display:flex;align-items:center;gap:14px}
.dot{width:22px;height:22px;border-radius:50%;flex:none;background:#ddd;box-shadow:0 0 0 6px #eee}
.dot.ok{background:var(--yes-d);box-shadow:0 0 0 6px #d8f5e9;animation:pulse 2s ease-in-out infinite}
.dot.bad{background:var(--no-d);box-shadow:0 0 0 6px #ffe1e8}
.dot.mid{background:var(--skip-d);box-shadow:0 0 0 6px #fff1c9;animation:pulse .8s ease-in-out infinite}
@keyframes pulse{50%{transform:scale(.8)}}
.st{font-size:22px;font-weight:900}
.facts{display:grid;grid-template-columns:repeat(auto-fit,minmax(130px,1fr));gap:8px;margin-top:14px}
.fact{background:#faf8ff;border-radius:14px;padding:8px 10px}
.fact b{display:block;font-size:15px;overflow-wrap:anywhere}
.fact span{font-size:11px;color:var(--muted);font-weight:800;text-transform:uppercase;letter-spacing:.4px}
.btns{display:grid;grid-template-columns:1fr 1fr;gap:10px}
button{font:inherit;border:0;cursor:pointer;color:inherit}
.b{border-radius:18px;padding:15px 10px;font-weight:900;font-size:16px;transition:transform .08s,box-shadow .08s}
.b:active{transform:translateY(4px)}
.b[disabled]{opacity:.5}
.b.go{background:var(--yes);color:#1f6b4f;box-shadow:0 5px 0 var(--yes-d);grid-column:1/-1;font-size:18px}
.b.alt{background:#fff;color:var(--accent-d);box-shadow:0 5px 0 #e3dafc}
.b.go:active{box-shadow:0 1px 0 var(--yes-d)} .b.alt:active{box-shadow:0 1px 0 #e3dafc}
.b.up{background:var(--accent);color:#fff;box-shadow:0 5px 0 var(--accent-d);grid-column:1/-1;font-size:18px}
.b.up:active{box-shadow:0 1px 0 var(--accent-d)}
.spin{display:inline-block;width:14px;height:14px;border-radius:50%;border:3px solid #f3e3a8;border-top-color:#7a5a06;animation:sp .8s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
pre.log.small{height:auto;max-height:40vh;margin-top:12px}
[hidden]{display:none!important}
.verdict{margin-top:14px;border-radius:16px;padding:12px 14px;font-weight:800;display:none}
.verdict.show{display:block;animation:pop .4s cubic-bezier(.3,1.5,.5,1)}
.verdict.ok{background:#e6f8f0;color:#1f6b4f} .verdict.bad{background:#ffe8ee;color:#8a2c48} .verdict.wait{background:#fff6d9;color:#7a5a06}
@keyframes pop{from{transform:scale(.9);opacity:0}}
.verdict pre{white-space:pre-wrap;font-size:12px;margin:8px 0 0;font-weight:600}
.loghead{display:flex;align-items:center;gap:10px;margin-bottom:10px;flex-wrap:wrap}
.loghead h2{margin:0;font-size:18px;flex:1}
.chip{border-radius:99px;padding:6px 12px;font-weight:800;font-size:13px;background:#f3eeff;color:var(--accent-d)}
.chip.on{background:var(--accent);color:#fff}
pre.log{background:#2b2438;color:#efeaff;border-radius:16px;padding:12px;margin:0;height:55vh;overflow:auto;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;word-break:break-word}
.log .err{color:#ff9fb4} .log .warn{color:#ffe08a} .log .mark{color:#8fe3c0;font-weight:700}
.hint{color:var(--no-d);font-weight:700;font-size:13px;margin-top:8px}
canvas{position:fixed;inset:0;pointer-events:none;width:100%;height:100%}
</style></head><body>
<main>
  <h1><span class="w">🔧</span> Tracker admin</h1>
  <p class="sub" id="unit">daily-tracker.service</p>
  <div class="card">
    <div class="status"><i class="dot" id="dot"></i><div><div class="st" id="st">Checking…</div><div class="sub" id="st2" style="margin:0"></div></div></div>
    <div class="facts" id="facts"></div>
  </div>
  <div class="card">
    <div class="btns">
      <button class="b go" id="rr">Reload &amp; restart</button>
    </div>
    <p class="sub" style="margin:12px 2px 0;font-size:13px">Runs <code>systemctl daemon-reload</code>, then <code>systemctl restart</code>, and checks the tracker comes back.</p>
    <div class="verdict" id="verdict"></div>
  </div>
  <div class="card" id="updCard" hidden>
    <div class="loghead" style="margin-bottom:6px"><h2>Update</h2><span class="sub" id="ver" style="margin:0;font-size:13px"></span></div>
    <div class="btns"><button class="b up" id="upd">Update from GitHub</button></div>
    <p class="sub" style="margin:12px 2px 0;font-size:13px">Runs <code>git pull</code>, then <code>sudo ./setup.sh</code>. Takes a minute or two; this page restarts along the way.</p>
    <div class="verdict" id="updVerdict"></div>
    <pre class="log small" id="updLog" hidden></pre>
  </div>
  <div class="card">
    <div class="loghead"><h2>Log</h2>
      <button class="chip on" id="follow">Live</button>
      <button class="chip" id="more">More lines</button>
    </div>
    <pre class="log" id="log">Loading…</pre>
    <div class="hint" id="loghint"></div>
  </div>
</main>
<canvas id="fx"></canvas>
<script>
"use strict";
const $ = s => document.querySelector(s);
const esc = s => String(s).replace(/[&<>]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));
let lines = 200, follow = true, busy = false, last = null;

async function getJSON(u) { const r = await fetch(u, { cache: "no-store" }); return r.json(); }
async function act(a) {
  const r = await fetch("/api/action/" + a, { method: "POST", headers: { "X-Admin": "1" } });
  return { code: r.status, body: await r.json() };
}

let pageVersion = null, updating = false;
function verText(v) { return v ? `${v.branch ? v.branch + " · " : ""}${v.commit} · ${v.when}` : ""; }
function paintStatus(s) {
  last = s;
  $("#updCard").hidden = !s.can_update;
  if (s.version) { $("#ver").textContent = verText(s.version); $("#ver").title = s.version.subject; if (!pageVersion) pageVersion = s.version.commit; }
  $("#unit").textContent = s.unit;
  const up = s.active === "active", mid = /activating|deactivating|reloading/.test(s.active);
  $("#dot").className = "dot " + (up && s.healthy ? "ok" : mid || (up && !s.healthy) ? "mid" : "bad");
  $("#st").textContent = up ? (s.healthy ? "Running & healthy" : "Running, not answering yet") :
    mid ? s.active[0].toUpperCase() + s.active.slice(1) + "…" : s.active === "unknown" ? "Unknown" : "Stopped (" + s.active + ")";
  $("#st2").textContent = s.error ? s.error : (s.sub ? `${s.active} / ${s.sub}` : "");
  const f = [["PID", s.pid || "—"], ["Started", s.since || "—"], ["Auto-restarts", s.restarts],
             ["Health check", s.healthy ? "OK" : "no answer"], ["Port", s.tracker_port]];
  $("#facts").innerHTML = f.map(([k, v]) => `<div class="fact"><span>${k}</span><b>${esc(v)}</b></div>`).join("");
}

function paintLogs(d, mark) {
  const box = $("#log"), atEnd = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box.innerHTML = d.lines.map(l => {
    const cls = /ERROR|CRITICAL|Traceback|Failed|failed/.test(l) ? "err" : /WARNING|warn/.test(l) ? "warn" :
      /Started |running\. On this|Daily Tracker running/.test(l) ? "mark" : "";
    return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l);
  }).join("\n") || "(no log lines yet)";
  $("#loghint").textContent = d.hint || "";
  if (atEnd || mark) box.scrollTop = box.scrollHeight;
}

async function refresh() {
  try { paintStatus(await getJSON("/api/status")); } catch { $("#st").textContent = "Admin page can't reach its server"; $("#dot").className = "dot bad"; }
  if (follow) { try { paintLogs(await getJSON("/api/logs?lines=" + lines)); } catch {} }
}

function verdict(cls, html) { const v = $("#verdict"); v.className = "verdict show " + cls; v.innerHTML = html; }

async function run(a) {
  if (busy) return; busy = true;
  document.querySelectorAll(".b").forEach(b => b.disabled = true);
  verdict("wait", "Reloading systemd and restarting… watching for the new process.");
  const { code, body } = await act(a).catch(e => ({ code: 0, body: { error: String(e) } }));
  if (code !== 200 || !body.ok) {
    const steps = (body.steps || []).map(s => `$ ${s.cmd}  (exit ${s.code})\n${s.output}`).join("\n");
    verdict("bad", `${esc(body.error || "That didn't work.")}${body.hint ? "<br>" + esc(body.hint) : ""}${steps ? `<pre>${esc(steps)}</pre>` : ""}`);
  } else {
    // Verify: new PID, active, and the tracker answering /healthz.
    const before = body.before, t0 = Date.now();
    let s = null;
    while (Date.now() - t0 < 30000) {
      await new Promise(r => setTimeout(r, 800));
      try { s = await getJSON("/api/status"); paintStatus(s); } catch { continue; }
      if (s.active === "active" && s.healthy && s.pid && s.pid !== before.pid) break;
    }
    const good = s && s.active === "active" && s.healthy && s.pid !== before.pid;
    verdict(good ? "ok" : "bad", good
      ? `Restarted ✓ PID ${before.pid || "—"} → ${s.pid}, started ${esc(s.since)}, and answering.`
      : `Not confirmed after 30 s: ${esc(s ? s.active + "/" + s.sub : "no status")}${s && s.healthy ? "" : ", not answering"}. Check the log below.`);
    if (good) burst(60);
    try { paintLogs(await getJSON("/api/logs?lines=" + lines), true); } catch {}
  }
  document.querySelectorAll(".b").forEach(b => b.disabled = false);
  busy = false;
}

$("#rr").onclick = () => run("reload-restart");

// ---------- update ----------
function updVerdict(cls, html) { const v = $("#updVerdict"); v.className = "verdict show " + cls; v.innerHTML = html; }
function paintUpd(u) {
  const box = $("#updLog");
  if (u.lines && u.lines.length) {
    box.hidden = false;
    box.innerHTML = u.lines.map(l => {
      const cls = /^==> Updated|^==> /.test(l) ? "mark" : /Refusing|error|fatal|Couldn't|failed/i.test(l) ? "err" : /warning/i.test(l) ? "warn" : "";
      return cls ? `<span class="${cls}">${esc(l)}</span>` : esc(l);
    }).join("\n");
    box.scrollTop = box.scrollHeight;
  }
}
async function watchUpdate(started) {
  updating = true; $("#upd").disabled = true;
  const t0 = Date.now(); let seenRunning = !started, misses = 0, u = null;
  while (Date.now() - t0 < 20 * 60 * 1000) {
    await new Promise(r => setTimeout(r, 1500));
    try { u = await getJSON("/api/update"); misses = 0; }
    catch { misses++; updVerdict("wait", `<span class="spin"></span>The admin page is restarting as part of the update…`); continue; }
    paintUpd(u);
    if (u.running) { seenRunning = true; updVerdict("wait", `<span class="spin"></span>Updating… (git pull, then setup.sh)`); continue; }
    if (!seenRunning && Date.now() - t0 < 8000) continue;  // the unit may not have started yet
    break;
  }
  updating = false; $("#upd").disabled = false;
  if (!u) return;
  const v = u.version;
  if (u.result === "success") {
    const changed = pageVersion && v && v.commit !== pageVersion;
    updVerdict("ok", `Updated ✓ ${v ? esc(verText(v)) : ""}${v && v.subject ? `<br><small>${esc(v.subject)}</small>` : ""}
      ${changed ? `<br><button class="chip on" id="reloadPage" style="margin-top:8px">Reload this page for the new version</button>` : ""}`);
    if (changed) $("#reloadPage").onclick = () => location.reload();
    burst(80);
  } else {
    updVerdict("bad", `The update didn't finish (${esc(u.result || u.active)}${u.exit ? ", exit " + esc(u.exit) : ""}). The log below says why.`);
  }
  refresh();
}
$("#upd").onclick = async () => {
  if (busy || updating) return;
  updVerdict("wait", `<span class="spin"></span>Starting the update…`);
  $("#updLog").hidden = true;
  const { code, body } = await act("update").catch(e => ({ code: 0, body: { error: String(e) } }));
  if (code !== 200 || !body.ok) { updVerdict("bad", esc(body.error || "That didn't work.") + (body.hint ? "<br>" + esc(body.hint) : "")); return; }
  watchUpdate(true);
};
getJSON("/api/update").then(u => { if (u.available && u.running) watchUpdate(false); else if (u.available) paintUpd(u); }).catch(() => {});
$("#follow").onclick = () => { follow = !follow; $("#follow").classList.toggle("on", follow); $("#follow").textContent = follow ? "Live" : "Paused"; };
$("#more").onclick = () => { lines = Math.min(lines * 2, 2000); $("#more").textContent = lines + " lines"; refresh(); };

// a little confetti, because restarts deserve celebrating too
const fx = $("#fx"), g = fx.getContext("2d"); let P = [];
function size() { fx.width = innerWidth * devicePixelRatio; fx.height = innerHeight * devicePixelRatio; g.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0); }
addEventListener("resize", size); size();
function burst(n) {
  if (matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const c = ["#ffadc0", "#8fe3c0", "#ffe39a", "#c3b2ff", "#9fd8ff"];
  for (let i = 0; i < n; i++) { const a = Math.random() * 6.28, v = 3 + Math.random() * 7;
    P.push({ x: innerWidth / 2, y: innerHeight / 3, vx: Math.cos(a) * v, vy: Math.sin(a) * v - 4, c: c[i % 5], r: 4 + Math.random() * 5, l: 0 }); }
  if (P.length === n) requestAnimationFrame(tick);
}
function tick() {
  g.clearRect(0, 0, innerWidth, innerHeight);
  P = P.filter(p => p.l < 110);
  for (const p of P) { p.l++; p.vy += .22; p.x += p.vx; p.y += p.vy; g.globalAlpha = Math.min(1, (110 - p.l) / 30); g.fillStyle = p.c; g.beginPath(); g.arc(p.x, p.y, p.r / 2, 0, 7); g.fill(); }
  if (P.length) requestAnimationFrame(tick);
}

refresh();
setInterval(() => { if (!busy) refresh(); }, 2500);
</script></body></html>
"""


def main():
    global CFG
    ap = argparse.ArgumentParser(description="Daily Tracker admin page (HTTPS)")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8081)
    ap.add_argument("--cert", required=True)
    ap.add_argument("--key", required=True)
    ap.add_argument("--unit", default="daily-tracker.service")
    ap.add_argument("--tracker-port", type=int, default=8080)
    ap.add_argument("--allow", default=DEFAULT_ALLOW,
                    help="comma-separated networks allowed to connect (default: private LAN ranges)")
    ap.add_argument("--systemctl", default="/usr/bin/systemctl")
    ap.add_argument("--journalctl", default="/usr/bin/journalctl")
    ap.add_argument("--sudo", default="/usr/bin/sudo")
    ap.add_argument("--git", default="/usr/bin/git")
    ap.add_argument("--app-dir", default=None, help="the app's git checkout (to show the version)")
    ap.add_argument("--update-unit", default=None, help="one-off unit that updates the app (enables the Update button)")
    ap.add_argument("--verbose", action="store_true")
    CFG = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if CFG.verbose else logging.INFO,
                        format="%(levelname)s %(message)s" if os.environ.get("INVOCATION_ID")
                        else "%(asctime)s %(levelname)s %(message)s", stream=sys.stderr)
    if not UNIT_RE.match(CFG.unit) or (CFG.update_unit and not UNIT_RE.match(CFG.update_unit)):
        sys.exit("bad --unit / --update-unit")
    try:
        CFG.allow_nets = [ipaddress.ip_network(n.strip(), strict=False) for n in CFG.allow.split(",") if n.strip()]
    except ValueError as e:
        sys.exit(f"bad --allow: {e}")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(CFG.cert, CFG.key)
    srv = TLSServer((CFG.host, CFG.port), Handler, ctx)
    log.info("Tracker admin on https://<this-computer>:%d for %s (allowed: %s)", CFG.port, CFG.unit, CFG.allow)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
