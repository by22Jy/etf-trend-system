"""
Binance Stocks 纯只读探路脚本（probe_binance.py）

严格只读（绝不发送任何下单或撤单请求），运行后自动核实 4 件事：
1. API 连通性、服务器时钟偏差、账户权限、资金钱包/现货钱包 USDC 可用余额与当前重建持仓；
2. 调用官方 GET /sapi/v1/equity/market/exchangeInfo，核对 SPY / SMH / SCHD / GLD / SGOV 是否在架、
   是否支持碎股（fractionable）、最小下单金额（minNotional）、数量步长（stepSize）及价格精度规范；
3. 调用官方 GET /sapi/v1/equity/market/quote，打印实时买一/卖一价与买卖点差（%），点差 > 0.2% 标红警告；
4. 明确打印与 2026 最新官方 Binance Stocks API 文档对齐后的精确 Endpoint 路径核对表。

使用方式：
    .venv/bin/python binance_us_live/probe_binance.py
"""

from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Dict, List

import pandas as pd
from tabulate import tabulate

# 确保同目录模块可直接导入
sys.path.insert(0, str(Path(__file__).resolve().parent))

from binance_client import OFFICIAL_ENDPOINTS, BinanceAPIError, BinanceStocksClient
from settings import (
    ENV_FILE,
    PROBE_EXTRA_TICKERS,
    PROBE_SPREAD_WARN_PCT,
    US_LIVE_POOL,
    load_runtime_settings,
)

RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"


