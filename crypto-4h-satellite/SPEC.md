# Crypto 4H Satellite v2.0 — Strategy and Interface Contract

Run from `~/crypto-4h-satellite` or `~/etf-trend-system/crypto-4h-satellite` on the server. The strategy trades BTC, ETH, SOL and BNB on Binance spot, long only and without leverage. The default quote is USDT (standalone subaccount); `QUOTE_ASSET=USDC` selects the corresponding USDC pairs. Section 4 defines the optional shared-account overrides to the standalone rules below.

## 1. Frozen Strategy Rules — Route 1

Use only closed UTC 4H candles (`close_time < now_ms`). Fetch up to 800 candles per symbol and require at least 245 closed candles. Runtime indicators use the Python standard library; the pandas expressions below define the reference calculation.

| Indicator | Formula |
| --- | --- |
| MA60 / MA120 / MA240 | `close.rolling(n).mean()` for 10 / 20 / 40 days |
| BTC 40-day gate | `BTC.close > BTC.ma240` (strict) |
| Three-speed trend | Count how many MAs are strictly below the close, then divide by 3 |
| `vol20d` | `close.pct_change().rolling(120).std(ddof=1) * sqrt(6 * 365.25)` |
| HH42 / LL21 | `high.shift(1).rolling(42).max()` / `low.shift(1).rolling(21).min()`; neither uses the current candle's high or low |
| ATR20 | Wilder RMA of true range, seeded with a 20-bar SMA, then `ewm(alpha=1/20, adjust=False).mean()` |

**Position sizing.** Total equity is spot USDT total (free and locked), Simple Earn USDT when available, and the four spot holdings marked at close. A symbol's target weight is `min(25%, 15% / max(vol20d, 1e-12)) × trend_speed`. At zero volatility the base weight is 25%.

- **Open:** A symbol is flat if its total position value is below `min_notional`. Open if the close is above both MA120 and HH42 and trend speed is positive (`DONCHIAN_42_HIGH_MA120`). Altcoins also require the BTC gate to be open; BTC itself does not. Desired buy = target weight × equity.
- **Exit:** Update the held position's peak close first. Sell all tradable free quantity on the first match: close below LL21 (`DONCHIAN_21_LOW`), close below peak − `3.5 × ATR20` (`ATR_TRAILING_STOP`), or trend speed zero (`TREND_SPEED_ZERO`). A closed BTC gate alone neither exits nor blocks rebalancing an existing altcoin position.
- **Rebalance:** For a held position without an exit signal, compare its total position value divided by equity to the target weight. Hold if the absolute difference is under **5 percentage points**. Otherwise buy the target shortfall in USDT (`REBALANCE_ADD`) or sell the excess (`REBALANCE_TRIM`). Round trims down to the quantity step and cap at free quantity. The trim and any remaining position must each meet `min_notional`; if the target value itself is below `min_notional`, attempt to sell all tradable free quantity instead.

**Execution order.** Sell exits and trims, refresh balances, redeem Simple Earn if enabled and needed, buy entries and adds, refresh balances, then evaluate the profit skim and optionally subscribe idle USDT. Cap each buy's desired amount first. If total demand exceeds `min(available USDT × (1 − CASH_RESERVE_PCT), MAX_TOTAL_ORDER_USD)`, scale eligible buys in proportion to capped demand. The default cash buffer is 0.5%. Wide-spread buy candidates are logged as `BLOCKED` and do not consume budget. If Earn redemption is not credited in full, recalculate budgets using actual spot free USDT. Pending buy budgets retain their reason; before processing a later candle, confirm any previously attempted orders have reached a terminal state.

**One-way profit skim.** Start from `SKIM_INITIAL_HWM_USD` (default 400 USDT; use first observed equity if the configured value is nonpositive). When equity reaches at least 130% of the high-water mark by default and exceeds the mark, the Feishu card recommends transferring 50% of the excess to the US ETF master account. The bot never transfers funds or replenishes the satellite from the master account. After the manual Binance transfer, run `live_bot.py --mode ack-skim --amount <USD>` with the actual amount. This resets the mark to the larger of post-transfer equity and the initial floor and writes `logs/skim_audit.csv`. Drawdowns alone do not reset the mark.

