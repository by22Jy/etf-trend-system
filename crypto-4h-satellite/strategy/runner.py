"""在账户锁内执行已收盘信号；实盘与演练各自防重。"""

from datetime import datetime, timedelta, timezone
from decimal import ROUND_UP
from pathlib import Path

from common.shared_ledger import (
    apply_auto_skim_to_ledger, apply_satellite_fill, init_shared_ledger, preview_auto_skim_amount,
    read_shared_ledger, record_shared_deposit,
)
from common.store import acquire_account_lock, append_csv_row, atomic_write_json, read_json_safe
from exchange.binance_spot import build_client_order_id, floor_to_step, format_decimal, round_price_to_tick
from notifier import send_webhook
from settings import (
    ASSET_BY_SYMBOL, ATR_STOP_MULT, BTC_REGIME_MA_WINDOW, EXECUTION_AUDIT_FILE, KLINE_FETCH_LIMIT,
    SKIM_AUDIT_FILE, STATE_FILE, Settings,
)
from strategy.engine import (
    ENTRY_REASON, SKIM_STATE_FIELDS, ZERO, Buy, account_equity, apply_ack_skim, balance, btc_regime_open,
    btc_bar, buy_budgets, decimal, evaluate_profit_skim, evaluate_signals, held, holdings_equity, raw_target_weight,
)
from strategy.indicators import compute_snapshot

DAY_MS = 86_400_000
BJ_TZ = timezone(timedelta(hours=8))
EXECUTION_HEADERS = ("timestamp_utc", "bar_open_ms", "mode", "symbol", "side", "reason", "status",
                     "client_order_id", "price", "quantity", "executed_qty", "quote_qty", "detail")
SKIM_HEADERS = ("timestamp_utc", "actual_amount_usd", "current_equity_usd", "previous_hwm_usd", *SKIM_STATE_FIELDS)
FINAL_ORDER_STATUSES = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}


def _build_market_sections(bars, balances, filters, earn, equity, quote, bar_ms, state, peak_key, ledger, settings):
    close_ms = next(iter(bars.values())).close_time
    when_bj = datetime.fromtimestamp((close_ms + 1) / 1000, tz=BJ_TZ).strftime("%Y-%m-%d %H:%M 北京时间")
    when_utc = datetime.fromtimestamp(bar_ms / 1000, tz=timezone.utc).strftime("%m-%d %H:%M UTC")
    btc = btc_bar(bars)
    gate_open = btc_regime_open(bars)
    gate_str = f"🟢 开启（BTC **{btc.close:,.2f}** > MA{BTC_REGIME_MA_WINDOW} {btc.ma240:,.2f}）" if gate_open else (
        f"🔴 关闭（BTC **{btc.close:,.2f}** ≤ MA{BTC_REGIME_MA_WINDOW} {btc.ma240:,.2f}）"
    )
    if ledger is not None:
        pool = _quote_pool(balances, quote, earn)
        hwm = decimal(ledger["skim_hwm_usd"])
        threshold = hwm * (1 + decimal(ledger["skim_trigger_pct"]))
        acct_line = (f"**💰 卫星权益**：**{equity:,.2f} {quote}** ｜ 账本现金 {ledger['satellite_cash_usd']:,.2f}"
                     f" / 主池 {pool:,.2f} ｜ 抽水触发 {threshold:,.2f}")
    else:
        skim_info = evaluate_profit_skim(equity, state, settings)
        acct_line = (f"**💰 卫星权益**：**{equity:,.2f} {quote}** ｜ 活期 {earn.get('position_usdt', 0):,.2f}"
                     f" ｜ 抽水触发 {skim_info['trigger_equity_usd']:,.2f}")

    header_sec = "\n".join([
        f"**🕒 4H K 线**：{when_bj} 收盘（{when_utc} 开盘）",
        acct_line,
        f"**🛡️ BTC 40 日门控**：{gate_str}",
    ])

    peaks = state.get(peak_key, state.get("peak_close", {}))
    coin_lines = ["**📊 四币实时判定（为什么买 / 没买）**："]
    for sym, bar in bars.items():
        qty = balance(balances, ASSET_BY_SYMBOL[sym], "total")
        speed_n = round(3 * bar.trend_speed)
        entry = max(bar.hh42, bar.ma120)
        dist_entry = entry / bar.close - 1
        if not held(bar, balances, filters):
            breakout = bar.close > bar.hh42 and bar.close > bar.ma120 and bar.trend_speed > 0
            if breakout and ASSET_BY_SYMBOL[sym] != "BTC" and not gate_open:
                verdict = "🟡 门控拦截（等 BTC 站上 MA240）"
            elif breakout:
                verdict = f"🟢 触发突破（目标 **{raw_target_weight(bar):.1%}**）"
            else:
                verdict = f"⚪ 观望（距突破 **{dist_entry:+.1%}**）"
            coin_lines.append(
                f"• **{sym}** 空仓 ｜ 现价 {bar.close:,.2f} ｜ 趋势 {speed_n}/3 ｜ 波动 {bar.vol20d:.1%} ｜ {verdict}"
            )
        else:
            cur_w = qty * decimal(bar.close) / equity if equity > ZERO else ZERO
            peak = max(peaks.get(sym) or bar.close, bar.close)
            stop = max(bar.ll21, peak - ATR_STOP_MULT * bar.atr20, min(bar.ma60, bar.ma120, bar.ma240))
            dist_stop = stop / bar.close - 1
            coin_lines.append(
                f"• **{sym}** 持仓 **{cur_w:.1%}**（目标 {raw_target_weight(bar):.1%}）｜ 现价 {bar.close:,.2f}"
                f" ｜ 趋势 {speed_n}/3 ｜ 距止损 **{dist_stop:+.1%}**"
            )
    return [header_sec, "\n".join(coin_lines)]


