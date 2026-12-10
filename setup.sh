#!/usr/bin/env bash
# Daily Tracker: install as a systemd service running from a Python venv.
#
#   sudo ./setup.sh                    install or update (port 8080)
#   sudo ./setup.sh --port 9000        another port
#   sudo ./setup.sh --user alice       run the service as this user (default: whoever ran sudo)
#   sudo ./setup.sh --credentials /path/service_account.json   Google Sheets key elsewhere
#   ./setup.sh --dry-run               show what would be done, change nothing
#   sudo ./setup.sh --uninstall        stop and remove the service (keeps data, logs, venv)
#
# The service:
#   1. runs from <repo>/.venv with packages from requirements.txt
#   2. starts on boot, after the network is up
#   3. restarts after any crash or error exit (Restart=always), with no retry limit
#   4. is restarted if it hangs: systemd's watchdog expects a ping that the server only
#      sends while its /healthz endpoint answers
#   5. logs to the journal (journalctl -u daily-tracker) and to <repo>/logs/daily-tracker.log
#      (rotated at 1 MB, 5 files kept)
# Re-running the script is safe: it updates the venv and the unit, then restarts.
set -euo pipefail

SERVICE=daily-tracker
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=8080
RUN_USER=""
CREDENTIALS=""
DRY_RUN=0
UNINSTALL=0
UNIT_PATH="/etc/systemd/system/${SERVICE}.service"
ORIG_ARGS=("$@")

say()  { printf '\033[1;35m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY_RUN )); then printf '  [dry-run] %s\n' "$*"; else "$@"; fi; }
usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while (( $# )); do
  case "$1" in
    --port) PORT="${2:?--port needs a number}"; shift 2 ;;
    --user) RUN_USER="${2:?--user needs a name}"; shift 2 ;;
    --credentials) CREDENTIALS="${2:?--credentials needs a path}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    -h|--help) usage 0 ;;
    *) warn "unknown option: $1"; usage 1 ;;
  esac
done

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then die "invalid port: $PORT"; fi
(( PORT >= 1024 )) || die "ports below 1024 need extra privileges; pick 1024 or higher"

# ---------- preflight ----------
command -v systemctl >/dev/null || die "systemctl not found; this script needs a systemd-based Linux"
if [[ "$(ps -p 1 -o comm= 2>/dev/null)" != "systemd" ]] && (( ! DRY_RUN )); then
  die "systemd is not running as PID 1 on this machine (container or WSL without systemd?)"
fi
if (( EUID != 0 )) && (( ! DRY_RUN )); then
  say "Root is needed to install a system service; re-running with sudo"
  exec sudo -- "$0" "${ORIG_ARGS[@]}"
fi

# ---------- uninstall ----------
if (( UNINSTALL )); then
  say "Removing ${SERVICE} service"
  run systemctl disable --now "$SERVICE" 2>/dev/null || true
  run rm -f "$UNIT_PATH"
  run systemctl daemon-reload
  say "Done. Data (${APP_DIR}/data), logs and .venv were left in place."
  exit 0
fi

# ---------- who runs it ----------
if [[ -z "$RUN_USER" ]]; then
  RUN_USER="${SUDO_USER:-$(stat -c '%U' "$APP_DIR")}"
fi
[[ "$RUN_USER" == "root" ]] && die "refusing to run the service as root; pass --user <name>"
id "$RUN_USER" >/dev/null 2>&1 || die "user '$RUN_USER' does not exist"
RUN_GROUP="$(id -gn "$RUN_USER")"
as_user() { if (( EUID == 0 )); then run sudo -u "$RUN_USER" -H -- "$@"; else run "$@"; fi; }

sudo -u "$RUN_USER" test -r "$APP_DIR/server.py" 2>/dev/null || (( DRY_RUN )) \
  || die "user '$RUN_USER' cannot read ${APP_DIR}; move the app or fix permissions"

# ---------- Python + venv ----------
PY="$(command -v python3 || true)"
[[ -n "$PY" ]] || die "python3 not found (Debian/Ubuntu/Raspberry Pi OS: sudo apt install python3 python3-venv)"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required"
"$PY" -c 'import venv, ensurepip' 2>/dev/null \
  || die "Python's venv module is missing (Debian/Ubuntu/Raspberry Pi OS: sudo apt install python3-venv)"

