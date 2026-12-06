"""在账户锁内执行已收盘信号；实盘与演练各自防重。"""

from datetime import datetime, timezone
from decimal import ROUND_UP
from pathlib import Path

from common.store import acquire_account_lock, append_csv_row, atomic_write_json, read_json_safe
from exchange.binance_spot import build_client_order_id, floor_to_step, format_decimal, round_price_to_tick
from notifier import send_webhook
from settings import (
    ASSET_BY_SYMBOL, ATR_STOP_MULT, BTC_REGIME_MA_WINDOW, EXECUTION_AUDIT_FILE, KLINE_FETCH_LIMIT, LOCK_FILE,
    SKIM_AUDIT_FILE, STATE_FILE, Settings,
)
from strategy.engine import (
    ENTRY_REASON, SKIM_STATE_FIELDS, ZERO, Buy, account_equity, apply_ack_skim, balance, btc_regime_open,
    buy_budgets, decimal, evaluate_profit_skim, evaluate_signals, held, raw_target_weight,
)
from strategy.indicators import compute_snapshot

DAY_MS = 86_400_000
EXECUTION_HEADERS = ("timestamp_utc", "bar_open_ms", "mode", "symbol", "side", "reason", "status",
                     "client_order_id", "price", "quantity", "executed_qty", "quote_qty", "detail")
SKIM_HEADERS = ("timestamp_utc", "actual_amount_usd", "current_equity_usd", "previous_hwm_usd", *SKIM_STATE_FIELDS)
FINAL_ORDER_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}


def _notify(settings, title, body, template=None):
    return send_webhook(settings.webhook_url, title, body, proxies=settings.proxies, template=template,
                        mentions=settings.webhook_mentions, mention_level=settings.webhook_mention_level)


def _bars(client, settings):
    return {symbol: compute_snapshot(symbol, client.get_klines_4h(symbol, limit=KLINE_FETCH_LIMIT))
            for symbol in settings.symbols}


def _earn(client, settings):
    return client.probe_simple_earn_usdt() if settings.enable_simple_earn else {"supported": False}


def _spread_too_wide(book, settings):
    return decimal(book["spread_pct"]) > decimal(settings.max_spread_pct)


def _terms(side, size, book, market, settings):
    if market["status"] != "TRADING":
        return None, None, "SYMBOL_NOT_TRADING"
    if _spread_too_wide(book, settings):
        return None, None, f"SPREAD_TOO_WIDE ({book['spread_pct']:.4%})"
    slip = decimal(settings.limit_slippage_pct)
    raw = decimal(book["ask"]) * (1 + slip) if side == "BUY" else decimal(book["bid"]) * (1 - slip)
    price = round_price_to_tick(raw, market["tick_size"], side)
    if price <= ZERO:
        return price, ZERO, "INVALID_LIMIT_PRICE"
    qty = floor_to_step(size / price if side == "BUY" else size, market["step_size"])
    if qty * price < market["min_notional"]:
        return price, qty, "BELOW_MIN_NOTIONAL"
    if qty <= ZERO or qty < market["min_qty"]:
        return price, qty, "BELOW_MIN_QTY"
    return price, qty, ""


def _fund_buys(client, settings, candidates, balances, earn, books, filters, live, record):
    free = balance(balances, settings.quote_asset)
    position = decimal(earn.get("position_usdt", 0))
    product = earn.get("product_id") if earn["supported"] else None
    eligible = [buy for buy in candidates if not _spread_too_wide(books[buy.symbol], settings)]
    budgets = buy_budgets(eligible, free + (position if product else ZERO), settings)
    needed = sum(budget for sym, budget in budgets.items()
                 if not _terms("BUY", budget, books[sym], filters[sym], settings)[2])
    usable_fraction = 1 - decimal(settings.cash_reserve_pct)
    if not product or needed <= free * usable_fraction:
        return budgets, balances, earn, True

    deficit = min(position, (needed / usable_fraction - free).quantize(decimal("0.00000001"), rounding=ROUND_UP))
    if not live:
        record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL", status="DRY_RUN")
        return budgets, balances, earn, True

    try:
        response = client.redeem_simple_earn_usdt(product, float(deficit))
        if response.get("success") is False:
            raise RuntimeError("API 未确认赎回")
    except Exception as exc:
        record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL", status="WARNING",
               detail=f"Simple Earn 赎回失败：{exc}")
    balances = client.get_account_balances()
    earn = _earn(client, settings)
    free = balance(balances, settings.quote_asset)
    confirmed = free * usable_fraction >= needed
    record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL",
           status="CONFIRMED" if confirmed else "WARNING",
           detail="" if confirmed else "Simple Earn 赎回未确认足额到账，按实际现货余额下单")
    if not confirmed:
        budgets = buy_budgets(eligible, free, settings)
    if not earn["supported"]:
        record(side="REDEEM", reason="EARN_BALANCE_UNAVAILABLE", status="WARNING",
               detail="Simple Earn 余额不可核实，本轮不评估抽水或申购")
    return budgets, balances, earn, confirmed


