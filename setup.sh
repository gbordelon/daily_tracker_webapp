#!/usr/bin/env bash
# Daily Tracker: install as a systemd service running from a Python venv.
#
#   sudo ./setup.sh                    install or update (port 8080)
#   sudo ./setup.sh --port 9000        another port
#   sudo ./setup.sh --user alice       run the service as this user (default: whoever ran sudo)
#   sudo ./setup.sh --credentials /path/service_account.json   Google Sheets key elsewhere
#   ./setup.sh --dry-run               show what would be done, change nothing
#   sudo ./setup.sh --uninstall        stop and remove both services (keeps data, logs, venv)
#   sudo ./setup.sh --admin-port 8443  admin page on another port (default 8081)
#   sudo ./setup.sh --admin-allow 192.168.86.0/24   networks allowed to open the admin page
#                                      (default: all private LAN ranges)
#   sudo ./setup.sh --new-cert         make a new HTTPS certificate for the admin page
#                                      (also done automatically when it is old, expiring,
#                                      or no longer matches this computer's address)
#   sudo ./setup.sh --no-admin         don't install the admin page (removes it if present)
#
# The service:
#   1. runs from <repo>/.venv with packages from requirements.txt
#   2. starts on boot, after the network is up
#   3. restarts after any crash or error exit (Restart=always), with no retry limit
#   4. is restarted if it hangs: systemd's watchdog expects a ping that the server only
#      sends while its /healthz endpoint answers
#   5. logs to the journal (journalctl -u daily-tracker) and to <repo>/logs/daily-tracker.log
#      (rotated at 1 MB, 5 files kept)
#
# The admin page (daily-tracker-admin.service, https://<this-computer>:8081/):
#   1. reloads systemd, restarts the tracker and confirms the restart, and shows its log
#   2. has no password: only devices on the allowed networks can open it, and it can run
#      nothing but those fixed commands (a sudoers rule allows exactly two systemctl commands)
#   3. uses a self-signed certificate, so the browser warns once; accept it to continue
#   4. has an Update button: git pull, then setup.sh as root, via a root-owned updater
#      (daily-tracker-update.service) that refuses unless the checkout matches GitHub
#
#   sudo ./setup.sh --update-url URL   where the updater fetches from as root (default: origin,
#                                      git@github.com:... turned into https://github.com/...)
#   sudo ./setup.sh --update-trust-local   let the updater run setup.sh from the checkout
#                                      without checking it against GitHub (see README: risky)
# Re-running the script is safe: it updates the venv and the units, then restarts.
set -euo pipefail

SERVICE=daily-tracker
APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UPDATE_SERVICE="daily-tracker-update"
UPDATER_PATH="/usr/local/sbin/${UPDATE_SERVICE}"
UPDATE_URL=""
TRUST_LOCAL=0
PORT=8080
RUN_USER=""
CREDENTIALS=""
DRY_RUN=0
UNINSTALL=0
UNIT_PATH="/etc/systemd/system/${SERVICE}.service"
ADMIN_SERVICE="${SERVICE}-admin"
ADMIN_UNIT_PATH="/etc/systemd/system/${ADMIN_SERVICE}.service"
SUDOERS_PATH="/etc/sudoers.d/${ADMIN_SERVICE}"
ADMIN=1
ADMIN_PORT=8081
ADMIN_ALLOW="127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,fe80::/10,fc00::/7"
NEW_CERT=0
ORIG_ARGS=("$@")