def _notify(settings, title, body, template=None):
    return send_webhook(settings.webhook_url, title, body, proxies=settings.proxies, template=template,
                        mentions=settings.webhook_mentions, mention_level=settings.webhook_mention_level)


def _bars(client, settings):
    return {symbol: compute_snapshot(symbol, client.get_klines_4h(symbol, limit=KLINE_FETCH_LIMIT))
            for symbol in settings.symbols}


def _earn(client, settings):
    if not settings.enable_simple_earn:
        return {"supported": False}
    if settings.quote_asset == "USDT" and settings.shared_ledger_path is None:
        return client.probe_simple_earn_usdt()
    return client.probe_simple_earn(settings.quote_asset)


def _shared_ledger(path):
    if path is None:
        return None
    ledger = read_shared_ledger(path)
    if ledger is None:
        raise FileNotFoundError(f"共享账本尚未初始化: {path}")
    return ledger


def _quote_pool(balances, quote, earn):
    return balance(balances, quote, "total") + decimal(earn.get("position_usdt", 0))


def _equity(balances, prices, quote, earn, ledger):
    if ledger is None:
        return account_equity(balances, prices, quote, earn.get("position_usdt", 0))
    cash = min(decimal(ledger["satellite_cash_usd"]), _quote_pool(balances, quote, earn))
    return cash + holdings_equity(balances, prices)


def _apply_order_fill(client, path, ledger, symbol, cid, side, order):
    quote_qty = decimal(order.get("cummulativeQuoteQty") or "0")
    if quote_qty <= ZERO or cid in ledger["applied_cids"]:
        return ledger, ZERO
    fills = order.get("fills")
    if not fills and "orderId" in order:
        # GET /order omits commissions; recover them before spending from the ledger again.
        fills = client.get_order_fills(symbol, order["orderId"])
        if not fills or sum(decimal(fill["qty"]) for fill in fills) != decimal(order["executedQty"]):
            raise RuntimeError(f"{cid} 成交明细不完整，停止更新账本")
    quote = symbol[len(ASSET_BY_SYMBOL[symbol]):]
    fee = sum(decimal(fill["commission"]) for fill in (fills or ()) if fill.get("commissionAsset") == quote)
    net_quote = quote_qty + fee if side == "BUY" else max(ZERO, quote_qty - fee)
    ledger, _ = apply_satellite_fill(path, cid, side, net_quote)
    return ledger, net_quote


def _spread_too_wide(book, settings, *, is_exit=False):
    limit = (
        max(decimal(settings.max_spread_pct), decimal(settings.exit_max_spread_pct))
        if is_exit
        else decimal(settings.max_spread_pct)
    )
    return decimal(book["spread_pct"]) > limit


