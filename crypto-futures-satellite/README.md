# H2 · Binance USD-M 4H 趋势卫星

默认运行 **PAPER_ONLY**。模拟盘用实时买卖盘口、标记价格及交易所公布的历史资金费率，不需要 Binance API Key。与现货卫星无共享状态、资金或调度。

## 运行模拟盘

在本目录用 Python 3.10+ 执行：

```sh
bash deploy_setup.sh                 # 优先用 ../.venv；否则建立本地 .venv
../.venv/bin/python live_bot.py       # 如果用本地 venv，改为 .venv/bin/python
../.venv/bin/python live_bot.py --mode paper --force-notify
../.venv/bin/python live_bot.py --mode status
bash deploy_setup.sh --install-timer # Linux systemd；只安装并启用模拟盘
journalctl -u crypto-futures-paper.service -n 50
```

程序每次执行一轮；timer 每 5 分钟执行。`.env` 可配置飞书机器人 webhook 与签名密钥（见 `.env.example`）；三个官方 Feishu/Lark webhook 域名均支持。状态命令只读本地文件。不要删除 `data/`，也不要复制纸盘状态到实盘路径。

## 信号和账本

- 全市场 USDT 永续按 24h 成交额筛选（默认 ≥ 5000 万 USDT，前 20 名），已持仓不受榜单退出影响。仅在新 UTC 4H 已收盘柱上扫描；Donchian 不含信号柱，EMA20 与 Wilder ATR14 用截至该柱的历史行情。
- 10 天突破开仓；5 天反向通道或 Mark Price 触及保护价离场。点差 ≤ 0.25%，不利资金费率 ≤ 0.05%，初始止损距 ≤ 15%。交易评价用实时 bid（多）或 ask（空）做 EMA 确认，模拟成交取对手价并另外计单边 5 bp 滑点和 5 bp 手续费。
- 初始止损距为 `max(2.5 ATR, 4% × entry)`，有利移动 1.5 倍初始距后才允许按 4 ATR 向有利方向追踪，且扣除双边模型成本后必须仍有利润。模拟 Mark Price 只按每次运行采样，无法捕获采样间瞬时触价；实盘另有交易所端保护单。
- 以 `max(0, min(balance, equity, 500))` 为默认风险基数。逐仓动态杠杆默认不超过 8x；单笔/组合/同向风险预算 1.5% / 6% / 4.5%，单笔/组合保证金预算 15% / 40%。以 UTC 当日首次观察的权益为日初权益，跌超 10% 时停止当天开仓并尝试清掉本机器人持仓。止损触发不保证成交价格，费用、资金费率、跳空与故障可能扩大损失。
- 模拟资金费按历史实际结算事件和该事件 Mark Price 计入，而非用 `lastFundingRate` 或虚构固定间隔；因此也支持交易所调整结算频率。账本是标记权益模拟，不模拟逐仓强平、深度或盘口排队。CSV 中 `cash_delta` 仅表示本系统可核实的账本变动（实盘成交不伪造手续费或净盈亏）。
- 权益达到抽水高水位的 130% 时建议抽走超额的 50%，一条未确认建议不会重复生成。模拟盘可用 `--mode ack-skim --amount 75` 模拟抽出；实盘实际手动划转后，用 `--mode ack-skim --amount 75 --i-understand-real-money` 仅登记，不会调用任何划转 API。登记以提醒时权益（若没有提醒则采用最近观测值）减实际金额更新高水位，不向下调；同日登记从当日基线扣除划转额。未配置 webhook 时仍可在 `--mode status` 查看建议。

## 实盘（无自动安装）

先跑模拟盘。实盘要求专用 Binance USD-M 子账户、单向持仓（One-way）和单资产保证金（Single-Asset）。密钥只开合约所需权限、禁提现、限制服务器 IP，不在机器人使用的合约上手动交易，也不要在多台机器上同时运行。实盘账户的 USDT 权益用于熔断和抽水；手动仓不平仓，但仍可能影响账户权益。只有明确需要开通时才运行：

```sh
../.venv/bin/python live_bot.py --mode live --i-understand-real-money
```

每一轮都会对账，只管理可归属到本机器人落盘订单的仓位。实盘先设逐仓与杠杆，市价成交后立即挂 Algo 服务的 `MARK_PRICE STOP_MARKET / closePosition=true`，三次挂单尝试仍无法确认时尝试 `reduceOnly=true` 市价应急退出。止损更换先确认新单再撤旧单；发现缺失时补挂。超时而无法判断订单是否成交时不盲目重发，报警并在下一轮按原订单 ID 查询。交易所不可达时，程序不能保证挂单或平仓成功；遇到未决订单、仓位不匹配或持续报警，请暂停实盘调度，在 Binance 核对仓位、Algo 订单和本地状态后处理。已启用实盘后需要自行安排每 5 分钟巡检，否则追踪/熔断/自愈不会自动运行。

`data/paper_state.json` 与 `data/live_state.json` 严格按 schema、模式隔离，实盘状态另绑定 API Key；换 key 前应停调度并平掉机器人仓位、确认无残留止损，再归档原实盘文件。`data/h2.lock` 在同一部署目录内排他执行；CSV 位于 `logs/paper_trades.csv`、`logs/live_trades.csv` 和 `logs/skim_audit.csv`。建议保留状态目录和日志的受限访问与备份。

## 测试

```sh
python -m unittest discover -s tests -v
```

单测使用本地模拟 API，不需要凭证，也不访问交易所或飞书。