def main() -> None:
    settings = load_runtime_settings()
    target_tickers: Dict[str, str] = {
        **{s: str(m["name"]) for s, m in US_LIVE_POOL.items()},
        **PROBE_EXTRA_TICKERS,
    }

    print("=" * 98)
    print(f"{BOLD}{CYAN}🔍 Binance Stocks (美股 ETF) 纯只读探路体检 — probe_binance.py{RESET}")
    print("=" * 98)
    print(f"配置文件: {ENV_FILE} ({'已加载' if ENV_FILE.exists() else '未找到，请先复制 .env.example 为 .env'})")
    print(f"API Base: {settings.base_url} | 代理: {settings.proxy_url or '直连(未配置)'} | 扣款钱包: {settings.wallet_type}")

    # -------------------------------------------------------------------------
    # 核对 4：打印官方精确 Endpoint 路径说明（与常见猜测路径的差异提醒）
    # -------------------------------------------------------------------------
    print(f"\n{BOLD}[核对 4/4] 官方 Binance Stocks REST API 精确路径规范（2026 官方文档已核验）{RESET}")
    print(f"  - 交易规则: {OFFICIAL_ENDPOINTS['exchange_info']}  (注意含 /market/ 前缀，且需携带 X-MBX-APIKEY)")
    print(f"  - 实时报价: {OFFICIAL_ENDPOINTS['quote']}?symbol=SPY  (服务端约 5s 缓存，USD 计价)")
    print(f"  - 下单接口: POST {OFFICIAL_ENDPOINTS['order_place']}  (LIMIT 价格上限 2 位小数，默认 quoteAsset=USDC)")
    print(f"  - 挂单查询: GET  {OFFICIAL_ENDPOINTS['open_orders']}")
    print(f"  - 订单详情: GET  {OFFICIAL_ENDPOINTS['order_detail']}  (支持 orderId 或 clientOrderId)")
    print(f"  - 成交明细: GET  {OFFICIAL_ENDPOINTS['trade_history']}  (当前无单独持仓接口，持仓由成交历史重建)")
    print(f"  - 资金余额: POST {OFFICIAL_ENDPOINTS['funding_wallet']}  (美股默认使用资金钱包 CARD 的 USDC，SELL 必回 CARD)")

    if not settings.has_credentials:
        print(
            f"\n{YELLOW}⚠️ 未检测到有效的 BINANCE_API_KEY / BINANCE_API_SECRET！{RESET}\n"
            f"   请按以下步骤配置后重新运行本脚本：\n"
            f"   1) cp binance_us_live/.env.example binance_us_live/.env\n"
            f"   2) 在 .env 中填入你的币安 API Key / Secret（如在国内网络，请同时填入 PROXY_URL）\n"
            f"   3) 再次运行: .venv/bin/python binance_us_live/probe_binance.py"
        )
        print("=" * 98)
        return

    client = BinanceStocksClient(settings)

    # -------------------------------------------------------------------------
    # 核对 1：连通性、时钟偏差、USDC 余额与当前重建持仓
    # -------------------------------------------------------------------------
    print(f"\n{BOLD}[核对 1/4] 连通性、账户权限、USDC 余额与美股持仓校验{RESET}")
    try:
        server_ms = client.get_server_time()
        local_ms = int(time.time() * 1000)
        drift_ms = local_ms - server_ms
        drift_color = GREEN if abs(drift_ms) < 2000 else RED
        print(f"  ✅ 网络连通正常 | 本机与币安服务器时差: {drift_color}{drift_ms:+d} ms{RESET}")
    except Exception as exc:
        print(f"  {RED}❌ 无法连接币安服务器 ({settings.base_url}): {exc}{RESET}")
        print(f"     {YELLOW}提示：如在国内网络，请在 binance_us_live/.env 中配置 PROXY_URL（例如 http://127.0.0.1:7890）。{RESET}")
        return

    try:
        funding = client.get_funding_usdc_balance()
        print(
            f"  ✅ 资金钱包 (CARD, 美股默认结算钱包) USDC: "
            f"可用 free={BOLD}{funding['free']:.4f}{RESET} | 冻结 locked={funding['locked']:.4f} | 合计={funding['total']:.4f}"
        )
    except Exception as exc:
        print(f"  {RED}❌ 读取资金钱包 USDC 失败: {exc}{RESET}")

    try:
        spot = client.get_spot_usdc_balance()
        print(
            f"  ℹ️  现货钱包 (MAIN, 仅买单可选)       USDC: "
            f"可用 free={spot['free']:.4f} | 冻结 locked={spot['locked']:.4f}"
        )
    except Exception as exc:
        print(f"  {YELLOW}⚠️ 读取现货钱包 USDC 失败（不影响 CARD 交易）: {exc}{RESET}")

    try:
        open_orders = client.get_open_orders()
        print(f"  ✅ 当前未成交美股挂单数: {len(open_orders)} 笔")
        holdings = client.reconstruct_equity_holdings()
        if holdings:
            hold_str = ", ".join(f"{k}: {v:.6f} 股" for k, v in sorted(holdings.items()))
            print(f"  ✅ 由成交历史重建的当前美股持仓: {hold_str}")
        else:
            print("  ✅ 当前美股历史成交重建持仓为空（0 持仓）")
    except BinanceAPIError as exc:
        print(f"  {RED}❌ 查询美股私有接口失败: {exc}{RESET}")
    except Exception as exc:
        print(f"  {RED}❌ 查询美股私有接口异常: {exc}{RESET}")

    # -------------------------------------------------------------------------
    # 核对 2：exchangeInfo 检查目标 ETF 在架状态与交易规则
    # -------------------------------------------------------------------------
    print(f"\n{BOLD}[核对 2/4] exchangeInfo 标的在架与交易规则核查{RESET}")
    rules_map: Dict[str, dict] = {}
    try:
        rules_map = client.get_symbol_rules_map()
        print(f"  ✅ 已拉取全量美股/ETF 列表，共 {len(rules_map)} 只标的")
    except Exception as exc:
        print(f"  {RED}❌ 拉取 exchangeInfo 失败: {exc}{RESET}")
        return

    info_rows: List[dict] = []
    for sym, cn_name in target_tickers.items():
        rule = rules_map.get(sym)
        if not rule:
            info_rows.append(
                {
                    "代码": sym,
                    "名称": cn_name,
                    "在架状态": "❌ 未上架",
                    "可交易方向": "-",
                    "常规碎股": "-",
                    "数量步长(stepSize)": "-",
                    "最小金额(USD)": "-",
                    "价格精度(官方)": "0.01 (2位小数)",
                    "退市计划": "-",
                }
            )
            continue

        tradability = str(rule.get("tradability", "UNKNOWN"))
        status_txt = "✅ 正常" if tradability == "BUY_SELL" else f"⚠️ 受限({tradability})"
        delist = rule.get("delistingTime")
        info_rows.append(
            {
                "代码": sym,
                "名称": cn_name,
                "在架状态": status_txt,
                "可交易方向": tradability,
                "常规碎股": "支持" if rule.get("fractionable") else "不支持",
                "数量步长(stepSize)": str(rule.get("stepSize", "-")),
                "最小金额(USD)": str(rule.get("minNotional", "-")),
                "价格精度(官方)": "0.01 (<=2位小数)",
                "退市计划": str(delist) if delist else "无",
            }
        )
    print(tabulate(pd.DataFrame(info_rows), headers="keys", tablefmt="github", showindex=False))

    # -------------------------------------------------------------------------
    # 核对 3：实时 quote 盘口与点差体检（> 0.2% 标红警告）
    # -------------------------------------------------------------------------
    print(f"\n{BOLD}[核对 3/4] 实时盘口报价与买卖点差体检（警戒线: {PROBE_SPREAD_WARN_PCT*100:.2f}%）{RESET}")
    quote_rows: List[dict] = []
    high_spread_alerts: List[str] = []

    for sym, cn_name in target_tickers.items():
        if sym not in rules_map:
            quote_rows.append(
                {"代码": sym, "名称": cn_name, "买一(Bid)": "-", "卖一(Ask)": "-", "买卖点差": "-", "流动性评级": "未上架"}
            )
            continue
        try:
            q = client.get_quote(sym)
            if not q or not q.get("bidPrice") or not q.get("askPrice"):
                quote_rows.append(
                    {
                        "代码": sym,
                        "名称": cn_name,
                        "买一(Bid)": str((q or {}).get("bidPrice", "-")),
                        "卖一(Ask)": str((q or {}).get("askPrice", "-")),
                        "买卖点差": "-",
                        "流动性评级": "⚠️ 当前无有效盘口(可能休市)",
                    }
                )
                continue

            bid = Decimal(str(q["bidPrice"]))
            ask = Decimal(str(q["askPrice"]))
            mid = (bid + ask) / Decimal("2")
            spread_pct = float((ask - bid) / mid) if mid > 0 else 999.0

            if spread_pct > PROBE_SPREAD_WARN_PCT:
                grade = f"🔴 偏高(>{PROBE_SPREAD_WARN_PCT*100:.1f}%)"
                high_spread_alerts.append(
                    f"{RED}⚠️ [点差警告] {sym} ({cn_name}) 当前点差 {spread_pct*100:.3f}%（Bid={bid}, Ask={ask}），"
                    f"超过 0.2% 警戒线！请确认当前是否为美股常规盘（09:30-16:00 ET）。{RESET}"
                )
            elif spread_pct > 0.001:
                grade = "🟡 正常偏宽"
            else:
                grade = "🟢 优秀"

            quote_rows.append(
                {
                    "代码": sym,
                    "名称": cn_name,
                    "买一(Bid)": f"{bid:.4f}",
                    "卖一(Ask)": f"{ask:.4f}",
                    "买卖点差": f"{spread_pct*100:.3f}%",
                    "流动性评级": grade,
                }
            )
        except Exception as exc:
            quote_rows.append(
                {"代码": sym, "名称": cn_name, "买一(Bid)": "ERR", "卖一(Ask)": "ERR", "买卖点差": "-", "流动性评级": str(exc)[:30]}
            )

    print(tabulate(pd.DataFrame(quote_rows), headers="keys", tablefmt="github", showindex=False))
    for alert in high_spread_alerts:
        print(f"  {alert}")

    print("\n" + "=" * 98)
    print(f"{GREEN}✅ 只读探路完成！未发送任何交易指令。{RESET}")
    print("=" * 98)


if __name__ == "__main__":
    main()
