#!/usr/bin/env bash
# =============================================================================
# Binance US ETF v2.0 — Ubuntu 服务器一键初始化与定时任务安装脚本
# 用法（在项目根目录执行）：
#   bash binance_us_live/deploy_setup.sh              # 仅安装依赖 + 生成 .env
#   bash binance_us_live/deploy_setup.sh --install-cron  # 安装安全模拟模式(--dry-run)定时任务
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${PROJECT_DIR}/.venv"
ENV_FILE="${SCRIPT_DIR}/.env"
CRON_LOG_DIR="${SCRIPT_DIR}/logs"

echo "========================================================================"
echo "  Binance US ETF v2.0 — 服务器部署初始化"
echo "  项目目录: ${PROJECT_DIR}"
echo "========================================================================"

# 1. 基础系统包检查（Ubuntu / Debian）
if command -v apt-get >/dev/null 2>&1; then
  echo "[1/4] 检查并安装系统基础包 (python3-venv, tzdata, curl)..."
  sudo apt-get update -qq
  sudo apt-get install -y -qq python3 python3-venv python3-pip tzdata curl >/dev/null
fi

# 2. 验证服务器到币安 API 连通性
echo "[2/4] 验证服务器直连 api.binance.com..."
HTTP_CODE="$(curl -s -m 8 -o /dev/null -w '%{http_code}' https://api.binance.com/api/v3/time || echo '000')"
if [ "${HTTP_CODE}" != "200" ]; then
  echo "❌ 警告：api.binance.com 返回 HTTP=${HTTP_CODE}（非 200），请确认服务器所在地区未被限制！"
  exit 1
fi
echo "  ✅ 币安 API 直连正常 (HTTP=200)"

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
mkdir -p "${CRON_LOG_DIR}"
if [ ! -f "${ENV_FILE}" ]; then
  cp "${SCRIPT_DIR}/.env.example" "${ENV_FILE}"
  chmod 600 "${ENV_FILE}"
  echo "  ✅ 已生成 ${ENV_FILE}（权限已锁定为 600，仅当前用户可读）"
else
  chmod 600 "${ENV_FILE}"
  echo "  ℹ️  ${ENV_FILE} 已存在（保持原样未覆盖）"
fi

# 可选：安装自动适配美东夏/冬令时的 crontab（默认强锁 --dry-run，绝不自动开实盘！）
if [ "${1:-}" = "--install-cron" ]; then
  echo ""
  echo "[安装定时任务] 正在写入自动适配美东夏/冬令时的 crontab（安全 --dry-run 模式）..."
  MARKER_BEGIN="# >>> BINANCE_US_ETF_V2_BEGIN >>>"
  MARKER_END="# <<< BINANCE_US_ETF_V2_END <<<"

  EXISTING_CRON="$(crontab -l 2>/dev/null || true)"
  CLEANED_CRON="$(printf '%s\n' "${EXISTING_CRON}" | awk "/${MARKER_BEGIN}/{flag=1;next}/${MARKER_END}/{flag=0;next}!flag")"

  NEW_BLOCK=$(cat <<EOF
${MARKER_BEGIN}
CRON_TZ=America/New_York
# 每周六美东 09:00（周五美股收盘且第三方复权日线完全落盘后）生成下周一计划并推送通知
0 9 * * 6 cd ${PROJECT_DIR} && ${VENV_DIR}/bin/python ${SCRIPT_DIR}/live_bot.py --mode signal >> ${CRON_LOG_DIR}/cron_signal.log 2>&1
# 每周一/周二美东 09:38（常规盘开盘 8 分钟后；周一休市自动顺延周二，正常周二会被幂等锁跳过）
# ⚠️ 默认使用 --dry-run 安全模拟！确认演练无误后，手动用 crontab -e 改为 --live
38 9 * * 1,2 cd ${PROJECT_DIR} && ${VENV_DIR}/bin/python ${SCRIPT_DIR}/live_bot.py --mode execute --dry-run >> ${CRON_LOG_DIR}/cron_execute.log 2>&1
${MARKER_END}
EOF
)

  printf '%s\n%s\n' "${CLEANED_CRON}" "${NEW_BLOCK}" | sed '/^[[:space:]]*$/N;/^\n$/D' | crontab -
  echo "  ✅ crontab 已安装！当前定时任务："
  crontab -l
fi

echo ""
echo "========================================================================"
echo "✅ 部署初始化完成！接下来请按顺序操作："
echo "  1) 编辑密钥与通知：nano ${ENV_FILE}"
echo "  2) 跑只读探路体检：${VENV_DIR}/bin/python ${SCRIPT_DIR}/probe_binance.py"
echo "  3) 确认无误后安装定时任务：bash ${SCRIPT_DIR}/deploy_setup.sh --install-cron"
echo "========================================================================"