say()  { printf '\033[1;35m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33mwarning:\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31merror:\033[0m %s\n' "$*" >&2; exit 1; }
run()  { if (( DRY_RUN )); then printf '  [dry-run] %s\n' "$*"; else "$@"; fi; }
usage() { sed -n '2,42p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while (( $# )); do
  case "$1" in
    --port) PORT="${2:?--port needs a number}"; shift 2 ;;
    --user) RUN_USER="${2:?--user needs a name}"; shift 2 ;;
    --credentials) CREDENTIALS="${2:?--credentials needs a path}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --admin-port) ADMIN_PORT="${2:?--admin-port needs a number}"; shift 2 ;;
    --admin-allow) ADMIN_ALLOW="${2:?--admin-allow needs networks, e.g. 192.168.86.0/24}"; shift 2 ;;
    --new-cert) NEW_CERT=1; shift ;;
    --no-admin) ADMIN=0; shift ;;
    --app-dir) APP_DIR="$(cd "${2:?--app-dir needs a folder}" && pwd)"; shift 2 ;;
    --update-url) UPDATE_URL="${2:?--update-url needs a URL}"; shift 2 ;;
    --update-trust-local) TRUST_LOCAL=1; shift ;;
    -h|--help) usage 0 ;;
    *) warn "unknown option: $1"; usage 1 ;;
  esac
done

if ! [[ "$PORT" =~ ^[0-9]+$ ]] || (( PORT < 1 || PORT > 65535 )); then die "invalid port: $PORT"; fi
(( PORT >= 1024 )) || die "ports below 1024 need extra privileges; pick 1024 or higher"
if ! [[ "$ADMIN_PORT" =~ ^[0-9]+$ ]] || (( ADMIN_PORT < 1024 || ADMIN_PORT > 65535 )); then
  die "invalid admin port: $ADMIN_PORT (use 1024-65535)"
fi
(( ADMIN_PORT != PORT )) || die "the admin page needs a different port than the tracker"
[[ "$ADMIN_ALLOW" =~ ^[0-9A-Fa-f:./,]+$ ]] || die "--admin-allow takes networks like 192.168.86.0/24,10.0.0.5/32"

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
  say "Removing ${SERVICE} and ${ADMIN_SERVICE} services"
  run systemctl disable --now "$ADMIN_SERVICE" 2>/dev/null || true
  run systemctl disable --now "$SERVICE" 2>/dev/null || true
  run rm -f "$UNIT_PATH" "$ADMIN_UNIT_PATH" "$SUDOERS_PATH" "$UPDATER_PATH" "/etc/systemd/system/${UPDATE_SERVICE}.service"
  run rm -rf "/var/lib/${SERVICE}"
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
"$PY" -I -c 'import sys; sys.exit(sys.version_info < (3, 8))' || die "Python 3.8 or newer is required"
"$PY" -I -c 'import venv, ensurepip' 2>/dev/null \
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

# install_unit NAME CONTENT: check with systemd-analyze, then install to /etc/systemd/system
install_unit() {
  local name="$1" content="$2" path="/etc/systemd/system/$1.service"
  say "Writing ${path}"
  if (( DRY_RUN )); then printf '%s\n' "$content" | sed 's/^/  | /'; return; fi
  local tmpd out
  tmpd="$(mktemp -d)"
  printf '%s\n' "$content" > "${tmpd}/${name}.service"
  if command -v systemd-analyze >/dev/null; then
    out="$(systemd-analyze verify "${tmpd}/${name}.service" 2>&1 | grep -F "${name}.service" || true)"
    [[ -z "$out" ]] || warn "systemd-analyze says: ${out}"
  fi
  install -m 644 "${tmpd}/${name}.service" "$path"
  rm -rf "$tmpd"
}
install_unit "$SERVICE" "$UNIT"

# ---------- start ----------
say "Enabling start on boot and (re)starting the service"
run systemctl daemon-reload
run systemctl enable --quiet "$SERVICE"
run systemctl restart "$SERVICE"

if (( ! DRY_RUN )); then
  ok=0
  for _ in $(seq 1 20); do
    # The venv belongs to the service user, so its Python runs as that user, never as root.
    if systemctl is-active --quiet "$SERVICE" && sudo -u "$RUN_USER" -- "$VENV/bin/python" -I -c "import urllib.request,sys; urllib.request.urlopen(sys.argv[1], timeout=2)" \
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

