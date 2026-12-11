#!/usr/bin/env bash
set -euo pipefail

if [[ $# -gt 1 || ( $# -eq 1 && "$1" != --install-service && "$1" != --install-timer ) ]]; then
  printf 'Usage: %s [--install-service]\n' "$0" >&2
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
quote_unit() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  printf '%s' "${value//%/%%}"
}
if systemctl list-unit-files --no-legend "$unit.timer" 2>/dev/null | grep -q "$unit.timer" || [[ -e "/etc/systemd/system/$unit.timer" ]]; then
  sudo systemctl disable --now "$unit.timer" || true
  sudo rm -f "/etc/systemd/system/$unit.timer"
fi
sudo tee "/etc/systemd/system/$unit.service" >/dev/null <<EOF
[Unit]
Description=H2 USD-M futures satellite 1H/15s daemon (PAPER_ONLY)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$(id -un)
UMask=0077
WorkingDirectory=$(quote_unit "$base")
ExecStart="$(quote_unit "$python")" live_bot.py --mode paper --loop --poll-seconds 15
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable "$unit.service"
sudo systemctl restart "$unit.service"
systemctl status --no-pager "$unit.service"