## 2. Production Safety Guardrails
1. **Default `--dry-run`**: live orders ONLY sent when `--live` is explicitly passed.
2. **Exclusive file lock**: `common.store.acquire_account_lock()` prevents overlapping runs.
3. **Deterministic `clientOrderId`**: `c4h_<bar_open_ms>_<SYM>_<B|S>` (<= 36 chars, alphanumeric + underscore) so retries never double-buy/double-sell; query existing order by `origClientOrderId` before submitting.
4. **Spread circuit breaker**: skip buys and rebalance trims & alert if `(ask - bid) / mid > MAX_SPREAD_PCT` (default `0.003` = 0.3%); full exits allow up to `EXIT_MAX_SPREAD_PCT` (default `0.015` = 1.5%) so crash-time stops are not blocked while still rejecting corrupted quotes.
5. **IOC Limit execution**: Buy at `ask * (1 + LIMIT_SLIPPAGE_PCT)` (`0.002`), rebalance trims at `bid * (1 - LIMIT_SLIPPAGE_PCT)` (`0.002`), and full exits at `bid * (1 - max(LIMIT_SLIPPAGE_PCT, EXIT_LIMIT_SLIPPAGE_PCT))` (`EXIT_LIMIT_SLIPPAGE_PCT` default `0.005` = 0.5%), rounded strictly to exchange `tickSize` and `stepSize`, respecting `MIN_NOTIONAL` / `NOTIONAL` filter.
6. **Buy caps**: single buy `<= MAX_ORDER_USD` (default 150 USDT); total buys per cycle `<= MAX_TOTAL_ORDER_USD` (default 500 USDT). Neither cap applies to exits or trims.
7. **Simple Earn**: If the sub-account lacks access, `probe_simple_earn_usdt()` returns `{"supported": False, "reason": ...}` and trades continue using spot USDT only.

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
    def get_order_fills(self, symbol: str, order_id: int) -> list[dict]: ...
    def probe_simple_earn(self, asset: str = "USDT") -> dict:
        # Pure read-only probe: {"supported": bool, "product_id": str | None, "apr": float, "position_usdt": float, "reason": str}
        # position_usdt is the compatibility key, in units of the requested asset.
    def subscribe_simple_earn(self, product_id: str, amount: float) -> dict: ...
    def redeem_simple_earn(self, product_id: str, amount: float) -> dict: ...
    # The three legacy *_usdt method names remain supported.
```
Also export pure helper functions in `exchange/binance_spot.py`:
- `floor_to_step(value: Decimal, step: Decimal) -> Decimal`
- `round_price_to_tick(price: Decimal, tick: Decimal, side: str) -> Decimal`
- `format_decimal(d: Decimal) -> str`
- `build_client_order_id(bar_open_ms: int, symbol: str, side: str) -> str`

## 4. Shared Master USDC Pool — Plan 4

The standalone mode uses a separate account and manual skim. Set `SHARED_LEDGER_FILE` to enable shared mode: both strategies use the same Binance master account, version 1 cash ledger, and account lock. Use USDC spot and `USDC001` (5.09% reference APR, not guaranteed). With colocated deployments, set in the satellite `.env`:

```dotenv
QUOTE_ASSET=USDC
ENABLE_SIMPLE_EARN=true
SHARED_LEDGER_FILE=../shared_cash_ledger.json
SHARED_LOCK_FILE=../.live_bot.lock
```

- **Cash separation:** The satellite's equity is the four spot holdings marked at closed-bar prices plus the lesser of reserved satellite cash and real quote holdings (free and locked spot plus Earn). The buy budget is capped by the lesser of reserved cash and spendable spot plus redeemable Earn, before existing reserve and order caps. Redeem only the buy shortfall. Live runs can resubscribe excess free spot after keeping `EARN_MIN_KEEP_SPOT_USD`; this changes cash location, not ownership. Missing or invalid ledgers abort runs before contacting Binance.
- **Settlement:** Only live terminal fills with positive cumulative quote value update the ledger. Add quote-denominated commission to buy cost and subtract it from sell proceeds; sells increase the budget available for that cycle. Order recovery uses the same client ID, including on the next bar, and retrieves Binance trade details if the order lacks fills. The version 1 ledger deduplicates the last 500 applied client IDs.
- **Automatic one-way skim:** At the configured threshold (default +30% above high-water mark), release the configured share of the excess (default 50%), capped by satellite ledger cash, with a minimum release of USD 5. The new high-water mark is post-skim equity. Live skims record an audit row and send an orange Feishu card; a dry run previews but never modifies the ledger. No account transfer or `ack-skim` is required.
- **Operations:** `live_bot.py --mode init-ledger --total-equity <USD> [--allocation 0.20]` initializes the 80/20 split under the shared lock, net of existing crypto holdings. `live_bot.py --mode record-deposit --amount <USD>` records an already credited deposit once, using the same split and raising the high-water mark by the satellite share. `--mode status` shows reserved versus real pool cash, satellite equity, the BTC gate, all four symbols' indicators and the skim threshold.
