"""全局配置与冻结策略参数加载器（Crypto 4H Satellite Spot Bot）。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional, Tuple

PROJECT_ROOT: Path = Path(__file__).resolve().parent
LOGS_DIR: Path = PROJECT_ROOT / "logs"
STATE_FILE: Path = PROJECT_ROOT / "state.json"
LOCK_FILE: Path = PROJECT_ROOT / ".crypto_bot.lock"
EXECUTION_AUDIT_FILE: Path = LOGS_DIR / "execution_audit.csv"
SKIM_AUDIT_FILE: Path = LOGS_DIR / "skim_audit.csv"

# 冻结策略参数（与 Satellite Arena 2022–2026 终审回测严格一致）
BASE_ASSETS = ("BTC", "ETH", "SOL", "BNB")
QUOTE_ASSET = "USDT"
QUOTE_ASSETS = ("USDT", "USDC")
SYMBOLS = tuple(base + QUOTE_ASSET for base in BASE_ASSETS)
ASSET_BY_SYMBOL = {base + quote: base for quote in QUOTE_ASSETS for base in BASE_ASSETS}
INTERVAL: str = "4h"
BAR_MS: int = 4 * 3600 * 1000
MA_FAST_WINDOW: int = 60
MA_WINDOW: int = 120
MA_SLOW_WINDOW: int = 240
BTC_REGIME_MA_WINDOW: int = MA_SLOW_WINDOW
VOL_WINDOW: int = 120
BARS_PER_YEAR: float = 6 * 365.25
VOL_TARGET_ANNUAL: float = 0.15
MAX_SYMBOL_WEIGHT: float = 0.25
REBALANCE_DEADBAND: float = 0.05
ENTRY_CHANNEL: int = 42
EXIT_CHANNEL: int = 21
ATR_WINDOW: int = 20
ATR_STOP_MULT: float = 3.5
# shortcut: 800 bars decay Wilder's reseeding error below the 1e-9 replay tolerance; revisit if price scales grow.
KLINE_FETCH_LIMIT: int = 800


def _load_dotenv(env_path: Path) -> Dict[str, str]:
    values: Dict[str, str] = {}
    if not env_path.exists():
        return values
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k:
            values[k] = v
    return values


def _get_env(key: str, file_env: Dict[str, str], default: str = "") -> str:
    val = os.environ.get(key)
    if val is not None and val != "":
        return val
    return file_env.get(key, default)


def _as_bool(raw: str, default: bool = False) -> bool:
    if not raw:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _as_float(raw: str, default: float) -> float:
    if not raw:
        return default
    return float(raw.strip())


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    api_secret: str = ""
    base_url: str = "https://api.binance.com"
    proxy_url: str = ""

    webhook_url: str = ""
    webhook_mentions: Tuple[str, ...] = field(default_factory=tuple)
    webhook_mention_level: str = "all"

    symbols: Tuple[str, ...] = ()
    quote_asset: str = QUOTE_ASSET
    max_order_usd: float = 150.0
    max_total_order_usd: float = 500.0
    max_spread_pct: float = 0.003
    exit_max_spread_pct: float = 0.015
    limit_slippage_pct: float = 0.002
    exit_limit_slippage_pct: float = 0.005
    cash_reserve_pct: float = 0.005

    skim_initial_hwm_usd: float = 400.0
    skim_trigger_pct: float = 0.30
    skim_fraction: float = 0.50

    enable_simple_earn: bool = False
    earn_min_subscribe_usd: float = 10.0
    earn_min_keep_spot_usd: float = 5.0
    shared_ledger_file: str = ""
    shared_lock_file: str = ""

    def __post_init__(self):
        if self.quote_asset not in QUOTE_ASSETS:
            raise ValueError("QUOTE_ASSET 必须为 USDT 或 USDC")
        if not self.symbols:
            object.__setattr__(self, "symbols", tuple(base + self.quote_asset for base in BASE_ASSETS))

    @property
    def shared_ledger_path(self) -> Optional[Path]:
        return (PROJECT_ROOT / self.shared_ledger_file).resolve() if self.shared_ledger_file else None

    @property
    def effective_lock_path(self) -> Path:
        return (PROJECT_ROOT / self.shared_lock_file).resolve() if self.shared_lock_file else LOCK_FILE

    @property
    def proxies(self) -> Optional[Dict[str, str]]:
        if not self.proxy_url:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}


def load_settings(env_path: Optional[Path] = None) -> Settings:
    target = env_path or (PROJECT_ROOT / ".env")
    fenv = _load_dotenv(target)
    mentions_raw = _get_env("WEBHOOK_MENTIONS", fenv, "")
    mentions = tuple(x.strip() for x in mentions_raw.split(",") if x.strip())

    return Settings(
        api_key=_get_env("BINANCE_API_KEY", fenv, ""),
        api_secret=_get_env("BINANCE_API_SECRET", fenv, ""),
        base_url=_get_env("BINANCE_BASE_URL", fenv, "https://api.binance.com").rstrip("/"),
        proxy_url=_get_env("PROXY_URL", fenv, ""),
        webhook_url=_get_env("WEBHOOK_URL", fenv, ""),
        webhook_mentions=mentions,
        webhook_mention_level=_get_env("WEBHOOK_MENTION_LEVEL", fenv, "all"),
        max_order_usd=_as_float(_get_env("MAX_ORDER_USD", fenv, ""), 150.0),
        max_total_order_usd=_as_float(_get_env("MAX_TOTAL_ORDER_USD", fenv, ""), 500.0),
        max_spread_pct=_as_float(_get_env("MAX_SPREAD_PCT", fenv, ""), 0.003),
        exit_max_spread_pct=_as_float(_get_env("EXIT_MAX_SPREAD_PCT", fenv, ""), 0.015),
        limit_slippage_pct=_as_float(_get_env("LIMIT_SLIPPAGE_PCT", fenv, ""), 0.002),
        exit_limit_slippage_pct=_as_float(_get_env("EXIT_LIMIT_SLIPPAGE_PCT", fenv, ""), 0.005),
        cash_reserve_pct=_as_float(_get_env("CASH_RESERVE_PCT", fenv, ""), 0.005),
        skim_initial_hwm_usd=_as_float(_get_env("SKIM_INITIAL_HWM_USD", fenv, ""), 400.0),
        skim_trigger_pct=_as_float(_get_env("SKIM_TRIGGER_PCT", fenv, ""), 0.30),
        skim_fraction=_as_float(_get_env("SKIM_FRACTION", fenv, ""), 0.50),
        enable_simple_earn=_as_bool(_get_env("ENABLE_SIMPLE_EARN", fenv, ""), False),
        earn_min_subscribe_usd=_as_float(_get_env("EARN_MIN_SUBSCRIBE_USD", fenv, ""), 10.0),
        earn_min_keep_spot_usd=_as_float(_get_env("EARN_MIN_KEEP_SPOT_USD", fenv, ""), 5.0),
        quote_asset=_get_env("QUOTE_ASSET", fenv, QUOTE_ASSET).strip().upper(),
        shared_ledger_file=_get_env("SHARED_LEDGER_FILE", fenv).strip(),
        shared_lock_file=_get_env("SHARED_LOCK_FILE", fenv).strip(),
    )
