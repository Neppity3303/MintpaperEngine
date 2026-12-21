#!/bin/bash
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR" || { echo "Mintpaper: Failed to resolve directory"; exit 1; }

if [ -z "$DISPLAY" ]; then
    export DISPLAY=:0
fi
export XDG_CURRENT_DESKTOP=Cinnamon

LOG_FILE="$DIR/startup_error.log"
VERSION="$(cat "$DIR/VERSION" 2>/dev/null)"
echo "Mintpaper: Starting Engine (v${VERSION:-unknown})..."

PY="$DIR/venv/bin/python3"
if [ ! -x "$PY" ] || ! "$PY" -c "import psutil, pynput, mpv" >/dev/null 2>&1; then
    {
        echo "Mintpaper: Python virtual environment is missing or outdated."
        echo "Mintpaper: This usually happens after a Linux Mint upgrade changes the system Python version."
        echo "Mintpaper: Rebuild it by running ./setup.sh in $DIR, then start Mintpaper again."
    } | tee -a "$LOG_FILE" >&2
    exit 1
fi

# Write to log and terminal simultaneously for easy debugging
"$PY" "$DIR/main.py" 2>&1 | tee "$LOG_FILE"
