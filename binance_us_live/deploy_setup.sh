#!/usr/bin/env bash
# =============================================================================
# Binance US ETF v2.2 — Ubuntu 服务器一键初始化与美东时区 systemd timer 安装脚本
#
# 关键加固：
#   - 采用 Ubuntu 原生 systemd timer + America/New_York 时区（自动适配夏/冬令时）；
#   - 周六信号 timer 启用 Persistent=true（服务器重启/短暂停机后自动补跑）；
#   - 周一/周二执行 timer 设 09:38 与 10:15 两次窗口内触发（首次遇瞬时点差/网络抖动自动补跑；已完成则静默跳过）；
#   - 兼容 sudo bash（自动识别 SUDO_USER 避免误用 root），路径严格加引号，支持读取 .env 中的 PROXY_URL；
#   - 自动清理旧版 crontab 中的 CRON_TZ 块，杜绝冲突。
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv"
ENV_FILE="${SCRIPT_DIR}/.env"
LOG_DIR="${SCRIPT_DIR}/logs"
RUN_USER="${SUDO_USER:-$(whoami)}"
ACTION="${1:-}"

echo "========================================================================"
echo "  Binance US ETF v2.2 — 服务器部署初始化"
echo "  项目目录: ${PROJECT_DIR} | 运行用户: ${RUN_USER}"
echo "========================================================================"

# 1. 基础系统包检查（Ubuntu / Debian）
if command -v apt-get >/dev/null 2>&1; then
  echo "[1/4] 检查并安装系统基础包 (python3-venv, tzdata, curl)..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3 python3-venv python3-pip tzdata curl >/dev/null
fi

# 2. 验证服务器到币安 API 连通性（自动沿用 .env 中的 PROXY_URL 与 BINANCE_BASE_URL）
echo "[2/4] 验证服务器连接币安 API..."
BINANCE_BASE="https://api.binance.com"
CURL_PROXY_ARGS=()
if [ -f "${ENV_FILE}" ]; then
  ENV_BASE="$(grep -E '^BINANCE_BASE_URL=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '\r"' || true)"
  ENV_PROXY="$(grep -E '^PROXY_URL=' "${ENV_FILE}" | tail -n 1 | cut -d= -f2- | tr -d '\r"' || true)"
  if [ -n "${ENV_BASE}" ]; then BINANCE_BASE="${ENV_BASE%/}"; fi
  if [ -n "${ENV_PROXY}" ]; then CURL_PROXY_ARGS=(--proxy "${ENV_PROXY}"); fi
fi
HTTP_CODE="$(curl -s -m 8 "${CURL_PROXY_ARGS[@]}" -o /dev/null -w '%{http_code}' "${BINANCE_BASE}/api/v3/time" || echo '000')"
if [ "${HTTP_CODE}" != "200" ]; then
  echo "❌ 警告：${BINANCE_BASE} 返回 HTTP=${HTTP_CODE}（非 200），请确认服务器所在地区或 .env 中 PROXY_URL！"
  exit 1
fi
echo "  ✅ 币安 API 连通正常 (${BINANCE_BASE} HTTP=200)"

# 3. 创建 Python 虚拟环境并安装依赖
echo "[3/4] 初始化 Python 虚拟环境并安装依赖..."
if [ ! -d "${VENV_DIR}" ]; then
  python3 -m venv "${VENV_DIR}"
fi
"${VENV_DIR}/bin/pip" install --upgrade pip -q
"${VENV_DIR}/bin/pip" install -r "${PROJECT_DIR}/requirements.txt" -q
echo "  ✅ Python 依赖安装完成"

# 4. 初始化 .env 与日志目录
echo "[4/4] 准备 .env 与日志目录..."
mkdir -p "${LOG_DIR}"
if [ ! -f "${ENV_FILE}" ]; then
  cp "${SCRIPT_DIR}/.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "  ✅ 已生成 ${ENV_FILE}（权限已锁定为 600）"
else
  chmod 600 "${ENV_FILE}"
  echo "  ℹ️  ${ENV_FILE} 已存在（保持原样未覆盖）"