# ---------- admin page ----------
if (( ADMIN )); then
  SYSTEMCTL="$(command -v systemctl)"
  JOURNALCTL="$(command -v journalctl || true)"
  SUDO_BIN="$(command -v sudo || true)"
  [[ -n "$JOURNALCTL" ]] || die "journalctl not found"
  [[ -n "$SUDO_BIN" ]] || die "sudo is needed for the admin page (sudo apt install sudo), or pass --no-admin"
  command -v visudo >/dev/null || die "visudo not found (it comes with sudo)"
  command -v openssl >/dev/null || die "openssl is needed for the admin page's certificate (sudo apt install openssl)"
  JOURNAL_GROUP=systemd-journal
  getent group "$JOURNAL_GROUP" >/dev/null || JOURNAL_GROUP=adm

  # 1. Self-signed certificate for HTTPS, covering this machine's names and addresses.
  #    iOS/macOS refuse (with no way to click through) TLS certificates that last more than
  #    825 days or lack the serverAuth extended key usage, so we stay well inside both.
  TLS_DIR="$APP_DIR/tls"
  CERT_DAYS=800
  HOST="$(hostname)"
  SAN="DNS:${HOST},DNS:${HOST}.local,DNS:localhost,IP:127.0.0.1"
  for ip in $(hostname -I 2>/dev/null); do SAN="${SAN},IP:${ip}"; done
  # cert_problem: prints why the current certificate must be replaced (nothing if it's fine)
  cert_problem() {
    local c="$TLS_DIR/cert.pem" start end days ext ip
    [[ -s "$c" && -s "$TLS_DIR/key.pem" ]] || { echo "none yet"; return; }
    openssl x509 -in "$c" -noout -checkend $((30 * 86400)) >/dev/null 2>&1 || { echo "expires within 30 days"; return; }
    start="$(date -d "$(openssl x509 -in "$c" -noout -startdate | cut -d= -f2)" +%s 2>/dev/null || echo 0)"
    end="$(date -d "$(openssl x509 -in "$c" -noout -enddate | cut -d= -f2)" +%s 2>/dev/null || echo 0)"
    days=$(( (end - start) / 86400 ))
    (( days > 0 && days <= 825 )) || { echo "valid for ${days} days; Apple devices allow at most 825"; return; }
    ext="$(openssl x509 -in "$c" -noout -text 2>/dev/null)"
    grep -q "TLS Web Server Authentication" <<<"$ext" || { echo "missing serverAuth extended key usage (Apple devices require it)"; return; }
    for ip in $(hostname -I 2>/dev/null); do
      grep -q "IP Address:${ip}\b" <<<"$ext" || { echo "doesn't cover this computer's address ${ip}"; return; }
    done
    grep -q "DNS:${HOST}.local" <<<"$ext" || { echo "doesn't cover ${HOST}.local"; return; }
  }
  why="$(cert_problem)"
  (( NEW_CERT )) && why="--new-cert"
  if [[ -n "$why" ]]; then
    say "Creating a self-signed HTTPS certificate (${why}): ${SAN}"
    as_user mkdir -p "$TLS_DIR"
    run chmod 700 "$TLS_DIR"
    as_user openssl req -x509 -newkey rsa:2048 -sha256 -nodes -days "$CERT_DAYS" \
      -subj "/CN=Daily Tracker admin (${HOST})" \
      -addext "subjectAltName=${SAN}" \
      -addext "basicConstraints=critical,CA:FALSE" \
      -addext "keyUsage=critical,digitalSignature,keyEncipherment" \
      -addext "extendedKeyUsage=serverAuth" \
      -keyout "$TLS_DIR/key.pem" -out "$TLS_DIR/cert.pem"
    run chmod 600 "$TLS_DIR/key.pem"
  fi

  # 3. Update button: a root-owned updater run as a one-off systemd unit.
  #    The tracker's user can edit everything in the app folder, so root never runs files
  #    from it. The updater pulls as that user, fetches the same branch from GitHub itself
  #    (into a root-only copy), refuses unless the checkout matches GitHub exactly, and then
  #    runs setup.sh taken from that root-only copy.
  UPDATE=0
  if command -v git >/dev/null && sudo -u "$RUN_USER" git -C "$APP_DIR" rev-parse --git-dir >/dev/null 2>&1; then
    UPDATE=1
    BRANCH="$(sudo -u "$RUN_USER" git -C "$APP_DIR" rev-parse --abbrev-ref HEAD)"
    REMOTE="${UPDATE_URL:-$(sudo -u "$RUN_USER" git -C "$APP_DIR" remote get-url origin 2>/dev/null || true)}"
    if [[ "$REMOTE" =~ ^git@github\.com:(.+)$ ]]; then REMOTE="https://github.com/${BASH_REMATCH[1]}"; fi
    if [[ "$BRANCH" == "HEAD" || -z "$REMOTE" ]]; then
      warn "the app folder is not on a branch with an 'origin' remote; the Update button is disabled"
      UPDATE=0
    fi
  else
    warn "the app folder is not a git checkout (or git is missing); the Update button is disabled"
  fi
  if (( UPDATE )); then
    # The same options as this run, so an update keeps the current configuration.
    SETUP_ARGS="$(printf '%q ' --port "$PORT" --admin-port "$ADMIN_PORT" --admin-allow "$ADMIN_ALLOW")"
    [[ -n "$CREDENTIALS" ]] && SETUP_ARGS+="$(printf '%q ' --credentials "$CREDENTIALS")"
    (( TRUST_LOCAL )) && SETUP_ARGS+="--update-trust-local "
    [[ -n "${UPDATE_URL:-}" ]] && SETUP_ARGS+="$(printf '%q ' --update-url "$UPDATE_URL")"
    UPDATER="$(cat <<EOF
