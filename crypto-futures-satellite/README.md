# H2 · Binance USD-M 1H 三榜突破 + 15 秒高频盯盘卫星

默认运行 **PAPER_ONLY**。模拟盘用实时买卖盘口、标记价格及交易所公布的历史资金费率，不需要 Binance API Key。与现货卫星无共享状态、资金或调度。

## 运行模拟盘

在本目录用 Python 3.10+ 执行：

```sh
bash deploy_setup.sh                                            # 优先用 ../.venv；否则建立本地 .venv
../.venv/bin/python live_bot.py                                 # 单轮执行；若用本地 venv 改为 .venv/bin/python
../.venv/bin/python live_bot.py --mode paper --force-notify     # 单轮执行并强制发送飞书汇总
../.venv/bin/python live_bot.py --mode paper --loop --poll-seconds 15  # 15 秒常驻盯盘
../.venv/bin/python live_bot.py --mode status                   # 只读查看本地状态
bash deploy_setup.sh --install-service                          # Linux systemd；只安装并启用模拟盘常驻服务（兼容 --install-timer）
journalctl -u crypto-futures-paper.service -n 50
```

常驻服务每 15 秒执行一轮：无持仓且未到新 1H 柱时仅做轻量报价与熔断检查；有持仓时每 15 秒检查 Mark Price 止损与追踪止损；每到 UTC 整点新 1H 已收盘柱时立即并发扫描 85 币。`.env` 可配置飞书机器人 webhook 与签名密钥（见 `.env.example`）；三个官方 Feishu/Lark webhook 域名均支持。状态命令只读本地文件。不要删除 `data/`，也不要复制纸盘状态到实盘路径。

## 信号和账本

- **三榜选币（85 币）**：全市场 USDT 永续按 24h 成交额 ≥ 500 万 USDT 过滤，取涨幅 Top 25 + 跌幅 Top 25 + 成交额补齐 Top 35（共 85 币，不过滤非 Crypto），已持仓不受榜单退出影响。
- **1H 触发 + 双均线过滤 + 防追高**：仅在每根 UTC 1H 已收盘柱上扫描，并发拉取 `1h (260)`、`4h (100)`、`1d (99)` K 线（6 线程，单币拉取失败只记日志不中断整轮）。
  - 10 天 Donchian 突破（1H 前 240 根，不含当前柱）开仓；5 天反向通道（1H 前 120 根，不含当前柱）或 Mark Price 触及保护价离场。
  - 多单要求 `close` 与 `bid` 均高于 `prior_high_240`、`4H EMA20` 和 `1D EMA50`；空单要求 `close` 与 `ask` 均低于 `prior_low_240`、`4H EMA20` 和 `1D EMA50`。
  - 点差 ≤ 0.25%；防追高要求模拟成交价与 1H 收盘价偏离 ≤ `0.75 × 4H ATR14`；初始止损距 ≤ 15%。
  - **资金费率不做硬拦截**，仅计入候选排序打分 `-direction * funding * 10000 + vol_ratio_1h`。模拟成交取对手价并另外计单边 5 bp 滑点和 5 bp 手续费。
- **止损与追踪**：初始止损距为 `max(2.5 × 4H ATR14, 4% × entry)`，有利移动 1.5 倍初始距后才允许按 `4 × 4H ATR14` 向有利方向追踪，且扣除双边模型成本后必须仍有利润。模拟 Mark Price 按 15 秒轮询采样，无法捕获采样间瞬时触价；实盘另有交易所端保护单。
- **风控与熔断**：以 `max(0, min(balance, equity, 500))` 为默认风险基数。逐仓动态杠杆默认不超过 8x；单笔/组合/同向风险预算 1.5% / 6% / 4.5%，单笔/组合保证金预算 15% / 40%。以 UTC 当日首次观察的权益为日初权益，跌超 10% 时停止当天开仓并尝试清掉本机器人持仓。止损触发不保证成交价格，费用、资金费率、跳空与故障可能扩大损失。
- **资金费与账本**：模拟资金费按历史实际结算事件和该事件 Mark Price 计入，而非用 `lastFundingRate` 或虚构固定间隔；因此也支持交易所调整结算频率。账本是标记权益模拟，不模拟逐仓强平、深度或盘口排队。CSV 中 `cash_delta` 仅表示本系统可核实的账本变动（实盘成交不伪造手续费或净盈亏）。
- **盈利抽水**：权益达到抽水高水位的 130% 时建议抽走超额的 50%，一条未确认建议不会重复生成。模拟盘可用 `--mode ack-skim --amount 75` 模拟抽出；实盘实际手动划转后，用 `--mode ack-skim --amount 75 --i-understand-real-money` 仅登记，不会调用任何划转 API。登记以提醒时权益（若没有提醒则采用最近观测值）减实际金额更新高水位，不向下调；同日登记从当日基线扣除划转额。未配置 webhook 时仍可在 `--mode status` 查看建议。

## 实盘（无自动安装）

先跑模拟盘。实盘要求专用 Binance USD-M 子账户、单向持仓（One-way）和单资产保证金（Single-Asset）。密钥只开合约所需权限、禁提现、限制服务器 IP，不在机器人使用的合约上手动交易，也不要在多台机器上同时运行。实盘账户的 USDT 权益用于熔断和抽水；手动仓不平仓，但仍可能影响账户权益。只有明确需要开通时才运行：

```sh
../.venv/bin/python live_bot.py --mode live --i-understand-real-money --loop --poll-seconds 15
```

每一轮都会对账，只管理可归属到本机器人落盘订单的仓位。实盘先设逐仓与杠杆，市价成交后立即挂 Algo 服务的 `MARK_PRICE STOP_MARKET / closePosition=true`，三次挂单尝试仍无法确认时尝试 `reduceOnly=true` 市价应急退出。止损更换先确认新单再撤旧单；发现缺失时补挂。超时而无法判断订单是否成交时不盲目重发，报警并在下一轮按原订单 ID 查询。交易所不可达时，程序不能保证挂单或平仓成功；遇到未决订单、仓位不匹配或持续报警，请暂停实盘调度，在 Binance 核对仓位、Algo 订单和本地状态后处理。

`data/paper_state.json` 与 `data/live_state.json` 严格按 schema（`futures-1h/v1`）、模式隔离，实盘状态另绑定 API Key；换 key 前应停调度并平掉机器人仓位、确认无残留止损，再归档原实盘文件。`data/h2.lock` 在同一部署目录内排他执行；CSV 位于 `logs/paper_trades.csv`、`logs/live_trades.csv` 和 `logs/skim_audit.csv`。建议保留状态目录和日志的受限访问与备份。

## 测试

```sh
python -m unittest discover -s tests -v
```

单测使用本地模拟 API，不需要凭证，也不访问交易所或飞书。
