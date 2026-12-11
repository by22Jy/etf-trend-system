# Binance US ETF 趋势跟踪实盘系统（含多稳定币活期优化器）

面向 **Binance Stocks（`/sapi/v1/equity/*`）** 的美股大类资产 ETF 中长线趋势跟踪全自动交易系统，内置 **多稳定币动态阶梯 Simple Earn 闲置现金优化器**，实现「趋势持仓 + 空仓多稳定币高息停泊 + 开盘前自动备钱」的全链路闭环。

系统默认以 `--dry-run` 安全模拟模式运行，具备 6 道实盘安全护栏、NYSE 节假日历、美东时区原生 `systemd` 调度、飞书交互式卡片告警与 **97 项单元测试**。

---

## 核心特性

- **低频稳健的美股趋势策略**：基于 4 只低相关美股大类资产 ETF（`SPY` / `SMH` / `SCHD` / `GLD`），采用 `MA200 ± 2%` 缓冲带趋势过滤、`4.5 × ATR(20)` 周频移动止损、10 个交易日止损冷却期，以及 **60 日逆波动率配仓 + 月度 5% 偏离动态再平衡**。
- **多稳定币动态活期吃息（`earn_optimizer.py`）**：
  - 统一基于 **现货钱包（`MAIN`）** 闭环运行，与币安 Simple Earn 活期和 0 费率稳定币现货直连，**无需开启高危万向划转权限**。
  - 在白名单稳定币（`USDC` / `USDT` / `RLUSD` / `U` / `USD1`）的阶梯利率区间内做连续最优分配，受单币仓位上限、双向脱锚熔断、盘口点差保护及最小利差/搬运金额门槛约束。
  - 美股开盘前（`prepare-cash`）按「低息优先」原则自动赎回并换回足额 `USDC`，确保买入资金不断档。
- **生产级安全护栏与幂等对账**：
  - 美东常规交易时段（RTH `09:35–11:00 ET`）+ NYSE 休市日历硬锁；
  - 确定性 `clientOrderId` 幂等防重复下单 + 跨计划未决订单启动前全量对账 + 排他文件锁防并发冲突；
  - 仅发 `LIMIT (RTH/DAY)` 限价单，买入/调仓盘口买卖点差超 `0.3%` 熔断，清仓/止损放宽至 `1.5%`（防止极端行情锁死逃生门）；
  - 单笔/单次总买入硬熔断，盈利持仓止损清仓超额时自动分批拆单卖出（最多 6 笔）；
  - 严格基于币安历史成交与公司行动（拆合股）重建真实持仓，现金估值统一合并现货、活期与在途资金，杜绝重复计数。
- **全流程可观测性**：支持飞书交互卡片（兼容 `open.feishu.cn` / `open.larksuite.com` / `open.larkoffice.com`）、企业微信与 Telegram Bot 通知，所有执行与理财操作均追加写入 CSV 审计日志。

---

## 策略与风控参数（冻结版）

### 1. 美股 ETF 趋势策略（`settings.py`）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| 候选标的池 | `SPY` / `SMH` / `SCHD` / `GLD` | 标普 500 / 美国半导体 / 红利低波 / 黄金（避开 QQQ 与场外定投互补） |
| 信号评估频率 | 每周五收盘后 | 由周六美东 `09:00` 定时任务生成 `pending_plan.json` |
| 入场条件 | `Close > MA200 × 1.02` | 突破 200 日均线上沿 2% 缓冲带 |
| 离场条件 | `Close < MA200 × 0.98` 或 `4.5 × ATR(20)` 移动止损 | 满足任一即触发清仓；移动止损仅在周五评估 |
| 止损冷却期 | `10` 个 NYSE 交易日 | 触发 ATR 移动止损后冷却期内不重入 |
| 仓位分配 | `60` 日波动率倒数（Inverse Volatility） | 波动越低权重越高；每月首个评估周五偏离 `> 5%` 触发再平衡 |
| 执行价格与点差保护 | 限价单 `Ask × 1.002` / `Bid × 0.998` | 买入/调仓点差 `> 0.3%` 熔断，止损/清仓放宽至 `1.5%`；买入预留 `0.5%` 资金缓冲 |
| 资金上限 | 单笔 `$1,000` / 单次总额 `$4,000` | 可在 `.env` 按实盘本金调整 |