def _terms(side, size, book, market, settings, *, is_exit=False):
    if market["status"] != "TRADING":
        return None, None, "SYMBOL_NOT_TRADING"
    if _spread_too_wide(book, settings, is_exit=is_exit):
        return None, None, f"SPREAD_TOO_WIDE ({book['spread_pct']:.4%})"
    slip = (
        max(decimal(settings.limit_slippage_pct), decimal(settings.exit_limit_slippage_pct))
        if is_exit
        else decimal(settings.limit_slippage_pct)
    )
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


def _fund_buys(client, settings, candidates, balances, earn, books, filters, live, record, sat_cash=None):
    free = balance(balances, settings.quote_asset)
    position = decimal(earn.get("position_usdt", 0))
    product = earn.get("product_id") if earn["supported"] else None
    eligible = [buy for buy in candidates if not _spread_too_wide(books[buy.symbol], settings)]
    available = free + (position if product else ZERO)
    if sat_cash is not None:
        available = min(sat_cash, available)
    budgets = buy_budgets(eligible, available, settings)
    needed = sum(budget for sym, budget in budgets.items()
                 if not _terms("BUY", budget, books[sym], filters[sym], settings)[2])
    usable_fraction = 1 - decimal(settings.cash_reserve_pct)
    spot_fraction = usable_fraction if sat_cash is None else 1
    if not product or needed <= free * spot_fraction:
        return budgets, balances, earn, True

    deficit = min(position, (needed / spot_fraction - free).quantize(decimal("0.00000001"), rounding=ROUND_UP))
    if sat_cash is not None:
        deficit = min(deficit, sat_cash - free)
    if not live:
        record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL", status="DRY_RUN")
        return budgets, balances, earn, True

    try:
        redeem = (client.redeem_simple_earn_usdt if settings.quote_asset == "USDT" and sat_cash is None
                  else client.redeem_simple_earn)
        response = redeem(product, float(deficit))
        if response.get("success") is False:
            raise RuntimeError("API 未确认赎回")
    except Exception as exc:
        record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL", status="WARNING",
               detail=f"Simple Earn 赎回失败：{exc}")
    balances = client.get_account_balances()
    earn = _earn(client, settings)
    free = balance(balances, settings.quote_asset)
    confirmed = free * spot_fraction >= needed
    record(side="REDEEM", quantity=deficit, reason="BUY_CASH_SHORTFALL",
           status="CONFIRMED" if confirmed else "WARNING",
           detail="" if confirmed else "Simple Earn 赎回未确认足额到账，按实际现货余额下单")
    if not confirmed:
        budgets = buy_budgets(eligible, free if sat_cash is None else min(free, sat_cash), settings)
    if not earn["supported"]:
        record(side="REDEEM", reason="EARN_BALANCE_UNAVAILABLE", status="WARNING",
               detail="Simple Earn 余额不可核实，本轮不评估抽水或申购")
    return budgets, balances, earn, confirmed


