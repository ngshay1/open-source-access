#!/usr/bin/env bash
# Install (or upgrade) Open Source Access as a systemd service that starts on boot.
#
#   sudo deploy/linux/install.sh              # install or upgrade; asks which setup to use
#   sudo deploy/linux/install.sh --profile ai-workstation-300 --access network   # no questions
#   sudo deploy/linux/install.sh --update     # back up, git pull, reinstall (keeps your setup)
#   sudo deploy/linux/install.sh --restore FILE.zip [--with-env]   # restore a backup
#   sudo deploy/linux/install.sh --uninstall  # remove the service (keeps your data)
#
# Daily backups (systemd timer, ~2:30 at night) are on unless you pass --backups off;
# the choice is remembered in .env (BACKUP_SCHEDULE). See `python -m app.cli backup --help`.
#
# Setup choices (asked in a terminal, or given as options; see `python -m app.cli setup --help`):
#   --profile NAME     hardware profile: default, small, medium, large, ai-workstation-300
#   --runtime NAME     ollama, lmstudio, lemonade (or custom with --base-url URL)
#   --access WHO       this-pc or network
#   --https on|off     encrypt connections (recommended with --access network)
# Settings are merged into .env (a backup is kept). When the app uses Ollama and
# Ollama runs as a systemd service, the profile's Ollama settings go in
# /etc/systemd/system/ollama.service.d/ (Ollama restarts only if they changed).
#
# Options (environment variables):
#   INSTALL_DIR=/opt/open-source-access   where the app is installed
#   SERVICE_USER=osa                      system account the app runs as
#   PYTHON=python3                        Python 3.10+ interpreter to use
#
# Upgrades keep your .env settings and data/ folder (users, chats, documents).
set -euo pipefail

INSTALL_DIR="${INSTALL_DIR:-/opt/open-source-access}"
SERVICE_USER="${SERVICE_USER:-osa}"
PYTHON="${PYTHON:-python3}"
SERVICE=open-source-access
UNIT_PATH="/etc/systemd/system/${SERVICE}.service"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

say()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mError:\033[0m %s\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] || die "Run with sudo: sudo $0 $*"
command -v systemctl >/dev/null || die "systemd is required (systemctl not found)."

PROFILE=""
UNINSTALL=false
UPDATE=false
AFTER_UPDATE=""     # internal: previous commit, set by --update when it re-runs the new installer
KEEP_SETUP=false    # internal: don't ask setup questions
RESTORE=""
WITH_ENV=false
BACKUPS=""
SETUP_ARGS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall) UNINSTALL=true ;;
    --update) UPDATE=true ;;
    --after-update) AFTER_UPDATE="${2:?}"; KEEP_SETUP=true; shift ;;
    --keep-setup) KEEP_SETUP=true ;;
    --restore) [[ -n "${2:-}" ]] || die "--restore needs a backup file"; RESTORE="$2"; shift ;;
    --with-env) WITH_ENV=true ;;
    --backups) [[ "${2:-}" =~ ^(on|off)$ ]] || die "--backups must be on or off"; BACKUPS="$2"; shift ;;
    --profile|--runtime|--access|--https|--base-url|--chat-model|--embed-model)
      [[ -n "${2:-}" ]] || die "$1 needs a value"
      [[ "$1" == --profile ]] && PROFILE="$2"
      SETUP_ARGS+=("$1" "$2"); shift ;;
    --profile=*|--runtime=*|--access=*|--https=*|--base-url=*|--chat-model=*|--embed-model=*)
      [[ "$1" == --profile=* ]] && PROFILE="${1#*=}"
      SETUP_ARGS+=("$1") ;;
    *) die "Unknown option: $1 (see the top of this script for options)" ;;
  esac
  shift
done

BACKUP_UNIT="/etc/systemd/system/${SERVICE}-backup.service"
BACKUP_TIMER="/etc/systemd/system/${SERVICE}-backup.timer"

