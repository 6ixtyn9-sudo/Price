"""Pre-specified low-degree-of-freedom US equity and ETF strategies.

Implements three structural daily strategies with fixed economic priors and
zero combinatorial rule-mining:
  - ``etf_momentum`` : skip-week risk-adjusted cross-sectional dual momentum
    across liquid macro/sector ETFs, rotating to uptrending defensive havens
    (or cash) during confirmed SPY bear regimes.
  - ``dual_sleeve``  : combines a cross-sectional ETF trend sleeve with a
    bull-regime oversold ETF pullback sleeve that exits on short-term mean
    reversion recovery.
  - ``hierarchical`` : top-down three-tier filter (SPY macro regime -> top-half
    Sector ETF relative strength -> uptrending liquid leader experiencing an
    orderly pullback without earnings-shock gap-downs).

The exact same indicator panel and decision functions power both the historical
portfolio backtester (``price.backtest``) and live signal generation
(``scan_strategy_signals`` -> ``scripts/paper_trade.py``).
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Dict, Iterable, List, Mapping, Optional, Set, Tuple

import numpy as np
import pandas as pd

from price.config import is_equity
from price.cost_model import CostModel, default_cost_model
from price.external_data import is_blackout
from price.leverage import total_open_notional
from price.position_manager import (
    ExitPolicy,
    check_exits,
    claiming_entry_rows,
    get_today_realized_pnl,
    recover_entry_context_for_symbol,
)
from price.risk_limits import (
    RiskLimits,
    check_entry,
    check_sector_concentration_cap,
    risk_group_key,
)
from price.stop_manager import reconcile_stops
from price.stops import load_stop_states
from price.trading import get_open_orders, get_open_positions, load_trade_journal
from price.warehouse import load_from_warehouse

STRATEGY_NAMES: Tuple[str, ...] = (
    "dual_sleeve",
    "hierarchical",
    "etf_momentum",
)

LOCKED_DEPLOYMENT_STRATEGY: str = "dual_sleeve"

LIVE_ELIGIBLE_STRATEGIES: Tuple[str, ...] = (
    "dual_sleeve",
    "etf_momentum",
)

RETIRED_LIVE_STRATEGIES: Tuple[str, ...] = (
    "hierarchical",
)

BENCHMARK_SYMBOL = "SPY"

CORE_RISK_ETFS: Tuple[str, ...] = (
    "SPY", "QQQ", "IWM", "DIA",
    "XLK", "XLF", "XLE", "XLI", "XLV", "XLY", "XLP", "XLU", "XLRE", "XLC",
    "SMH", "XOP", "XME", "IYT", "XBI", "KRE", "XRT", "USO",
)

DEFENSIVE_ETFS: Tuple[str, ...] = (
    "GLD", "IEF", "TLT",
)

SECTOR_BENCHMARK_ETFS: Dict[str, str] = {
    "SEMI_TECH": "XLK",
    "FIN": "XLF",
    "NRG": "XLE",
    "HLTH": "XLV",
    "IND": "XLI",
    "CONS": "XLY",
    "COMM": "XLC",
    "UTIL_REIT": "XLU",
}

# Research-only static large-cap basket for `hierarchical` (not point-in-time
# constituent-adjusted; `hierarchical` is retired from live trading in favor of
# survivorship-free broad/sector ETFs under `etf_momentum`).
LIQUID_LEADERS: Tuple[str, ...] = (
    # Semis & Tech
    "AAPL", "MSFT", "NVDA", "AVGO", "AMD", "KLAC", "LRCX", "AMAT", "TXN", "QCOM",
    "ORCL", "CRM", "ADBE", "ACN", "INTC",
    # Communication
    "META", "GOOGL", "NFLX", "DIS", "CMCSA", "VZ",
    # Financials
    "JPM", "BAC", "GS", "V", "MA",
    # Healthcare
    "LLY", "UNH", "JNJ", "ABBV", "MRK", "TMO", "ABT", "DHR", "PFE",
    # Consumer
    "AMZN", "TSLA", "WMT", "PG", "HD", "COST", "MCD", "PEP", "KO", "NKE",
    # Industrials, Materials & Energy
    "CAT", "GE", "HON", "CSX", "LIN", "CVX", "XOM",
)

SYMBOL_CLUSTER_MAP: Dict[str, str] = {
    # Broad US index
    "SPY": "broad_index", "DIA": "broad_index", "IWM": "broad_index",
    # Semis & Tech
    "QQQ": "semi_tech", "XLK": "semi_tech", "SMH": "semi_tech", "SOXX": "semi_tech",
    "AAPL": "semi_tech", "MSFT": "semi_tech", "NVDA": "semi_tech", "AVGO": "semi_tech",
    "AMD": "semi_tech", "KLAC": "semi_tech", "LRCX": "semi_tech", "AMAT": "semi_tech",
    "TXN": "semi_tech", "QCOM": "semi_tech", "ORCL": "semi_tech", "CRM": "semi_tech",
    "ADBE": "semi_tech", "ACN": "semi_tech", "INTC": "semi_tech",
    # Communication
    "XLC": "comm_media", "META": "comm_media", "GOOGL": "comm_media", "GOOG": "comm_media",
    "NFLX": "comm_media", "DIS": "comm_media", "CMCSA": "comm_media", "VZ": "comm_media",
    # Financials
    "XLF": "financials", "KRE": "financials", "KBE": "financials",
    "JPM": "financials", "BAC": "financials", "GS": "financials", "V": "financials", "MA": "financials",
    # Energy & Materials
    "XLE": "energy_materials", "XOP": "energy_materials", "USO": "energy_materials",
    "XME": "energy_materials", "CVX": "energy_materials", "XOM": "energy_materials", "LIN": "energy_materials",
    # Industrials & Transports
    "XLI": "industrials", "IYT": "industrials",
    "CAT": "industrials", "GE": "industrials", "HON": "industrials", "CSX": "industrials",
    # Healthcare & Biotech
    "XLV": "healthcare", "XBI": "healthcare", "IBB": "healthcare",
    "LLY": "healthcare", "UNH": "healthcare", "JNJ": "healthcare", "ABBV": "healthcare",
    "MRK": "healthcare", "TMO": "healthcare", "ABT": "healthcare", "DHR": "healthcare", "PFE": "healthcare",
    # Cyclical & Defensive Consumer
    "XLY": "consumer", "XRT": "consumer", "AMZN": "consumer", "TSLA": "consumer",
    "HD": "consumer", "MCD": "consumer", "NKE": "consumer",
    "XLP": "defensive_equity", "WMT": "defensive_equity", "PG": "defensive_equity",
    "COST": "defensive_equity", "PEP": "defensive_equity", "KO": "defensive_equity",
    # Utilities & Real Estate
    "XLU": "defensive_equity", "XLRE": "defensive_equity", "IYR": "defensive_equity", "SPG": "defensive_equity",
    # Defensive Havens
    "IEF": "duration_rates", "TLT": "duration_rates",
    "GLD": "gold_commodities",
}


def cluster_for_symbol(symbol: str) -> str:
    sym = str(symbol or "").strip().upper()
    return SYMBOL_CLUSTER_MAP.get(sym, sym.lower() or "unclassified")


def strategy_universe(strategy_name: str) -> List[str]:
    """Return the deduplicated symbol universe required by `strategy_name`."""
    name = str(strategy_name or "").strip().lower()
    if name not in STRATEGY_NAMES:
        raise ValueError(f"Unknown strategy {strategy_name!r}; expected one of {STRATEGY_NAMES}")
    base = list(CORE_RISK_ETFS) + list(DEFENSIVE_ETFS)
    if name == "hierarchical":
        base.extend(LIQUID_LEADERS)
    seen: Set[str] = set()
    ordered: List[str] = []
    for sym in base:
        if sym not in seen:
            seen.add(sym)
            ordered.append(sym)
    return ordered


def format_strategy_slice(strategy_name: str, sleeve: str, cluster: str) -> str:
    """Canonical slice label compatible with risk_group_key and position_manager."""
    return f"strategy={strategy_name} + sleeve={sleeve} + cluster={cluster}"


@dataclass(frozen=True)
class StrategyParameters:
    """Fixed institutional priors shared across the pre-specified strategies."""

    recovery_ma_window: int = 5
    pullback_ma_window: int = 20
    medium_ma_window: int = 50
    defensive_ma_window: int = 100
    long_ma_window: int = 200
    atr_window: int = 14
    vol_window: int = 20
    momentum_skip_bars: int = 5
    momentum_medium_bars: int = 63
    momentum_long_bars: int = 126
    pullback_short_bars: int = 3
    pullback_atr_threshold: float = -1.25
    pullback_vol_sigma_threshold: float = -1.75
    max_single_day_shock_sigma: float = 4.0
    vix_panic_level: float = 35.0
    vix_panic_ratio: float = 1.25
    momentum_max_positions: int = 4
    momentum_hold_rank_buffer: int = 6
    dual_trend_slots: int = 3
    dual_pullback_slots: int = 2
    hierarchical_max_positions: int = 5
    defensive_max_positions: int = 2
    trend_stop_atr_mult: float = 2.5
    pullback_stop_atr_mult: float = 2.0
    trend_exit_horizon: int = 20
    pullback_exit_horizon: int = 7
    hierarchical_exit_horizon: int = 8
    missing_bar_liquidation_grace: int = 3


@dataclass(frozen=True)
class SymbolMetrics:
    """Point-in-time indicator snapshot for a single symbol at bar close."""

    symbol: str
    bar_ts_utc: pd.Timestamp
    open_adj: float
    high_adj: float
    low_adj: float
    close_adj: float
    sma_recovery: float
    sma_pullback: float
    sma_medium: float
    sma_defensive: float
    sma_long: float
    atr: float
    daily_vol: float
    ret_day: float
    ret_short: float
    ret_medium_skip: float
    ret_long_skip: float
    ret_medium_raw: float
    momentum_score: float
    atr_extension: float


@dataclass(frozen=True)
class MarketSnapshot:
    """Cross-sectional point-in-time market state on a single trading date."""

    as_of: pd.Timestamp
    metrics: Mapping[str, SymbolMetrics]
    vix_close: Optional[float] = None
    vix_sma: Optional[float] = None
    blackout: bool = False


@dataclass(frozen=True)
class CandidateEntry:
    """Ranked entry candidate produced by a strategy evaluation."""

    symbol: str
    strategy: str
    sleeve: str
    cluster: str
    score: float
    close_adj: float
    atr: float
    stop_atr_mult: float
    exit_horizon: int
    bar_ts_utc: pd.Timestamp
    conviction: float = 1.0
    rationale: str = ""

    @property
    def slice_combination(self) -> str:
        return format_strategy_slice(self.strategy, self.sleeve, self.cluster)


@dataclass(frozen=True)
class StrategyExit:
    """Explicit strategy-level exit trigger for an open symbol."""

    symbol: str
    reason: str


@dataclass
class DailyStrategyPlan:
    """Complete decision output of a strategy on one trading day."""

    strategy: str
    as_of: pd.Timestamp
    macro_regime: str
    vix_panic: bool
    blackout: bool
    entries: List[CandidateEntry] = field(default_factory=list)
    exits: List[StrategyExit] = field(default_factory=list)
    qualifying_sectors: List[str] = field(default_factory=list)


def compute_indicator_frame(
    df: pd.DataFrame,
    params: Optional[StrategyParameters] = None,
) -> pd.DataFrame:
    """Compute strictly backward-looking daily indicators for one symbol."""
    p = params or StrategyParameters()
    if df is None or df.empty:
        return pd.DataFrame()

    work = df.sort_values("bar_ts_utc").drop_duplicates(subset=["bar_ts_utc"], keep="last").copy()
    work["bar_ts_utc"] = pd.to_datetime(work["bar_ts_utc"], utc=True)

    close_col = "close_adj" if "close_adj" in work.columns else "close_raw"
    open_col = "open_adj" if "open_adj" in work.columns else close_col
    high_col = "high_adj" if "high_adj" in work.columns else close_col
    low_col = "low_adj" if "low_adj" in work.columns else close_col

    close = pd.to_numeric(work[close_col], errors="coerce")
    open_px = pd.to_numeric(work[open_col], errors="coerce").fillna(close)
    high_px = pd.to_numeric(work[high_col], errors="coerce").fillna(close)
    low_px = pd.to_numeric(work[low_col], errors="coerce").fillna(close)

    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high_px - low_px,
            (high_px - prev_close).abs(),
            (low_px - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    # Simple rolling mean True Range (`SMA(TR, atr_window)`), shared identically
    # across backtest indicator panels and live volatility sizing.
    atr = tr.rolling(p.atr_window, min_periods=p.atr_window).mean()

    ret_day = close.pct_change(1)
    ret_short = close.pct_change(p.pullback_short_bars)
    daily_vol = ret_day.rolling(p.vol_window, min_periods=p.vol_window).std()
    mom_vol = ret_day.rolling(p.momentum_medium_bars, min_periods=p.vol_window).std()

    sma_recovery = close.rolling(p.recovery_ma_window, min_periods=p.recovery_ma_window).mean()
    sma_pullback = close.rolling(p.pullback_ma_window, min_periods=p.pullback_ma_window).mean()
    sma_medium = close.rolling(p.medium_ma_window, min_periods=p.medium_ma_window).mean()
    sma_defensive = close.rolling(p.defensive_ma_window, min_periods=p.defensive_ma_window).mean()
    sma_long = close.rolling(p.long_ma_window, min_periods=p.long_ma_window).mean()

    shifted_recent = close.shift(p.momentum_skip_bars)
    ret_medium_skip = shifted_recent / close.shift(p.momentum_medium_bars) - 1.0
    ret_long_skip = shifted_recent / close.shift(p.momentum_long_bars) - 1.0
    ret_medium_raw = close / close.shift(p.momentum_medium_bars) - 1.0

    safe_mom_vol = mom_vol.where(mom_vol > 1e-8, np.nan)
    safe_atr = atr.where(atr > 1e-8, np.nan)
    momentum_score = 0.5 * (ret_medium_skip / safe_mom_vol) + 0.5 * (ret_long_skip / safe_mom_vol)
    atr_extension = (close - sma_pullback) / safe_atr

    out = pd.DataFrame(
        {
            "bar_ts_utc": work["bar_ts_utc"].reset_index(drop=True),
            "bar_date": work["bar_ts_utc"].dt.normalize().reset_index(drop=True),
            "open_adj": open_px.to_numpy(),
            "high_adj": high_px.to_numpy(),
            "low_adj": low_px.to_numpy(),
            "close_adj": close.to_numpy(),
            "sma_recovery": sma_recovery.to_numpy(),
            "sma_pullback": sma_pullback.to_numpy(),
            "sma_medium": sma_medium.to_numpy(),
            "sma_defensive": sma_defensive.to_numpy(),
            "sma_long": sma_long.to_numpy(),
            "atr": atr.to_numpy(),
            "daily_vol": daily_vol.to_numpy(),
            "ret_day": ret_day.to_numpy(),
            "ret_short": ret_short.to_numpy(),
            "ret_medium_skip": ret_medium_skip.to_numpy(),
            "ret_long_skip": ret_long_skip.to_numpy(),
            "ret_medium_raw": ret_medium_raw.to_numpy(),
            "momentum_score": momentum_score.to_numpy(),
            "atr_extension": atr_extension.to_numpy(),
        }
    )
    return out.drop_duplicates(subset=["bar_date"], keep="last").reset_index(drop=True)


def build_symbol_panel(
    frames: Mapping[str, pd.DataFrame],
    params: Optional[StrategyParameters] = None,
) -> Dict[str, pd.DataFrame]:
    """Precompute indexed daily indicator frames for a dictionary of symbols."""
    panel: Dict[str, pd.DataFrame] = {}
    for sym, raw in frames.items():
        ind = compute_indicator_frame(raw, params=params)
        if not ind.empty:
            panel[str(sym).upper()] = ind.set_index("bar_date", drop=False)
    return panel


def row_to_symbol_metrics(symbol: str, row: pd.Series) -> SymbolMetrics:
    return SymbolMetrics(
        symbol=symbol,
        bar_ts_utc=pd.Timestamp(row["bar_ts_utc"]),
        open_adj=float(row["open_adj"]),
        high_adj=float(row["high_adj"]),
        low_adj=float(row["low_adj"]),
        close_adj=float(row["close_adj"]),
        sma_recovery=float(row["sma_recovery"]),
        sma_pullback=float(row["sma_pullback"]),
        sma_medium=float(row["sma_medium"]),
        sma_defensive=float(row["sma_defensive"]),
        sma_long=float(row["sma_long"]),
        atr=float(row["atr"]),
        daily_vol=float(row["daily_vol"]),
        ret_day=float(row["ret_day"]),
        ret_short=float(row["ret_short"]),
        ret_medium_skip=float(row["ret_medium_skip"]),
        ret_long_skip=float(row["ret_long_skip"]),
        ret_medium_raw=float(row["ret_medium_raw"]),
        momentum_score=float(row["momentum_score"]),
        atr_extension=float(row["atr_extension"]),
    )


def snapshot_from_panel(
    panel: Mapping[str, pd.DataFrame],
    as_of: pd.Timestamp,
    vix_series: Optional[pd.DataFrame] = None,
) -> MarketSnapshot:
    """Extract a cross-sectional `MarketSnapshot` for `as_of` without look-ahead."""
    day = pd.Timestamp(as_of)
    if day.tzinfo is None:
        day = day.tz_localize("UTC")
    else:
        day = day.tz_convert("UTC")
    day_norm = day.normalize()

    metrics: Dict[str, SymbolMetrics] = {}
    for sym, indexed in panel.items():
        if day_norm in indexed.index:
            row = indexed.loc[day_norm]
            if isinstance(row, pd.DataFrame):
                row = row.iloc[-1]
            metrics[sym] = row_to_symbol_metrics(sym, row)

    vix_close: Optional[float] = None
    vix_sma: Optional[float] = None
    if vix_series is not None and not vix_series.empty and "bar_ts_utc" in vix_series.columns:
        vix_col = (
            "vix_close"
            if "vix_close" in vix_series.columns
            else ("close_adj" if "close_adj" in vix_series.columns else None)
        )
        if vix_col is not None:
            vix_ts = pd.to_datetime(vix_series["bar_ts_utc"], utc=True, errors="coerce")
            elig = vix_series.loc[vix_ts <= day_norm + pd.Timedelta(hours=23, minutes=59)]
            if not elig.empty:
                vix_close = float(elig[vix_col].iloc[-1])
                if len(elig) >= 20:
                    vix_sma = float(elig[vix_col].iloc[-20:].mean())

    return MarketSnapshot(
        as_of=day_norm,
        metrics=metrics,
        vix_close=vix_close,
        vix_sma=vix_sma,
        blackout=bool(is_blackout(day_norm + pd.Timedelta(hours=20))),
    )


def _finite(*vals: float) -> bool:
    return all(v is not None and not math.isnan(float(v)) and math.isfinite(float(v)) for v in vals)


def classify_macro_regime(
    spy: Optional[SymbolMetrics],
    vix_close: Optional[float] = None,
    vix_sma: Optional[float] = None,
    params: Optional[StrategyParameters] = None,
) -> Tuple[str, bool]:
    """Classify SPY macro regime ('bull' | 'neutral' | 'bear' | 'unknown') + VIX panic."""
    p = params or StrategyParameters()
    vix_panic = False
    if vix_close is not None and math.isfinite(vix_close):
        if vix_close >= p.vix_panic_level:
            if vix_sma is None or not math.isfinite(vix_sma) or vix_close >= p.vix_panic_ratio * vix_sma:
                vix_panic = True

    if spy is None or not _finite(spy.close_adj, spy.sma_medium, spy.sma_long):
        return "unknown", vix_panic

    if spy.close_adj > spy.sma_long and spy.sma_medium >= spy.sma_long:
        return "bull", vix_panic
    if spy.close_adj < spy.sma_long and spy.sma_medium < spy.sma_long:
        return "bear", vix_panic
    return "neutral", vix_panic


def _defensive_candidates(
    snapshot: MarketSnapshot,
    strategy_name: str,
    params: StrategyParameters,
) -> List[CandidateEntry]:
    """Qualifying defensive ETFs (GLD / IEF / TLT) in their own confirmed uptrend."""
    ranked: List[CandidateEntry] = []
    for sym in DEFENSIVE_ETFS:
        m = snapshot.metrics.get(sym)
        if m is None or not _finite(m.close_adj, m.sma_defensive, m.atr, m.ret_medium_raw):
            continue
        if m.close_adj > m.sma_defensive and m.ret_medium_raw > 0.0 and m.atr > 0.0:
            score = m.momentum_score if _finite(m.momentum_score) else m.ret_medium_raw
            ranked.append(
                CandidateEntry(
                    symbol=sym,
                    strategy=strategy_name,
                    sleeve="defensive",
                    cluster=cluster_for_symbol(sym),
                    score=float(score),
                    close_adj=m.close_adj,
                    atr=m.atr,
                    stop_atr_mult=params.trend_stop_atr_mult,
                    exit_horizon=params.trend_exit_horizon,
                    bar_ts_utc=m.bar_ts_utc,
                    conviction=0.85,
                    rationale="spy_bear_defensive_uptrend",
                )
            )
    ranked.sort(key=lambda c: c.score, reverse=True)
    selected: List[CandidateEntry] = []
    used_clusters: Set[str] = set()
    for cand in ranked:
        if cand.cluster in used_clusters:
            continue
        used_clusters.add(cand.cluster)
        selected.append(cand)
        if len(selected) >= params.defensive_max_positions:
            break
    return selected


def _rank_etf_trends(
    snapshot: MarketSnapshot,
    strategy_name: str,
    params: StrategyParameters,
    include_gold: bool = True,
) -> List[CandidateEntry]:
    """Rank risk ETFs (+ optional GLD) by skip-week risk-adjusted dual momentum."""
    universe = list(CORE_RISK_ETFS) + (["GLD"] if include_gold else [])
    eligible: List[CandidateEntry] = []
    for sym in universe:
        m = snapshot.metrics.get(sym)
        if m is None or not _finite(m.close_adj, m.sma_long, m.atr, m.ret_long_skip, m.momentum_score):
            continue
        if m.close_adj <= m.sma_long or m.ret_long_skip <= 0.0 or m.atr <= 0.0:
            continue
        eligible.append(
            CandidateEntry(
                symbol=sym,
                strategy=strategy_name,
                sleeve="trend",
                cluster=cluster_for_symbol(sym),
                score=float(m.momentum_score),
                close_adj=m.close_adj,
                atr=m.atr,
                stop_atr_mult=params.trend_stop_atr_mult,
                exit_horizon=params.trend_exit_horizon,
                bar_ts_utc=m.bar_ts_utc,
                conviction=1.0,
                rationale="dual_momentum_uptrend",
            )
        )
    eligible.sort(key=lambda c: c.score, reverse=True)
    return eligible


def _is_orderly_pullback(m: SymbolMetrics, params: StrategyParameters) -> bool:
    """True when an uptrending asset experiences a controlled pullback without a crash gap."""
    if not _finite(
        m.close_adj,
        m.sma_pullback,
        m.sma_medium,
        m.sma_long,
        m.atr,
        m.daily_vol,
        m.ret_day,
        m.ret_short,
        m.atr_extension,
    ):
        return False
    if m.atr <= 0.0 or m.daily_vol <= 0.0:
        return False
    # Structural primary uptrend required
    if not (m.close_adj > m.sma_long and m.sma_medium >= m.sma_long):
        return False
    # Anti-earnings-shock / crash-bar guard
    if m.ret_day <= -params.max_single_day_shock_sigma * m.daily_vol:
        return False
    # Oversold pullback vs 20-day mean or 3-day sigma flush, still below 5-day recovery mean
    oversold_atr = m.atr_extension <= params.pullback_atr_threshold
    oversold_ret = m.ret_short <= params.pullback_vol_sigma_threshold * m.daily_vol
    not_yet_recovered = not _finite(m.sma_recovery) or m.close_adj < m.sma_recovery
    return (oversold_atr or oversold_ret) and not_yet_recovered


def evaluate_etf_momentum(
    snapshot: MarketSnapshot,
    open_symbols: Optional[Iterable[str]] = None,
    params: Optional[StrategyParameters] = None,
) -> DailyStrategyPlan:
    """Pure ETF Cross-Sectional Momentum with dual-momentum bear protection."""
    p = params or StrategyParameters()
    held = {str(s).upper() for s in (open_symbols or ())}
    spy = snapshot.metrics.get(BENCHMARK_SYMBOL)
    regime, vix_panic = classify_macro_regime(spy, snapshot.vix_close, snapshot.vix_sma, p)

    plan = DailyStrategyPlan(
        strategy="etf_momentum",
        as_of=snapshot.as_of,
        macro_regime=regime,
        vix_panic=vix_panic,
        blackout=snapshot.blackout,
    )

    if regime == "bear":
        defensive = _defensive_candidates(snapshot, "etf_momentum", p)
        defensive_keep = {c.symbol for c in defensive}
        for sym in sorted(held):
            if sym not in defensive_keep:
                plan.exits.append(StrategyExit(sym, "spy_bear_regime_rotation"))
        if not snapshot.blackout:
            plan.entries = [c for c in defensive if c.symbol not in held]
        return plan

    # Bull / Neutral / Unknown: rank risk ETFs + GLD
    ranked = _rank_etf_trends(snapshot, "etf_momentum", p, include_gold=True)
    rank_by_symbol = {c.symbol: idx + 1 for idx, c in enumerate(ranked)}

    # Exit non-risk defensive bond ETFs when SPY is back in bull, or trend-broken/low-rank holdings
    kept_clusters: Set[str] = set()
    active_kept_count = 0
    for sym in sorted(held):
        if sym in ("IEF", "TLT") and regime == "bull":
            plan.exits.append(StrategyExit(sym, "spy_bull_exit_defensive_rates"))
            continue
        m = snapshot.metrics.get(sym)
        rnk = rank_by_symbol.get(sym)
        if m is None or not _finite(m.close_adj, m.sma_long):
            kept_clusters.add(cluster_for_symbol(sym))
            active_kept_count += 1
            continue
        if m.close_adj <= m.sma_long:
            plan.exits.append(StrategyExit(sym, "trend_broken_below_long_sma"))
        elif rnk is None or rnk > p.momentum_hold_rank_buffer:
            plan.exits.append(StrategyExit(sym, f"momentum_rank_dropped_outside_buffer({rnk})"))
        else:
            kept_clusters.add(cluster_for_symbol(sym))
            active_kept_count += 1

    if snapshot.blackout or vix_panic:
        return plan

    slots_left = max(0, p.momentum_max_positions - active_kept_count)
    for cand in ranked:
        if slots_left <= 0:
            break
        if cand.symbol in held or cand.cluster in kept_clusters:
            continue
        kept_clusters.add(cand.cluster)
        plan.entries.append(cand)
        slots_left -= 1

    return plan


def evaluate_dual_sleeve(
    snapshot: MarketSnapshot,
    open_symbols: Optional[Iterable[str]] = None,
    open_sleeves: Optional[Mapping[str, str]] = None,
    params: Optional[StrategyParameters] = None,
) -> DailyStrategyPlan:
    """Dual-Sleeve ETF strategy: Cross-Sectional Trend + Bull-Regime Pullbacks."""
    p = params or StrategyParameters()
    held = {str(s).upper() for s in (open_symbols or ())}
    sleeves = {str(k).upper(): str(v).lower() for k, v in (open_sleeves or {}).items()}
    spy = snapshot.metrics.get(BENCHMARK_SYMBOL)
    regime, vix_panic = classify_macro_regime(spy, snapshot.vix_close, snapshot.vix_sma, p)

    plan = DailyStrategyPlan(
        strategy="dual_sleeve",
        as_of=snapshot.as_of,
        macro_regime=regime,
        vix_panic=vix_panic,
        blackout=snapshot.blackout,
    )

    if regime == "bear":
        defensive = _defensive_candidates(snapshot, "dual_sleeve", p)
        defensive_keep = {c.symbol for c in defensive}
        for sym in sorted(held):
            if sym not in defensive_keep:
                plan.exits.append(StrategyExit(sym, "spy_bear_regime_dismount"))
        if not snapshot.blackout:
            plan.entries = [c for c in defensive if c.symbol not in held]
        return plan

    ranked_trend = _rank_etf_trends(snapshot, "dual_sleeve", p, include_gold=True)
    trend_rank = {c.symbol: idx + 1 for idx, c in enumerate(ranked_trend)}
    trend_buffer = p.dual_trend_slots + 2

    kept_trend = 0
    kept_pullback = 0
    used_clusters: Set[str] = set()

    for sym in sorted(held):
        sleeve = sleeves.get(sym, "trend")
        if sym in ("IEF", "TLT") and regime == "bull":
            plan.exits.append(StrategyExit(sym, "spy_bull_exit_defensive_rates"))
            continue
        m = snapshot.metrics.get(sym)
        if m is None or not _finite(m.close_adj, m.sma_long):
            if sleeve == "pullback":
                kept_pullback += 1
            else:
                kept_trend += 1
            used_clusters.add(cluster_for_symbol(sym))
            continue
        if sleeve == "pullback":
            if m.close_adj < m.sma_long:
                plan.exits.append(StrategyExit(sym, "pullback_structural_trend_broken"))
            elif _finite(m.sma_recovery) and m.close_adj >= m.sma_recovery:
                plan.exits.append(StrategyExit(sym, "pullback_mean_reversion_recovered"))
            else:
                kept_pullback += 1
                used_clusters.add(cluster_for_symbol(sym))
        else:
            rnk = trend_rank.get(sym)
            if m.close_adj <= m.sma_long:
                plan.exits.append(StrategyExit(sym, "trend_broken_below_long_sma"))
            elif rnk is None or rnk > trend_buffer:
                plan.exits.append(StrategyExit(sym, f"trend_rank_outside_buffer({rnk})"))
            else:
                kept_trend += 1
                used_clusters.add(cluster_for_symbol(sym))

    if snapshot.blackout or vix_panic:
        return plan

    # 1. Fill Trend Sleeve slots first
    selected_symbols = set(held)
    trend_slots_left = max(0, p.dual_trend_slots - kept_trend)
    for cand in ranked_trend:
        if trend_slots_left <= 0:
            break
        if cand.symbol in selected_symbols or cand.cluster in used_clusters:
            continue
        plan.entries.append(cand)
        selected_symbols.add(cand.symbol)
        used_clusters.add(cand.cluster)
        trend_slots_left -= 1

    # 2. Fill Pullback Sleeve slots when SPY is above its 200-day trend
    spy_above_long = spy is not None and _finite(spy.close_adj, spy.sma_long) and spy.close_adj > spy.sma_long
    if spy_above_long:
        pullback_cands: List[CandidateEntry] = []
        for sym in CORE_RISK_ETFS:
            if sym in selected_symbols:
                continue
            m = snapshot.metrics.get(sym)
            if m is None or not _is_orderly_pullback(m, p):
                continue
            trend_boost = max(0.0, m.momentum_score) if _finite(m.momentum_score) else 0.0
            pb_score = abs(min(m.atr_extension, -0.5)) * (1.0 + 0.25 * trend_boost)
            pullback_cands.append(
                CandidateEntry(
                    symbol=sym,
                    strategy="dual_sleeve",
                    sleeve="pullback",
                    cluster=cluster_for_symbol(sym),
                    score=float(pb_score),
                    close_adj=m.close_adj,
                    atr=m.atr,
                    stop_atr_mult=p.pullback_stop_atr_mult,
                    exit_horizon=p.pullback_exit_horizon,
                    bar_ts_utc=m.bar_ts_utc,
                    conviction=1.0,
                    rationale="uptrend_etf_oversold_pullback",
                )
            )
        pullback_cands.sort(key=lambda c: c.score, reverse=True)
        total_dual_slots = p.dual_trend_slots + p.dual_pullback_slots
        pb_slots_left = min(
            max(0, p.dual_pullback_slots - kept_pullback),
            max(0, total_dual_slots - kept_trend - kept_pullback),
        )
        for cand in pullback_cands:
            if pb_slots_left <= 0:
                break
            if cand.cluster in used_clusters:
                continue
            plan.entries.append(cand)
            selected_symbols.add(cand.symbol)
            used_clusters.add(cand.cluster)
            pb_slots_left -= 1

    return plan


def evaluate_hierarchical(
    snapshot: MarketSnapshot,
    open_symbols: Optional[Iterable[str]] = None,
    open_sleeves: Optional[Mapping[str, str]] = None,
    params: Optional[StrategyParameters] = None,
) -> DailyStrategyPlan:
    """Three-tier top-down strategy: Macro Regime -> Sector Strength -> Leader Pullback."""
    from price.universe import get_symbol_sector

    p = params or StrategyParameters()
    held = {str(s).upper() for s in (open_symbols or ())}
    sleeves = {str(k).upper(): str(v).lower() for k, v in (open_sleeves or {}).items()}
    spy = snapshot.metrics.get(BENCHMARK_SYMBOL)
    regime, vix_panic = classify_macro_regime(spy, snapshot.vix_close, snapshot.vix_sma, p)

    plan = DailyStrategyPlan(
        strategy="hierarchical",
        as_of=snapshot.as_of,
        macro_regime=regime,
        vix_panic=vix_panic,
        blackout=snapshot.blackout,
    )

    if regime == "bear":
        defensive = _defensive_candidates(snapshot, "hierarchical", p)
        defensive_keep = {c.symbol for c in defensive}
        for sym in sorted(held):
            if sym not in defensive_keep:
                plan.exits.append(StrategyExit(sym, "spy_bear_regime_dismount"))
        if not snapshot.blackout:
            plan.entries = [c for c in defensive if c.symbol not in held]
        return plan

    # Tier 2: Rank Sector ETFs by skip-week risk-adjusted relative strength
    sector_scores: Dict[str, float] = {}
    for sector_code, etf_sym in SECTOR_BENCHMARK_ETFS.items():
        sm = snapshot.metrics.get(etf_sym)
        if sm is None or not _finite(sm.close_adj, sm.sma_medium, sm.momentum_score):
            continue
        if sm.close_adj > sm.sma_medium:
            sector_scores[sector_code] = float(sm.momentum_score)

    qualifying_sectors: Set[str] = set()
    if sector_scores:
        vals = sorted(sector_scores.values())
        median_score = vals[len(vals) // 2]
        qualifying_sectors = {sec for sec, sc in sector_scores.items() if sc >= median_score}
    plan.qualifying_sectors = sorted(qualifying_sectors)

    # Evaluate exits on open holdings
    active_kept = 0
    cluster_counts: Dict[str, int] = {}
    sector_counts: Dict[str, int] = {}
    for sym in sorted(held):
        sleeve = sleeves.get(sym, "leader_pullback")
        if sym in ("IEF", "TLT") and regime == "bull":
            plan.exits.append(StrategyExit(sym, "spy_bull_exit_defensive_rates"))
            continue
        m = snapshot.metrics.get(sym)
        if m is None or not _finite(m.close_adj, m.sma_long):
            continue
        if sleeve == "defensive":
            if not _finite(m.sma_defensive) or m.close_adj <= m.sma_defensive:
                plan.exits.append(StrategyExit(sym, "defensive_trend_broken"))
            else:
                active_kept += 1
            continue

        if m.close_adj < m.sma_long:
            plan.exits.append(StrategyExit(sym, "leader_structural_trend_broken"))
        elif _finite(m.sma_recovery) and m.close_adj >= m.sma_recovery:
            plan.exits.append(StrategyExit(sym, "leader_pullback_recovered"))
        else:
            active_kept += 1
            cl = cluster_for_symbol(sym)
            cluster_counts[cl] = cluster_counts.get(cl, 0) + 1
            sec = get_symbol_sector(sym)
            if sec:
                sector_counts[sec] = sector_counts.get(sec, 0) + 1

    spy_above_long = spy is not None and _finite(spy.close_adj, spy.sma_long) and spy.close_adj > spy.sma_long
    if snapshot.blackout or vix_panic or not spy_above_long or not qualifying_sectors:
        return plan

    # Tier 3: Select orderly pullbacks among uptrending leaders in top-half sectors
    candidates: List[CandidateEntry] = []
    pool = list(LIQUID_LEADERS) + list(SECTOR_BENCHMARK_ETFS.values())
    seen_pool: Set[str] = set()
    for sym in pool:
        if sym in seen_pool or sym in held:
            continue
        seen_pool.add(sym)
        sec = get_symbol_sector(sym)
        if sec not in qualifying_sectors:
            continue
        m = snapshot.metrics.get(sym)
        if m is None or not _is_orderly_pullback(m, p):
            continue
        if not _finite(m.ret_medium_raw) or m.ret_medium_raw <= 0.0:
            continue
        sec_strength = max(0.0, sector_scores.get(sec, 0.0))
        score = abs(min(m.atr_extension, -0.5)) * (1.0 + 0.35 * sec_strength)
        candidates.append(
            CandidateEntry(
                symbol=sym,
                strategy="hierarchical",
                sleeve="leader_pullback",
                cluster=cluster_for_symbol(sym),
                score=float(score),
                close_adj=m.close_adj,
                atr=m.atr,
                stop_atr_mult=p.pullback_stop_atr_mult,
                exit_horizon=p.hierarchical_exit_horizon,
                bar_ts_utc=m.bar_ts_utc,
                conviction=1.0,
                rationale=f"sector={sec}_leader_pullback",
            )
        )

    candidates.sort(key=lambda c: c.score, reverse=True)
    slots_left = max(0, p.hierarchical_max_positions - active_kept)
    for cand in candidates:
        if slots_left <= 0:
            break
        sec = get_symbol_sector(cand.symbol)
        if cluster_counts.get(cand.cluster, 0) >= 2:
            continue
        if sec and sector_counts.get(sec, 0) >= 2:
            continue
        plan.entries.append(cand)
        cluster_counts[cand.cluster] = cluster_counts.get(cand.cluster, 0) + 1
        if sec:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        slots_left -= 1

    return plan


def evaluate_strategy(
    strategy_name: str,
    snapshot: MarketSnapshot,
    open_symbols: Optional[Iterable[str]] = None,
    open_sleeves: Optional[Mapping[str, str]] = None,
    params: Optional[StrategyParameters] = None,
) -> DailyStrategyPlan:
    """Dispatch point-in-time evaluation for any registered strategy."""
    name = str(strategy_name or "").strip().lower()
    if name == "etf_momentum":
        return evaluate_etf_momentum(snapshot, open_symbols=open_symbols, params=params)
    if name == "dual_sleeve":
        return evaluate_dual_sleeve(
            snapshot, open_symbols=open_symbols, open_sleeves=open_sleeves, params=params
        )
    if name == "hierarchical":
        return evaluate_hierarchical(
            snapshot, open_symbols=open_symbols, open_sleeves=open_sleeves, params=params
        )
    raise ValueError(f"Unknown strategy {strategy_name!r}; expected one of {STRATEGY_NAMES}")


def compute_volatility_sized_qty(
    price: float,
    atr: float,
    stop_atr_mult: float,
    max_notional: float,
    equity: Optional[float],
    risk_fraction: float,
    conviction: float = 1.0,
) -> int:
    """Two-rail position sizing: min(notional cap, R-dollar volatility budget)."""
    if not _finite(price) or price <= 0.0 or max_notional <= 0.0:
        return 0
    conv = max(0.0, min(1.25, float(conviction)))
    qty_notional = int(math.floor((conv * max_notional) / price))
    if equity is None or not _finite(equity, atr, stop_atr_mult) or equity <= 0.0 or atr <= 0.0 or stop_atr_mult <= 0.0:
        return max(0, qty_notional)
    stop_distance = stop_atr_mult * atr
    risk_dollars = conv * float(risk_fraction) * float(equity)
    qty_risk = int(math.floor(risk_dollars / stop_distance))
    return max(0, min(qty_notional, qty_risk))


def expected_latest_completed_session(
    reference_utc: Optional[datetime] = None,
) -> Optional[pd.Timestamp]:
    """Return the date-normalized UTC timestamp of the most recent completed NYSE session."""
    ref = reference_utc if reference_utc is not None else datetime.now(timezone.utc)
    ref_ts = pd.Timestamp(ref)
    if ref_ts.tzinfo is None:
        ref_ts = ref_ts.tz_localize("UTC")
    else:
        ref_ts = ref_ts.tz_convert("UTC")

    start_str = (ref_ts - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
    end_str = (ref_ts + pd.Timedelta(days=2)).strftime("%Y-%m-%d")
    try:
        import pandas_market_calendars as mcal

        nyse = mcal.get_calendar("NYSE")
        sched = nyse.schedule(start_date=start_str, end_date=end_str)
        if sched.empty:
            return None
        closes = pd.to_datetime(sched["market_close"], utc=True)
        completed = sched.loc[closes <= ref_ts]
        if completed.empty:
            return None
        latest_idx = pd.Timestamp(completed.index[-1])
        return pd.Timestamp(latest_idx.date(), tz="UTC")
    except Exception:  # noqa: BLE001
        return None


def is_daily_bar_fresh(
    latest_bar_ts: pd.Timestamp,
    reference_utc: Optional[datetime] = None,
) -> Tuple[bool, Optional[pd.Timestamp]]:
    """Verify `latest_bar_ts` is at least as recent as the latest completed NYSE session.

    Fails closed `(False, None)` if the NYSE market calendar cannot be loaded.
    """
    expected = expected_latest_completed_session(reference_utc=reference_utc)
    if expected is None:
        return False, None
    bar_ts = pd.Timestamp(latest_bar_ts)
    if bar_ts.tzinfo is None:
        bar_ts = bar_ts.tz_localize("UTC")
    else:
        bar_ts = bar_ts.tz_convert("UTC")
    return bar_ts.date() >= expected.date(), expected


def _recover_open_entry_dates(open_stop_states: Mapping[str, object]) -> Dict[str, pd.Timestamp]:
    """Recover normalized UTC entry session dates for open symbols from journal/stops."""
    entry_dates: Dict[str, pd.Timestamp] = {}
    journal = load_trade_journal()
    if journal is not None and not journal.empty and "action" in journal.columns and "symbol" in journal.columns:
        entries = journal[journal["action"].astype(str) == "entry"].copy()
        if not entries.empty:
            status_series = (
                entries["broker_status"]
                if "broker_status" in entries.columns
                else entries.get("status", pd.Series("", index=entries.index))
            )
            status = status_series.astype(str).str.lower()
            entries = entries[status.isin({"filled", "partially_filled", "closed"})].copy()
        if not entries.empty:
            try:
                claimed = claiming_entry_rows(journal, entries)
            except Exception:  # noqa: BLE001
                claimed = entries.groupby("symbol").tail(1)
            for _, row in claimed.iterrows():
                sym = str(row.get("symbol", "") or "").strip().upper()
                raw_ts = row.get("entry_bar_ts") or row.get("timestamp_utc") or row.get("submitted_at")
                parsed = pd.to_datetime(raw_ts, errors="coerce", utc=True)
                if sym and pd.notna(parsed):
                    entry_dates[sym] = pd.Timestamp(parsed).normalize()

    for sym, st_state in (open_stop_states or {}).items():
        sym_up = str(sym or "").strip().upper()
        if sym_up and sym_up not in entry_dates:
            opened_raw = getattr(st_state, "opened_at", None)
            parsed = pd.to_datetime(opened_raw, errors="coerce", utc=True)
            if pd.notna(parsed):
                entry_dates[sym_up] = pd.Timestamp(parsed).normalize()
    return entry_dates


def _load_open_strategy_context() -> Tuple[Dict[str, str], Dict[str, str]]:
    """Recover (symbol -> slice_label, symbol -> sleeve) from trade_journal / fallback."""
    labels: Dict[str, str] = {}
    sleeves: Dict[str, str] = {}
    journal = load_trade_journal()
    if journal is not None and not journal.empty and "action" in journal.columns:
        entries = journal[journal["action"].astype(str) == "entry"].copy()
        if not entries.empty:
            status_series = (
                entries["broker_status"]
                if "broker_status" in entries.columns
                else entries.get("status", pd.Series("", index=entries.index))
            )
            status = status_series.astype(str).str.lower()
            entries = entries[status.isin({"filled", "partially_filled", "closed"})].copy()
        if not entries.empty:
            qty_col = "filled_qty" if "filled_qty" in entries.columns else "qty"
            if qty_col in entries.columns:
                entries["_qty"] = pd.to_numeric(entries[qty_col], errors="coerce").fillna(0.0)
                entries = entries[entries["_qty"] > 0].copy()
        if not entries.empty and "timestamp_utc" in entries.columns:
            entries["ts"] = pd.to_datetime(entries["timestamp_utc"], errors="coerce", utc=True)
            entries = entries.sort_values("ts").dropna(subset=["ts"])
        if not entries.empty:
            try:
                claimed = claiming_entry_rows(journal, entries)
            except Exception:  # noqa: BLE001
                claimed = entries.groupby("symbol").tail(1)
            for _, row in claimed.iterrows():
                sym = str(row.get("symbol", "") or "").strip().upper()
                lbl = str(
                    row.get("slice_combination", "")
                    or row.get("slice_label", "")
                    or ""
                ).strip()
                if sym and lbl:
                    labels[sym] = lbl

    open_pos_df = get_open_positions()
    if open_pos_df is not None and not open_pos_df.empty and "symbol" in open_pos_df.columns:
        for raw_sym in open_pos_df["symbol"].dropna().tolist():
            sym = str(raw_sym).strip().upper()
            if sym and sym not in labels:
                ctx = recover_entry_context_for_symbol(sym)
                if ctx and ctx.get("slice_combination"):
                    labels[sym] = str(ctx["slice_combination"])

    for sym, lbl in labels.items():
        for part in lbl.split("+"):
            part = part.strip()
            if part.startswith("sleeve="):
                sleeves[sym] = part.split("=", 1)[1].strip()
    return labels, sleeves


def scan_strategy_signals(
    strategy_name: str,
    limits: Optional[RiskLimits] = None,
    dry_run: bool = False,
    exit_policy: Optional[ExitPolicy] = None,
    cost_model: Optional[CostModel] = None,
    entry_sync_blocked: bool = False,
    reconciliation_health: Optional[dict] = None,
    params: Optional[StrategyParameters] = None,
    reference_utc: Optional[datetime] = None,
    enforce_bar_freshness: bool = False,
    allow_retired_research: bool = False,
) -> List[dict]:
    """Live execution adapter: runs stops, exits, and daily strategy scan."""
    name = str(strategy_name or "").strip().lower()
    if name not in STRATEGY_NAMES:
        raise ValueError(f"Unknown strategy {strategy_name!r}; expected one of {STRATEGY_NAMES}")
    if name in RETIRED_LIVE_STRATEGIES and not allow_retired_research:
        raise ValueError(
            f"Strategy {name!r} is retired from live trading; locked deployment candidate is {LOCKED_DEPLOYMENT_STRATEGY!r}."
        )

    now_ts = reference_utc if reference_utc is not None else datetime.now(timezone.utc)
    limits = limits or RiskLimits()
    cost_model = cost_model or default_cost_model()
    p = params or StrategyParameters()
    signals: List[dict] = []

    open_positions_df = get_open_positions()
    open_positions_list = [
        pos for pos in (
            open_positions_df.to_dict("records")
            if open_positions_df is not None and not open_positions_df.empty
            else []
        )
        if is_equity(str(pos.get("symbol", "")).strip().upper())
    ]
    open_orders_df = get_open_orders()
    open_orders_list = [
        ord_row for ord_row in (
            open_orders_df.to_dict("records")
            if open_orders_df is not None and not open_orders_df.empty
            else []
        )
        if is_equity(str(ord_row.get("symbol", "")).strip().upper())
    ]

    today_pnl = get_today_realized_pnl()
    open_slice_labels, open_sleeves = _load_open_strategy_context()

    # 1. Position-manager exit checks:
    #    - Legacy non-strategy lots (e.g. SPG) retain caller's full `exit_policy`.
    #    - Strategy-owned lots (`strategy=...`) run pure horizon + `+1R` winner-hold
    #      with zero un-backtested profit-lock / tail-watchdog exits for 1:1 parity.
    emitted_exit_symbols: Set[str] = set()
    if open_positions_list and open_positions_df is not None and not open_positions_df.empty:
        sym_series = open_positions_df["symbol"].astype(str).str.strip().str.upper()
        is_strategy_lot = sym_series.map(lambda s: "strategy=" in str(open_slice_labels.get(s, "")))
        legacy_df = open_positions_df.loc[~is_strategy_lot]
        strat_df = open_positions_df.loc[is_strategy_lot]

        pm_exits: List[dict] = []
        if not legacy_df.empty:
            try:
                pm_exits.extend(check_exits(legacy_df, open_slice_labels, exit_policy=exit_policy))
            except Exception as exc:  # noqa: BLE001
                print(f"  legacy exit-check failed: {exc}")

        if not strat_df.empty:
            strategy_parity_policy = ExitPolicy(
                horizon_bars=p.trend_exit_horizon,
                respect_r_multiple_gate=True,
                profit_policy=None,
                pure_horizon_exits=True,
                watchdog=None,
            )
            try:
                strat_exits = check_exits(strat_df, open_slice_labels, exit_policy=strategy_parity_policy)
            except Exception as exc:  # noqa: BLE001
                print(f"  strategy exit-check failed: {exc}")
                strat_exits = []
            for intent in strat_exits:
                if intent.get("action") == "exit":
                    raw_reason = str(intent.get("reason", "") or "")
                    if not raw_reason.startswith("strategy_exit"):
                        intent = {**intent, "reason": f"strategy_exit (horizon): {raw_reason}"}
                pm_exits.append(intent)

        for intent in pm_exits:
            if intent.get("action") == "exit":
                emitted_exit_symbols.add(str(intent.get("symbol", "")).upper())
            signals.append({
                "kind": "exit_intent",
                **intent,
                "timestamp_utc": now_ts.isoformat(),
            })

    # 2. Broker-side protective stop reconciliation (covers legacy SPG and strategy lots)
    try:
        stop_intents = reconcile_stops(open_positions_df, limits, dry_run=dry_run)
    except Exception as exc:  # noqa: BLE001
        print(f"  stop-reconciliation failed: {exc}")
        stop_intents = []
    for intent in stop_intents:
        signals.append({
            "kind": "stop_intent",
            **intent,
            "timestamp_utc": now_ts.isoformat(),
        })

    open_stop_states = load_stop_states()

    # 3. Load daily warehouse bars for strategy universe + any strategy-owned open positions.
    #    Keep horizon-exiting symbols inside `strategy_owned_open` during `evaluate_strategy`
    #    (matching `backtest.py` Phase C and preventing same-pass wash-rebuy of a just-exited lot),
    #    while still netting all `emitted_exit_symbols` out of slot/risk caps in step 5.
    strategy_owned_open: Set[str] = set()
    for pos in open_positions_list:
        sym = str(pos.get("symbol", "")).strip().upper()
        lbl = open_slice_labels.get(sym, "")
        if f"strategy={name}" in lbl or (
            name == "dual_sleeve" and "strategy=etf_momentum" in lbl and "sleeve=trend" in lbl
        ):
            strategy_owned_open.add(sym)

    symbols_needed = sorted(set(strategy_universe(name)) | strategy_owned_open | {BENCHMARK_SYMBOL})
    raw_frames: Dict[str, pd.DataFrame] = {}
    for sym in symbols_needed:
        df = load_from_warehouse(sym, "1d")
        if df is not None and not df.empty:
            raw_frames[sym] = df

    if BENCHMARK_SYMBOL not in raw_frames:
        signals.append({
            "kind": "state_unavailable",
            "symbol": BENCHMARK_SYMBOL,
            "timeframe": "1d",
            "reason": "missing_spy_daily_warehouse",
            "timestamp_utc": now_ts.isoformat(),
        })
        return signals

    panel = build_symbol_panel(raw_frames, params=p)
    spy_panel = panel.get(BENCHMARK_SYMBOL)
    if spy_panel is None or spy_panel.empty:
        return signals

    latest_day = pd.Timestamp(spy_panel.index[-1])
    if enforce_bar_freshness:
        fresh, expected_session = is_daily_bar_fresh(latest_day, reference_utc=now_ts)
        if not fresh:
            stale_reason = (
                "calendar_unavailable: unable_to_verify_nyse_completed_session"
                if expected_session is None
                else (
                    f"stale_daily_bar: latest={latest_day.strftime('%Y-%m-%d')} "
                    f"< expected={expected_session.strftime('%Y-%m-%d')}"
                )
            )
            signals.append({
                "kind": "state_unavailable",
                "symbol": BENCHMARK_SYMBOL,
                "timeframe": "1d",
                "reason": stale_reason,
                "timestamp_utc": now_ts.isoformat(),
            })
            return signals

    # Per-symbol staleness / delisting parity check for held strategy-owned positions
    if strategy_owned_open:
        spy_session_dates = spy_panel.index.normalize()
        open_entry_dates = _recover_open_entry_dates(open_stop_states)
        for held_sym in sorted(list(strategy_owned_open)):
            sym_panel = panel.get(held_sym)
            valid_sym = (
                sym_panel.loc[sym_panel["close_adj"].notna()]
                if (sym_panel is not None and not sym_panel.empty and "close_adj" in sym_panel.columns)
                else pd.DataFrame()
            )
            if not valid_sym.empty:
                sym_last_day = pd.Timestamp(valid_sym.index[-1]).normalize()
                missing_sessions = int((spy_session_dates > sym_last_day).sum())
            else:
                entry_day = open_entry_dates.get(held_sym)
                if entry_day is not None:
                    missing_sessions = int((spy_session_dates > entry_day).sum())
                else:
                    missing_sessions = max(1, int(p.missing_bar_liquidation_grace))

            if p.missing_bar_liquidation_grace > 0 and missing_sessions >= p.missing_bar_liquidation_grace:
                signals.append({
                    "kind": "exit_intent",
                    "symbol": held_sym,
                    "slice_combination": open_slice_labels.get(held_sym, f"strategy={name}"),
                    "action": "exit",
                    "timeframe": "1d",
                    "reason": f"strategy_exit ({name}): stale_or_delisted_symbol({missing_sessions}d)",
                    "timestamp_utc": now_ts.isoformat(),
                })
                emitted_exit_symbols.add(held_sym)
                strategy_owned_open.discard(held_sym)
            elif missing_sessions > 0:
                signals.append({
                    "kind": "state_unavailable",
                    "symbol": held_sym,
                    "timeframe": "1d",
                    "reason": f"stale_held_symbol_bar({missing_sessions}d)",
                    "timestamp_utc": now_ts.isoformat(),
                })

    vix_df = None
    try:
        from price.external_data import fetch_vix_daily
        vix_df = fetch_vix_daily()
    except Exception:  # noqa: BLE001
        vix_df = None

    snapshot = snapshot_from_panel(panel, latest_day, vix_series=vix_df)
    # Use real-time calendar check for live execution day blackout as well
    live_blackout = bool(is_blackout(pd.Timestamp(now_ts).tz_convert("UTC")))
    if live_blackout and not snapshot.blackout:
        snapshot = MarketSnapshot(
            as_of=snapshot.as_of,
            metrics=snapshot.metrics,
            vix_close=snapshot.vix_close,
            vix_sma=snapshot.vix_sma,
            blackout=True,
        )

    plan = evaluate_strategy(
        name,
        snapshot,
        open_symbols=strategy_owned_open,
        open_sleeves=open_sleeves,
        params=p,
    )

    # 4. Emit explicit strategy-driven exits (mean-reversion recovery, rank drop, bear rotation)
    for st_exit in plan.exits:
        if st_exit.symbol in emitted_exit_symbols:
            continue
        signals.append({
            "kind": "exit_intent",
            "symbol": st_exit.symbol,
            "slice_combination": open_slice_labels.get(st_exit.symbol, f"strategy={name}"),
            "action": "exit",
            "timeframe": "1d",
            "reason": f"strategy_exit ({name}): {st_exit.reason}",
            "timestamp_utc": now_ts.isoformat(),
        })
        emitted_exit_symbols.add(st_exit.symbol)

    # 5. Net out positions scheduled for same-pass exit before sizing/risk-gating replacements
    remaining_open_positions = [
        pos for pos in open_positions_list
        if str(pos.get("symbol", "")).strip().upper() not in emitted_exit_symbols
    ]
    exposure_for_entry_gate = remaining_open_positions + open_orders_list
    open_positions_notional = total_open_notional(remaining_open_positions)
    active_stop_states = {
        sym: st_state
        for sym, st_state in open_stop_states.items()
        if str(sym).strip().upper() not in emitted_exit_symbols
    }

    exposure_symbols = {
        str(pos.get("symbol", "")).upper()
        for pos in exposure_for_entry_gate
        if pos.get("symbol")
    }
    open_position_risk_groups = {
        sym: risk_group_key(sym, lbl)
        for sym, lbl in open_slice_labels.items()
        if lbl and sym in exposure_symbols
    }
    sector_commit = list(exposure_for_entry_gate)

    buying_power = None
    if (
        getattr(limits, "target_leverage_multiple", 1.0) != 1.0
        and getattr(limits, "margin_cushion_pct", None)
    ):
        try:
            from price.trading import get_account_info
            buying_power = get_account_info().get("buying_power")
        except Exception:  # noqa: BLE001
            buying_power = None

    for cand in plan.entries:
        qty = compute_volatility_sized_qty(
            price=cand.close_adj,
            atr=cand.atr,
            stop_atr_mult=cand.stop_atr_mult,
            max_notional=limits.max_notional_per_position,
            equity=limits.account_equity_for_sizing,
            risk_fraction=limits.risk_fraction_per_trade,
            conviction=cand.conviction,
        )
        r_per_share = cand.stop_atr_mult * cand.atr if (cand.atr > 0 and cand.stop_atr_mult > 0) else 0.0
        if (
            qty > 0
            and r_per_share > 0.0
            and getattr(limits, "max_aggregate_open_risk_pct", None)
            and limits.account_equity_for_sizing
        ):
            from price.stops import check_aggregate_risk_budget
            _, cur_risk_detail = check_aggregate_risk_budget(
                proposed_r_dollars=0.0,
                states=active_stop_states,
                equity=limits.account_equity_for_sizing,
                max_aggregate_open_risk_pct=limits.max_aggregate_open_risk_pct,
            )
            cur_open_risk = float(cur_risk_detail.get("current_open_risk_dollars") or 0.0)
            risk_budget = float(limits.max_aggregate_open_risk_pct) * float(limits.account_equity_for_sizing)
            if cur_open_risk + qty * r_per_share > risk_budget:
                capped_qty = int(math.floor(max(0.0, risk_budget - cur_open_risk) / r_per_share))
                if capped_qty >= 1:
                    qty = capped_qty

        if qty > 0 and cand.close_adj > 0.0 and limits.account_equity_for_sizing:
            lev_mult = float(getattr(limits, "target_leverage_multiple", 1.0) or 1.0)
            gross_budget = float(limits.account_equity_for_sizing) * lev_mult
            if open_positions_notional + qty * cand.close_adj > gross_budget:
                cash_qty = int(math.floor(max(0.0, gross_budget - open_positions_notional) / cand.close_adj))
                if cash_qty >= 1:
                    qty = cash_qty

        candidate_group = risk_group_key(cand.symbol, cand.slice_combination)
        proposed_r_dollars = (
            r_per_share * qty if qty > 0 and r_per_share > 0.0 else None
        )

        knife_blocked = False
        knife_reason = None
        if getattr(limits, "knife_cooldown_days", 0) > 0:
            from price.stops import stopout_count_within_days
            recent_stopouts = stopout_count_within_days(cand.symbol, limits.knife_cooldown_days)
            if recent_stopouts > 0:
                knife_blocked = True
                knife_reason = (
                    f"blocked_by_knife_cooldown: {recent_stopouts} stop-out(s) in last "
                    f"{limits.knife_cooldown_days}d for {cand.symbol}"
                )

        if not dry_run:
            risk_result = check_entry(
                symbol=cand.symbol,
                qty=qty,
                price=cand.close_adj,
                limits=limits,
                open_positions=sector_commit,
                today_realized_pnl=today_pnl,
                side="long",
                symbol_risk_group=candidate_group,
                open_position_risk_groups=open_position_risk_groups,
                proposed_r_dollars=proposed_r_dollars,
                open_stop_states=active_stop_states,
                equity_for_risk_cap=limits.account_equity_for_sizing,
                open_positions_notional=open_positions_notional,
                buying_power=buying_power,
                timeframe="1d",
                slice_combination=cand.slice_combination,
                bin_mode="rolling",
            )
            gate_reasons = list(risk_result.reasons)
            tradable = risk_result.allowed
            if live_blackout:
                tradable = False
                gate_reasons.insert(0, "macro-event blackout (FOMC/CPI/NFP/OPEX); new entries paused")
            if entry_sync_blocked:
                tradable = False
                gate_reasons.insert(0, "broker reconciliation incomplete; new entry blocked")
            if knife_blocked and knife_reason:
                tradable = False
                gate_reasons.insert(0, knife_reason)
            risk_payload = {
                "allowed": tradable,
                "reasons": gate_reasons,
                "details": {**risk_result.details, "reconciliation_health": reconciliation_health},
            }
        else:
            gate_reasons = ["dry_run"]
            tradable = qty > 0 and not live_blackout and not entry_sync_blocked and not knife_blocked
            if not check_sector_concentration_cap(
                cand.symbol,
                sector_commit,
                max_per_sector=getattr(limits, "max_positions_per_sector", 2),
            ):
                tradable = False
                gate_reasons.append(f"blocked_by_sector_concentration_cap: sector limit reached for {cand.symbol}")
            if live_blackout:
                gate_reasons.append("macro-event blackout (FOMC/CPI/NFP/OPEX); new entries paused")
            if entry_sync_blocked:
                gate_reasons.append("broker reconciliation incomplete; new entry blocked")
            if knife_blocked and knife_reason:
                gate_reasons.append(knife_reason)
            risk_payload = {
                "allowed": tradable,
                "reasons": gate_reasons,
                "details": {"reconciliation_health": reconciliation_health},
            }

        sig = {
            "kind": "entry_signal",
            "symbol": cand.symbol,
            "timeframe": "1d",
            "slice_combination": cand.slice_combination,
            "bin_mode": "rolling",
            "matched": True,
            "tradable": tradable,
            "side": "long",
            "bar_ts_utc": cand.bar_ts_utc.isoformat(),
            "close_adj": cand.close_adj,
            "suggested_qty": qty,
            "suggested_side": "buy",
            "suggested_notional": round(qty * cand.close_adj, 2),
            "risk_group": candidate_group,
            "exit_horizon": cand.exit_horizon,
            "stop_atr_mult": cand.stop_atr_mult,
            "sizing_atr": round(cand.atr, 8),
            "sizing_mode": "strategy_volatility_rail",
            "conviction": cand.conviction,
            "regime_symbol": BENCHMARK_SYMBOL,
            "regime": plan.macro_regime,
            "regime_favourable": plan.macro_regime != "bear" or cand.sleeve == "defensive",
            "strategy_score": round(cand.score, 4),
            "strategy_rationale": cand.rationale,
            "risk_check": risk_payload,
            "timestamp_utc": now_ts.isoformat(),
        }
        if tradable:
            sector_commit.append({"symbol": cand.symbol, "market_value": qty * cand.close_adj})
            open_position_risk_groups[cand.symbol] = candidate_group
            open_positions_notional += qty * cand.close_adj
            if r_per_share > 0.0 and qty > 0:
                from price.stops import StopState
                active_stop_states[cand.symbol] = StopState(
                    symbol=cand.symbol,
                    side="long",
                    qty=qty,
                    entry_price=cand.close_adj,
                    initial_stop_price=cand.close_adj - r_per_share,
                    current_stop_price=cand.close_adj - r_per_share,
                    r_per_share=r_per_share,
                    stage="initial",
                    extreme_price=cand.close_adj,
                )
        signals.append(sig)

    return signals
