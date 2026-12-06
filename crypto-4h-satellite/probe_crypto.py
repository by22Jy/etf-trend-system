"""只读币安现货体检：python probe_crypto.py。"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sys

from exchange.binance_spot import BinanceApiError, BinanceSpotClient, format_decimal
from settings import load_settings


def main() -> int:
    settings = load_settings()
    client = BinanceSpotClient(settings)
    try:
        client.ping()
        client.get_server_time_ms()
        print(f"Ping 正常；服务器时间偏移 {client.time_offset_ms:+d} ms")

        print("\n最新已收盘 4H K 线：")
        beijing = timezone(timedelta(hours=8))
        for symbol in settings.symbols:
            bars = client.get_klines_4h(symbol, limit=1)
            if not bars:
                raise BinanceApiError(f"{symbol}: 未返回已收盘 K 线")
            last = bars[-1]
            closed = datetime.fromtimestamp(last["close_time"] / 1000, tz=timezone.utc)
            print(f"  {symbol}: {closed.isoformat(timespec='milliseconds')} UTC / "
                  f"{closed.astimezone(beijing).isoformat(timespec='milliseconds')} 北京时间；收盘价 {last['close']}")

        quote = settings.quote_asset
        budget = Decimal(400) / len(settings.symbols)
        print(f"\n交易规则（示例预算 400 {quote}，单币名义预算 {budget:g} {quote}）：")
        filters = client.get_exchange_filters(list(settings.symbols))
        for symbol in settings.symbols:
            rule = filters[symbol]
            check = "达标" if budget >= rule["min_notional"] else "不足"
            print(f"  {symbol}: {rule['status']}；stepSize={format_decimal(rule['step_size'])}，"
                  f"minQty={format_decimal(rule['min_qty'])}，tickSize={format_decimal(rule['tick_size'])}，"
                  f"minNotional={format_decimal(rule['min_notional'])} {quote}（{check}）")

        print(f"\n实时盘口（MAX_SPREAD_PCT={settings.max_spread_pct:.3%}）：")
        for symbol in settings.symbols:
            book = client.get_book_ticker(symbol)
            check = "超限" if book["spread_pct"] > settings.max_spread_pct else "正常"
            print(f"  {symbol}: bid={book['bid']}，ask={book['ask']}，spread={book['spread_pct']:.4%}（{check}）")

        if not (settings.api_key and settings.api_secret):
            print("\n未同时配置 BINANCE_API_KEY / BINANCE_API_SECRET，仅完成公共行情体检。")
            return 0

        print("\n现货余额：")
        for asset, balance in client.get_account_balances().items():
            print(f"  {asset}: 可用 {balance['free']}，锁定 {balance['locked']}，合计 {balance['total']}")

        earn = client.probe_simple_earn(quote)
        if earn["supported"]:
            print(f"\nSimple Earn {quote} 活期：支持；产品 {earn['product_id']}，"
                  f"APR {earn['apr']:.4%}，持仓 {earn['position_usdt']} {quote}")
        else:
            print(f"\nSimple Earn {quote} 活期：不支持或无法访问；{earn['reason']}")
    except BinanceApiError as exc:
        code = f" (code={exc.code})" if exc.code is not None else ""
        print(f"体检失败：{exc}{code}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
