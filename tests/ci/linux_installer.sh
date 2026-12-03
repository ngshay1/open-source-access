#!/usr/bin/env bash
# CI: exercise deploy/linux/install.sh end to end under real systemd (GitHub's Ubuntu runners).
# Run as the normal CI user from the repository root; uses sudo for the installer.
set -euo pipefail
step() { printf '\n\033[1;34m===== %s\033[0m\n' "$*"; }
fail() { echo "FAILED: $*" >&2; exit 1; }
health() { curl -sf --max-time 5 "$@"; }
REPO=$PWD
WORK=$(mktemp -d)
APP=/opt/open-source-access

step "Stand-in model server on :11434"
python3 -m venv "$WORK/fake" && "$WORK/fake/bin/pip" install -q fastapi uvicorn
"$WORK/fake/bin/python" tests/ci/fake_model_server.py 11434 > "$WORK/fake.log" 2>&1 &
for _ in $(seq 1 30); do health http://127.0.0.1:11434/v1/models >/dev/null && break; sleep 1; done

step "A clone that tracks a 'remote', like a real checkout (so --update can be tested)"
git -C "$REPO" checkout -q -B ci-under-test
git clone -q --bare "$REPO" "$WORK/remote.git"
git clone -q -b ci-under-test "$WORK/remote.git" "$WORK/clone"
git -C "$WORK/clone" config user.email ci@example.com
git -C "$WORK/clone" config user.name CI
CLONE=$WORK/clone

step "Install"
sudo "$CLONE/deploy/linux/install.sh" --profile default --runtime ollama --access this-pc
systemctl is-active --quiet open-source-access || fail "service not active"
health http://127.0.0.1:8000/api/health | grep -q '"model_server":true' || fail "health"
systemctl list-timers --all | grep -q open-source-access-backup.timer || fail "backup timer missing"
systemd-analyze verify /etc/systemd/system/open-source-access*.{service,timer}
systemd-analyze security open-source-access.service --no-pager | tail -1

step "doctor (as the service account)"
(cd $APP && sudo -u osa .venv/bin/python -m app.cli doctor) || fail "doctor reported problems"

step "Scheduled backup, run now"
sudo systemctl start open-source-access-backup
sudo ls $APP/data/backups | grep -q '^osa-backup-.*\.zip$' || fail "no backup written"

step "Restore brings back a deleted user"
(cd $APP && sudo -u osa .venv/bin/python -c "
from app.db import Database; from app import auth; from pathlib import Path
Database(Path('data/app.db')).create_user('carol', auth.hash_password('carolpass1'), False)")
sudo systemctl start open-source-access-backup
BACKUP=$(sudo bash -c "ls -t $APP/data/backups/osa-backup-*.zip | head -1")
(cd $APP && sudo -u osa .venv/bin/python -c "
from app.db import Database; from pathlib import Path
db = Database(Path('data/app.db')); db.delete_user(db.get_user_by_name('carol')['id'])")
sudo "$CLONE/deploy/linux/install.sh" --restore "$BACKUP"
(cd $APP && sudo -u osa .venv/bin/python -c "
from app.db import Database; from pathlib import Path
assert Database(Path('data/app.db')).get_user_by_name('carol'), 'carol not restored'")
health http://127.0.0.1:8000/api/health >/dev/null || fail "not running after restore"

step "HTTPS on the office network"
sudo "$CLONE/deploy/linux/install.sh" --access network --https on
health --cacert <(sudo cat $APP/data/tls/ca.crt) https://localhost:8000/api/health >/dev/null || fail "https"
health -o /dev/null https://localhost:8000/api/health && fail "https accepted without the CA" || true
sudo "$CLONE/deploy/linux/install.sh" --access this-pc --https off

step "--update: already up to date, then a new commit"
sudo "$CLONE/deploy/linux/install.sh" --update | tee "$WORK/u1.log"
grep -q "Already up to date" "$WORK/u1.log" || fail "expected 'Already up to date'"
git clone -q -b ci-under-test "$WORK/remote.git" "$WORK/dev"
sed -i 's/Ask anything\./Ask anything (CI update)./' "$WORK/dev/app/static/index.html"
git -C "$WORK/dev" -c user.email=ci@example.com -c user.name=CI commit -qam "CI update test"
git -C "$WORK/dev" push -q
sudo "$CLONE/deploy/linux/install.sh" --update
grep -q "CI update" $APP/app/static/index.html || fail "update not deployed"
sudo ls $APP/data/backups | grep -q before-update || fail "no before-update backup"
health http://127.0.0.1:8000/ | grep -q "CI update" || fail "running app not updated"

step "--backups off is remembered"
sudo "$CLONE/deploy/linux/install.sh" --backups off
[[ ! -e /etc/systemd/system/open-source-access-backup.timer ]] || fail "timer still installed"
sudo "$CLONE/deploy/linux/install.sh" < /dev/null
[[ ! -e /etc/systemd/system/open-source-access-backup.timer ]] || fail "re-run turned backups back on"

step "Uninstall"
sudo "$CLONE/deploy/linux/install.sh" --uninstall
! systemctl is-active --quiet open-source-access || fail "still running"
[[ ! -e /etc/systemd/system/open-source-access.service ]] || fail "unit left behind"
echo "Linux installer: all checks passed"