fi
if [ "$(id -u)" -eq 0 ] && [ "${RUN_USER}" != "root" ]; then
  chown "${RUN_USER}:${RUN_USER}" "${ENV_FILE}"
  chown -R "${RUN_USER}:${RUN_USER}" "${LOG_DIR}" "${VENV_DIR}"
fi

_clean_legacy_crontab_for_user() {
  local TARGET_USER="$1"
  local MARKER_BEGIN="# >>> BINANCE_US_ETF_V2_BEGIN >>>"
  local MARKER_END="# <<< BINANCE_US_ETF_V2_END <<<"
  if command -v crontab >/dev/null 2>&1; then
    local EXISTING
    EXISTING="$(sudo crontab -u "${TARGET_USER}" -l 2>/dev/null || true)"
    if printf '%s' "${EXISTING}" | grep -q "${MARKER_BEGIN}"; then
      printf '%s\n' "${EXISTING}" | awk "/${MARKER_BEGIN}/{flag=1;next}/${MARKER_END}/{flag=0;next}!flag" | sudo crontab -u "${TARGET_USER}" -
      echo "  🧹 已清理用户 ${TARGET_USER} 的旧版 crontab（防止旧 CRON_TZ 与 systemd timer 冲突）"
    fi
  fi
}

_install_systemd_timers() {
  local EXEC_FLAG="$1"  # --dry-run 或 --live
  echo ""
  echo "[安装 systemd 定时任务] 校验 America/New_York 时区日历支持（模式: ${EXEC_FLAG}）..."

  if ! command -v systemctl >/dev/null 2>&1 || ! command -v systemd-analyze >/dev/null 2>&1; then
    echo "❌ 当前环境未检测到 systemd，无法安装原生美东时区 timer！"
    exit 1
  fi

  systemd-analyze calendar "Sat *-*-* 09:00:00 America/New_York" >/dev/null
  systemd-analyze calendar "Mon,Tue *-*-* 09:38:00 America/New_York" >/dev/null
  systemd-analyze calendar "Mon,Tue *-*-* 10:15:00 America/New_York" >/dev/null

  _clean_legacy_crontab_for_user "${RUN_USER}"

  # 确保运行目录、.env 与日志目录均归属 RUN_USER（避免 sudo bash 安装后服务无权读取 .env）
  sudo chown "${RUN_USER}:${RUN_USER}" "${ENV_FILE}"
  sudo chown -R "${RUN_USER}:${RUN_USER}" "${LOG_DIR}"

  # 1) 周六信号服务与定时器（Persistent=true：重启停机后自动补跑）
  sudo tee /etc/systemd/system/binance-us-etf-signal.service >/dev/null <<EOF
[Unit]
Description=Binance US ETF v2.2 Weekly Signal Generator
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
ExecStart=/bin/bash -lc 'exec "${VENV_DIR}/bin/python" "${SCRIPT_DIR}/live_bot.py" --mode signal >> "${LOG_DIR}/cron_signal.log" 2>&1'
EOF

  sudo tee /etc/systemd/system/binance-us-etf-signal.timer >/dev/null <<EOF
[Unit]
Description=Run Binance US ETF v2.2 Signal every Saturday 09:00 America/New_York

[Timer]
OnCalendar=Sat *-*-* 09:00:00 America/New_York
Persistent=true
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF

  # 2) 周一/周二美股开盘前自动备钱服务与定时器（09:20 主备钱 + 10:05 补跑前再备钱；与执行模式同步 --dry-run / --live）
  sudo tee /etc/systemd/system/binance-us-etf-prepare-cash.service >/dev/null <<EOF
[Unit]
Description=Binance US ETF v2.2 Pre-Open Multi-Stablecoin Cash Preparation (${EXEC_FLAG})
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
ExecStart=/bin/bash -lc 'exec "${VENV_DIR}/bin/python" "${SCRIPT_DIR}/earn_optimizer.py" --mode prepare-cash ${EXEC_FLAG} >> "${LOG_DIR}/cron_prepare_cash.log" 2>&1'
EOF

  sudo tee /etc/systemd/system/binance-us-etf-prepare-cash.timer >/dev/null <<EOF
[Unit]
Description=Run Pre-Open Cash Preparation Mon/Tue 09:20 & 10:05 America/New_York (${EXEC_FLAG})

[Timer]
OnCalendar=Mon,Tue *-*-* 09:20:00 America/New_York
OnCalendar=Mon,Tue *-*-* 10:05:00 America/New_York
Persistent=false
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF

  # 3) 周一/周二执行服务与定时器（09:38 主跑 + 10:15 窗口内自动补跑；周一已完成则后续静默跳过）
  sudo tee /etc/systemd/system/binance-us-etf-execute.service >/dev/null <<EOF
[Unit]
Description=Binance US ETF v2.2 Execution Bot (${EXEC_FLAG})
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
ExecStart=/bin/bash -lc 'exec "${VENV_DIR}/bin/python" "${SCRIPT_DIR}/live_bot.py" --mode execute ${EXEC_FLAG} >> "${LOG_DIR}/cron_execute.log" 2>&1'
EOF

  sudo tee /etc/systemd/system/binance-us-etf-execute.timer >/dev/null <<EOF
[Unit]
Description=Run Binance US ETF v2.2 Execute Mon/Tue 09:38 & 10:15 America/New_York (${EXEC_FLAG})

[Timer]
OnCalendar=Mon,Tue *-*-* 09:38:00 America/New_York
OnCalendar=Mon,Tue *-*-* 10:15:00 America/New_York
Persistent=false
AccuracySec=15s

[Install]
WantedBy=timers.target
EOF

  # 4) 每日闲置多稳定币活期优化服务与定时器（美东 12:15：严格避开 09:30-11:00 美股执行窗口）
  sudo tee /etc/systemd/system/binance-us-etf-earn-optimize.service >/dev/null <<EOF
[Unit]
Description=Binance US ETF v2.2 Daily Multi-Stablecoin Simple Earn Optimizer (${EXEC_FLAG})
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=${RUN_USER}
WorkingDirectory=${PROJECT_DIR}
ExecStart=/bin/bash -lc 'exec "${VENV_DIR}/bin/python" "${SCRIPT_DIR}/earn_optimizer.py" --mode optimize ${EXEC_FLAG} >> "${LOG_DIR}/cron_earn_optimize.log" 2>&1'
EOF

  sudo tee /etc/systemd/system/binance-us-etf-earn-optimize.timer >/dev/null <<EOF
[Unit]
Description=Run Daily Simple Earn Optimizer at 12:15 America/New_York (${EXEC_FLAG})

[Timer]
OnCalendar=*-*-* 12:15:00 America/New_York
Persistent=false
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF

  sudo systemctl daemon-reload
  sudo systemctl enable --now \
    binance-us-etf-signal.timer \
    binance-us-etf-prepare-cash.timer \
    binance-us-etf-execute.timer \
    binance-us-etf-earn-optimize.timer

  echo "  ✅ systemd 美东时区定时任务已生效（signal + prepare-cash + execute + earn-optimize）！下次触发时间预览："
  systemctl list-timers --no-pager 'binance-us-etf-*'
}

if [ "${ACTION}" = "--install-cron" ] || [ "${ACTION}" = "--install-timer" ]; then
  _install_systemd_timers "--dry-run"
elif [ "${ACTION}" = "--enable-live" ]; then
  _install_systemd_timers "--live"
fi

echo ""
echo "========================================================================"
echo "✅ 完成！常用命令："
echo "  1) 安装/重置为安全模拟定时任务：bash binance_us_live/deploy_setup.sh --install-cron"
echo "  2) 确认无误后切换为实盘定时任务：bash binance_us_live/deploy_setup.sh --enable-live"
echo "  3) 查看下次美东精准触发时间：    systemctl list-timers 'binance-us-etf-*'"
echo "========================================================================"