def run_cycle(client, settings: Settings, live=False, state_path: Path = STATE_FILE,
              audit_path: Path = EXECUTION_AUDIT_FILE, lock_path: Path | None = None, *, force_notify=False,
              skim_audit_path: Path = SKIM_AUDIT_FILE):
    mode = "实盘" if live else "DRY_RUN 模拟"
    bar_ms = None
    rows = []

    def record(**fields):
        row = {"timestamp_utc": datetime.now(timezone.utc).isoformat(), "bar_open_ms": bar_ms,
               "mode": "LIVE" if live else "DRY_RUN", **fields}
        append_csv_row(audit_path, EXECUTION_HEADERS, row)
        rows.append(row)

    try:
        with acquire_account_lock(settings.effective_lock_path if lock_path is None else lock_path):
            try:
                ledger_path = settings.shared_ledger_path
                ledger = _shared_ledger(ledger_path)
                bars = _bars(client, settings)
                if len({(bar.open_time, bar.close_time) for bar in bars.values()}) != 1:
                    times = ", ".join(f"{s}={bar.open_time}/{bar.close_time}" for s, bar in bars.items())
                    raise ValueError(f"已收盘 4H K 线不同步，安全中止：{times}")
                bar_ms = next(iter(bars.values())).open_time
                state = read_json_safe(state_path)
                completed_key = "last_completed_bar_ms" if live else "last_dry_run_bar_ms"
                if state.get(completed_key) == bar_ms:
                    if force_notify:
                        balances = client.get_account_balances()
                        filters = client.get_exchange_filters(list(bars))
                        earn = _earn(client, settings)
                        marks = {sym: bar.close for sym, bar in bars.items()}
                        equity = _equity(balances, marks, settings.quote_asset, earn, ledger)
                        peak_key = "peak_close" if live else "dry_run_peak_close"
                        sections = _build_market_sections(
                            bars, balances, filters, earn, equity, settings.quote_asset,
                            bar_ms, state, peak_key, ledger, settings,
                        )
                        sections.append("**🎯 本轮状态**：本根 4H 已处理完成，未重复下单。")
                        _notify(settings, f"4H 卫星 · {mode} · 行情巡检", "\n---\n".join(sections),
                                "green" if live else "blue")
                    return {"status": "SKIPPED", "bar_open_ms": bar_ms, "actions": rows}
                return _execute_cycle(client, settings, live, state_path, force_notify, bars, bar_ms, state,
                                      completed_key, mode, record, rows, ledger_path, ledger, skim_audit_path)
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
                   completed_key, mode, record, rows, ledger_path, ledger, skim_audit_path):
    quote = settings.quote_asset
    plan = state.get("pending_cycle") if live else None
    if plan and plan["bar_open_ms"] != bar_ms:
        for cid in plan["attempted"]:
            symbol = cid.split("_")[2]  # c4h_<bar_open_ms>_<SYMBOL>_<SIDE>
            if ledger is not None and symbol not in bars:
                raise ValueError(f"{symbol} 不属于当前结算币交易对，无法恢复旧执行计划")
            order = client.get_order_by_client_id(symbol, cid)
            if not order or order.get("status") not in FINAL_ORDER_STATUSES:
                raise RuntimeError(f"{cid} 上一根 K 线的订单尚未确认结束，不重发")
            if ledger is not None:
                side = "BUY" if cid.endswith("_B") else "SELL"
                ledger, _ = _apply_order_fill(client, ledger_path, ledger, symbol, cid, side, order)
        plan = None
    balances = client.get_account_balances()
    free_quote = balance(balances, quote)
    filters = client.get_exchange_filters(list(bars))
    books = {sym: client.get_book_ticker(sym) for sym in bars}
    earn = _earn(client, settings)
    earn_was_supported = earn["supported"]
    marks = {sym: bar.close for sym, bar in bars.items()}
    peak_key = "peak_close" if live else "dry_run_peak_close"
    if not plan:
        equity = _equity(balances, marks, quote, earn, ledger)
        sells, candidates, peaks = evaluate_signals(bars, balances, filters,
                                                   state.get(peak_key, state.get("peak_close", {})), equity)
        plan = {"bar_open_ms": bar_ms, "sells": [(s.symbol, format_decimal(s.quantity), s.reason) for s in sells],
                "candidates": [(b.symbol, format_decimal(b.desired_usd), b.reason) for b in candidates],
                "peaks": peaks, "attempted": []}
        if live:
            state["pending_cycle"] = plan
            atomic_write_json(state_path, state)

    def execute(symbol, side, size, reason):
        nonlocal ledger, free_quote
        if ledger is not None and symbol not in bars:
            raise ValueError(f"{symbol} 不属于当前结算币交易对，无法恢复旧执行计划")
        cid = build_client_order_id(bar_ms, symbol, side)
        row = {"symbol": symbol, "side": side, "reason": reason, "client_order_id": cid}
        order = client.get_order_by_client_id(symbol, cid) if live else None
        reused = order is not None
        if not reused:
            if cid in plan["attempted"]:
                raise RuntimeError(f"{cid} 上次提交结果未知且暂未查到订单，不重发")
            if side == "SELL":
                size = min(size, balance(balances, ASSET_BY_SYMBOL[symbol]))
            elif live and ledger is not None:
                reserve = max(ZERO, decimal(settings.cash_reserve_pct))
                spendable = decimal(ledger["satellite_cash_usd"]) * (1 - reserve)
                size = min(size, spendable, free_quote)
            is_exit = side == "SELL" and reason != "REBALANCE_TRIM"
            price, qty, blocked = _terms(side, size, books[symbol], filters[symbol], settings, is_exit=is_exit)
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
        if ledger is not None:
            ledger, net_quote = _apply_order_fill(client, ledger_path, ledger, symbol, cid, side, order)
            if side == "BUY" and not reused:
                free_quote = max(ZERO, free_quote - net_quote)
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
            desired = _equity(balances, marks, quote, earn, ledger) / 4
            candidates = [Buy(symbol, desired, ENTRY_REASON) for symbol in pending]
        else:
            candidates = [Buy(symbol, decimal(desired), reason) for symbol, desired, reason in pending]
        budgets, balances, earn, earn_settled = _fund_buys(
            client, settings, candidates, balances, earn, books, filters, live, record,
            decimal(ledger["satellite_cash_usd"]) if ledger is not None else None,
        )
        free_quote = balance(balances, quote)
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

    equity = _equity(balances, marks, quote, earn, ledger)
    skim = None
    skim_preview = None
    if not earn_was_supported or earn["supported"]:
        if ledger is None:
            skim = evaluate_profit_skim(equity, state, settings)
            state.setdefault("skim_hwm_usd", skim["hwm_usd"])
        elif live:
            previous_hwm = ledger["skim_hwm_usd"]
            ledger, event = apply_auto_skim_to_ledger(ledger_path, equity)
            if event is not None:
                amount = event["actual_skim_usd"]
                append_csv_row(skim_audit_path, SKIM_HEADERS, {
                    "timestamp_utc": datetime.now(timezone.utc).isoformat(), "actual_amount_usd": amount,
                    "current_equity_usd": float(equity), "previous_hwm_usd": previous_hwm, **event,
                })
                _notify(settings, "4H 卫星 · 自动抽水",
                        f"已从卫星现金账本划转 **{amount:.2f} {quote}** 到美股主仓可用现金，无需手动操作。"
                        f"\n新高水位 {event['skim_hwm_usd']:.2f} {quote}。", "orange")
                equity = _equity(balances, marks, quote, earn, ledger)
        else:
            skim_preview = float(preview_auto_skim_amount(ledger, equity))
    if live and earn_settled and earn["supported"] and earn.get("product_id"):
        idle = balance(balances, quote) - decimal(settings.earn_min_keep_spot_usd)
        if idle > ZERO and idle >= decimal(settings.earn_min_subscribe_usd):
            try:
                subscribe = (client.subscribe_simple_earn_usdt if quote == "USDT" and ledger is None
                             else client.subscribe_simple_earn)
                response = subscribe(earn["product_id"], float(idle))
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
        body = _build_market_sections(
            bars, balances, filters, earn, equity, quote, bar_ms, state, peak_key, ledger, settings,
        )
        if rows:
            body.append("**🎯 本轮执行明细**：\n" + "\n".join(
                f"• {r.get('symbol', '')} {r.get('side', '')} `{r['status']}` {r.get('reason', '')} "
                f"{r.get('quantity') or ''} {r.get('detail', '')}" for r in rows
            ))
        else:
            body.append("**🎯 本轮动作**：无买卖或调仓信号，保持空仓/持仓观望。")
        if alert:
            body.append(skim["message"])
        blocked = any(r["status"] in {"WARNING", "BLOCKED"} for r in rows)
        title = f"4H 卫星 · {mode}" + (" · 抽水提醒" if alert else " · 护栏/告警" if blocked else "")
        if _notify(settings, title, "\n---\n".join(body), "orange" if alert or blocked else None) and alert:
            state.update(last_skim_alert_hwm=skim["hwm_usd"], last_skim_alert_bar_ms=bar_ms)
            atomic_write_json(state_path, state)
    result = {"status": "COMPLETED", "bar_open_ms": bar_ms, "total_equity": float(equity), "actions": rows}
    if skim_preview is not None:
        result["skim_preview_usd"] = skim_preview
    return result


