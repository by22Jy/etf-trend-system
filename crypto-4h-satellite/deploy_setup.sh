#!/usr/bin/env bash
set -euo pipefail

case "$#:${1:-}" in
  0:) EXEC_FLAG= ;;
  1:--install-cron) EXEC_FLAG=--dry-run ;;
  1:--enable-live) EXEC_FLAG=--live ;;
  *) printf '用法：%s [--install-cron | --enable-live]\n' "$0" >&2; exit 2 ;;
esac

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
PROJECT_DIR="$PWD"
RUN_USER="$(id -un)"
if (( EUID == 0 )); then
  RUN_USER="${SUDO_USER:-root}"
  if [[ "$(id -u "$RUN_USER")" == 0 ]]; then
    printf '请用项目所属的普通用户登录并运行脚本，不要直接用 root 部署。\n' >&2
    exit 1
  fi
fi

UNIT=crypto-4h-satellite
CALENDAR='*-*-* 00,04,08,12,16,20:01:00 UTC'

as_root() {
  if (( EUID == 0 )); then "$@"; else sudo -- "$@"; fi
}

as_user() {
  if (( EUID == 0 )); then sudo -u "$RUN_USER" -- "$@"; else "$@"; fi
}

printf '项目：%s | 运行用户：%s\n' "$PROJECT_DIR" "$RUN_USER"
systemd-analyze calendar "$CALENDAR" >/dev/null

printf '初始化 .env、日志目录与 Python 环境…\n'
as_user bash -c '
  set -eu
  umask 077
  if [[ ! -e .env ]]; then
    (set -o noclobber; cat .env.example > .env)
  fi
  chmod 600 .env
  mkdir -p logs
'
if [[ ! -x .venv/bin/pip ]]; then
  as_root apt-get update -qq
  as_root apt-get install -y -qq python3 python3-venv
  as_user python3 -m venv .venv
fi
as_user .venv/bin/python -m pip install -r requirements.txt

printf '检查币安 /api/v3/time 连通性…\n'
as_user .venv/bin/python -B - "$EXEC_FLAG" <<'PY'
import sys

import requests
from settings import PROJECT_ROOT, Settings, _load_dotenv

config = _load_dotenv(PROJECT_ROOT / ".env")
if sys.argv[1] == "--live" and not all(
    config.get(key, "").strip() for key in ("BINANCE_API_KEY", "BINANCE_API_SECRET")
):
    sys.exit("实盘未启用：请先在 .env 中填写子账户的 API Key 和 Secret。")

base_url = config.get("BINANCE_BASE_URL", Settings.base_url).rstrip("/")
proxy = config.get("PROXY_URL")
with requests.Session() as session:
    # systemd 不继承部署终端中的代理设置。
    session.trust_env = False
    if proxy:
        session.proxies.update(http=proxy, https=proxy)
    try:
        response = session.get(f"{base_url}/api/v3/time", timeout=8, allow_redirects=False)
        payload = response.json() if response.status_code == 200 else None
    except (requests.RequestException, ValueError):
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("serverTime"), int):
        sys.exit("币安连通性检查失败：请检查服务器网络及 .env 的 BINANCE_BASE_URL / PROXY_URL。")
PY
printf '初始化与连通性检查完成。\n'
[[ -n "$EXEC_FLAG" ]] || exit 0

if [[ ! -f live_bot.py ]]; then
  printf '未安装 timer：缺少 live_bot.py，请上传完整项目。\n' >&2
  exit 1
fi
if [[ "$PROJECT_DIR" == *$'\n'* || "$PROJECT_DIR" == *$'\r'* ]]; then
  printf '无法安装 systemd 单元：项目路径包含换行符。\n' >&2
  exit 1
fi
# ExecStart 先由 systemd 解析，项目路径作为参数传给 shell，不拼入命令。
UNIT_DIR="${PROJECT_DIR//\\/\\\\}"
UNIT_DIR="${UNIT_DIR//\"/\\\"}"
UNIT_DIR="${UNIT_DIR//%/%%}"

if [[ "$EXEC_FLAG" == --live ]]; then
  printf '\n!!! 实盘确认：子账户凭证已填写。即将启用 %s.timer，下次触发将允许真实下单。!!!\n\n' "$UNIT"
fi

as_root tee "/etc/systemd/system/$UNIT.service" >/dev/null <<EOF
[Unit]
Description=Crypto 4H Satellite ($EXEC_FLAG)
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=$RUN_USER
ExecStart=:/bin/bash -c 'cd -- "\$1" && exec .venv/bin/python live_bot.py --mode run "\$2"' _ "$UNIT_DIR" $EXEC_FLAG
MemoryMax=384M
CPUQuota=50%
EOF

as_root tee "/etc/systemd/system/$UNIT.timer" >/dev/null <<EOF
[Unit]
Description=Run Crypto 4H Satellite one minute after each UTC 4H close

[Timer]
OnCalendar=$CALENDAR
AccuracySec=15s
Persistent=false

[Install]
WantedBy=timers.target
EOF

as_root systemctl daemon-reload
as_root systemctl enable --now "$UNIT.timer"
printf '已启用 %s.timer（%s）。\n' "$UNIT" "$EXEC_FLAG"
systemctl list-timers --no-pager "$UNIT.timer"