#!/usr/bin/env bash
# Installed by setup.sh (root-owned). Re-run setup.sh instead of editing.
# Updates Daily Tracker: git pull as ${RUN_USER}, verify against GitHub as root, run setup.sh.
set -euo pipefail
main() {
  export PATH=/usr/sbin:/usr/bin:/sbin:/bin LANG=C.UTF-8
  cd /
  umask 022
  local app=$(printf %q "$APP_DIR") user=$(printf %q "$RUN_USER") remote=$(printf %q "$REMOTE") branch=$(printf %q "$BRANCH")
  local trust_local=${TRUST_LOCAL} mirror=/var/lib/${SERVICE}/src.git
  local home; home="\$(getent passwd "\$user" | cut -d: -f6)"
  exec 9>/run/${SERVICE}-update.lock
  flock -n 9 || { echo "Another update is already running."; exit 1; }
  as_user() { runuser -u "\$user" -- env HOME="\$home" GIT_TERMINAL_PROMPT=0 "\$@"; }

  echo "==> git pull (\${branch}) in \${app} as \${user}"
  local before after want
  before="\$(as_user git -C "\$app" rev-parse --short HEAD)"
  as_user git -C "\$app" pull --ff-only origin "\$branch"
  after="\$(as_user git -C "\$app" rev-parse HEAD)"
  WORK="\$(mktemp -d /run/${SERVICE}-update.XXXXXX)"   # global: the EXIT trap runs after main returns
  trap 'rm -rf "\$WORK"' EXIT
  if (( trust_local )); then
    echo "==> Using setup.sh from the checkout (--update-trust-local)"
    cp "\$app/setup.sh" "\$WORK/setup.sh"
  else
    echo "==> Checking the checkout against \${remote} (fetched as root)"
    if [[ ! -d "\$mirror" ]]; then
      install -d -m 700 "\$(dirname "\$mirror")"
      git init -q --bare "\$mirror"
    fi
    git --git-dir="\$mirror" fetch -q --force "\$remote" "+refs/heads/\${branch}:refs/heads/\${branch}" \\
      || { echo "Couldn't fetch \${remote} as root. A private repository needs --update-url with a token, or --update-trust-local."; exit 1; }
    want="\$(git --git-dir="\$mirror" rev-parse "refs/heads/\${branch}")"
    if [[ "\$after" != "\$want" ]]; then
      echo "Refusing to run setup.sh: the checkout is at \${after:0:7} but \${branch} on GitHub is \${want:0:7}."
      echo "Local commits or a diverged branch? Fix the checkout, then try again."
      exit 1
    fi
    git --git-dir="\$mirror" show "\${want}:setup.sh" > "\$WORK/setup.sh"
  fi
  echo "==> sudo ./setup.sh"
  bash "\$WORK/setup.sh" --app-dir "\$app" --user "\$user" ${SETUP_ARGS}
  echo "==> Updated \${before} -> \${after:0:7}"
}
main "\$@"
exit
EOF
)"
    UPDATE_UNIT="$(cat <<EOF
