"""
中长线 ETF 趋势跟踪系统 (v2.0 方案 A 冻结正式版) — 全局参数配置模块
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Literal, Optional

# 项目根目录与数据/产物目录（backtest/ 位于仓库子目录，数据缓存保持在仓库根目录 data/）
BASE_DIR: Path = Path(__file__).resolve().parent.parent
CACHE_DIR: Path = BASE_DIR / "data"
OUTPUT_DIR: Path = BASE_DIR / "output"
STATE_FILE: Path = BASE_DIR / "portfolio_state.json"
LIVE_TRADES_LOG: Path = OUTPUT_DIR / "live_trades_log.csv"

# 数据拉取配置
START_DATE: str = "20130101"       # 尽量拉取全历史，覆盖 5~10+ 年完整牛熊周期
END_DATE: str = "20991231"         # 自动拉取至最新交易日
ADJUST: str = "qfq"                # 前复权
CACHE_FORMAT: Literal["csv", "parquet"] = "csv"

# 正式冻结默认标的池（候选池 2：A股硬科技 + A股防守红利 + 全球避险黄金）
# 权重字段用于等权基准及等权模式；波动率倒数配仓模式下会自动按 60 日波动率动态分配
DEFAULT_ETF_POOL: Dict[str, Dict[str, object]] = {
    "588000": {"name": "科创50ETF", "weight": 0.25},
    "512480": {"name": "半导体ETF", "weight": 0.25},
    "512890": {"name": "红利低波ETF", "weight": 0.25},
    "518880": {"name": "黄金ETF", "weight": 0.25},
}


@dataclass(frozen=True)
class StrategyConfig:
    """ETF 趋势跟踪策略参数配置（v2.0 方案 A 冻结版，同时兼容 v1.0 对照）"""

    # 策略模式：
    # - "v2_trend_atr": v2.0 方案 A（长周期单均线 + 缓冲带 + ATR 移动止损 + 冷却期 + 波动率倒数配仓）
    # - "v1_ma_cross":  v1.0 原版（MA20/60 双均线金叉死叉 + 8% 固定成本硬止损）
    strategy_mode: Literal["v1_ma_cross", "v2_trend_atr"] = "v2_trend_atr"

    # --- 均线趋势参数（已冻结） ---
    short_ma: int = 20                     # 短期均线周期（仅 v1_ma_cross 使用）
    long_ma: int = 200                     # 长期均线周期（冻结：200 日年线）
    buffer_pct: float = 0.02               # 均线上下缓冲带（冻结：±2%）

    # --- 止损与止盈参数（已冻结） ---
    stop_loss_pct: float = 0.08            # 固定成本硬止损比例（仅 v1_ma_cross 使用）
    atr_window: int = 20                   # ATR 波动幅度计算窗口（冻结：20 个交易日）
    atr_stop_mult: Optional[float] = 4.5   # 移动止盈/止损宽度（冻结：从最高收盘价回落 4.5×ATR）
    atr_check_freq: Literal["eval_day", "daily"] = "eval_day"
    # ATR 检查频率（冻结："eval_day" = 仅每周五收盘检查）
    cooldown_days: int = 10                # 触发移动止损后的冷静期（冻结：10 个交易日）

    # --- 评估频率与仓位配比（已冻结） ---
    signal_freq: Literal["daily", "weekly_friday"] = "weekly_friday"
    # 评估频率（冻结：仅每周五收盘评估）
    weighting_mode: Literal["equal", "inv_vol"] = "inv_vol"
    # 配仓方式（冻结：60 日波动率倒数配仓）
    vol_window: int = 60                   # 波动率统计窗口（冻结：60 个交易日）
    enable_rebalance: bool = True          # 是否开启每月首个周五的偏离调仓检查
    rebalance_drift_threshold: float = 0.05  # 月度调仓防碎单阈值：偏离目标权重超过 5% 才加减仓

    # --- 摩擦成本与资金参数（默认采用严苛实盘口径） ---
    one_way_cost: float = 0.0015           # 单边交易成本（手续费 + 滑点 = 0.15%）
    cash_annual_rate: float = 0.012        # 空仓闲置资金年化停泊收益（1.2%）
    initial_capital: float = 1_000_000.0   # 回测默认初始资金（元）


# v1.0 参数高原网格（保留兼容）
SHORT_MA_GRID: List[int] = [15, 20, 25]
LONG_MA_GRID: List[int] = [50, 55, 60, 65, 70]

# v2.0 方案 A 参数高原测试网格（长期均线周期 × ATR 移动止损倍数）
V2_LONG_MA_GRID: List[int] = [100, 120, 150, 180, 200]
V2_ATR_MULT_GRID: List[float] = [3.5, 4.0, 4.5, 5.0, 5.5]

# 默认策略配置（v2.0 方案 A 正式冻结版）与 v1.0 历史对照配置
DEFAULT_STRATEGY_CONFIG = StrategyConfig()

V1_STRATEGY_CONFIG = StrategyConfig(
    strategy_mode="v1_ma_cross",
    short_ma=20,
    long_ma=60,
    buffer_pct=0.0,
    stop_loss_pct=0.08,
    atr_stop_mult=None,
    atr_check_freq="eval_day",
    cooldown_days=0,
    signal_freq="daily",
    weighting_mode="equal",
    enable_rebalance=False,
    one_way_cost=0.0015,
    cash_annual_rate=0.012,
)
