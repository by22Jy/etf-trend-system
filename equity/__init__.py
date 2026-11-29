"""Equity jobs and their explicit runtime dependencies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable

from binance_client import BinanceStocksClient
from notifier import send_webhook
from settings import AUDIT_LOG_FILE, LOGS_DIR, PENDING_PLAN_FILE, STATE_FILE

RED = "\033[1;31m"
YELLOW = "\033[1;33m"
GREEN = "\033[1;32m"
CYAN = "\033[1;36m"
BOLD = "\033[1m"
RESET = "\033[0m"


@dataclass(frozen=True)
class EquityContext:
    """Per-call dependencies keep legacy facade patches out of module globals."""

    state_file: Path = STATE_FILE
    pending_plan_file: Path = PENDING_PLAN_FILE
    audit_log_file: Path = AUDIT_LOG_FILE
    logs_dir: Path = LOGS_DIR
    clock: type[datetime] = datetime
    client_factory: Callable = BinanceStocksClient
    send_webhook: Callable = send_webhook
    audit_writer: Callable | None = None
