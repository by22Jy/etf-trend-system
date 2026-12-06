# Crypto 4H Satellite Production Bot — Interface Contract (`SPEC.md`)

Target directory: `/Users/bytedance/.t3/scratch/2026-12-06-https-www-douyin-com-user-9aff179e/crypto-4h-satellite`

## 1. Frozen Strategy Rules (Verified in Satellite Arena 2022–2026)
- Universe: `BTCUSDT`, `ETHUSDT`, `SOLUSDT`, `BNBUSDT` (Binance Spot, **pure long, strictly 1x no leverage**).
- Bar timeframe: **4H closed UTC candles only** (`close_time < now_ms`, NEVER use the currently forming bar).
- Indicators (computed strictly on closed bars `0..T`):
  - `ma120 = close.rolling(120).mean()`
  - `hh42 = high.shift(1).rolling(42).max()`
  - `ll21 = low.shift(1).rolling(21).min()`
  - `atr20 = Wilder ATR(20)` seeded with 20-bar SMA of True Range, then `ewm(alpha=1/20, adjust=False).mean()`.
- Exit (evaluated before entries):
  - Hold symbol `s`: update `peak_close = max(peak_close, close[T])`.
  - Exit if `close[T] < ll21[T]` (`DONCHIAN_21_LOW`) OR `close[T] < peak_close - 3.5 * atr20[T]` (`ATR_TRAILING_STOP`).
- Entry:
  - Flat symbol `s`: enter if `close[T] > hh42[T]` AND `close[T] > ma120[T]`.
  - Target weight per symbol: `25%` of total satellite equity (`USDT free + Simple Earn USDT if any + 4-coin spot market value`), reserving `0.5%` cash buffer for fees/slippage.
  - Scale proportionally if simultaneous entries exceed available USDT cash.
- One-Way Profit Skim (High-Water-Mark Ratchet, **never lowers HWM on losses**):
  - Initial `hwm_usd` initialized from `SKIM_INITIAL_HWM_USD` (default `400.0`) or first observed equity if unset.
  - When `total_equity >= hwm_usd * (1 + SKIM_TRIGGER_PCT)` (default `+30%`):
    - Recommend skimming `(total_equity - hwm_usd) * SKIM_FRACTION` (default `50%`) back to master US ETF account via manual transfer in Binance UI (API has NO transfer permission!).
    - Send highlighted Feishu interactive card with exact recommended USDT amount and CLI command `live_bot.py --mode ack-skim --amount <USD>`.
    - Only when user runs `--mode ack-skim --amount <USD>` does `hwm_usd` reset to `max(current_equity_after_transfer, initial_floor)` and log to `logs/skim_audit.csv`.

## 2. Production Safety Guardrails
1. **Default `--dry-run`**: live orders ONLY sent when `--live` is explicitly passed.
2. **Exclusive file lock**: `common.store.acquire_account_lock()` prevents overlapping runs.
3. **Deterministic `clientOrderId`**: `c4h_<bar_open_ms>_<SYM>_<B|S>` (<= 36 chars, alphanumeric + underscore) so retries never double-buy/double-sell; query existing order by `origClientOrderId` before submitting.
4. **Spread circuit breaker**: skip order & alert if `(ask - bid) / mid > MAX_SPREAD_PCT` (default `0.003` = 0.3%).
5. **IOC Limit execution**: Buy at `ask * (1 + LIMIT_SLIPPAGE_PCT)` (`0.002`), Sell at `bid * (1 - LIMIT_SLIPPAGE_PCT)` (`0.002`), rounded strictly to exchange `tickSize` and `stepSize`, respecting `MIN_NOTIONAL` / `NOTIONAL` filter.
6. **Hard USD caps**: single buy `<= MAX_ORDER_USD` (default `150.0` for 400U account), total buys per cycle `<= MAX_TOTAL_ORDER_USD` (default `500.0`). Sells (exits/stop-loss) are NEVER blocked by buy caps!
7. **Simple Earn optionality**: Binance virtual sub-accounts may not have Simple Earn API enabled. `probe_simple_earn()` must catch permission/unsupported errors gracefully and return `{"supported": False, "reason": ...}` without crashing trading!

## 3. Exact `BinanceSpotClient` Interface (`exchange/binance_spot.py`)
```python
class BinanceApiError(RuntimeError):
    def __init__(self, message: str, status_code: int = 0, code: int | None = None): ...

class BinanceSpotClient:
    def __init__(self, settings: Settings): ...
    def ping(self) -> bool: ...
    def get_server_time_ms(self) -> int: ...
    def get_klines_4h(self, symbol: str, limit: int = 220) -> list[dict]:
        # Returns ONLY CLOSED 4H candles:
        # [{"open_time": int_ms, "close_time": int_ms, "open": float, "high": float, "low": float, "close": float, "volume": float}, ...]
    def get_exchange_filters(self, symbols: list[str]) -> dict[str, dict]:
        # Returns {sym: {"step_size": Decimal, "min_qty": Decimal, "tick_size": Decimal, "min_notional": Decimal, "status": str}}
    def get_book_ticker(self, symbol: str) -> dict:
        # Returns {"symbol": str, "bid": float, "ask": float, "mid": float, "spread_pct": float}
    def get_account_balances(self) -> dict[str, dict[str, float]]:
        # Returns {asset: {"free": float, "locked": float, "total": float}} for non-zero + tracked assets
    def get_order_by_client_id(self, symbol: str, client_order_id: str) -> dict | None:
        # Returns Binance order dict if found, None if order does not exist (code -2013)
    def place_ioc_limit_order(
        self, symbol: str, side: str, quantity: Decimal, price: Decimal, client_order_id: str
    ) -> dict:
        # Sends POST /api/v3/order with type=LIMIT, timeInForce=IOC, newClientOrderId=client_order_id
    def probe_simple_earn_usdt(self) -> dict:
        # Pure read-only probe: {"supported": bool, "product_id": str | None, "apr": float, "position_usdt": float, "reason": str}
    def subscribe_simple_earn_usdt(self, product_id: str, amount: float) -> dict: ...
    def redeem_simple_earn_usdt(self, product_id: str, amount: float) -> dict: ...
```
Also export pure helper functions in `exchange/binance_spot.py`:
- `floor_to_step(value: Decimal, step: Decimal) -> Decimal`
- `round_price_to_tick(price: Decimal, tick: Decimal, side: str) -> Decimal`
- `format_decimal(d: Decimal) -> str`
- `build_client_order_id(bar_open_ms: int, symbol: str, side: str) -> str`
