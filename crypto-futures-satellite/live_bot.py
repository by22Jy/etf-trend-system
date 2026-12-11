"""1H breakout + 15s polling daemon; paper by default."""
import argparse
from functools import partial
import json
from math import isfinite
import signal
import sys
import threading
from time import time_ns

from exchange.binance_futures import BinanceFutures
from notifier import send_card
from settings import LIVE, PAPER, Settings
from strategy.runner import Runner, Store, ack_skim


def _run_loop(cfg, store, api, notify, mode, poll_seconds, force_notify, stop_event=None):
    stop = stop_event if stop_event is not None else threading.Event()
    registered = []
    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum, _frame):
            stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            registered.append((sig, signal.getsignal(sig)))
            signal.signal(sig, _handle_signal)
    first = True
    try:
        while not stop.is_set():
            try:
                runner = Runner(cfg, store, api, notify)
                runner.run(first and force_notify)
                first = False
                print(f"{mode}: equity {runner.state['last_equity']:.2f} USDT, positions {len(runner.positions)}",
                      flush=True)
            except (RuntimeError, OSError, KeyError, TypeError, ValueError) as exc:
                print(f"{mode}: {exc}", file=sys.stderr, flush=True)
                if notify:
                    notify(f"永续合约 1H 卫星 · {mode} · 巡检异常", str(exc), "red")
            if stop.wait(poll_seconds):
                break
    finally:
        for sig, prev in registered:
            signal.signal(sig, prev)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("paper", "status", "live", "ack-skim"), default="paper")
    parser.add_argument("--i-understand-real-money", action="store_true",
                        help="required for live orders; selects live state for ack-skim")
    parser.add_argument("--amount", type=float)
    parser.add_argument("--force-notify", action="store_true", help="send a summary even without trades")
    parser.add_argument("--loop", action="store_true", help="run continuously as a polling daemon")
    parser.add_argument("--poll-seconds", type=float, default=15.0,
                        help="seconds between polling cycles in --loop mode (default: 15)")
    args = parser.parse_args(argv)
    if args.mode == "live" and not args.i_understand_real_money:
        parser.error("--mode live requires --i-understand-real-money")
    if args.i_understand_real_money and args.mode not in ("live", "ack-skim"):
        parser.error("real-money flag is only valid for live or ack-skim")
    if (args.mode == "ack-skim") != (args.amount is not None):
        parser.error("--amount is required for ack-skim and only valid there")
    if args.force_notify and args.mode not in ("paper", "live"):
        parser.error("--force-notify is only valid for paper or live")
    if args.loop and args.mode not in ("paper", "live"):
        parser.error("--loop is only valid for paper or live")
    if not isfinite(args.poll_seconds) or args.poll_seconds <= 0:
        parser.error("--poll-seconds must be a positive number")
    mode = LIVE if args.i_understand_real_money else PAPER
    notify = None
    try:
        cfg = Settings.load()
        if args.mode in ("paper", "live"):
            notify = partial(send_card, cfg.webhook, cfg.webhook_secret,
                             mentions=cfg.webhook_mentions, mention_level=cfg.webhook_mention_level)
        store = Store(cfg, mode)
        with store.lock():
            if args.mode == "status":
                for account in (PAPER, LIVE):
                    state = Store(cfg, account).load()
                    for key in ("pending_audit", "pending_funding", "api_fingerprint"):
                        state.pop(key)
                    print(json.dumps(state, ensure_ascii=False, indent=2))
            elif args.mode == "ack-skim":
                hwm = ack_skim(store, args.amount, time_ns() // 1_000_000)
                print(f"{mode}: skim of {args.amount:g} USDT recorded, HWM {hwm:.2f}")
            else:
                if mode == LIVE and not (cfg.api_key and cfg.api_secret):
                    raise ValueError("configure FUTURES_BINANCE_API_KEY and FUTURES_BINANCE_API_SECRET first")
                api = BinanceFutures(cfg.api_key, cfg.api_secret) if mode == LIVE else BinanceFutures()
                if args.loop:
                    _run_loop(cfg, store, api, notify, mode, args.poll_seconds, args.force_notify)
                else:
                    runner = Runner(cfg, store, api, notify)
                    runner.run(args.force_notify)
                    print(f"{mode}: equity {runner.state['last_equity']:.2f} USDT, positions {len(runner.positions)}")
    except (RuntimeError, OSError, KeyError, TypeError, ValueError) as exc:
        print(f"{mode}: {exc}", file=sys.stderr)
        if notify and "H2 already running" not in str(exc):
            notify(f"永续合约 1H 卫星 · {mode} · 巡检异常", str(exc), "red")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
