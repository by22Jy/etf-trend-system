"""One H2 cycle per invocation; paper by default."""
import argparse
from functools import partial
import json
import sys
from time import time_ns

from exchange.binance_futures import BinanceFutures
from notifier import send_card
from settings import LIVE, PAPER, Settings
from strategy.runner import Runner, Store, ack_skim


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("paper", "status", "live", "ack-skim"), default="paper")
    parser.add_argument("--i-understand-real-money", action="store_true",
                        help="required for live orders; selects live state for ack-skim")
    parser.add_argument("--amount", type=float)
    parser.add_argument("--force-notify", action="store_true", help="send a summary even without trades")
    args = parser.parse_args(argv)
    if args.mode == "live" and not args.i_understand_real_money:
        parser.error("--mode live requires --i-understand-real-money")
    if args.i_understand_real_money and args.mode not in ("live", "ack-skim"):
        parser.error("real-money flag is only valid for live or ack-skim")
    if (args.mode == "ack-skim") != (args.amount is not None):
        parser.error("--amount is required for ack-skim and only valid there")
    if args.force_notify and args.mode not in ("paper", "live"):
        parser.error("--force-notify is only valid for paper or live")
    mode = LIVE if args.i_understand_real_money else PAPER
    notify = None
    try:
        cfg = Settings.load()
        if args.mode in ("paper", "live"):
            notify = partial(send_card, cfg.webhook, cfg.webhook_secret)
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
                runner = Runner(cfg, store, api, notify)
                runner.run(args.force_notify)
                print(f"{mode}: equity {runner.state['last_equity']:.2f} USDT, positions {len(runner.positions)}")
    except (RuntimeError, OSError, KeyError, TypeError, ValueError) as exc:
        print(f"{mode}: {exc}", file=sys.stderr)
        if notify and "H2 already running" not in str(exc):
            notify(f"H2 {mode} 巡检异常", str(exc), "red")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