VENV="$APP_DIR/.venv"
say "Preparing virtual environment in ${VENV} (as ${RUN_USER})"
if [[ ! -x "$VENV/bin/python" ]]; then
  as_user "$PY" -m venv "$VENV"
fi
as_user "$VENV/bin/python" -m pip install --quiet --upgrade pip
as_user "$VENV/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt"

as_user mkdir -p "$APP_DIR/data" "$APP_DIR/logs"

# ---------- unit file ----------
CRED_ARG=""
if [[ -n "$CREDENTIALS" ]]; then
  [[ -f "$CREDENTIALS" ]] || (( DRY_RUN )) || die "credentials file not found: $CREDENTIALS"
  CREDENTIALS="$(cd "$(dirname "$CREDENTIALS")" && pwd)/$(basename "$CREDENTIALS")"
  CRED_ARG=" --credentials ${CREDENTIALS}"
fi

UNIT="$(cat <<EOF
# Installed by ${APP_DIR}/setup.sh. Re-run that script instead of editing this file.
[Unit]
Description=Daily Tracker (LAN web app)
Documentation=file://${APP_DIR}/README.md
After=network-online.target
Wants=network-online.target
# Never stop retrying after repeated crashes.
StartLimitIntervalSec=0

[Service]
Type=notify
NotifyAccess=main
User=${RUN_USER}
Group=${RUN_GROUP}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
Environment=TRACKER_DATA=${APP_DIR}/data
ExecStart=${VENV}/bin/python ${APP_DIR}/server.py --port ${PORT} --log-file ${APP_DIR}/logs/daily-tracker.log${CRED_ARG}
# Restart on crashes, error exits, kills and watchdog timeouts.
Restart=always
RestartSec=5
# The server pings systemd only while /healthz answers; no ping for 60 s means it hung.
WatchdogSec=60
TimeoutStartSec=60
TimeoutStopSec=15
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${SERVICE}
# Light hardening that does not get in the way of the app.
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=full
ReadWritePaths=${APP_DIR}/data ${APP_DIR}/logs

[Install]
WantedBy=multi-user.target
EOF
)"

say "Writing ${UNIT_PATH}"
if (( DRY_RUN )); then
  printf '%s\n' "$UNIT" | sed 's/^/  | /'
else
  tmpd="$(mktemp -d)"
  printf '%s\n' "$UNIT" > "${tmpd}/${SERVICE}.service"
  if command -v systemd-analyze >/dev/null; then
    out="$(systemd-analyze verify "${tmpd}/${SERVICE}.service" 2>&1 | grep -F "${SERVICE}.service" || true)"
    [[ -z "$out" ]] || warn "systemd-analyze says: ${out}"
  fi
  install -m 644 "${tmpd}/${SERVICE}.service" "$UNIT_PATH"
  rm -rf "$tmpd"
fi

# ---------- start ----------
say "Enabling start on boot and (re)starting the service"
run systemctl daemon-reload
run systemctl enable --quiet "$SERVICE"
run systemctl restart "$SERVICE"

if (( ! DRY_RUN )); then
  ok=0
  for _ in $(seq 1 20); do
    if systemctl is-active --quiet "$SERVICE" && "$VENV/bin/python" -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=2)" \
         "http://127.0.0.1:${PORT}/healthz" >/dev/null 2>&1; then
      ok=1; break
    fi
    sleep 1
  done
  if (( ! ok )); then
    systemctl --no-pager --lines=30 status "$SERVICE" || true
    die "the service did not come up; see the log above or: journalctl -u ${SERVICE} -n 100"
  fi
fi

if (( DRY_RUN )); then say "Dry run finished; nothing was changed."; exit 0; fi

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
say "Daily Tracker is running"
cat <<EOF
  On your phone:   http://${IP:-<this-computer-ip>}:${PORT}
  Status:          systemctl status ${SERVICE}
  Live log:        journalctl -u ${SERVICE} -f
  Log file:        ${APP_DIR}/logs/daily-tracker.log
  Restart:         sudo systemctl restart ${SERVICE}
  Update the app:  git pull && sudo ./setup.sh
  Remove:          sudo ./setup.sh --uninstall
EOF
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
  warn "ufw firewall is active. To allow phones on your network: sudo ufw allow ${PORT}/tcp"
fi