def show_status(client, settings: Settings, state_path: Path = STATE_FILE):
    ledger = _shared_ledger(settings.shared_ledger_path)
    quote = settings.quote_asset
    state = read_json_safe(state_path)
    bars = _bars(client, settings)
    balances = client.get_account_balances()
    filters = client.get_exchange_filters(list(bars))
    earn = _earn(client, settings)
    equity = _equity(balances, {sym: bar.close for sym, bar in bars.items()}, quote, earn, ledger)
    if ledger is None:
        skim = evaluate_profit_skim(equity, state, settings)
        hwm, threshold = skim["hwm_usd"], skim["trigger_equity_usd"]
        free = balance(balances, quote)
        print(f"权益 {equity:.2f} {quote} | 现货可用 {free:.2f} {quote} | Earn {earn.get('position_usdt', 0):.2f} {quote}")
    else:
        hwm = decimal(ledger["skim_hwm_usd"])
        threshold = hwm * (1 + decimal(ledger["skim_trigger_pct"]))
        pool = _quote_pool(balances, quote, earn)
        print(f"主账户共享池模式 | 卫星账本现金 {ledger['satellite_cash_usd']:.2f} / "
              f"主账户真实 {quote} 池 {pool:.2f} | 卫星权益 {equity:.2f} {quote}")
    if settings.enable_simple_earn and not earn["supported"]:
        print(f"Simple Earn 不可用：{earn.get('reason', '')}")
    btc = btc_bar(bars)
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
    progress = f"{equity / decimal(threshold):.2%}" if threshold > 0 else "—"
    label = "自动抽水" if ledger is not None else "抽水"
    print(f"{label}高水位 {hwm:.2f} {quote} | 触发权益 {threshold:.2f} {quote} | 当前进度 {progress}")


