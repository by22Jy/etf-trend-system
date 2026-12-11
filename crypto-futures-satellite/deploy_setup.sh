#!/usr/bin/env bash
set -euo pipefail

if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --install-timer ) ]]; then
  printf 'Usage: %s [--install-timer]\n' "$0" >&2
  exit 2
fi
if (( EUID == 0 )); then
  printf 'Run as the unprivileged deployment user, not root.\n' >&2
  exit 1
fi
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
base="$PWD"
if [[ "$base" == *$'\n'* || "$base" == *$'\r'* ]]; then
  printf 'A newline in the project path is unsupported.\n' >&2
  exit 1
fi
umask 077
[[ -e .env || -L .env ]] || (set -o noclobber; cp -n -- .env.example .env)
if [[ ! -f .env || -L .env ]]; then
  printf '.env must be a regular local file.\n' >&2
  exit 1
fi
chmod 600 .env
mkdir -p data logs
python="$(dirname -- "$base")/.venv/bin/python"
if [[ ! -x "$python" ]] || ! "$python" -c 'import requests, sys; sys.exit(sys.version_info < (3, 10))'; then
  python="$base/.venv/bin/python"
  [[ -x "$python" ]] || python3 -m venv .venv
  "$python" -c 'import sys; sys.exit(sys.version_info < (3, 10))'
  "$python" -m pip install -r requirements.txt
fi
printf 'Paper environment ready. Python: %s\n' "$python"
[[ $# -eq 1 ]] || exit 0

unit=crypto-futures-paper
calendar='*-*-* *:00/5:00 UTC'
systemd-analyze calendar "$calendar" >/dev/null
quote_unit() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '%s' "${value//%/%%}"
}
sudo tee "/etc/systemd/system/$unit.service" >/dev/null <<EOF
[Unit]
Description=H2 USD-M futures satellite (PAPER_ONLY)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$(id -un)
UMask=0077
WorkingDirectory="$(quote_unit "$base")"
ExecStart="$(quote_unit "$python")" live_bot.py --mode paper
TimeoutStartSec=270
EOF
sudo tee "/etc/systemd/system/$unit.timer" >/dev/null <<EOF
[Unit]
Description=Run H2 futures paper every five minutes

[Timer]
OnCalendar=$calendar
AccuracySec=15s
Persistent=false

[Install]
WantedBy=timers.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now "$unit.timer"
systemctl list-timers --no-pager "$unit.timer"