def run_cycle(client, settings: Settings, live=False, state_path: Path = STATE_FILE,
              audit_path: Path = EXECUTION_AUDIT_FILE, lock_path: Path = LOCK_FILE, *, force_notify=False):
    mode = "实盘" if live else "DRY_RUN 模拟"
    bar_ms = None
    rows = []

    def record(**fields):
        row = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "bar_open_ms": bar_ms,
               "mode": "LIVE" if live else "DRY_RUN", **fields}
        append_csv_row(audit_path, EXECUTION_HEADERS, row)
        rows.append(row)

    try:
        with acquire_account_lock(lock_path):
            try:
                bars = _bars(client, settings)
                if len({(bar.open_time, bar.close_time) for bar in bars.values()}) != 1:
                    times = ", ".join(f"{s}={bar.open_time}/{bar.close_time}" for s, bar in bars.items())
                    raise ValueError(f"已收盘 4H K 线不同步，安全中止：{times}")
                bar_ms = next(iter(bars.values())).open_time
                state = read_json_safe(state_path)
                completed_key = "last_completed_bar_ms" if live else "last_dry_run_bar_ms"
                if state.get(completed_key) == bar_ms:
                    if force_notify:
                        _notify(settings, f"4H 卫星 · {mode} · 测试通知", "本根已处理，未重复执行。", "blue")
                    return {"status": "SKIPPED", "bar_open_ms": bar_ms, "actions": rows}
                return _execute_cycle(client, settings, live, state_path, force_notify, bars, bar_ms, state,
                                      completed_key, mode, record, rows)
            except Exception as exc:
                try:
                    record(status="ERROR", detail=str(exc))
                except OSError:
                    pass
                raise
    except Exception as exc:
        _notify(settings, f"4H 卫星 · {mode} · 异常中止", str(exc), "red")
        raise