### 2. 多稳定币动态活期优化器（`earn/`）

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| 白名单与单币上限 | `USDC:100%`, `USDT:60%`, `RLUSD:50%`, `U:35%`, `USD1:25%` | 控制非结算稳定币集中度风险 |
| 双向脱锚熔断 | 换入偏离 `> 0.25%` 拒买；换回偏离 `> 0.30%` 拒割肉并告警 | 防止极端行情下低价割肉或接盘脱锚币 |
| 换汇点差与单笔上限 | 点差上限 `0.15%` / 单笔换汇上限 `$2,000` | 现货 IOC 限价分片执行并轮询到账 |
| 跨币搬运门槛 | 年化利差 `≥ +0.3%` 且金额 `≥ $100` | 防止微弱利差下反复搬运产生磨损 |

---

## 目录结构

```text
etf-trend-system/
├── live_bot.py                 # 美股趋势策略 CLI 入口（signal / execute / earn-sweep）
├── earn_optimizer.py           # 多稳定币 Simple Earn 优化器 CLI 入口（status / optimize / prepare-cash）
├── probe_binance.py            # 纯只读探路体检脚本（连通性、余额、在架规则、实时点差）
├── settings.py                 # 全局运行配置、冻结策略参数与 .env 加载器
├── binance_client.py           # 组合后的币安 REST 客户端门面（兼容入口）
├── market_data.py              # 美股 ETF 复权日线拉取（yfinance 主源 + 腾讯美股前复权备源）
├── notifier.py                 # 消息推送模块（飞书交互卡片 / 企业微信 / Telegram）
├── deploy_setup.sh             # Ubuntu 一键初始化与美东时区 systemd timer 安装脚本
├── .env.example                # 环境变量配置模板
├── requirements.txt            # Python 依赖清单
├── common/                     # 共享底座（live_bot 与 earn_optimizer 唯一真相源）
│   ├── store.py                # 原子 JSON 读写、排他文件锁、审计 CSV 追加
│   ├── wallet.py               # 统一钱包现金估值与到账轮询（零重复计数）
│   └── plan_contract.py        # pending_plan.json 契约校验与备钱金额估算
├── exchange/                   # 模块化币安 REST API 层
│   ├── http_base.py            # 签名、重试、代理、精度对齐与异常定义
│   ├── equity_api.py           # 美股行情、严格历史持仓重建与订单接口
│   └── earn_spot_api.py        # 现货/资金钱包、Simple Earn 申赎与现货 IOC 下单
├── equity/                     # 美股策略执行引擎
│   ├── market_hours.py         # NYSE 节假日历、RTH 窗口锁与冷却期交易日计算
│   ├── reconciler.py           # 状态持久化、审计记录与跨计划未决订单恢复
│   ├── signal_job.py           # 周五指标计算、逆波动率配仓与计划生成
│   └── execute_job.py          # 6 道护栏预检、分片卖出、买入执行与闲置 USDC 归集
├── earn/                       # 多稳定币活期优化引擎
│   ├── planner.py              # 连续阶梯最优分配、边际搬运、低息抽离与加权 APR 核算
│   ├── spot_router.py          # 稳定币现货路由、脱锚校验、CID 对账与钱包桥接
│   └── jobs.py                 # status / optimize / prepare-cash 任务编排与通知
├── backtest/                   # 离线回测与对照实验脚本
│   ├── us_etf_backtest.py      # 美股 ETF 15 年跨市场盲测（SPY/SMH/SCHD/GLD）
│   ├── experiment_midweek_stop.py  # 周中黑天鹅止损保险丝对照实验
│   ├── backtester.py           # 通用回测核心引擎
│   ├── config.py               # 回测策略配置
│   ├── data_loader.py          # 历史数据加载与缓存
│   └── metrics.py              # 绩效指标（CAGR / MaxDD / Calmar / Sharpe）与绘图
└── tests/                      # 97 项离线单元测试套件
    ├── test_live_bot.py
    ├── test_equity_modules.py
    ├── test_earn_optimizer.py
    ├── test_earn_planner.py
    └── test_exchange.py
```

