"""纯策略计算；不读写账户、文件或网络。"""

from dataclasses import dataclass
from decimal import Decimal

from exchange.binance_spot import floor_to_step
from settings import ASSET_BY_SYMBOL, ATR_STOP_MULT, Settings
from strategy.indicators import BarSnapshot

ZERO = Decimal(0)
SKIM_STATE_FIELDS = ("skim_hwm_usd", "skim_total_usd", "skim_count")


@dataclass(frozen=True)
class Sell:
    symbol: str
    quantity: Decimal
    reason: str


def decimal(value) -> Decimal:
    return Decimal(str(value))


def held(bar: BarSnapshot, balances: dict, filters: dict) -> bool:
    qty = balance(balances, ASSET_BY_SYMBOL[bar.symbol], "total")
    return qty * decimal(bar.close) >= filters[bar.symbol]["min_notional"]


def balance(balances: dict, asset: str, field: str = "free") -> Decimal:
    return decimal(balances.get(asset, {}).get(field, 0))


def account_equity(balances: dict, prices: dict, quote_asset: str, earn_usdt=0) -> Decimal:
    return balance(balances, quote_asset, "total") + decimal(earn_usdt) + sum(
        balance(balances, ASSET_BY_SYMBOL[symbol], "total") * decimal(price)
        for symbol, price in prices.items()
    )


def evaluate_signals(bars: dict[str, BarSnapshot], balances: dict, filters: dict, peak_close: dict):
    sells, candidates, peaks = [], [], {}
    for symbol, bar in bars.items():
        if not held(bar, balances, filters):
            if bar.close > bar.hh42 and bar.close > bar.ma120:
                candidates.append(symbol)
            continue

        peak = peaks[symbol] = max(peak_close.get(symbol) or bar.close, bar.close)
        if bar.close < bar.ll21:
            reason = "DONCHIAN_21_LOW"
        elif bar.close < peak - ATR_STOP_MULT * bar.atr20:
            reason = "ATR_TRAILING_STOP"
        else:
            continue
        quantity = floor_to_step(balance(balances, ASSET_BY_SYMBOL[symbol]), filters[symbol]["step_size"])
        sells.append(Sell(symbol, quantity, reason))
    return sells, candidates, peaks


def buy_budgets(candidates: list[str], total_equity: Decimal, available_usdt: Decimal, settings: Settings):
    if not candidates:
        return {}
    per_symbol = min(total_equity / 4, decimal(settings.max_order_usd))
    available = min(available_usdt * (1 - decimal(settings.cash_reserve_pct)),
                    decimal(settings.max_total_order_usd))
    budget = max(ZERO, min(per_symbol, available / len(candidates)))
    return dict.fromkeys(candidates, budget)


def evaluate_profit_skim(total_equity, state: dict, settings: Settings) -> dict:
    equity = decimal(total_equity)
    initial = decimal(settings.skim_initial_hwm_usd)
    hwm = decimal(state.get("skim_hwm_usd", initial if initial > ZERO else equity))
    threshold = hwm * (1 + decimal(settings.skim_trigger_pct))
    trigger = equity >= threshold and equity > hwm
    amount = (equity - hwm) * decimal(settings.skim_fraction) if trigger else ZERO
    message = ""
    if trigger:
        message = (f"**单向利润抽水：建议划转 {amount:.2f} USDT**\n"
                   f"子账户权益 {equity:.2f} USDT，高水位 {hwm:.2f} USDT。"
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
