"""
Binance Stocks 纯只读探路脚本（probe_binance.py，v2.2 加固版）

严格只读（绝不发送任何下单或撤单请求），核实：
1. API 连通性、时钟偏差、资金钱包 CARD 可用/冻结/在途 USDC、严格持仓重建与未成交挂单；
2. exchangeInfo 核对 SPY / SMH / SCHD / GLD / SGOV 在架状态与交易规则；
3. quote 实时买一/卖一报价与买卖点差（>0.2% 标红警告）；
4. 任意必检项失败时返回非零退出码（exit 1），不再误报成功。
"""

from __future__ import annotations

import sys
import time
from decimal import Decimal
from pathlib import Path
from typing import Dict, List

import pandas as pd
from tabulate import tabulate

sys.path.insert(0, str(Path(__file__).resolve().parent))

from binance_client import (
    OFFICIAL_ENDPOINTS,
    BinanceAPIError,
    BinanceStocksClient,
    HoldingsReconstructionError,
)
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
    try:
        settings = load_runtime_settings()
    except Exception as exc:
        print(f"{RED}❌ 配置加载失败: {exc}{RESET}")
        sys.exit(1)

    target_tickers: Dict[str, str] = {
        **{s: str(m["name"]) for s, m in US_LIVE_POOL.items()},
        **PROBE_EXTRA_TICKERS,
    }
    failures: List[str] = []

    print("=" * 98)
    print(f"{BOLD}{CYAN}🔍 Binance Stocks (美股 ETF) 纯只读探路体检 — probe_binance.py (v2.2){RESET}")
    print("=" * 98)
    print(f"配置文件: {ENV_FILE} ({'已加载' if ENV_FILE.exists() else '未找到'})")
    print(f"API Base: {settings.base_url} | 代理: {settings.proxy_url or '直连'} | 闭环钱包: {settings.wallet_type}")

    print(f"\n{BOLD}[核对 4/4] 官方 Binance Stocks REST API 精确路径规范{RESET}")
    print(f"  - 交易规则: {OFFICIAL_ENDPOINTS['exchange_info']}")
    print(f"  - 实时报价: {OFFICIAL_ENDPOINTS['quote']}?symbol=SPY")
    print(f"  - 限价下单: POST {OFFICIAL_ENDPOINTS['order_place']}  (LIMIT 价格<=2位小数, quoteAsset=USDC)")
    print(f"  - 挂单/详情: GET {OFFICIAL_ENDPOINTS['open_orders']} | {OFFICIAL_ENDPOINTS['order_detail']}")
    print(f"  - 持仓重建: {OFFICIAL_ENDPOINTS['trade_history']} + {OFFICIAL_ENDPOINTS['corp_action_history']} + {OFFICIAL_ENDPOINTS['tokenized_history']}")
    print(f"  - 资金余额: POST {OFFICIAL_ENDPOINTS['funding_wallet']} (CARD)")

    if not settings.has_credentials:
        print(f"\n{YELLOW}⚠️ 未检测到有效的 BINANCE_API_KEY / BINANCE_API_SECRET，请先配置 binance_us_live/.env！{RESET}")
        sys.exit(1)

    client = BinanceStocksClient(settings)

    print(f"\n{BOLD}[核对 1/4] 连通性、账户权限、USDC 余额与美股持仓校验{RESET}")
    try:
        server_ms = client.get_server_time()
        drift_ms = int(time.time() * 1000) - server_ms
        drift_color = GREEN if abs(drift_ms) < 2000 else RED
        print(f"  ✅ 网络连通正常 | 本机与币安服务器时差: {drift_color}{drift_ms:+d} ms{RESET}")
    except Exception as exc:
        print(f"  {RED}❌ 无法连接币安服务器 ({settings.base_url}): {exc}{RESET}")
        sys.exit(1)

    try:
        funding = client.get_funding_usdc_balance()
        print(
            f"  ✅ 资金钱包 (CARD) USDC: 可用 free={BOLD}{funding['free']:.4f}{RESET} | "
            f"locked={funding['locked']:.4f} | freeze={funding['freeze']:.4f} | 总计={funding['total']:.4f}"
        )
    except Exception as exc:
        print(f"  {RED}❌ 读取资金钱包 USDC 失败: {exc}{RESET}")
        failures.append(f"资金钱包读取失败: {exc}")

    try:
        spot = client.get_spot_usdc_balance()
        print(f"  ℹ️  现货钱包 (MAIN) USDC: free={spot['free']:.4f} | locked={spot['locked']:.4f}")
    except Exception as exc:
        print(f"  {YELLOW}⚠️ 读取现货钱包 USDC 失败（不影响 CARD 交易）: {exc}{RESET}")

    try:
        earn_pos = client.get_simple_earn_usdc_position()
        earn_prod = client.get_simple_earn_usdc_product()
        print(
            f"  ✅ 活期理财 (Simple Earn {earn_prod['product_id']}) USDC: 持仓={BOLD}{earn_pos['total_amount']:.4f}{RESET} | "
            f"实时年化={earn_prod['base_apr']*100:.2f}% + 阶梯加息 {earn_prod['tier_apr']*100:.2f}% = "
            f"{GREEN}{earn_prod['total_top_apr']*100:.2f}%{RESET} | 可申购={earn_prod['can_purchase']}"
        )
    except Exception as exc:
        print(f"  {YELLOW}⚠️ 读取活期理财 USDC 失败: {exc}{RESET}")

    try:
        open_orders = client.get_open_orders()
        print(f"  ✅ 当前未成交美股挂单数: {len(open_orders)} 笔")
        detailed = client.reconstruct_equity_positions_detailed(target_symbols=list(target_tickers.keys()))
        if detailed:
            hold_str = ", ".join(
                f"{k}: {v['shares']:.6f}股 (建仓日 {v.get('buy_date_et') or '-'})"
                for k, v in sorted(detailed.items())
            )
            print(f"  ✅ 严格历史重建持仓: {hold_str}")
        else:
            print("  ✅ 严格历史重建持仓为空（0 持仓）")
    except (BinanceAPIError, HoldingsReconstructionError) as exc:
        print(f"  {RED}❌ 私有接口/持仓重建核验失败: {exc}{RESET}")
        failures.append(f"持仓重建失败: {exc}")
    except Exception as exc:
        print(f"  {RED}❌ 查询私有接口异常: {exc}{RESET}")
        failures.append(f"私有接口异常: {exc}")

    print(f"\n{BOLD}[核对 2/4] exchangeInfo 标的在架与交易规则核查{RESET}")
    try:
        rules_map = client.get_symbol_rules_map()
        print(f"  ✅ 已拉取全量美股/ETF 列表，共 {len(rules_map)} 只标的")
    except Exception as exc:
        print(f"  {RED}❌ 拉取 exchangeInfo 失败: {exc}{RESET}")
        sys.exit(1)

    info_rows: List[dict] = []
    for sym, cn_name in target_tickers.items():
        rule = rules_map.get(sym)
        if not rule:
            info_rows.append(
                {
                    "代码": sym, "名称": cn_name, "在架状态": "❌ 未上架", "可交易方向": "-",
                    "常规碎股": "-", "数量步长(stepSize)": "-", "最小金额(USD)": "-",
                    "价格精度(官方)": "0.01 (<=2位小数)", "退市计划": "-",
                }
            )
            if sym in US_LIVE_POOL:
                failures.append(f"主池标的 {sym} 未上架")
            continue
        tradability = str(rule.get("tradability", "UNKNOWN"))
        status_txt = "✅ 正常" if tradability == "BUY_SELL" else f"⚠️ 受限({tradability})"
        info_rows.append(
            {
                "代码": sym, "名称": cn_name, "在架状态": status_txt, "可交易方向": tradability,
                "常规碎股": "支持" if rule.get("fractionable") else "不支持",
                "数量步长(stepSize)": str(rule.get("stepSize", "-")),
                "最小金额(USD)": str(rule.get("minNotional", "-")),
                "价格精度(官方)": "0.01 (<=2位小数)",
                "退市计划": str(rule.get("delistingTime") or "无"),
            }
        )
    print(tabulate(pd.DataFrame(info_rows), headers="keys", tablefmt="github", showindex=False))

    print(f"\n{BOLD}[核对 3/4] 实时盘口报价与买卖点差体检（警戒线: {PROBE_SPREAD_WARN_PCT*100:.2f}%）{RESET}")
    quote_rows: List[dict] = []
    high_spread_alerts: List[str] = []
    for sym, cn_name in target_tickers.items():
        if sym not in rules_map:
            quote_rows.append({"代码": sym, "名称": cn_name, "买一(Bid)": "-", "卖一(Ask)": "-", "买卖点差": "-", "流动性评级": "未上架"})
            continue
        try:
            q = client.get_quote(sym)
            if not q or q.get("bidPrice") in (None, "") or q.get("askPrice") in (None, ""):
                quote_rows.append({"代码": sym, "名称": cn_name, "买一(Bid)": "-", "卖一(Ask)": "-", "买卖点差": "-", "流动性评级": "❌ 无有效盘口"})
                if sym in US_LIVE_POOL:
                    failures.append(f"{sym} 报价为空")
                continue
            bid = Decimal(str(q["bidPrice"]))
            ask = Decimal(str(q["askPrice"]))
            if bid <= 0 or ask <= 0 or ask < bid:
                quote_rows.append({"代码": sym, "名称": cn_name, "买一(Bid)": f"{bid:.4f}", "卖一(Ask)": f"{ask:.4f}", "买卖点差": "异常", "流动性评级": "❌ 非正/倒挂盘口"})
                if sym in US_LIVE_POOL:
                    failures.append(f"{sym} 盘口异常(Bid={bid}, Ask={ask})")
                continue
            mid = (bid + ask) / Decimal("2")
            spread_pct = float((ask - bid) / mid)
            if spread_pct > PROBE_SPREAD_WARN_PCT:
                grade = f"🔴 偏高(>{PROBE_SPREAD_WARN_PCT*100:.1f}%)"
                high_spread_alerts.append(
                    f"{RED}⚠️ [点差警告] {sym} ({cn_name}) 当前点差 {spread_pct*100:.3f}% (Bid={bid}, Ask={ask})，超 0.2% 警戒线！{RESET}"
                )
            elif spread_pct > 0.001:
                grade = "🟡 正常偏宽"
            else:
                grade = "🟢 优秀"
            quote_rows.append({"代码": sym, "名称": cn_name, "买一(Bid)": f"{bid:.4f}", "卖一(Ask)": f"{ask:.4f}", "买卖点差": f"{spread_pct*100:.3f}%", "流动性评级": grade})
        except Exception as exc:
            quote_rows.append({"代码": sym, "名称": cn_name, "买一(Bid)": "ERR", "卖一(Ask)": "ERR", "买卖点差": "-", "流动性评级": str(exc)[:30]})
            if sym in US_LIVE_POOL:
                failures.append(f"{sym} 报价查询失败: {exc}")

    print(tabulate(pd.DataFrame(quote_rows), headers="keys", tablefmt="github", showindex=False))
    for alert in high_spread_alerts:
        print(f"  {alert}")

    print("\n" + "=" * 98)
    if failures:
        print(f"{RED}❌ 探路体检存在 {len(failures)} 项必检失败：{'; '.join(failures)}{RESET}")
        print("=" * 98)
        sys.exit(1)
    print(f"{GREEN}✅ 只读探路全部必检项通过！未发送任何交易指令。{RESET}")
    print("=" * 98)


if __name__ == "__main__":
    main()
