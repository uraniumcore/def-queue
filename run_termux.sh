#!/usr/bin/env sh
# Termux smartphone supervisor for @def_queue_bot
# Acquires Android wake-lock, enforces 0600 on .env, and auto-restarts on Wi-Fi/LTE drops.

set -eu

DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
cd "$DIR"

if [ ! -f ".env" ]; then
  echo "Error: .env not found in $DIR (copy .env.example to .env first)." >&2
  exit 1
fi

chmod 600 .env

if command -v termux-wake-lock >/dev/null 2>&1; then
  termux-wake-lock
  trap 'termux-wake-unlock 2>/dev/null || true' EXIT INT TERM
  echo "[termux] Wake-lock acquired."
fi

while true; do
  echo "[supervisor] Starting @def_queue_bot ($(date '+%Y-%m-%d %H:%M:%S'))..."
  python3 -u bot.py || true
  echo "[supervisor] Process exited; restarting in 5s..."
  sleep 5
done