def ack_skim(client, settings: Settings, amount_usd, state_path: Path = STATE_FILE,
             skim_audit_path: Path = SKIM_AUDIT_FILE, lock_path: Path | None = None):
    with acquire_account_lock(settings.effective_lock_path if lock_path is None else lock_path,
                              owner_label="crypto_4h_ack_skim"):
        if settings.shared_ledger_path is not None:
            raise ValueError("主账户共享池使用自动抽水，不支持 ack-skim")
        quote = settings.quote_asset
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
        body = (f"已确认手动划转 **{row['actual_amount_usd']:.2f} {quote}**。"
                f"\n当前权益 {equity:.2f} {quote}；新高水位 **{row['skim_hwm_usd']:.2f} {quote}**。"
                f"\n累计抽水 {row['skim_total_usd']:.2f} {quote}（{row['skim_count']} 次）。")
        print(body.replace("**", ""))
        _notify(settings, "4H 卫星 · 抽水确认", body, "orange")
        return row


def init_ledger_cmd(client, settings: Settings, total_equity, allocation=0.20, lock_path: Path | None = None):
    path = settings.shared_ledger_path
    if path is None:
        raise ValueError("init-ledger 需要配置 SHARED_LEDGER_FILE")
    with acquire_account_lock(settings.effective_lock_path if lock_path is None else lock_path):
        if read_shared_ledger(path) is not None:
            raise FileExistsError(f"共享账本已初始化，拒绝覆盖: {path}")
        balances = client.get_account_balances()
        prices = {sym: client.get_book_ticker(sym)["mid"] for sym in settings.symbols}
        holdings = holdings_equity(balances, prices)
        ledger = init_shared_ledger(path, total_equity, holdings, allocation,
                                    settings.skim_trigger_pct, settings.skim_fraction)
        sat = decimal(ledger["satellite_allocation_pct"])
        total = decimal(total_equity)
        body = (f"初始目标分账：美股 {1 - sat:.0%} / 币圈 {sat:.0%}"
                f"（{total * (1 - sat):.2f} / {total * sat:.2f} USD）。\n"
                f"现有币圈持仓 {holdings:.2f} USD；卫星账本现金 {ledger['satellite_cash_usd']:.2f} USD；"
                f"初始抽水高水位 {ledger['skim_hwm_usd']:.2f} USD。")
        print(body)
        _notify(settings, "4H 卫星 · 共享账本初始化", body)
        return ledger


def record_deposit_cmd(settings: Settings, amount_usd, lock_path: Path | None = None):
    path = settings.shared_ledger_path
    if path is None:
        raise ValueError("record-deposit 需要配置 SHARED_LEDGER_FILE")
    with acquire_account_lock(settings.effective_lock_path if lock_path is None else lock_path):
        ledger = _shared_ledger(path)
        deposit = record_shared_deposit(path, amount_usd)
        sat = decimal(ledger["satellite_allocation_pct"])
        us_pct, sat_pct = format_decimal((1 - sat) * 100), format_decimal(sat * 100)
        body = (f"新充值按 {us_pct}/{sat_pct} 分配："
                f"美股 +{us_pct}%（{deposit['us_added_usd']:.2f} USD） / "
                f"币圈 +{sat_pct}%（{deposit['sat_added_usd']:.2f} USD），"
                f"高水位同步抬升至 {deposit['skim_hwm_usd']:.2f} USD。")
        print(body)
        _notify(settings, "4H 卫星 · 新充值分账", body)
        return deposit