# Run git as the owner of the clone (root running git in someone else's clone is refused by git).
CLONE_OWNER=$(stat -c %U "$SRC_DIR")
run_git() {
  if [[ "$CLONE_OWNER" == root ]]; then git -C "$SRC_DIR" "$@"; else runuser -u "$CLONE_OWNER" -- git -C "$SRC_DIR" "$@"; fi
}
env_value() { grep -E "^$1=" "$INSTALL_DIR/.env" 2>/dev/null | tail -1 | cut -d= -f2- || true; }
installed() { [[ -x "$INSTALL_DIR/.venv/bin/python" && -f "$INSTALL_DIR/.env" ]]; }
fix_permissions() {
  # Code is root-owned and read-only to the service; only data/ and .env belong to it.
  chown -R root:root "$INSTALL_DIR"
  chmod -R go-w "$INSTALL_DIR"
  chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/data"
  chmod 750 "$INSTALL_DIR/data"
  chown "root:$SERVICE_USER" "$INSTALL_DIR/.env"
  chmod 640 "$INSTALL_DIR/.env"   # may hold an API key: readable by the service, not by everyone
  local bdir; bdir=$(env_value BACKUP_DIR)
  if [[ -n "$bdir" && -d "$bdir" && "$bdir" != "$INSTALL_DIR/data"* ]]; then
    chown "$SERVICE_USER:$SERVICE_USER" "$bdir" 2>/dev/null || true
  fi
}

if $UNINSTALL; then
  say "Stopping and removing the ${SERVICE} service"
  systemctl disable --now "$SERVICE" "${SERVICE}-backup.timer" 2>/dev/null || true
  rm -f "$UNIT_PATH" "$BACKUP_UNIT" "$BACKUP_TIMER"
  if [[ -f /etc/systemd/system/ollama.service.d/50-open-source-access.conf ]]; then
    rm -f /etc/systemd/system/ollama.service.d/50-open-source-access.conf
    say "Removed the Ollama settings added by --profile (restart Ollama to apply)"
  fi
  systemctl daemon-reload
  say "Done. Your app files, data and backups are still in ${INSTALL_DIR}."
  say "To delete everything: sudo rm -rf ${INSTALL_DIR} && sudo userdel ${SERVICE_USER}"
  exit 0
fi
# ---- restore a backup -------------------------------------------------------
if [[ -n "$RESTORE" ]]; then
  installed || die "Open Source Access isn't installed in ${INSTALL_DIR}; install it first, then restore."
  file=$(realpath "$RESTORE" 2>/dev/null) && [[ -f "$file" ]] || die "No such file: $RESTORE"
  was_active=false; systemctl is-active --quiet "$SERVICE" && was_active=true
  say "Stopping the app"
  systemctl stop "$SERVICE"
  restore_args=(--yes); $WITH_ENV && restore_args+=(--with-env)
  if ! (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli restore "$file" "${restore_args[@]}"); then
    $was_active && systemctl start "$SERVICE"
    die "Restore failed (see above); nothing was changed."
  fi
  fix_permissions
  systemctl start "$SERVICE"
  (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli wait-ready --timeout 30) \
    || die "Restored, but the app didn't start. See: journalctl -u ${SERVICE} -n 50"
  say "Restored and running."
  exit 0
fi

# ---- update: back up, pull, reinstall with the new installer ----------------
if $UPDATE; then
  command -v git >/dev/null || die "git is required for --update (sudo apt install git)."
  run_git rev-parse --git-dir >/dev/null 2>&1 || die "${SRC_DIR} isn't a git clone, so --update can't pull."
  run_git diff --quiet HEAD -- || die "There are local changes in ${SRC_DIR}. Commit or discard them, then retry."
  upstream=$(run_git rev-parse --abbrev-ref '@{u}' 2>/dev/null) \
    || die "This branch doesn't track a remote branch. Run 'git pull' yourself, then: sudo $0"
  say "Checking ${upstream} for updates"
  run_git fetch --quiet || die "Couldn't fetch updates (network or credentials?). Run 'git pull' yourself, then: sudo $0"
  count=$(run_git rev-list --count 'HEAD..@{u}')
  if [[ "$count" == 0 ]]; then
    say "Already up to date."
    exit 0
  fi
  say "${count} new change(s):"
  run_git log --oneline --no-decorate 'HEAD..@{u}' | head -20 | sed 's/^/      /'
  if installed; then
    say "Backing up first"
    (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli backup --label before-update) \
      || die "Backup failed, so nothing was updated (see above)."
  fi
  old=$(run_git rev-parse HEAD)
  run_git merge --ff-only --quiet '@{u}' \
    || die "Couldn't fast-forward (your branch has diverged). Resolve it with git, then: sudo $0"
  say "Installing the new version"
  extra=(); [[ -n "$BACKUPS" ]] && extra+=(--backups "$BACKUPS")
  exec "$SRC_DIR/deploy/linux/install.sh" --after-update "$old" "${extra[@]}"