---

## 快速开始

### 1. 环境准备

要求 **Python 3.10+**。

```bash
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
```

### 2. 配置 `.env`

```bash
cp .env.example .env
chmod 600 .env
```

编辑 `.env` 填入真实凭证与风控上限（`.env` 已被 `.gitignore` 忽略，**严禁提交至 Git**）：

> **API Key 最小权限建议**：在币安新建专用 API Key，**务必绑定服务器公网 IP 白名单**，仅勾选「读取」与「现货及杠杆交易（含 SAPI）」，**严禁勾选提现与万向划转权限**。

核心环境变量说明：

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `BINANCE_API_KEY` / `BINANCE_API_SECRET` | — | 币安 API 凭证 |
| `BINANCE_BASE_URL` | `https://api.binance.com` | 币安 REST API 地址 |
| `PROXY_URL` | 空 | 可选 HTTP/SOCKS 代理；海外直连服务器留空 |
| `WEBHOOK_URL` | 空 | 飞书 / 企业微信 / Telegram 推送 Webhook |
| `BINANCE_WALLET_TYPE` | `MAIN` | 交易钱包，强烈推荐 `MAIN`（现货钱包）；亦兼容 `CARD` |
| `MAX_ORDER_USD` / `MAX_TOTAL_ORDER_USD` | `1000` / `4000` | 单笔与单次总买入美元硬上限 |
| `AUTO_EARN_IDLE_USDC` | `true` | 美股执行后是否自动归集闲置 USDC 至活期 |
| `EARN_WHITELIST` / `EARN_COIN_CAPS` | 见 `.env.example` | 多稳定币白名单与单币仓位占比上限 |
| `EARN_MAX_BUY_DEPEG_PCT` / `EARN_MAX_SELL_DEPEG_PCT` | `0.0025` / `0.0030` | 换入/换回稳定币双向脱锚熔断阈值 |
| `EARN_MIN_APR_ADVANTAGE` / `EARN_MIN_MOVE_USD` | `0.015` / `100` | 跨稳定币搬运最小年化利差与最小金额 |

### 3. 只读体检与手动演练

```bash
# 1) 纯只读体检（核对连通性、账户余额、持仓重建、ETF 在架状态与盘口点差）
.venv/bin/python probe_binance.py

# 2) 生成周度交易信号并写入 pending_plan.json（不发交易指令）
.venv/bin/python live_bot.py --mode signal

# 3) 安全模拟执行（默认 --dry-run，演练 6 道护栏与拟发订单，绝不发真实订单）
.venv/bin/python live_bot.py --mode execute --dry-run

# 4) 查看多稳定币活期收益看板（纯只读）
.venv/bin/python earn_optimizer.py --mode status

# 5) 演练多稳定币活期优化与盘前备钱（默认 --dry-run）
.venv/bin/python earn_optimizer.py --mode optimize --dry-run
.venv/bin/python earn_optimizer.py --mode prepare-cash --dry-run
```

> 确认演练无误后，将 `--dry-run` 替换为 `--live` 即可进入真实执行。若只需将现货闲置 `USDC` 单独存入活期，也可运行 `.venv/bin/python live_bot.py --mode earn-sweep --dry-run`。

---

## 生产部署（Ubuntu + systemd）

