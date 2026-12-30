#!/usr/bin/env bash
# ---------------------------------------------------------------------------
# Deploy Tikpilot² from a panel archive onto a clean Ubuntu machine.
#
#   sudo bash restore.sh          from inside the unpacked archive
#   sudo bash restore.sh --yes    without the confirmation question
#
# The archive contains the code, database and router backups. It includes
# data/fernet.key only when that file exists; environment settings are not
# archived. If the source used FERNET_KEY, place a private env file beside this
# script before running it so the original key is configured before startup.
#
# Nothing is deleted. An existing installation is moved aside to data.bak-<date>
# and .env.bak-<date>, so a mistake stays reversible.
#
# All messages are in English.
# ---------------------------------------------------------------------------
set -euo pipefail

cd "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

APP_DIR="${APP_DIR:-/opt/tikpilot}"
APP_USER="${APP_USER:-tikpilot}"
SERVICE="${SERVICE:-tikpilot}"
STAMP="$(date '+%Y%m%d-%H%M%S')"
ASSUME_YES=0
[ "${1:-}" = "--yes" ] && ASSUME_YES=1


say()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m [!]\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m [v]\033[0m %s\n' "$*"; }
die()  { printf '\n\033[1;31m [x]\033[0m %s\n\n' "$*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run it with sudo:  sudo bash restore.sh"

# --- 1. Is this really an archive -------------------------------------------
# Checked before anything is touched: a wrong folder must not cost the current
# installation.
for required in data/tikpilot.db app/main.py install-ubuntu.sh requirements.txt; do
    [ -e "$required" ] || die "No $required next to the script. Run it from inside the unpacked archive."
done

if [ -f manifest.json ]; then
    say "Archive"
    python3 - <<'PY' || true
import json
data = json.load(open("manifest.json", encoding="utf-8"))
rows = [
    ("panel version", data.get("version", "?")),
    ("created", data.get("created", "?")),
    ("devices", data.get("devices", "?")),
    ("users", data.get("users", "?")),
    ("router backups", data.get("device_backups", "?")),
]
for name, value in rows:
    print("    %-16s %s" % (name, value))
PY
fi

# --- 2. An existing installation is moved aside, never deleted --------------
HAD_OLD=0
if [ -f "$APP_DIR/data/tikpilot.db" ]; then
    HAD_OLD=1
    warn "There is already a panel in $APP_DIR with its own database."
    echo "    It will be moved to data.bak-$STAMP, nothing is deleted."
    if [ "$ASSUME_YES" != "1" ]; then
        printf '\n    %s ' "Continue? [y/N]"
        read -r answer </dev/tty || answer=""
        case "$answer" in
            [yY]|[yY][eE][sS]|[dD]|[dD][aA]) ;;
            *) die "Cancelled, nothing was changed." ;;
        esac
    fi
fi

if systemctl list-unit-files 2>/dev/null | grep -q "^$SERVICE.service"; then
    say "Stopping the service"
    systemctl stop "$SERVICE" || true
fi

if [ "$HAD_OLD" = "1" ]; then
    say "Moving the old data aside"
    mv "$APP_DIR/data" "$APP_DIR/data.bak-$STAMP"
    echo "    $APP_DIR/data.bak-$STAMP"
    if [ -f "$APP_DIR/.env" ]; then
        mv "$APP_DIR/.env" "$APP_DIR/.env.bak-$STAMP"
        echo "    $APP_DIR/.env.bak-$STAMP"
    fi
fi

# --- 3. Data into place before the installer runs ---------------------------
# The installer leaves an existing database and .env alone, so putting them
# first means it will not create an empty base with a random password.
say "Unpacking the data"
mkdir -p "$APP_DIR/data/backups"
cp data/tikpilot.db "$APP_DIR/data/tikpilot.db"
echo "    tikpilot.db"

if [ -f data/fernet.key ]; then
    cp data/fernet.key "$APP_DIR/data/fernet.key"
    chmod 600 "$APP_DIR/data/fernet.key"
    echo "    fernet.key"
else
    warn "Archive has no fernet.key: ensure the source FERNET_KEY is configured before startup, or passwords will not decrypt."
fi

if [ -d data/backups ] && [ -n "$(ls -A data/backups 2>/dev/null)" ]; then
    cp -r data/backups/. "$APP_DIR/data/backups/"
    echo "    router backups: $(ls -1 data/backups | wc -l)"
fi

if [ -f env ]; then
    cp env "$APP_DIR/.env"
    chmod 600 "$APP_DIR/.env"
    echo "    .env"
fi

# --- 4. The installer does the rest -----------------------------------------
say "Installing the application"
bash install-ubuntu.sh

# --- 5. Verification --------------------------------------------------------
# Not «the service is up» but «the data really arrived»: a running panel with
# an empty base is the failure that hurts most.
say "Checking the restored data"
"$APP_DIR/.venv/bin/python" - <<PY
import sqlite3, sys
sys.path.insert(0, "$APP_DIR")
conn = sqlite3.connect("$APP_DIR/data/tikpilot.db")
devices = conn.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
row = conn.execute(
    "SELECT password_enc FROM devices WHERE password_enc <> '' LIMIT 1").fetchone()
conn.close()
print("    devices: %d, users: %d" % (devices, users))
if row:
    import os
    os.environ.setdefault("DATA_DIR", "$APP_DIR/data")
    from app.crypto import decrypt
    try:
        decrypt(row[0])
        print("    device passwords decrypt")
    except Exception as exc:
        print("    [x] passwords do NOT decrypt: %s" % exc)
        raise SystemExit(1)
PY

echo
ok "The panel has been restored."
echo "    Log in with the same username and password as before: they live in the database."
if [ "$HAD_OLD" = "1" ]; then
    echo
    warn "The previous installation is kept in:"
    echo "    $APP_DIR/data.bak-$STAMP"
    echo "    Remove it once you are sure everything works."
fi