fi

# Check option values before installing anything.
for ((i = 0; i < ${#SETUP_ARGS[@]}; i++)); do
  opt="${SETUP_ARGS[i]}"; val=""
  if [[ "$opt" == *=* ]]; then val="${opt#*=}"; opt="${opt%%=*}"; else val="${SETUP_ARGS[i+1]:-}"; fi
  case "$opt" in
    --runtime) [[ "$val" =~ ^(ollama|lmstudio|lemonade|custom)$ ]] \
                 || die "Unknown runtime '$val'. Use: ollama, lmstudio, lemonade, custom" ;;
    --access)  [[ "$val" =~ ^(this-pc|network)$ ]] || die "Unknown access '$val'. Use: this-pc, network" ;;
    --https)   [[ "$val" =~ ^(on|off)$ ]] || die "--https must be on or off" ;;
  esac
done
if [[ -n "$PROFILE" && ! -f "$SRC_DIR/deploy/profiles/$PROFILE/app.env" ]]; then
  die "Unknown profile '$PROFILE'. Available: $(ls "$SRC_DIR/deploy/profiles" 2>/dev/null | tr '\n' ' ')"
fi

# ---- checks -----------------------------------------------------------------
command -v "$PYTHON" >/dev/null || die "$PYTHON not found. Install Python 3.10+ (Ubuntu: sudo apt install python3 python3-venv)."
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' \
  || die "Python 3.10+ is required ($("$PYTHON" --version 2>&1) found)."
"$PYTHON" -c 'import venv, ensurepip' 2>/dev/null \
  || die "Python venv support is missing. Ubuntu/Debian: sudo apt install python3-venv"
[[ -f "$SRC_DIR/app/main.py" ]] || die "Run this script from inside the open-source-access repository."

# ---- service account --------------------------------------------------------
if ! id "$SERVICE_USER" >/dev/null 2>&1; then
  say "Creating system user '${SERVICE_USER}'"
  useradd --system --home-dir "$INSTALL_DIR" --shell /usr/sbin/nologin "$SERVICE_USER"
fi

# ---- app files --------------------------------------------------------------
was_running=false
systemctl is-active --quiet "$SERVICE" 2>/dev/null && was_running=true

say "Installing app files to ${INSTALL_DIR}"
mkdir -p "$INSTALL_DIR/data"
if [[ "$SRC_DIR" != "$INSTALL_DIR" ]]; then
  # Replace code only; never touch .env, data/ or the virtualenv.
  rm -rf "$INSTALL_DIR/app" "$INSTALL_DIR/deploy"
  cp -r "$SRC_DIR/app" "$SRC_DIR/deploy" "$INSTALL_DIR/"
  cp "$SRC_DIR/requirements.txt" "$SRC_DIR/.env.example" "$SRC_DIR/README.md" "$INSTALL_DIR/"
  find "$INSTALL_DIR/app" -name '__pycache__' -type d -prune -exec rm -rf {} +
fi

if [[ ! -f "$INSTALL_DIR/.env" ]]; then
  say "Creating ${INSTALL_DIR}/.env from .env.example (edit it to change settings)"
  cp "$INSTALL_DIR/.env.example" "$INSTALL_DIR/.env"
fi

say "Installing Python dependencies (this can take a minute)"
[[ -x "$INSTALL_DIR/.venv/bin/python" ]] || "$PYTHON" -m venv "$INSTALL_DIR/.venv"
"$INSTALL_DIR/.venv/bin/pip" install --quiet --upgrade pip
"$INSTALL_DIR/.venv/bin/pip" install --quiet -r "$INSTALL_DIR/requirements.txt"

