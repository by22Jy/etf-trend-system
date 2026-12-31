"""Frozen H2 parameters and local credentials."""
from dataclasses import dataclass
import math
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PAPER = "PAPER_ONLY"
LIVE = "LIVE_REAL_MONEY"


@dataclass(frozen=True)
class Settings:
    min_quote_volume_24h: float = 5_000_000
    rank_change_size: int = 25
    rank_volume_size: int = 35
    max_capital_usd: float = 500
    max_leverage: int = 8
    fee: float = 0.0005
    slippage: float = 0.0005
    direction_mode: str = "both"
    max_adverse_funding_rate: float = 0.0
    dynamic_atr_trailing: bool = True
    api_key: str = ""
    api_secret: str = ""
    webhook: str = ""
    webhook_secret: str = ""
    webhook_mentions: tuple = ()
    webhook_mention_level: str = "all"
    data_dir: Path = ROOT / "data"
    log_dir: Path = ROOT / "logs"

    def __post_init__(self):
        if not (math.isfinite(self.min_quote_volume_24h) and self.min_quote_volume_24h >= 0
                and self.rank_change_size >= 0 and self.rank_volume_size >= 0
                and (self.rank_change_size > 0 or self.rank_volume_size > 0)
                and math.isfinite(self.max_capital_usd)
                and self.max_capital_usd > 0 and 1 <= self.max_leverage <= 125
                and 0 <= self.fee < 1 and 0 <= self.slippage < 1
                and self.direction_mode in ("both", "long_only", "short_only")
                and math.isfinite(self.max_adverse_funding_rate) and 0 <= self.max_adverse_funding_rate < 1
                and isinstance(self.dynamic_atr_trailing, bool)):
            raise ValueError("invalid H2 configuration")

    @classmethod
    def load(cls):
        values = {}
        if (ROOT / ".env").is_file():
            for line in (ROOT / ".env").read_text().splitlines():
                if line.strip() and not line.lstrip().startswith("#"):
                    key, val = line.split("=", 1)
                    values[key.strip()] = val.strip().strip('"\'')
        values.update(os.environ)
        dyn_raw = values.get("FUTURES_DYNAMIC_ATR_TRAILING", "").strip().lower()
        if dyn_raw in ("", "1", "true", "yes", "on"):
            dynamic_atr = True
        elif dyn_raw in ("0", "false", "no", "off"):
            dynamic_atr = False
        else:
            raise ValueError(f"invalid FUTURES_DYNAMIC_ATR_TRAILING: {dyn_raw!r}")
        return cls(
            min_quote_volume_24h=float(values.get("FUTURES_MIN_QUOTE_VOLUME_24H", "5000000")),
            rank_change_size=int(values.get("FUTURES_RANK_CHANGE_SIZE", "25")),
            rank_volume_size=int(values.get("FUTURES_RANK_VOLUME_SIZE", values.get("FUTURES_RANK_TOP_N", "35"))),
            max_capital_usd=float(values.get("FUTURES_MAX_CAPITAL_USD", "500")),
            max_leverage=int(values.get("FUTURES_MAX_LEVERAGE", "8")),
            direction_mode=values.get("FUTURES_DIRECTION_MODE", "both").strip().lower() or "both",
            max_adverse_funding_rate=float(values.get("FUTURES_MAX_ADVERSE_FUNDING_RATE", "0") or "0"),
            dynamic_atr_trailing=dynamic_atr,
            api_key=values.get("FUTURES_BINANCE_API_KEY", ""),
            api_secret=values.get("FUTURES_BINANCE_API_SECRET", ""),
            webhook=values.get("FUTURES_FEISHU_WEBHOOK", ""),
            webhook_secret=values.get("FUTURES_FEISHU_SECRET", ""),
            webhook_mentions=tuple(
                x.strip()
                for x in values.get("FUTURES_FEISHU_MENTIONS", values.get("WEBHOOK_MENTIONS", "")).split(",")
                if x.strip()
            ),
            webhook_mention_level=values.get(
                "FUTURES_FEISHU_MENTION_LEVEL", values.get("WEBHOOK_MENTION_LEVEL", "all")
            ).strip().lower() or "all",
        )
