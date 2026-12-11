"""
Binance Stocks 美股 ETF 全自动执行工程 — 配置与策略冻结参数模块 (v2.1 安全加固版)
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Tuple

# 目录与文件路径
LIVE_DIR: Path = Path(__file__).resolve().parent
PROJECT_ROOT: Path = LIVE_DIR
ENV_FILE: Path = LIVE_DIR / ".env"
STATE_FILE: Path = LIVE_DIR / "state.json"
PENDING_PLAN_FILE: Path = LIVE_DIR / "pending_plan.json"
LOCK_FILE: Path = LIVE_DIR / ".live_bot.lock"
LOGS_DIR: Path = LIVE_DIR / "logs"
AUDIT_LOG_FILE: Path = LOGS_DIR / "execution_audit.csv"
EARN_AUDIT_LOG_FILE: Path = LOGS_DIR / "earn_audit.csv"
EARN_LOCK_FILE: Path = LIVE_DIR / ".earn_optimizer.lock"

# 多稳定币动态活期默认白名单与单币仓位上限（占总闲置现金比例，可在 .env 覆盖）
DEFAULT_EARN_WHITELIST: List[str] = ["USDC", "USDT", "RLUSD", "U", "USD1"]
DEFAULT_EARN_COIN_CAPS: Dict[str, float] = {
    "USDC": 1.00,   # 美股结算主币，无上限
    "USDT": 0.60,   # 一线高流动性稳定币
    "RLUSD": 0.50,  # 美国 NYDFS+OCC 双监管，BNY 托管
    "U": 0.35,      # 币安生态稳定币（BVI 离岸主体，设上限控制集中度）
    "USD1": 0.25,   # 曾出现 -6% 瞬时脱锚，严控单币上限并开启双向脱锚保护
}

# 正式冻结的美股候选池 1（避开 QQQ，与场外纳指定投互补）
US_LIVE_POOL: Dict[str, Dict[str, object]] = {
    "SPY": {"name": "标普500ETF", "weight": 0.25},
    "SMH": {"name": "美国半导体ETF", "weight": 0.25},
    "SCHD": {"name": "美股红利低波ETF", "weight": 0.25},
    "GLD": {"name": "美股黄金ETF", "weight": 0.25},
}

# 探路脚本额外探测的空仓停泊标的（超短美债 ETF）
PROBE_EXTRA_TICKERS: Dict[str, str] = {
    "SGOV": "0-3月超短美债ETF(空仓停泊候选)",
}

# 冻结的 v2.0（方案 A）策略核心参数（与回测 100% 一致，禁止随意改动）
LONG_MA: int = 200
BUFFER_PCT: float = 0.02
ATR_WINDOW: int = 20
ATR_STOP_MULT: float = 4.5
COOLDOWN_DAYS: int = 10
VOL_WINDOW: int = 60
REBALANCE_DRIFT_THRESHOLD: float = 0.05  # 每月首个评估周五偏离 > 5% 才调仓

# 6 道安全护栏硬性阈值
PROBE_SPREAD_WARN_PCT: float = 0.002     # probe_binance.py 点差 > 0.2% 标红警告
EXEC_SPREAD_BLOCK_PCT: float = 0.003     # live_bot.py 买入/调仓减仓点差 > 0.3% 暂停下单并告警
EXEC_EXIT_SPREAD_BLOCK_PCT: float = 0.015  # live_bot.py 止损/清仓放宽至 1.5%（防极端行情锁死逃生门，仅防异常坏报价）
LIMIT_BUY_SLIPPAGE: float = 0.002        # 限价买入 = 卖一价 × 1.002
LIMIT_SELL_SLIPPAGE: float = 0.002       # 限价卖出 = 买一价 × 0.998
BUY_FEE_RESERVE_RATIO: float = 0.005     # 买入前预留 0.5% 资金缓冲（覆盖手续费 + 限价上浮）
DUST_POSITION_USD: float = 5.0           # 低于 $5（平台 minNotional）的不可交易碎股微尘视作策略空仓
MAX_SELL_CHUNKS: int = 6                 # 盈利持仓超单笔上限时，止损/清仓最多自动拆分为 6 笔顺序卖出
RTH_START_HHMM: tuple[int, int] = (9, 35)
RTH_END_HHMM: tuple[int, int] = (11, 0)


def _load_dotenv_file(path: Path = ENV_FILE) -> None:
    """零依赖加载 .env 文件（仅填充未在系统环境变量中设置的键）。"""
    if not path.exists():
        return
    with open(path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


@dataclass(frozen=True)
class RuntimeSettings:
    api_key: str
    api_secret: str
    base_url: str
    proxy_url: str
    webhook_url: str
    wallet_type: str
    max_order_usd: float
    max_total_order_usd: float
    sim_init_cash_usd: float
    webhook_mentions: Tuple[str, ...] = ()     # 飞书/企微卡片 @ 提醒名单（支持邮箱/open_id/user_id/all，留空不 @）
    webhook_mention_level: str = "all"         # @ 触发级别：all(全部) / important(绿橙红) / alert(仅橙红告警) / none(关闭)
    auto_earn_idle_usdc: bool = True
    earn_min_subscribe_usd: float = 10.0
    earn_keep_cash_buffer_usd: float = 0.0
    earn_whitelist: Tuple[str, ...] = ("USDC", "USDT", "RLUSD", "U", "USD1")
    earn_coin_caps: Dict[str, float] | None = None
    earn_max_buy_depeg_pct: float = 0.0025     # 换入非 USDC 稳定币前：偏离 1.0 超 ±0.25% 拒买
    earn_max_sell_depeg_pct: float = 0.0030    # 换回 USDC 前：偏离 1.0 超 ±0.30% 拒割肉并告警
    earn_max_swap_spread_pct: float = 0.0015   # 现货稳定币对点差超 0.15% 拒换
    earn_min_apr_advantage: float = 0.003      # 跨稳定币搬运最小年化利差门槛 (+0.3%)
    earn_min_move_usd: float = 100.0           # 跨稳定币单次搬运最小金额 ($100)
    earn_max_single_swap_usd: float = 2000.0   # 单笔稳定币互换硬熔断上限 ($2000)
    shared_ledger_file: str = ""

    @property
    def shared_ledger_path(self) -> Path | None:
        return LIVE_DIR / self.shared_ledger_file if self.shared_ledger_file else None

    def get_earn_cap(self, asset: str) -> float:
        caps = self.earn_coin_caps if self.earn_coin_caps is not None else DEFAULT_EARN_COIN_CAPS
        return float(caps.get(asset.upper(), 0.25))

    @property
    def has_credentials(self) -> bool:
        return (
            bool(self.api_key)
            and bool(self.api_secret)
            and "your_binance_api" not in self.api_key
            and "your_binance_api" not in self.api_secret
        )

    @property
    def proxies(self) -> Dict[str, str] | None:
        if not self.proxy_url:
            return None
        return {"http": self.proxy_url, "https": self.proxy_url}


def load_runtime_settings() -> RuntimeSettings:
    """读取 .env 并返回强类型运行配置；仅允许使用 MAIN（现货钱包，与 Simple Earn 无缝闭环，推荐）或 CARD（资金钱包）。"""
    _load_dotenv_file(ENV_FILE)
    wallet = os.environ.get("BINANCE_WALLET_TYPE", "MAIN").strip().upper()
    if wallet not in {"MAIN", "CARD"}:
        raise ValueError(
            f"不支持 BINANCE_WALLET_TYPE={wallet}：仅允许 MAIN（现货钱包，支持活期直连免划转）或 CARD（资金钱包）。"
        )
    auto_earn_raw = os.environ.get("AUTO_EARN_IDLE_USDC", "true").strip().lower()
    auto_earn = auto_earn_raw in {"1", "true", "yes", "on"}

    wl_raw = os.environ.get("EARN_WHITELIST", ",".join(DEFAULT_EARN_WHITELIST)).strip()
    wl = tuple(dict.fromkeys(x.strip().upper() for x in wl_raw.split(",") if x.strip())) or tuple(DEFAULT_EARN_WHITELIST)
    if "USDC" not in wl:
        wl = ("USDC",) + wl

    caps = dict(DEFAULT_EARN_COIN_CAPS)
    caps_raw = os.environ.get("EARN_COIN_CAPS", "").strip()
    if caps_raw:
        for pair in caps_raw.split(","):
            if ":" in pair:
                k, v = pair.split(":", 1)
                caps[k.strip().upper()] = max(0.0, min(1.0, float(v.strip())))

    mentions_raw = os.environ.get("WEBHOOK_MENTIONS", "").strip()
    webhook_mentions = tuple(dict.fromkeys(x.strip() for x in mentions_raw.split(",") if x.strip()))
    mention_level = os.environ.get("WEBHOOK_MENTION_LEVEL", "all").strip().lower() or "all"
    if mention_level not in {"all", "important", "alert", "none", "off"}:
        raise ValueError(
            f"不支持 WEBHOOK_MENTION_LEVEL={mention_level}：仅允许 all / important / alert / none。"
        )

    return RuntimeSettings(
        api_key=os.environ.get("BINANCE_API_KEY", "").strip(),
        api_secret=os.environ.get("BINANCE_API_SECRET", "").strip(),
        base_url=os.environ.get("BINANCE_BASE_URL", "https://api.binance.com").strip().rstrip("/"),
        proxy_url=os.environ.get("PROXY_URL", "").strip(),
        webhook_url=os.environ.get("WEBHOOK_URL", "").strip(),
        wallet_type=wallet,
        max_order_usd=float(os.environ.get("MAX_ORDER_USD", "1000")),
        max_total_order_usd=float(os.environ.get("MAX_TOTAL_ORDER_USD", "4000")),
        sim_init_cash_usd=float(os.environ.get("SIM_INIT_CASH_USD", "5000")),
        webhook_mentions=webhook_mentions,
        webhook_mention_level=mention_level,
        auto_earn_idle_usdc=auto_earn,
        earn_min_subscribe_usd=float(os.environ.get("EARN_MIN_SUBSCRIBE_USD", "10")),
        earn_keep_cash_buffer_usd=float(os.environ.get("EARN_KEEP_CASH_BUFFER_USD", "0")),
        earn_whitelist=wl,
        earn_coin_caps=caps,
        earn_max_buy_depeg_pct=float(os.environ.get("EARN_MAX_BUY_DEPEG_PCT", "0.0025")),
        earn_max_sell_depeg_pct=float(os.environ.get("EARN_MAX_SELL_DEPEG_PCT", "0.0030")),
        earn_max_swap_spread_pct=float(os.environ.get("EARN_MAX_SWAP_SPREAD_PCT", "0.0015")),
        earn_min_apr_advantage=float(os.environ.get("EARN_MIN_APR_ADVANTAGE", "0.003")),
        earn_min_move_usd=float(os.environ.get("EARN_MIN_MOVE_USD", "100")),
        earn_max_single_swap_usd=float(os.environ.get("EARN_MAX_SINGLE_SWAP_USD", "2000")),
        shared_ledger_file=os.environ.get("SHARED_LEDGER_FILE", "").strip(),
    )


def get_pool_symbols() -> List[str]:
    return list(US_LIVE_POOL.keys())


def get_pool_names() -> Dict[str, str]:
    return {s: str(meta["name"]) for s, meta in US_LIVE_POOL.items()}