# ---- setup: hardware profile, runtime, who can connect ----------------------
# Asks in a terminal (with a recommendation for this PC); with options or without
# a terminal it applies only what was given. Re-running offers to keep the setup.
if [[ ${#SETUP_ARGS[@]} -gt 0 ]]; then
  (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli setup --non-interactive "${SETUP_ARGS[@]}" --env-file .env) \
    || die "Setup failed (see above)."
elif ! $KEEP_SETUP && [[ -t 0 && -t 1 ]]; then
  say "Setup"
  (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli setup --env-file .env) || die "Setup failed (see above)."
fi

# ---- Ollama settings for the chosen profile ---------------------------------
OLLAMA_DROPIN="/etc/systemd/system/ollama.service.d/50-open-source-access.conf"
set +e
ollama_values=$(cd "$INSTALL_DIR" && .venv/bin/python -m app.cli ollama-env --env-file .env)
ollama_rc=$?
set -e
if [[ $ollama_rc -eq 0 ]]; then   # the app uses Ollama (3 = another runtime: leave Ollama alone)
  if [[ -f /etc/systemd/system/ollama.service || -f /usr/lib/systemd/system/ollama.service \
        || -f /lib/systemd/system/ollama.service ]]; then
    new_conf=""
    if [[ -n "$ollama_values" ]]; then
      new_conf="# Written by Open Source Access install.sh (hardware profile settings)
[Service]
$(sed 's/.*/Environment="&"/' <<<"$ollama_values")"
    fi
    old_conf=$(cat "$OLLAMA_DROPIN" 2>/dev/null || true)
    if [[ "$new_conf" != "$old_conf" ]]; then
      if [[ -n "$new_conf" ]]; then
        mkdir -p "$(dirname "$OLLAMA_DROPIN")"
        printf '%s\n' "$new_conf" > "$OLLAMA_DROPIN"
      else
        rm -f "$OLLAMA_DROPIN"
      fi
      systemctl daemon-reload
      say "Restarting Ollama with the profile's settings"
      systemctl restart ollama
    fi
  elif [[ -n "$ollama_values" ]]; then
    say "Ollama isn't installed as a systemd service, so set these in its environment yourself:"
    sed 's/^/      /' <<<"$ollama_values"
  fi
fi

# Daily backups: on unless turned off (remembered in .env).
if [[ -n "$BACKUPS" ]]; then
  schedule=daily; [[ "$BACKUPS" == off ]] && schedule=off
  (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli set-env "BACKUP_SCHEDULE=$schedule" --env-file .env)
fi
backup_schedule=$(env_value BACKUP_SCHEDULE); backup_schedule=${backup_schedule:-daily}
backup_dir=$(env_value BACKUP_DIR)
if [[ -n "$backup_dir" && ! -d "$backup_dir" ]]; then
  mkdir -p "$backup_dir" || die "Can't create BACKUP_DIR $backup_dir"
fi

fix_permissions

# ---- systemd unit -----------------------------------------------------------
say "Installing systemd unit ${UNIT_PATH}"
sed -e "s#/opt/open-source-access#${INSTALL_DIR}#g" \
    -e "s#^User=osa#User=${SERVICE_USER}#" \
    -e "s#^Group=osa#Group=${SERVICE_USER}#" \
    "$SRC_DIR/deploy/linux/${SERVICE}.service" > "$UNIT_PATH"
if [[ "$INSTALL_DIR" == /home/* || "$INSTALL_DIR" == /root/* ]]; then
  # ProtectHome=true would hide the app's own files; read-only + ReadWritePaths still protects the rest.
  sed -i 's#^ProtectHome=true#ProtectHome=read-only#' "$UNIT_PATH"
fi
if [[ "$backup_schedule" == daily ]]; then
  sed -e "s#/opt/open-source-access#${INSTALL_DIR}#g" \
      -e "s#^User=osa#User=${SERVICE_USER}#" -e "s#^Group=osa#Group=${SERVICE_USER}#" \
      "$SRC_DIR/deploy/linux/${SERVICE}-backup.service" > "$BACKUP_UNIT"
  if [[ -n "$backup_dir" && "$backup_dir" != "$INSTALL_DIR/data"* ]]; then
    sed -i "s#^ReadWritePaths=.*#& ${backup_dir}#" "$BACKUP_UNIT"
    runuser -u "$SERVICE_USER" -- test -w "$backup_dir" \
      || say "Warning: ${SERVICE_USER} can't write to BACKUP_DIR ${backup_dir}; backups will fail until it can."
  fi
  [[ "$INSTALL_DIR" == /home/* || "$INSTALL_DIR" == /root/* ]] && sed -i 's#^ProtectHome=true#ProtectHome=read-only#' "$BACKUP_UNIT"
  cp "$SRC_DIR/deploy/linux/${SERVICE}-backup.timer" "$BACKUP_TIMER"
else
  systemctl disable --now "${SERVICE}-backup.timer" 2>/dev/null || true
  rm -f "$BACKUP_UNIT" "$BACKUP_TIMER"
fi
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
[[ "$backup_schedule" == daily ]] && systemctl enable --now "${SERVICE}-backup.timer" >/dev/null
if $was_running; then
  systemctl restart "$SERVICE"
else
  systemctl start "$SERVICE"
fi

# ---- summary ----------------------------------------------------------------
host=$(grep -E '^HOST=' "$INSTALL_DIR/.env" | tail -1 | cut -d= -f2- || true)
port=$(grep -E '^PORT=' "$INSTALL_DIR/.env" | tail -1 | cut -d= -f2- || true)
host=${host:-127.0.0.1}; port=${port:-8000}

# Wait until the app actually answers (not just "process started"). wait-ready
# reads .env, so it uses HTTPS and trusts this install's own certificate when on.
say "Waiting for the app to respond"
if ! (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli wait-ready --timeout 30); then
  if [[ -n "$AFTER_UPDATE" ]]; then
    say "The updated version didn't start."
    rollback=n
    if [[ -t 0 ]]; then
      read -r -p "Roll back to the previous version (${AFTER_UPDATE:0:7})? [Y/n] " rollback
      rollback=${rollback:-y}
    fi
    if [[ "${rollback,,}" == y* ]]; then
      run_git reset --hard --quiet "$AFTER_UPDATE"
      say "Rolled back the code; reinstalling the previous version"
      exec "$SRC_DIR/deploy/linux/install.sh" --keep-setup
    fi
    echo "  To roll back later:  cd ${SRC_DIR} && git reset --hard ${AFTER_UPDATE:0:7} && sudo $0 --keep-setup"
    bdir=$(env_value BACKUP_DIR)
    echo "  A backup from just before the update is in: ${bdir:-${INSTALL_DIR}/data/backups}"
  fi
  die "The app didn't start. See: journalctl -u ${SERVICE} -n 50"
fi
say "Open Source Access is running and will start automatically on boot."
echo
https=$(grep -E '^HTTPS=' "$INSTALL_DIR/.env" | tail -1 | cut -d= -f2- || true)
scheme=http; [[ "${https,,}" =~ ^(on|true|1|yes)$ ]] && scheme=https
echo "  Open:      ${scheme}://127.0.0.1:${port}"
if [[ "$host" == "0.0.0.0" ]]; then
  # Prefer a private address: that's what staff PCs use, and what the HTTPS certificate covers.
  ip=$(hostname -I 2>/dev/null | tr ' ' '\n' | grep -E '^(10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)' | head -1)
  ip=${ip:-$(hostname -I 2>/dev/null | awk '{print $1}')}
  echo "  Network:   ${scheme}://${ip:-<this-pc-ip>}:${port}"
  if [[ $scheme == https ]]; then
    echo "  Each PC:   install ${scheme}://${ip:-<this-pc-ip>}:${port}/ca.crt once (the login page shows how)"
  else
    echo "  Note:      logins cross the network unencrypted. Turn on HTTPS: sudo $0 --https on"
  fi
  echo "  Firewall:  if ufw is enabled, allow your LAN, e.g.: sudo ufw allow from 192.168.0.0/16 to any port ${port} proto tcp"
fi
echo "  Settings:  sudo nano ${INSTALL_DIR}/.env   then   sudo systemctl restart ${SERVICE}"
echo "  Logs:      journalctl -u ${SERVICE} -f"
echo "  Add user:  cd ${INSTALL_DIR} && sudo -u ${SERVICE_USER} .venv/bin/python -m app.cli create-user <name> [--admin]"
echo "  Check:     cd ${INSTALL_DIR} && sudo -u ${SERVICE_USER} .venv/bin/python -m app.cli doctor"
if [[ "$backup_schedule" == daily ]]; then
  echo "  Backups:   daily at ~2:30, keeping $(env_value BACKUP_KEEP | grep . || echo 7), in ${backup_dir:-${INSTALL_DIR}/data/backups}"
  echo "             back up now: sudo systemctl start ${SERVICE}-backup   restore: sudo $0 --restore FILE.zip"
else
  echo "  Backups:   off (turn on: sudo $0 --backups on)"
fi
if ! command -v tesseract >/dev/null; then
  echo "  OCR:       to read scanned PDFs and images, install Tesseract: sudo apt install tesseract-ocr"
fi
echo "  Update:    sudo $0 --update"
echo "  Change setup (profile, runtime, access):  sudo $0   (asks again)"
