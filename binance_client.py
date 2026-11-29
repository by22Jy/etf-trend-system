"""
Binance Stocks (美股 ETF) REST API 客户端模块 (v2.2 安全加固版)

严格对照 2026 官方 Binance Stocks Trading REST API 规范（/sapi/v1/equity/*）：
- 资金钱包 CARD：`total = free + locked + freeze`（防止 T+1 在途资金从总权益蒸发）；
- 持仓重建严格性：
  1. `trade/history` 严格校验分页连续性、总记录条数（无论是否含 executionId 均严格核对 `len == total`），
     合法新账号 `total==0`（含 `rows: null/[]`）返回空仓；
  2. `corp-action/history` 与 `tokenized/history` 游标分页严格 fail-closed（满页耗尽 max_pages、游标不推进、
     缺少游标或响应结构异常一律抛 `HoldingsReconstructionError`，绝不静默返回半截历史）；
  3. 公司行动严格白名单：显式跳过现金分红（`DIVIDEND` 非送股、`CASH`、`USDC/USD/USDT`）与未生效状态；
     合股减股保留总成本不按卖出缩减；未明确方向的股数公司行动一律 fail-closed；
  4. 周期起点追踪：清仓后残留 `<$5` 不可交易微尘时重置当前持仓周期，防止污染下一周期 `buy_date_et`。
"""

from __future__ import annotations

# Keep the original module namespace available to existing callers.
import hashlib
import hmac
import time
import uuid
from datetime import datetime
from decimal import Decimal, ROUND_DOWN, ROUND_UP
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import requests

from settings import DUST_POSITION_USD, RuntimeSettings
from exchange.earn_spot_api import EarnSpotApiMixin
from exchange.equity_api import (
    ET_TZ,
    EquityApiMixin,
    HoldingsReconstructionError,
    _extract_list_rows,
    _first_present,
)
from exchange.http_base import (
    OFFICIAL_ENDPOINTS,
    BinanceAPIError,
    BinanceHttpBase,
    align_quantity_to_step,
    decimal_to_plain_str,
    format_limit_price,
)


class BinanceStocksClient(EquityApiMixin, EarnSpotApiMixin, BinanceHttpBase):
    """基于官方 /sapi/v1/equity/* 规范的安全可审计 REST 客户端。"""

    pass