# Installed by ${APP_DIR}/setup.sh. Re-run that script instead of editing this file.
[Unit]
Description=Daily Tracker update (git pull, then setup.sh)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=${UPDATER_PATH}
Environment=HOME=/root
TimeoutStartSec=20min
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${UPDATE_SERVICE}
EOF
)"
    say "Writing ${UPDATER_PATH}"
    if (( DRY_RUN )); then
      printf '%s\n' "$UPDATER" | sed 's/^/  | /'
    else
      tmpu="$(mktemp)"
      printf '%s\n' "$UPDATER" > "$tmpu"
      bash -n "$tmpu" || { rm -f "$tmpu"; die "the generated updater has a syntax error"; }
      chown root:root "$tmpu"; chmod 755 "$tmpu"
      mv -f "$tmpu" "$UPDATER_PATH"   # rename, so a running update keeps reading the old file
    fi
    install_unit "$UPDATE_SERVICE" "$UPDATE_UNIT"
    UPDATE_SUDO=", ${SYSTEMCTL} start --no-block ${UPDATE_SERVICE}.service"
  else
    UPDATE_SUDO=""
    run rm -f "$UPDATER_PATH" "/etc/systemd/system/${UPDATE_SERVICE}.service"
  fi

  # 4. sudoers: exactly these commands, no password, nothing else.
  SUDOERS="$(cat <<EOF
# Installed by ${APP_DIR}/setup.sh for ${ADMIN_SERVICE}. Re-run that script instead of editing.
# Lets the admin page reload systemd, restart the tracker and start the updater without a
# password. Nothing else.
Defaults:${RUN_USER} !requiretty
${RUN_USER} ALL=(root) NOPASSWD: ${SYSTEMCTL} daemon-reload, ${SYSTEMCTL} restart ${SERVICE}.service${UPDATE_SUDO}
EOF
)"
  say "Writing ${SUDOERS_PATH}"
  if (( DRY_RUN )); then
    printf '%s\n' "$SUDOERS" | sed 's/^/  | /'
  else
    tmps="$(mktemp)"
    printf '%s\n' "$SUDOERS" > "$tmps"
    visudo -cf "$tmps" >/dev/null || { rm -f "$tmps"; die "the generated sudoers rule did not validate"; }
    install -m 440 -o root -g root "$tmps" "$SUDOERS_PATH"
    rm -f "$tmps"
  fi

  # 5. The admin service. It must not use NoNewPrivileges, because it calls sudo.
  ADMIN_UNIT="$(cat <<EOF