项目内置 `deploy_setup.sh`，采用 Ubuntu 原生 `systemd timer` 并显式绑定 **`America/New_York` 时区**（自动适配美东夏令时与冬令时，无需人工改 Cron）：

```bash
# 1) 首次部署：安装依赖、初始化 .env 并启用【安全模拟模式】定时任务
bash deploy_setup.sh --install-cron

# 2) 观察盘口与模拟日志确认无误后，一键切换为【实盘模式】定时任务
bash deploy_setup.sh --enable-live
```

### 定时任务调度表

| Systemd Timer | 美东时间（`America/New_York`） | 北京时间（夏令时 / 冬令时） | 执行内容 |
| :--- | :--- | :--- | :--- |
| `binance-us-etf-signal.timer` | 每周六 `09:00`（`Persistent=true`） | 周六 `21:00` / `22:00` | 拉取周五收盘复权日线，生成 `pending_plan.json` 并推送周报 |
| `binance-us-etf-prepare-cash.timer` | 周一、周二 `09:20` & `10:05` | `21:20` & `22:05` / `22:20` & `23:05` | 开盘前按计划自动从低息稳定币赎回/换回足额 `USDC` |
| `binance-us-etf-execute.timer` | 周一、周二 `09:38` & `10:15` | `21:38` & `22:15` / `22:38` & `23:15` | 6 道护栏校验后执行卖/买与闲置归集；周一完成后后续自动跳过（若遇周一美股休市自动顺延至周二） |
| `binance-us-etf-earn-optimize.timer` | 每日 `12:15` | 次日 `00:15` / `01:15` | 避开美股执行窗口，每日优化闲置多稳定币活期阶梯分配 |

### 常用运维命令

```bash
# 查看 4 个定时任务与下次精确触发时间
systemctl list-timers --no-pager 'binance-us-etf-*'

# 查看执行与理财日志
tail -n 80 logs/cron_signal.log
tail -n 80 logs/cron_prepare_cash.log
tail -n 80 logs/cron_execute.log
tail -n 80 logs/cron_earn_optimize.log

# 查看逐笔审计流水
tail -n 30 logs/execution_audit.csv
tail -n 30 logs/earn_audit.csv
```

---

## 测试与离线回测

### 运行单元测试

全部 97 项测试均为离线 Mock 测试，不依赖网络与真实 API 凭证：

```bash
.venv/bin/python -m unittest discover -s tests -v
```

### 运行离线回测（`backtest/`）

```bash
# 美股 ETF 15 年跨市场盲测（数据缓存于 data/us/，图表输出至 output/）
.venv/bin/python backtest/us_etf_backtest.py

# 黑天鹅周中止损保险丝对照实验
.venv/bin/python backtest/experiment_midweek_stop.py
```

---

## 安全与免责声明

- 运行态文件（`.env`、`state.json`、`earn_state.json`、`pending_plan.json`、`logs/`）均已纳入 `.gitignore`，在共享服务器部署时建议将项目目录权限设为 `700`、`.env` 设为 `600`。
- 本项目仅供个人量化研究与自动化执行工具参考，不构成任何投资建议。实盘前请充分理解美股与加密平台规则、点差/滑点及稳定币脱锚风险，先经充分的 `--dry-run` 演练与小资金验证。

## 与 Crypto 4H 卫星共享 USDC 池（方案 4，可选）

美股和 [Crypto 4H 卫星](crypto-4h-satellite/README.md#主账户共享-usdc-池方案-4) 可在同一个币安主账户使用 USDC 与 USDC001 活期池。两边配置同一个 `shared_cash_ledger.json`，卫星的 `SHARED_LOCK_FILE` 指向本项目的 `.live_bot.lock`。初始分账和已到账新充值默认按美股 80% / 卫星 20%；美股扣除卫星预留现金后使用余款，卫星盈利抽水通过降低预留现金自动释放给美股，无需链上交易或账户划转。未启用共享账本时，原有独立子账户 USDT 模式不变。
