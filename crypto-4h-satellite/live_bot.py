"""Crypto 4H 卫星策略命令行入口。"""

import argparse
import sys
from decimal import Decimal, InvalidOperation

from exchange.binance_spot import BinanceSpotClient
from settings import load_settings
from strategy.runner import ack_skim, init_ledger_cmd, record_deposit_cmd, run_cycle, show_status


def _amount(value):
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("金额必须为有限正数") from None
    if not amount.is_finite() or amount <= 0:
        raise argparse.ArgumentTypeError("金额必须为有限正数")
    return amount


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("run", "status", "ack-skim", "init-ledger", "record-deposit"), default="run")
    order_mode = parser.add_mutually_exclusive_group()
    order_mode.add_argument("--dry-run", action="store_true", help="仅模拟（默认）")
    order_mode.add_argument("--live", action="store_true", help="允许真实交易及启用的 Simple Earn 操作")
    parser.add_argument("--force-notify", action="store_true", help="run 模式强制发一张飞书卡片")
    parser.add_argument("--amount", type=_amount, metavar="USD", help="已手动划转的抽水或已到账的新充值金额")
    parser.add_argument("--total-equity", type=_amount, metavar="USD", help="初始化时的主账户总权益")
    parser.add_argument("--allocation", type=_amount, help="初始及新充值的卫星占比（默认 0.20）")
    args = parser.parse_args(argv)
    if args.mode != "run" and (args.live or args.dry_run or args.force_notify):
        parser.error("--live、--dry-run、--force-notify 只用于 --mode run")
    if (args.mode in ("ack-skim", "record-deposit")) != (args.amount is not None):
        parser.error("--amount 必须且只能用于 --mode ack-skim 或 record-deposit")
    if (args.mode == "init-ledger") != (args.total_equity is not None):
        parser.error("--total-equity 必须且只能用于 --mode init-ledger")
    if args.allocation is not None and (args.mode != "init-ledger" or args.allocation >= 1):
        parser.error("--allocation 仅用于 --mode init-ledger，必须在 (0, 1) 内")

    try:
        settings = load_settings()
        client = BinanceSpotClient(settings)
        if args.mode == "status":
            show_status(client, settings)
        elif args.mode == "ack-skim":
            ack_skim(client, settings, args.amount)
        elif args.mode == "init-ledger":
            init_ledger_cmd(client, settings, args.total_equity, args.allocation or Decimal("0.20"))
        elif args.mode == "record-deposit":
            record_deposit_cmd(settings, args.amount)
        else:
            result = run_cycle(client, settings, live=args.live, force_notify=args.force_notify)
            if not args.live:
                print(f"DRY_RUN 模拟 | {result['status']} | 4H bar {result['bar_open_ms']}")
                if (preview := result.get("skim_preview_usd")) is not None:
                    print(f"自动抽水预览：{'预计 ' + format(preview, '.2f') + ' USD' if preview else '不触发'}")
    except Exception as exc:
        print(f"运行失败：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
