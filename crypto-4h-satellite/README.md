# Crypto 4H Satellite v2.0

用币安独立子账户运行 400 USDT 卫星仓：只做现货多头，不加杠杆。v2.0 路线 1 用 BTC 40 日均线筛选山寨币的新开仓，再按每币的趋势和波动率控仓。先模拟 1–2 天，再开启自动实盘。

| 项目 | 默认规则 |
| --- | --- |
| 币种与周期 | BTCUSDT、ETHUSDT、SOLUSDT、BNBUSDT；只用已收盘的 4 小时 K 线，每币至少 245 根 |
| 入场 | 收盘同时高于 MA120（20 日）和 HH42（前 42 根最高价），趋势分非零；新开山寨仓还要求 BTC 收盘高于 MA240（40 日），BTC 自身不受此门控 |
| 三速趋势 | 收盘每高于一条均线得 1 分：MA60 / MA120 / MA240（10 / 20 / 40 日）；分数除以 3 得到趋势系数 |
| 波动率控仓 | 单币目标权重 = `min(25%, 15% / 20 日年化波动率) × 趋势系数`；零波动时用 `25% × 趋势系数` |
| 调仓死区 | 当前与目标权重相差不到 **5 个百分点**不动；达到 5 个百分点才加减仓。BTC 门控不强制平掉已持有的山寨仓，也不阻止其按规则调仓 |
| 全清 | 收盘跌破 LL21（前 21 根最低价）或峰值收盘价减 `3.5 × ATR20`，或趋势分归零，卖出可用仓位；减仓目标低于最小下单额时也尝试清仓 |
| 买入额度 | 权益含现货 USDT 总额、Earn USDT 及四币估值；默认预留 0.5% 可用现金，单币/单轮买入上限 150/500 USDT。现金不足时按各币期望额等比例缩减，宽点差候选不占额度 |
| 单向抽水 | 权益比抽水高水位上涨至少 30% 时，提醒手动划走超出高水位部分的 50%；回撤时不从主仓补钱 |
| 调度 | UTC 00:01 / 04:01 / 08:01 / 12:01 / 16:01 / 20:01；北京时间 08:01 / 12:01 / 16:01 / 20:01 / 次日 00:01 / 04:01。停机错过的场次不补跑 |

每轮先卖后买：卖出后刷新余额，必要时赎回 Simple Earn，再买入；之后评估抽水，按配置申购闲置 USDT。策略细节见 [SPEC.md](SPEC.md)。

## 首次上线：5 步

在 Ubuntu 服务器上用有 `sudo` 权限的普通用户操作。除示例中的 `sudo` 命令外，应用和部署命令都用该用户运行。

1. 进入服务器上的项目目录：独立部署用 `~/crypto-4h-satellite`，作为 ETF 项目子目录则用 `~/etf-trend-system/crypto-4h-satellite`。运行以下命令初始化依赖和本项目的 `.env`，不会安装定时器。

   ```bash
   ./deploy_setup.sh
   ```

2. 编辑 `.env`，填写**子账户**的 `BINANCE_API_KEY` 和 `BINANCE_API_SECRET`。只勾选读取和「现货及杠杆交易」权限，禁止提现、划转和合约；程序只下现货单，不用杠杆。需要飞书抽水提醒时填 `WEBHOOK_URL`。如果初始化报币安连通性错误，在 `.env` 配好 `PROXY_URL` 后重跑 `./deploy_setup.sh`。`.env` 不入库。
3. 运行只读探测，核对余额和 Simple Earn 支持情况。未确认支持时保持 `ENABLE_SIMPLE_EARN=false`。

   ```bash
   .venv/bin/python probe_crypto.py
   ```

4. 先手动跑一次模拟，再开模拟定时器。看 1–2 天的日志，确认每次准时运行、账户正确、无异常，再开实盘。

   ```bash
   .venv/bin/python live_bot.py --mode run --dry-run
   ./deploy_setup.sh --install-cron
   ```

5. 开启实盘。脚本会检查凭证非空并显示实盘提示；下一次定时触发即可真实下单。

   ```bash
   ./deploy_setup.sh --enable-live
   ```

## 日常运维

以下命令在实际部署的 `crypto-4h-satellite` 目录下运行。`status` 会显示 BTC 40 日门控、每币当前和目标权重、趋势分、波动率、距突破/止损线的百分比，以及抽水进度。目标权重是模型值，不代表本轮一定会下单。

```bash
.venv/bin/python live_bot.py --mode status                 # 账户和策略状态
systemctl list-timers --all crypto-4h-satellite.timer       # 下次运行时间
systemctl status crypto-4h-satellite.timer                 # 定时器状态
sudo journalctl -u crypto-4h-satellite.service -n 100 --no-pager  # 最近日志
sudo systemctl stop crypto-4h-satellite.timer             # 暂停后续触发，不中断已开始的执行
```

要恢复模拟，运行 `./deploy_setup.sh --install-cron`。只有本项目的 `.service` 和 `.timer` 会被安装；每次运行上限为 384 MiB 内存、半个 CPU 核。超过内存上限可能终止本服务，这不是整台服务器不会 OOM 的保证。

**收到抽水提醒：** 在币安界面从卫星子账户手动划转 USDT 到美股主仓账户。确认到账后，按实际划转额运行下列命令（示例为 60 USDT），登记新高水位。命令不负责划转，流水记在 `logs/skim_audit.csv`。

```bash
.venv/bin/python live_bot.py --mode ack-skim --amount 60
```

## 离线测试

运行 `.venv/bin/python -m unittest discover -s tests -v`，不会连币安。真实行情对照需要在测试环境安装 `pandas`、`pyarrow`，并设置 `CRYPTO_4H_PARQUET_DIR` 指向含 `BTCUSDT.parquet` 和 `SOLUSDT.parquet` 的目录；缺少数据或测试依赖只会跳过这一项，实盘无需安装它们。
