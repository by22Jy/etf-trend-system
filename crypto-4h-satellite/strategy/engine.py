"""纯策略计算；不读写账户、文件或网络。"""

from dataclasses import dataclass
from decimal import Decimal

from exchange.binance_spot import floor_to_step
from settings import ASSET_BY_SYMBOL, ATR_STOP_MULT, MAX_SYMBOL_WEIGHT, REBALANCE_DEADBAND, VOL_TARGET_ANNUAL, Settings
from strategy.indicators import BarSnapshot

ZERO = Decimal(0)
ENTRY_REASON = "DONCHIAN_42_HIGH_MA120"
SKIM_STATE_FIELDS = ("skim_hwm_usd", "skim_total_usd", "skim_count")


@dataclass(frozen=True)
class Sell:
    symbol: str
    quantity: Decimal
    reason: str


@dataclass(frozen=True)
class Buy:
    symbol: str
    desired_usd: Decimal
    reason: str


def decimal(value) -> Decimal:
    return Decimal(str(value))


def held(bar: BarSnapshot, balances: dict, filters: dict) -> bool:
    qty = balance(balances, ASSET_BY_SYMBOL[bar.symbol], "total")
    return qty * decimal(bar.close) >= filters[bar.symbol]["min_notional"]


def balance(balances: dict, asset: str, field: str = "free") -> Decimal:
    return decimal(balances.get(asset, {}).get(field, 0))


def holdings_equity(balances: dict, prices: dict) -> Decimal:
    return sum((balance(balances, ASSET_BY_SYMBOL[symbol], "total") * decimal(price)
                for symbol, price in prices.items()), ZERO)


def account_equity(balances: dict, prices: dict, quote_asset: str, earn_usdt=0) -> Decimal:
    return balance(balances, quote_asset, "total") + decimal(earn_usdt) + holdings_equity(balances, prices)


def raw_target_weight(bar: BarSnapshot) -> float:
    return min(MAX_SYMBOL_WEIGHT, VOL_TARGET_ANNUAL / max(bar.vol20d, 1e-12)) * bar.trend_speed


def btc_bar(bars: dict[str, BarSnapshot]) -> BarSnapshot:
    return next(bar for symbol, bar in bars.items() if ASSET_BY_SYMBOL[symbol] == "BTC")


def btc_regime_open(bars: dict[str, BarSnapshot]) -> bool:
    btc = btc_bar(bars)
    return btc.close > btc.ma240


def evaluate_signals(bars: dict[str, BarSnapshot], balances: dict, filters: dict, peak_close: dict,
                     total_equity: Decimal):
    btc_bull = btc_regime_open(bars)
    deadband = decimal(REBALANCE_DEADBAND)
    sells, candidates, peaks = [], [], {}
    for symbol, bar in bars.items():
        target_w = decimal(raw_target_weight(bar))
        if not held(bar, balances, filters):
            if (bar.close > bar.hh42 and bar.close > bar.ma120 and bar.trend_speed > 0
                    and (ASSET_BY_SYMBOL[symbol] == "BTC" or btc_bull)):
                candidates.append(Buy(symbol, total_equity * target_w, ENTRY_REASON))
            continue

        peak = peaks[symbol] = max(peak_close.get(symbol) or bar.close, bar.close)
        asset = ASSET_BY_SYMBOL[symbol]
        free = balance(balances, asset)
        step = filters[symbol]["step_size"]
        if bar.close < bar.ll21:
            reason = "DONCHIAN_21_LOW"
        elif bar.close < peak - ATR_STOP_MULT * bar.atr20:
            reason = "ATR_TRAILING_STOP"
        elif bar.trend_speed == 0:
            reason = "TREND_SPEED_ZERO"
        else:
            if total_equity <= ZERO:
                continue
            close = decimal(bar.close)
            total_qty = balance(balances, asset, "total")
            delta = target_w - total_qty * close / total_equity
            if abs(delta) < deadband:
                continue
            if delta > ZERO:
                candidates.append(Buy(symbol, delta * total_equity, "REBALANCE_ADD"))
                continue
            reason = "REBALANCE_TRIM"
            minimum = filters[symbol]["min_notional"]
            if target_w * total_equity >= minimum:
                trim = floor_to_step(min(free, -delta * total_equity / close), step)
                remainder = (total_qty - trim) * close
                if trim * close >= minimum and (remainder >= minimum or remainder == ZERO):
                    sells.append(Sell(symbol, trim, reason))
                continue
        sells.append(Sell(symbol, floor_to_step(free, step), reason))
    return sells, candidates, peaks


def buy_budgets(candidates: list[Buy], available_usdt: Decimal, settings: Settings) -> dict[str, Decimal]:
    cap = decimal(settings.max_order_usd)
    desired = {buy.symbol: min(buy.desired_usd, cap) for buy in candidates}
    total = sum(desired.values())
    usable = max(ZERO, min(available_usdt * (1 - decimal(settings.cash_reserve_pct)),
                           decimal(settings.max_total_order_usd)))
    if total <= usable:
        return desired
    scale = usable / total
    return {symbol: amount * scale for symbol, amount in desired.items()}


def evaluate_profit_skim(total_equity, state: dict, settings: Settings) -> dict:
    equity = decimal(total_equity)
    initial = decimal(settings.skim_initial_hwm_usd)
    hwm = decimal(state.get("skim_hwm_usd", initial if initial > ZERO else equity))
    threshold = hwm * (1 + decimal(settings.skim_trigger_pct))
    trigger = equity >= threshold and equity > hwm
    amount = (equity - hwm) * decimal(settings.skim_fraction) if trigger else ZERO
    message = ""
    if trigger:
        quote = settings.quote_asset
        message = (f"**单向利润抽水：建议划转 {amount:.2f} {quote}**\n"
                   f"子账户权益 {equity:.2f} {quote}，高水位 {hwm:.2f} {quote}。"
                   "请在 Binance 界面手动划转至主账户用于美股 ETF；机器人不会划转或补仓。\n"
                   f"确认划转后执行 `python live_bot.py --mode ack-skim --amount {amount:.2f}`"
                   "（若实际划转不同，请填实际金额）。")
    return {"hwm_usd": float(hwm), "trigger_equity_usd": float(threshold), "should_skim": trigger,
            "recommended_skim_usd": float(amount), "message": message}


def apply_ack_skim(state: dict, actual_amount_usd, current_equity_usd, settings: Settings) -> dict:
    amount, equity = decimal(actual_amount_usd), decimal(current_equity_usd)
    if not amount.is_finite() or amount <= ZERO:
        raise ValueError("抽水金额必须为有限正数")
    if not equity.is_finite() or equity < ZERO:
        raise ValueError("子账户当前权益无效")
    return {"actual_amount_usd": float(amount), "current_equity_usd": float(equity),
            "previous_hwm_usd": evaluate_profit_skim(equity, state, settings)["hwm_usd"],
            "skim_hwm_usd": float(max(equity, decimal(settings.skim_initial_hwm_usd))),
            "skim_total_usd": float(decimal(state.get("skim_total_usd", 0)) + amount),
            "skim_count": state.get("skim_count", 0) + 1}
