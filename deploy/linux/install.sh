#!/usr/bin/env bash
# Install (or upgrade) Open Source Access as a systemd service that starts on boot.
#
#   sudo deploy/linux/install.sh                                # install or upgrade
#   sudo deploy/linux/install.sh --profile ai-workstation-300   # + tuned settings for that machine
#   sudo deploy/linux/install.sh --uninstall                    # remove the service (keeps your data)
#
# --profile NAME applies deploy/profiles/NAME: app settings are merged into .env
# (a backup is kept) and, if Ollama runs as a systemd service, its settings go in
# /etc/systemd/system/ollama.service.d/ and Ollama is restarted.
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
while [[ $# -gt 0 ]]; do
  case "$1" in
    --uninstall) UNINSTALL=true ;;
    --profile) [[ -n "${2:-}" ]] || die "--profile needs a name"; PROFILE="$2"; shift ;;
    --profile=*) PROFILE="${1#*=}" ;;
    *) die "Unknown option: $1 (use --profile NAME or --uninstall)" ;;
  esac
  shift
done

if $UNINSTALL; then
  say "Stopping and removing the ${SERVICE} service"
  systemctl disable --now "$SERVICE" 2>/dev/null || true
  rm -f "$UNIT_PATH"
  if [[ -f /etc/systemd/system/ollama.service.d/50-open-source-access.conf ]]; then
    rm -f /etc/systemd/system/ollama.service.d/50-open-source-access.conf
    say "Removed the Ollama settings added by --profile (restart Ollama to apply)"
  fi
  systemctl daemon-reload
  say "Done. Your app files and data are still in ${INSTALL_DIR}."
  say "To delete everything: sudo rm -rf ${INSTALL_DIR} && sudo userdel ${SERVICE_USER}"
  exit 0
fi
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

# ---- hardware profile -------------------------------------------------------
OLLAMA_DROPIN_DIR=/etc/systemd/system/ollama.service.d
if [[ -n "$PROFILE" ]]; then
  say "Applying hardware profile '${PROFILE}'"
  (cd "$INSTALL_DIR" && .venv/bin/python -m app.cli apply-profile "$PROFILE" --env-file .env)
  ollama_env="$INSTALL_DIR/deploy/profiles/$PROFILE/ollama.env"
  if [[ -f "$ollama_env" ]]; then
    if [[ -f /etc/systemd/system/ollama.service || -f /usr/lib/systemd/system/ollama.service \
          || -f /lib/systemd/system/ollama.service ]]; then
      mkdir -p "$OLLAMA_DROPIN_DIR"
      {
        echo "# Written by Open Source Access install.sh --profile ${PROFILE}"
        echo "[Service]"
        grep -E '^[A-Z_]+=' "$ollama_env" | sed 's/.*/Environment="&"/'
      } > "$OLLAMA_DROPIN_DIR/50-open-source-access.conf"
      systemctl daemon-reload
      say "Restarting Ollama with the profile's settings"
      systemctl restart ollama
    else
      say "Ollama isn't installed as a systemd service, so set these in its environment yourself:"
      grep -E '^[A-Z_]+=' "$ollama_env" | sed 's/^/      /'
    fi
  fi
fi

# Code is root-owned and read-only to the service; only data/ and .env belong to it.
chown -R root:root "$INSTALL_DIR"
chmod -R go-w "$INSTALL_DIR"
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR/data"
chmod 750 "$INSTALL_DIR/data"
chown "root:$SERVICE_USER" "$INSTALL_DIR/.env"
chmod 640 "$INSTALL_DIR/.env"   # may hold an API key: readable by the service, not by everyone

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
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
if $was_running; then
  systemctl restart "$SERVICE"
else
  systemctl start "$SERVICE"
fi

# ---- summary ----------------------------------------------------------------
host=$(grep -E '^HOST=' "$INSTALL_DIR/.env" | tail -1 | cut -d= -f2- || true)
port=$(grep -E '^PORT=' "$INSTALL_DIR/.env" | tail -1 | cut -d= -f2- || true)
host=${host:-127.0.0.1}; port=${port:-8000}

# Wait until the app actually answers (not just "process started").
case "$host" in
  0.0.0.0|127.0.0.1|localhost|"") check_host=127.0.0.1 ;;
  ::|::1) check_host="[::1]" ;;
  *) check_host="$host" ;;
esac
say "Waiting for the app to respond"
ok=false
for _ in $(seq 1 30); do
  if "$INSTALL_DIR/.venv/bin/python" -c "import urllib.request,sys; urllib.request.urlopen('http://${check_host}:${port}/api/health', timeout=2)" 2>/dev/null; then
    ok=true; break
  fi
  sleep 1
done
$ok || die "The app didn't start. See: journalctl -u ${SERVICE} -n 50"
say "Open Source Access is running and will start automatically on boot."
echo
echo "  Open:      http://127.0.0.1:${port}"
if [[ "$host" == "0.0.0.0" ]]; then
  ip=$(hostname -I 2>/dev/null | awk '{print $1}')
  echo "  Network:   http://${ip:-<this-pc-ip>}:${port}"
  echo "  Firewall:  if ufw is enabled, allow your LAN, e.g.: sudo ufw allow from 192.168.0.0/16 to any port ${port} proto tcp"
fi
echo "  Settings:  sudo nano ${INSTALL_DIR}/.env   then   sudo systemctl restart ${SERVICE}"
echo "  Logs:      journalctl -u ${SERVICE} -f"
echo "  Add user:  cd ${INSTALL_DIR} && sudo -u ${SERVICE_USER} .venv/bin/python -m app.cli create-user <name> [--admin]"
echo "  Check:     cd ${INSTALL_DIR} && sudo -u ${SERVICE_USER} .venv/bin/python -m app.cli doctor"
