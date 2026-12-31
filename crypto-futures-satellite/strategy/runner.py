"""Two-speed runner, durable execution state and audit."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
import csv
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import logging
from math import isclose, isfinite
import os
from tempfile import NamedTemporaryFile
from uuid import uuid4

from exchange.binance_futures import BinanceError, market_quantity, stop_trigger
from settings import LIVE, PAPER
from strategy import engine

SCHEMA = "futures-1h/v1"
FIELDS = ("id", "time_ms", "mode", "event", "symbol", "direction", "quantity", "price",
          "cash_delta", "reason", "order_ref")
log = logging.getLogger(__name__)


class Store:
    def __init__(self, cfg, mode):
        if mode not in (PAPER, LIVE):
            raise ValueError("unknown state mode")
        self.cfg, self.mode = cfg, mode
        self.label = "live" if mode == LIVE else "paper"
        self.path = cfg.data_dir / f"{self.label}_state.json"

    @contextmanager
    def lock(self):
        self.cfg.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (self.cfg.data_dir / "h2.lock").open("a") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("H2 already running") from None
            yield

    def load(self):
        try:
            with self.path.open() as stream:
                state = json.load(stream)
        except FileNotFoundError:
            return dict(schema=SCHEMA, mode=self.mode, positions={}, pending_audit=[], pending_funding=[],
                        balance=self.cfg.max_capital_usd if self.mode == PAPER else None,
                        last_entry_scan_bar_ms=None, utc_day=None, day_start_equity=None,
                        breaker=False, last_equity=None, skim_hwm_usd=self.cfg.max_capital_usd,
                        skim=None, api_fingerprint=None)
        if not isinstance(state, dict) or (state.get("schema"), state.get("mode")) != (SCHEMA, self.mode):
            raise ValueError(f"schema/mode mismatch: {self.path.name}")
        return state

    def save(self, state):
        stream = NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False)
        tmp = stream.name
        try:
            with stream:
                json.dump(state, stream, allow_nan=False, separators=(",", ":"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, self.path)
            if os.name == "posix":
                fd = os.open(self.path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def flush(self, state):
        pending = state["pending_audit"]
        if not pending:
            return
        self.cfg.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        files = {"skim_audit" if row["event"] == "SKIM" else f"{self.label}_trades" for row in pending}
        for name in files:
            path = self.cfg.log_dir / f"{name}.csv"
            with path.open("a+", newline="") as stream:
                stream.seek(0)
                existing = {row["id"] for row in csv.DictReader(stream)}
                writer = csv.DictWriter(stream, FIELDS)
                if stream.tell() == 0:
                    writer.writeheader()
                for row in pending:
                    target = "skim_audit" if row["event"] == "SKIM" else f"{self.label}_trades"
                    if target == name and row["id"] not in existing:
                        writer.writerow(row)
                stream.flush()
                os.fsync(stream.fileno())
        state["pending_audit"] = []
        self.save(state)


def _positive(value):
    value = float(value)
    if not isfinite(value) or value <= 0:
        raise ValueError("non-positive or invalid price/quantity")
    return value


def _audit(state, now, event, **fields):
    state["pending_audit"].append(dict(id=uuid4().hex, time_ms=now, mode=state["mode"], event=event, **fields))


def ack_skim(store, amount, now):
    amount = _positive(amount)
    state = store.load()
    equity = state["last_equity"]
    if equity is None:
        raise ValueError("run the selected mode before acknowledging a skim")
    reference = state["skim"]["equity"] if state["skim"] else equity
    if amount > reference or (store.mode == PAPER and amount > min(state["balance"], equity)):
        raise ValueError("skim exceeds recorded funds")
    if store.mode == PAPER:
        state["balance"] -= amount
        state["last_equity"] -= amount
    if state["utc_day"] == _day(now):
        state["day_start_equity"] = max(0, state["day_start_equity"] - amount)
    state["skim_hwm_usd"] = max(state["skim_hwm_usd"], reference - amount)
    state["skim"] = None
    _audit(state, now, "SKIM", cash_delta=-amount, reason="ACKNOWLEDGED")
    store.save(state)
    store.flush(state)
    return state["skim_hwm_usd"]


def _day(now):
    return datetime.fromtimestamp(now / 1000, timezone.utc).date().isoformat()


def _fill(row):
    if not row or row["status"] not in ("FILLED", "EXPIRED", "EXPIRED_IN_MATCH", "CANCELED", "REJECTED"):
        return None
    qty = float(row["executedQty"])
    if not isfinite(qty) or qty < 0:
        raise ValueError("invalid exchange fill quantity")
    return (qty, _positive(row["avgPrice"]) if qty else None)


class Runner:
    def __init__(self, cfg, store, api, notify):
        self.cfg, self.store, self.api, self.notify = cfg, store, api, notify
        self.state = store.load()
        self.live = store.mode == LIVE
        self.positions = self.state["positions"]
        self.now = 0
        self.info = {}
        self.closed = set()
        self.messages = []
        if self.live:
            fingerprint = hashlib.sha256(cfg.api_key.encode()).hexdigest()
            if self.state["api_fingerprint"] not in (None, fingerprint):
                raise ValueError("live state belongs to a different API key")
            self.state["api_fingerprint"] = fingerprint

    def save(self):
        self.store.save(self.state)

    def trade(self, event, symbol, pos, price, reason, cash_delta=None, order_ref=None):
        _audit(self.state, self.now, event, symbol=symbol, direction=pos["direction"], quantity=pos["qty"],
               price=price, cash_delta=cash_delta, reason=reason, order_ref=order_ref)
        self.messages.append(f"{event} {symbol} {pos['qty']:g} @ {price if price is not None else '—'} · {reason}")

    def meta(self, symbol):
        if not self.info:
            self.info = {row["symbol"]: row for row in self.api.symbols()}
        return self.info[symbol]

    def book(self, symbol):
        row = self.books[symbol]
        bid, ask = _positive(row["bidPrice"]), _positive(row["askPrice"])
        if bid > ask:
            raise ValueError("crossed order book")
        return bid, ask

    def mark(self, symbol):
        return _positive(self.premiums[symbol]["markPrice"])

    def equity(self):
        if self.live:
            balance, equity, available = self.api.balances()
            if not all(map(isfinite, (balance, equity, available))):
                raise ValueError("invalid exchange balances")
            return balance, equity, available
        balance = self.state["balance"]
        equity = balance + sum(p["qty"] * p["direction"] * (self.mark(s) - p["entry"])
                               for s, p in self.positions.items())
        return balance, equity, balance

    def settle_funding(self, symbol, pos, end):
        for row in self.api.funding(symbol, pos["funding_ms"] + 1, end):
            funding_ms = int(row["fundingTime"])
            mark = _positive(row["markPrice"])
            cash = -pos["direction"] * pos["qty"] * mark * float(row["fundingRate"])
            if not isfinite(cash):
                raise ValueError("invalid funding cash flow")
            self.state["balance"] += cash
            pos["funding_ms"] = funding_ms
            _audit(self.state, funding_ms, "FUNDING", symbol=symbol, direction=pos["direction"],
                   quantity=pos["qty"], price=mark, cash_delta=cash, reason="HISTORIC_FUNDING_RATE")
            self.save()

    def _paper_close(self, symbol, pos, reason):
        price = engine.market_fill(*self.book(symbol), -pos["direction"], self.cfg.slippage)
        cash = (pos["direction"] * (price - pos["entry"]) - price * self.cfg.fee) * pos["qty"]
        self.state["balance"] += cash
        self.trade("EXIT", symbol, pos, price, reason, cash)
        if pos.get("funding_pending"):
            self.state["pending_funding"].append({**pos, "symbol": symbol, "end": self.now})
        del self.positions[symbol]
        self.closed.add(symbol)
        self.save()

    @staticmethod
    def _owned_stops(symbol, pos, stops):
        return [row for row in stops if row["symbol"] == symbol
                and row["clientAlgoId"].startswith(pos["tag"] + "-s")]

    @staticmethod
    def _valid_stop(row, pos, trigger):
        return ((row.get("orderType", row.get("type")), row.get("workingType"), row.get("side"),
                 row.get("positionSide")) == ("STOP_MARKET", "MARK_PRICE",
                 "SELL" if pos["direction"] == 1 else "BUY", "BOTH")
                and str(row.get("closePosition")).lower() == "true"
                and float(row.get("triggerPrice", 0)) == float(trigger)
                and row.get("algoStatus") == "NEW")

    def _finish_live(self, symbol, pos, reason, price=None, order_ref=None):
        for row in self._owned_stops(symbol, pos, self.api.open_stops(symbol)):
            self.api.cancel_stop(row["clientAlgoId"])
        self.trade("EXIT", symbol, pos, price, reason, order_ref=order_ref)
        del self.positions[symbol]
        self.closed.add(symbol)
        self.save()

    @staticmethod
    def _matching(pos, remote):
        return (remote.get("positionSide") == "BOTH" and remote.get("marginType") == "isolated"
                and isclose(float(remote["positionAmt"]), pos["direction"] * pos["qty"], rel_tol=1e-9)
                and isclose(float(remote["entryPrice"]), pos["entry"], rel_tol=1e-7))

    def _live_close(self, symbol, pos, reason, *, fresh=False):
        intent = pos.get("closing")
        if intent:
            result = self.api.order(symbol, client_id=intent["id"])
            fill = _fill(result)
            if fill is None:
                raise RuntimeError(f"{symbol}: close status unknown; no duplicate market order sent")
        else:
            if not fresh:
                remote = self.api.positions().get(symbol)
                if remote is None:
                    self._reconcile_flat(symbol, pos)
                    return
                if not self._matching(pos, remote):
                    raise RuntimeError(f"{symbol}: exchange position differs from owned position; inspect manually")
            intent = {"id": "h2-c" + uuid4().hex[:24], "reason": reason}
            pos["closing"] = intent
            pos["exit_pending"] = reason
            try:
                self.save()
            except OSError:
                if not fresh:
                    raise
                # The opening intent is durable; never delay the emergency flatten for disk I/O.
            try:
                result = self.api.market(symbol, -pos["direction"], pos["qty"], intent["id"], reduce_only=True)
            except BinanceError as exc:
                if not exc.uncertain:
                    del pos["closing"]
                    self.save()
                raise
            fill = _fill(result)
            if fill is None:
                raise RuntimeError(f"{symbol}: close status unknown")
        qty, price = fill
        remote = self.api.positions().get(symbol)
        if remote is None:
            self._finish_live(symbol, pos, intent["reason"] if qty else "EXCHANGE_FLAT", price, intent["id"])
        elif qty and qty < pos["qty"]:
            remaining = {**pos, "qty": pos["qty"] - qty}
            if not self._matching(remaining, remote):
                raise RuntimeError(f"{symbol}: exchange position changed during partial close")
            self.trade("PARTIAL_EXIT", symbol, {**pos, "qty": qty}, price, intent["reason"], order_ref=intent["id"])
            pos["qty"] = abs(float(remote["positionAmt"]))
            del pos["closing"]
            self.save()
            raise RuntimeError(f"{symbol}: partially closed; protection remains, retry required")
        elif qty == 0:
            del pos["closing"]
            self.save()
            raise RuntimeError(f"{symbol}: close did not fill; retry required")
        else:
            raise RuntimeError(f"{symbol}: exchange has a position after the full reduce-only fill")

    def _reconcile_flat(self, symbol, pos):
        for stop_id in dict.fromkeys(filter(None, (pos.get("pending_stop_id"), pos.get("stop_id")))):
            algo = self.api.stop_order(stop_id)
            if algo and algo.get("actualOrderId") not in (None, "", "0", 0):
                fill = _fill(self.api.order(symbol, order_id=algo["actualOrderId"]))
                if fill and isclose(fill[0], pos["qty"], rel_tol=1e-9):
                    self._finish_live(symbol, pos, "TRAILING_STOP" if pos["trailing"] else "STOP_LOSS",
                                      fill[1], stop_id)
                    return
        self._finish_live(symbol, pos, "EXCHANGE_FLAT")

    def protect(self, symbol, pos, *, fresh=False):
        try:
            trigger = stop_trigger(self.meta(symbol), pos["stop"], pos["direction"])
        except (BinanceError, KeyError, ValueError, StopIteration):
            self._live_close(symbol, pos, "PROTECTION_FAILED", fresh=fresh)
            return
        # Confirm the new stop before canceling the old one.
        stop_id = pos["tag"] + "-s" + hashlib.sha256(trigger.encode()).hexdigest()[:8]
        if pos.get("pending_stop_id", pos.get("stop_id")) != stop_id:
            pos["pending_stop_id"] = stop_id
            if not fresh:
                self.save()
        stops = []
        valid = None
        for attempt in range(4):
            if not fresh or attempt:
                try:
                    stops = self._owned_stops(symbol, pos, self.api.open_stops(symbol))
                    valid = next((r for r in stops if self._valid_stop(r, pos, trigger)), None)
                except (BinanceError, TypeError, KeyError, ValueError):
                    stops = []
            if valid is not None or attempt == 3:
                break
            try:
                result = self.api.place_stop(symbol, pos["direction"], trigger, stop_id)
                if result.get("clientAlgoId") == stop_id and self._valid_stop(result, pos, trigger):
                    valid = result
                    break
            except (BinanceError, AttributeError, TypeError, ValueError):
                pass
        if valid is None:
            self._live_close(symbol, pos, "PROTECTION_FAILED", fresh=fresh)
            return
        pos["stop_id"] = valid["clientAlgoId"]
        pos.pop("pending_stop_id", None)
        self.save()
        for row in stops:
            if row["clientAlgoId"] != pos["stop_id"]:
                self.api.cancel_stop(row["clientAlgoId"])

    def _adopt_entry(self, symbol, pos, order):
        fill = _fill(order)
        if fill is None:
            raise RuntimeError(f"{symbol}: entry status unknown; no duplicate market order sent")
        qty, entry = fill
        if not qty:
            del self.positions[symbol]
            self.closed.add(symbol)
            self.save()
            return
        pos.update(qty=qty, entry=entry, peak=entry)
        pos["initial_distance"] = engine.stop_distance(entry, pos["atr"])
        pos["stop"] = entry - pos["direction"] * pos["initial_distance"]
        pos.pop("opening")
        self.trade("ENTRY", symbol, pos, entry, "DONCHIAN_10D_BREAKOUT", order_ref=pos["tag"])
        self.protect(symbol, pos, fresh=True)
        if symbol not in self.positions:
            return
        limit_qty, leverage = engine.size(entry, pos["initial_distance"], pos["direction"],
                                          pos["sizing_capital"], pos["sizing_capital"],
                                          [p for s, p in self.positions.items() if s != symbol], self.cfg)
        if ((qty > limit_qty and not isclose(qty, limit_qty, rel_tol=1e-9)) or leverage < pos["leverage"]
                or qty * entry / pos["leverage"] > pos["sizing_available"]):
            self._live_close(symbol, pos, "FILL_RISK_LIMIT")

    def fast(self, symbol, pos, remote):
        if self.live:
            if pos.get("opening"):
                order = self.api.order(symbol, client_id=pos["tag"])
                fill = _fill(order)
                if fill and fill[0] and remote is not None and not self._matching(
                        {**pos, "qty": fill[0], "entry": fill[1]}, remote):
                    raise RuntimeError(f"{symbol}: cannot attribute exchange position to opening order")
                if fill and fill[0] and remote is None:
                    self.trade("ENTRY", symbol, {**pos, "qty": fill[0]}, fill[1], "RECOVERED_OPEN", order_ref=pos["tag"])
                    self._finish_live(symbol, {**pos, "qty": fill[0]}, "EXCHANGE_FLAT")
                else:
                    self._adopt_entry(symbol, pos, order)
                return
            if pos.get("closing"):
                if remote is None and self.api.order(symbol, client_id=pos["closing"]["id"]) is None:
                    self._reconcile_flat(symbol, pos)
                else:
                    try:
                        self._live_close(symbol, pos, pos["closing"]["reason"])
                    except (RuntimeError, KeyError, ValueError):
                        if remote is not None and self._matching(pos, remote) and pos.get("closing"):
                            self.protect(symbol, pos)
                        raise
                return
            if remote is None:
                self._reconcile_flat(symbol, pos)
                return
            if not self._matching(pos, remote):
                raise RuntimeError(f"{symbol}: exchange position differs from owned position; inspect manually")
            if pos.get("exit_pending"):
                self._live_close(symbol, pos, pos["exit_pending"])
                return
        funding_error = None
        if not self.live:
            try:
                self.settle_funding(symbol, pos, self.now)
                pos.pop("funding_pending", None)
            except (RuntimeError, KeyError, ValueError) as exc:
                pos["funding_pending"] = True
                funding_error = exc
        if self.state["breaker"]:
            self.close(symbol, pos, "DAILY_LOSS_LIMIT")
        else:
            mark = self.mark(symbol) if symbol in self.premiums or not self.live else _positive(remote["markPrice"])
            d = pos["direction"]
            if d * (mark - pos["stop"]) > 0:
                pos["peak"], stop = engine.trailing_stop(pos, mark, self.cfg)
                if stop != pos["stop"]:
                    pos.update(stop=stop, trailing=True)
            if d * (mark - pos["stop"]) <= 0:
                self.close(symbol, pos, "TRAILING_STOP" if pos["trailing"] else "STOP_LOSS")
            elif self.live:
                self.protect(symbol, pos)
            else:
                self.save()
        if funding_error:
            raise funding_error

    def close(self, symbol, pos, reason):
        if self.live:
            self._live_close(symbol, pos, reason)
        else:
            self._paper_close(symbol, pos, reason)

    def enter(self, symbol, direction, ind, balance, equity, available):
        bid, ask = self.book(symbol)
        entry = engine.market_fill(bid, ask, direction, self.cfg.slippage)
        distance = engine.stop_distance(entry, ind.atr14_4h)
        qty, leverage = engine.size(entry, distance, direction, balance, equity, self.positions.values(), self.cfg)
        if self.live:
            qty = min(qty, max(0, available) * leverage / entry)
        quantity = market_quantity(self.meta(symbol), qty, entry)
        if float(quantity) <= 0:
            return
        pos = dict(tag="h2-e" + uuid4().hex[:20], direction=direction, qty=float(quantity), entry=entry,
                   atr=ind.atr14_4h, peak=entry, initial_distance=distance, stop=entry - direction * distance,
                   trailing=False, leverage=leverage, funding_ms=self.now)
        if self.live:
            if symbol in self.api.positions() or self.api.open_orders(symbol) or self.api.open_stops(symbol):
                return
            self.api.ensure_isolated_and_leverage(symbol, leverage)
            pos.update(opening=True, sizing_capital=max(0, min(balance, equity, self.cfg.max_capital_usd)),
                       sizing_available=available)
            self.positions[symbol] = pos
            self.save()
            try:
                order = self.api.market(symbol, direction, quantity, pos["tag"])
            except BinanceError as exc:
                if not exc.uncertain:
                    del self.positions[symbol]
                    self.save()
                    raise
                order = self.api.order(symbol, client_id=pos["tag"])
                if _fill(order) is None:
                    raise
            else:
                if _fill(order) is None:
                    order = self.api.order(symbol, client_id=pos["tag"])
            self._adopt_entry(symbol, pos, order)
        else:
            cost = pos["qty"] * entry * self.cfg.fee
            self.state["balance"] -= cost
            self.positions[symbol] = pos
            self.trade("ENTRY", symbol, pos, entry, "DONCHIAN_10D_BREAKOUT", -cost)
            self.save()

    def _fetch_indicators(self, symbol, bar):
        rows_1h = self.api.bars(symbol, self.now, interval="1h", limit=260)
        rows_4h = self.api.bars(symbol, self.now, interval="4h", limit=100)
        rows_1d = self.api.bars(symbol, self.now, interval="1d", limit=99)
        return engine.indicators(rows_1h, rows_4h, rows_1d, self.now, bar)

    def _scan(self):
        bar = engine.latest_closed_open(self.now)
        if self.state["last_entry_scan_bar_ms"] == bar:
            return
        held = set(self.positions)
        errors = []
        for symbol in sorted(held):
            try:
                ind = self._fetch_indicators(symbol, bar)
                if ind is None:
                    raise RuntimeError("current closed 1H kline unavailable")
                pos = self.positions[symbol]
                if self.cfg.dynamic_atr_trailing:
                    pos["atr"] = ind.atr14_4h
                if engine.donchian_exit(ind, pos["direction"]):
                    self.close(symbol, pos, "DONCHIAN_5D_EXIT")
            except (RuntimeError, KeyError, ValueError) as exc:
                errors.append(f"{symbol}: {exc}")
        if errors:
            raise RuntimeError("; ".join(errors))
        if not self.info:
            self.info = {row["symbol"]: row for row in self.api.symbols()}
        tickers = self.api.tickers()
        vol_map = {r["symbol"]: float(r.get("quoteVolume") or 0.0) for r in tickers if "symbol" in r}
        eligible = engine.universe(self.info.values(), tickers, held, self.cfg, now_ms=self.now)
        scan_symbols = sorted(eligible - held - self.closed)
        candidates = []
        if scan_symbols:
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {pool.submit(self._fetch_indicators, symbol, bar): symbol for symbol in scan_symbols}
                for future in as_completed(futures):
                    symbol = futures[future]
                    try:
                        ind = future.result()
                    except (RuntimeError, OSError, KeyError, TypeError, ValueError) as exc:
                        log.warning("kline fetch failed for %s: %s", symbol, exc)
                        continue
                    if ind is None or symbol not in self.books or symbol not in self.premiums:
                        continue
                    try:
                        signal = engine.entry_signal(
                            ind, *self.book(symbol),
                            float(self.premiums[symbol]["lastFundingRate"]),
                            slippage=self.cfg.slippage,
                            direction_mode=self.cfg.direction_mode,
                            max_adverse_funding=self.cfg.max_adverse_funding_rate,
                        )
                    except (KeyError, TypeError, ValueError) as exc:
                        log.warning("signal evaluation failed for %s: %s", symbol, exc)
                        continue
                    if signal is not None:
                        direction, score = signal
                        candidates.append((-score, -vol_map.get(symbol, 0.0), symbol, direction, ind))
        # shortcut: failed entry consumes this bar; add per-symbol progress only if replay is needed.
        self.state["last_entry_scan_bar_ms"] = bar
        self.save()
        for _, _, symbol, direction, ind in sorted(candidates):
            balance, equity, available = self.equity()
            if self._breaker(equity):
                break
            self.enter(symbol, direction, ind, balance, equity, available)

    def _breaker(self, equity):
        day = _day(self.now)
        if self.state["utc_day"] != day:
            self.state.update(utc_day=day, day_start_equity=equity, breaker=False)
        if not self.state["breaker"] and equity < 0.90 * self.state["day_start_equity"]:
            self.state["breaker"] = True
            _audit(self.state, self.now, "BREAKER", reason="DAILY_LOSS_LIMIT")
            self.messages.append("日亏损熔断：清仓并停止当日开仓")
        self.state["last_equity"] = equity
        self.save()
        return self.state["breaker"]

    def _format_card(self, equity):
        bj = datetime.fromtimestamp(self.now / 1000, timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M 北京时间")
        base_cap = float(self.cfg.max_capital_usd)
        pnl = equity - base_cap
        pnl_pct = (pnl / base_cap * 100.0) if base_cap > 0 else 0.0
        bal = self.state.get("balance")
        bal_str = f"{bal:.2f} USDT" if isinstance(bal, (int, float)) else "—"
        hwm = float(self.state.get("skim_hwm_usd") or base_cap)
        skim_line = hwm * 1.30
        summary = "\n".join([
            f"**🕒 巡检时间**：{bj}",
            f"**💰 当前权益**：**{equity:.2f} USDT**（相对 {base_cap:.0f}U **{pnl:+.2f} USDT / {pnl_pct:+.2f}%**）",
            f"**🏦 账户余额**：{bal_str} ｜ **抽水触发线**：{skim_line:.2f} USDT",
        ])

        if self.positions:
            pos_lines = [f"**📊 当前持仓（共 {len(self.positions)} 笔）**："]
            for sym, p in sorted(self.positions.items()):
                side_txt = "🟢 多" if p["direction"] == 1 else "🔴 空"
                entry = float(p["entry"])
                qty = float(p["qty"])
                lev = int(p.get("leverage") or 1)
                stop = float(p["stop"])
                trail_tag = "追踪" if p.get("trailing") else "初始"
                try:
                    mk = self.mark(sym)
                    upnl = p["direction"] * (mk - entry) * qty
                    upnl_pct = p["direction"] * (mk / entry - 1.0) * 100.0 if entry > 0 else 0.0
                    px_str = f"{entry:g} → {mk:g}（浮盈 **{upnl:+.2f} U / {upnl_pct:+.2f}%**）"
                except (KeyError, ValueError):
                    px_str = f"入场 {entry:g}"
                pos_lines.append(
                    f"• **{sym}** {side_txt} {lev}x ｜ 数量 {qty:g} ｜ {px_str} ｜ {trail_tag}止损 {stop:g}"
                )
            pos_sec = "\n".join(pos_lines)
        else:
            pos_sec = "**📊 当前持仓**：空仓观望（0 笔）"

        if self.messages:
            act_sec = "**🎯 本轮触发动作**：\n" + "\n".join(f"• {m}" for m in self.messages)
        else:
            act_sec = "**🎯 本轮状态**：无新开平仓，15 秒高频盯盘与 1H 三榜扫描正常。"
        return "\n---\n".join([summary, pos_sec, act_sec])

    def _skim(self, equity):
        hwm = self.state["skim_hwm_usd"]
        if self.state["skim"] is None and equity >= hwm * 1.30:
            self.state["skim"] = {"equity": equity, "amount": (equity - hwm) * 0.50, "notified": False}
            self.save()
        skim = self.state["skim"]
        if skim and not skim["notified"]:
            flag = " --i-understand-real-money" if self.live else ""
            mode_label = "实盘" if self.live else "模拟盘"
            if self.notify(f"永续合约 1H 卫星 · {mode_label} · 盈利抽水", f"建议手动抽出 **{skim['amount']:.2f} USDT** 回美股主仓。\n"
                           f"完成后执行 --mode ack-skim --amount <实际金额>{flag}。", "orange"):
                skim["notified"] = True
                self.save()

    def run(self, force_notify=False):
        self.closed = set()
        self.messages = []
        self.now = self.api.server_time()
        if self.live:
            self.api.require_account_mode()
        remote = self.api.positions() if self.live else {}
        errors = []
        try:
            for attr in ("premiums", "books"):
                try:
                    setattr(self, attr, {row["symbol"]: row for row in getattr(self.api, attr)()})
                except (RuntimeError, KeyError, ValueError) as exc:
                    setattr(self, attr, {})
                    errors.append(str(exc))
            for pos in list(self.state["pending_funding"]):
                try:
                    self.settle_funding(pos["symbol"], pos, pos["end"])
                    self.state["pending_funding"].remove(pos)
                    self.save()
                except (RuntimeError, KeyError, ValueError) as exc:
                    errors.append(str(exc))
            try:
                self._breaker(self.equity()[1])
            except (RuntimeError, KeyError, ValueError) as exc:
                errors.append(str(exc))
            for symbol, pos in list(self.positions.items()):
                try:
                    self.fast(symbol, pos, remote.get(symbol))
                except (RuntimeError, KeyError, ValueError) as exc:
                    errors.append(f"{symbol}: {exc}")
            equity = self.equity()[1]
            self._breaker(equity)
            if not errors and not self.state["breaker"]:
                self._scan()
                equity = self.equity()[1]
                self._breaker(equity)
            if self.state["breaker"]:
                for symbol, pos in list(self.positions.items()):
                    if not pos.get("opening") and not pos.get("closing"):
                        try:
                            self.close(symbol, pos, "DAILY_LOSS_LIMIT")
                        except (RuntimeError, KeyError, ValueError) as exc:
                            errors.append(f"{symbol}: {exc}")
                equity = self.equity()[1]
                self.state["last_equity"] = equity
                self.save()
            if errors:
                raise RuntimeError("; ".join(errors))
            self._skim(equity)
            should_notify = bool(self.messages) or force_notify
        finally:
            self.store.flush(self.state)
            if self.messages or locals().get("should_notify"):
                eq_val = float(self.state.get("last_equity") or self.cfg.max_capital_usd)
                mode_label = "实盘 (LIVE)" if self.live else "模拟盘 (PAPER_ONLY)"
                color = "orange" if self.state.get("breaker") else ("green" if self.live else "blue")
                self.notify(f"永续合约 1H 卫星 · {mode_label}", self._format_card(eq_val), color)