def _execute_cycle(client, settings, live, state_path, force_notify, bars, bar_ms, state,
                   completed_key, mode, record, rows):
    plan = state.get("pending_cycle") if live else None
    if plan and plan["bar_open_ms"] != bar_ms:
        for cid in plan["attempted"]:
            symbol = cid.split("_")[2]  # c4h_<bar_open_ms>_<SYMBOL>_<SIDE>
            order = client.get_order_by_client_id(symbol, cid)
            if not order or order.get("status") not in FINAL_ORDER_STATUSES:
                raise RuntimeError(f"{cid} 上一根 K 线的订单尚未确认结束，不重发")
        plan = None
    balances = client.get_account_balances()
    filters = client.get_exchange_filters(list(bars))
    books = {sym: client.get_book_ticker(sym) for sym in bars}
    earn = _earn(client, settings)
    earn_was_supported = earn["supported"]
    marks = {sym: bar.close for sym, bar in bars.items()}
    peak_key = "peak_close" if live else "dry_run_peak_close"
    if not plan:
        equity = account_equity(balances, marks, settings.quote_asset, earn.get("position_usdt", 0))
        sells, candidates, peaks = evaluate_signals(bars, balances, filters,
                                                   state.get(peak_key, state.get("peak_close", {})), equity)
        plan = {"bar_open_ms": bar_ms, "sells": [(s.symbol, format_decimal(s.quantity), s.reason) for s in sells],
                "candidates": [(b.symbol, format_decimal(b.desired_usd), b.reason) for b in candidates],
                "peaks": peaks, "attempted": []}
        if live:
            state["pending_cycle"] = plan
            atomic_write_json(state_path, state)

    def execute(symbol, side, size, reason):
        cid = build_client_order_id(bar_ms, symbol, side)
        row = {"symbol": symbol, "side": side, "reason": reason, "client_order_id": cid}
        order = client.get_order_by_client_id(symbol, cid) if live else None
        reused = order is not None
        if not reused:
            if cid in plan["attempted"]:
                raise RuntimeError(f"{cid} 上次提交结果未知且暂未查到订单，不重发")
            if side == "SELL":
                size = min(size, balance(balances, ASSET_BY_SYMBOL[symbol]))
            price, qty, blocked = _terms(side, size, books[symbol], filters[symbol], settings)
            row.update(price=price, quantity=qty)
            if blocked or not live:
                record(**row, status="BLOCKED" if blocked else "DRY_RUN", detail=blocked)
                return False
            # 超时或进程中断可能发生在交易所已接单之后；先记意图，再发单。
            plan["attempted"].append(cid)
            atomic_write_json(state_path, state)
            order = client.place_ioc_limit_order(symbol, side, qty, price, cid)
        row.update(price=order.get("price", row.get("price", "")),
                   quantity=order.get("origQty", row.get("quantity", "")))
        status = order.get("status", "UNKNOWN")
        record(**row, status=status, executed_qty=order.get("executedQty", ""),
               quote_qty=order.get("cummulativeQuoteQty", ""), detail="REUSED" if reused else "")
        if status not in FINAL_ORDER_STATUSES:
            if cid not in plan["attempted"]:
                plan["attempted"].append(cid)
                atomic_write_json(state_path, state)
            raise RuntimeError(f"{cid} 的 IOC 订单状态 {status} 尚未确认结束")
        if status == "REJECTED":
            record(**row, status="WARNING", detail="交易所拒绝 IOC 订单")
        return True

    earn_settled = True
    if "buys" not in plan:
        sold = False
        for symbol, qty, reason in plan["sells"]:
            sold = execute(symbol, "SELL", decimal(qty), reason) or sold
        if sold:
            balances = client.get_account_balances()
        pending = plan["candidates"]
        if pending and isinstance(pending[0], str):  # v1 plan without budgets yet.
            desired = account_equity(balances, marks, settings.quote_asset, earn.get("position_usdt", 0)) / 4
            candidates = [Buy(symbol, desired, ENTRY_REASON) for symbol in pending]
        else:
            candidates = [Buy(symbol, decimal(desired), reason) for symbol, desired, reason in pending]
        budgets, balances, earn, earn_settled = _fund_buys(
            client, settings, candidates, balances, earn, books, filters, live, record,
        )
        plan["buys"] = [(b.symbol, format_decimal(budgets.get(b.symbol, ZERO)), b.reason) for b in candidates]
        if live:
            atomic_write_json(state_path, state)

    buys = plan["buys"]
    if isinstance(buys, dict):  # v1 persisted budgets without reasons.
        buys = [(symbol, budget, ENTRY_REASON) for symbol, budget in buys.items()]
    bought = False
    for symbol, budget, reason in buys:
        bought = execute(symbol, "BUY", decimal(budget), reason) or bought
    if bought:
        balances = client.get_account_balances()

    equity = account_equity(balances, marks, settings.quote_asset, earn.get("position_usdt", 0))
    skim = None
    if not earn_was_supported or earn["supported"]:
        skim = evaluate_profit_skim(equity, state, settings)
        state.setdefault("skim_hwm_usd", skim["hwm_usd"])
    if live and earn_settled and earn["supported"] and earn.get("product_id"):
        idle = balance(balances, settings.quote_asset) - decimal(settings.earn_min_keep_spot_usd)
        if idle > ZERO and idle >= decimal(settings.earn_min_subscribe_usd):
            try:
                response = client.subscribe_simple_earn_usdt(earn["product_id"], float(idle))
                if response.get("success") is False:
                    raise RuntimeError("API 未确认申购")
            except Exception as exc:
                record(side="SUBSCRIBE", quantity=idle, status="WARNING", detail=f"Simple Earn 申购失败：{exc}")
            else:
                record(side="SUBSCRIBE", quantity=idle, status="SUBMITTED")

    state[peak_key] = {sym: plan["peaks"].get(sym, bar.close)
                       for sym, bar in bars.items() if held(bar, balances, filters)}
    state[completed_key] = bar_ms
    if live:
        state.pop("pending_cycle", None)
    atomic_write_json(state_path, state)

    alert = skim and skim["should_skim"] and (
        state.get("last_skim_alert_hwm") != skim["hwm_usd"]
        or bar_ms - state.get("last_skim_alert_bar_ms", -DAY_MS) >= DAY_MS
    )
    if alert or rows or force_notify or bar_ms % DAY_MS == 0:
        when = datetime.fromtimestamp(bar_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        body = [f"**4H K 线**：{when} 开盘 | **权益**：{equity:.2f} USDT"]
        if rows:
            body.append("\n".join(
                f"- {r.get('symbol', '')} {r.get('side', '')} `{r['status']}` {r.get('reason', '')} "
                f"{r.get('quantity') or ''} {r.get('detail', '')}" for r in rows
            ))
        if alert:
            body.append(skim["message"])
        blocked = any(r["status"] in {"WARNING", "BLOCKED"} for r in rows)
        title = f"4H 卫星 · {mode}" + (" · 抽水提醒" if alert else " · 护栏/告警" if blocked else "")
        if _notify(settings, title, "\n---\n".join(body), "orange" if alert or blocked else None) and alert:
            state.update(last_skim_alert_hwm=skim["hwm_usd"], last_skim_alert_bar_ms=bar_ms)
            atomic_write_json(state_path, state)
    return {"status": "COMPLETED", "bar_open_ms": bar_ms, "total_equity": float(equity), "actions": rows}


def show_status(client, settings: Settings, state_path: Path = STATE_FILE):
    state = read_json_safe(state_path)
    bars = _bars(client, settings)
    balances = client.get_account_balances()
    filters = client.get_exchange_filters(list(bars))
    earn = _earn(client, settings)
    equity = account_equity(balances, {sym: bar.close for sym, bar in bars.items()}, settings.quote_asset,
                            earn.get("position_usdt", 0))
    skim = evaluate_profit_skim(equity, state, settings)
    free = balance(balances, settings.quote_asset)
    print(f"权益 {equity:.2f} USDT | 现货可用 {free:.2f} USDT | Earn {earn.get('position_usdt', 0):.2f} USDT")
    if settings.enable_simple_earn and not earn["supported"]:
        print(f"Simple Earn 不可用：{earn.get('reason', '')}")
    btc = bars["BTCUSDT"]
    gate = "开启" if btc_regime_open(bars) else "关闭"
    print(f"BTC 40日门控：{gate}（BTC 收盘 {btc.close:g} vs MA{BTC_REGIME_MA_WINDOW} {btc.ma240:g}）")
    peaks = state.get("peak_close", state.get("dry_run_peak_close", {}))
    for sym, bar in bars.items():
        qty = balance(balances, ASSET_BY_SYMBOL[sym], "total")
        current = qty * decimal(bar.close) / equity if equity > ZERO else ZERO
        entry = max(bar.hh42, bar.ma120)
        peak = max(peaks.get(sym) or bar.close, bar.close)
        stop = max(bar.ll21, peak - ATR_STOP_MULT * bar.atr20, min(bar.ma60, bar.ma120, bar.ma240))
        position = "持仓" if held(bar, balances, filters) else "空仓"
        print(f"{sym} {position} {format_decimal(qty)} | 收盘 {bar.close:g} | "
              f"当前/目标占比 {current:.2%}/{raw_target_weight(bar):.2%} | "
              f"三速趋势 {round(3 * bar.trend_speed)}/3 | 20 日年化波动率 {bar.vol20d:.2%} | "
              f"涨至突破线 {entry / bar.close - 1:+.2%} | 跌至止损线 {1 - stop / bar.close:+.2%}")
    threshold = skim["trigger_equity_usd"]
    progress = f"{float(equity) / threshold:.2%}" if threshold > 0 else "—"
    print(f"抽水高水位 {skim['hwm_usd']:.2f} USDT | 触发权益 {threshold:.2f} USDT | 当前进度 {progress}")


def ack_skim(client, settings: Settings, amount_usd, state_path: Path = STATE_FILE,
             skim_audit_path: Path = SKIM_AUDIT_FILE, lock_path: Path = LOCK_FILE):
    with acquire_account_lock(lock_path, owner_label="crypto_4h_ack_skim"):
        state = read_json_safe(state_path)
        balances = client.get_account_balances()
        prices = {sym: client.get_book_ticker(sym)["mid"] for sym in settings.symbols}
        earn = _earn(client, settings)
        equity = account_equity(balances, prices, settings.quote_asset, earn.get("position_usdt", 0))
        row = apply_ack_skim(state, amount_usd, equity, settings)
        row["timestamp_utc"] = datetime.now(timezone.utc).isoformat()
        state.update({key: row[key] for key in SKIM_STATE_FIELDS})
        state.pop("last_skim_alert_hwm", None)
        state.pop("last_skim_alert_bar_ms", None)
        append_csv_row(skim_audit_path, SKIM_HEADERS, row)
        atomic_write_json(state_path, state)
        body = (f"已确认手动划转 **{row['actual_amount_usd']:.2f} USDT**。"
                f"\n当前权益 {equity:.2f} USDT；新高水位 **{row['skim_hwm_usd']:.2f} USDT**。"
                f"\n累计抽水 {row['skim_total_usd']:.2f} USDT（{row['skim_count']} 次）。")
        print(body.replace("**", ""))
        _notify(settings, "4H 卫星 · 抽水确认", body, "orange")
        return row