# Installed by ${APP_DIR}/setup.sh. Re-run that script instead of editing this file.
[Unit]
Description=Daily Tracker admin page (HTTPS)
Documentation=file://${APP_DIR}/README.md
After=network-online.target ${SERVICE}.service
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
User=${RUN_USER}
Group=${RUN_GROUP}
# Lets it read the tracker's journal.
SupplementaryGroups=${JOURNAL_GROUP}
WorkingDirectory=${APP_DIR}
Environment=PYTHONUNBUFFERED=1
ExecStart=${VENV}/bin/python ${APP_DIR}/admin.py --port ${ADMIN_PORT} --cert ${TLS_DIR}/cert.pem --key ${TLS_DIR}/key.pem --unit ${SERVICE}.service --tracker-port ${PORT} --allow ${ADMIN_ALLOW} --systemctl ${SYSTEMCTL} --journalctl ${JOURNALCTL} --sudo ${SUDO_BIN} --app-dir ${APP_DIR}$( (( UPDATE )) && echo " --update-unit ${UPDATE_SERVICE}.service")
Restart=always
RestartSec=5
StandardOutput=journal
StandardError=journal
SyslogIdentifier=${ADMIN_SERVICE}
PrivateTmp=yes
ProtectSystem=full

[Install]
WantedBy=multi-user.target
EOF
)"
  install_unit "$ADMIN_SERVICE" "$ADMIN_UNIT"
  run systemctl daemon-reload
  run systemctl enable --quiet "$ADMIN_SERVICE"
  run systemctl restart "$ADMIN_SERVICE"

  if (( ! DRY_RUN )); then
    ok=0
    for _ in $(seq 1 15); do
      if systemctl is-active --quiet "$ADMIN_SERVICE" && sudo -u "$RUN_USER" -- "$VENV/bin/python" -I -c "import ssl,sys,urllib.request; urllib.request.urlopen(sys.argv[1], timeout=2, context=ssl._create_unverified_context())" \
           "https://127.0.0.1:${ADMIN_PORT}/api/status" >/dev/null 2>&1; then
        ok=1; break
      fi
      sleep 1
    done
    if (( ! ok )); then
      systemctl --no-pager --lines=30 status "$ADMIN_SERVICE" || true
      die "the admin page did not come up; see: journalctl -u ${ADMIN_SERVICE} -n 100"
    fi
    sudo -u "$RUN_USER" -- "$SUDO_BIN" -n -l "$SYSTEMCTL" restart "${SERVICE}.service" >/dev/null 2>&1 \
      || warn "sudo doesn't list the restart rule for ${RUN_USER}; the Restart button may fail"
  fi
else
  if [[ -f "$ADMIN_UNIT_PATH" || -f "$SUDOERS_PATH" ]]; then
    say "Removing the admin page (--no-admin)"
    run systemctl disable --now "$ADMIN_SERVICE" 2>/dev/null || true
    run rm -f "$ADMIN_UNIT_PATH" "$SUDOERS_PATH" "$UPDATER_PATH" "/etc/systemd/system/${UPDATE_SERVICE}.service"
    run systemctl daemon-reload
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
  Update the app:  git pull && sudo ./setup.sh   (or the Update button on the admin page)
  Remove:          sudo ./setup.sh --uninstall
EOF
if (( ADMIN )); then
  cat <<EOF
  Admin page:      https://${IP:-<this-computer-ip>}:${ADMIN_PORT}/   (accept the certificate warning once)
                   https://$(hostname).local:${ADMIN_PORT}/   (by name; needs avahi-daemon)
  Admin log:       journalctl -u ${ADMIN_SERVICE} -f
EOF
fi
if ! systemctl is-active --quiet avahi-daemon 2>/dev/null; then
  warn "avahi-daemon isn't running, so phones can't find this computer as $(hostname).local. Use the IP address, or: sudo apt install avahi-daemon"
fi
if command -v ufw >/dev/null && ufw status 2>/dev/null | grep -q "Status: active"; then
  warn "ufw firewall is active. To allow phones on your network: sudo ufw allow ${PORT}/tcp$( (( ADMIN )) && echo " && sudo ufw allow ${ADMIN_PORT}/tcp")"
fi
