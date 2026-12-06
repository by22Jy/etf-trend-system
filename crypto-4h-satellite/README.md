# Crypto 4H Satellite

用币安独立子账户运行 400 USDT 卫星仓：只做现货多头，不加杠杆。先模拟 1–2 天，再开启自动实盘。

| 项目 | 默认规则 |
| --- | --- |
| 初始资金 | 400 USDT；每币目标占权益 25%，预留 0.5% 现金 |
| 币种 | BTCUSDT、ETHUSDT、SOLUSDT、BNBUSDT |
| 入场 | 已收盘的 4 小时 K 线同时突破 MA120（120 根均价）和 HH42（前 42 根最高价） |
| 离场 | 收盘跌破 LL21（前 21 根最低价），或比持仓期峰值收盘价低超过 3.5 × ATR20 |
| 单向抽水 | 权益比上次高水位上涨至少 30% 时，提醒手动划走超出高水位部分的 50%；回撤时不从主仓补钱 |
| 调度 | UTC 00:01 / 04:01 / 08:01 / 12:01 / 16:01 / 20:01；北京时间 08:01 / 12:01 / 16:01 / 20:01 / 次日 00:01 / 04:01。停机错过的场次不补跑 |

## 首次上线：5 步

在 Ubuntu 服务器上用有 `sudo` 权限的普通用户操作。除示例中的 `sudo` 命令外，应用和部署命令都用该用户运行。

1. 上传完整项目到 `~/crypto-4h-satellite`，初始化依赖和 `.env`。这一步不会安装定时器。

   ```bash
   cd ~/crypto-4h-satellite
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

以下命令在 `~/crypto-4h-satellite` 下运行：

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
