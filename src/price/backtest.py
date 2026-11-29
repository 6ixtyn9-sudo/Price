"""Event-driven daily portfolio backtester and out-of-sample evaluation suite.

Simulates the pre-specified strategies (`dual_sleeve`, `hierarchical`,
`etf_momentum`) alongside an equal-cost `SPY` buy-and-hold benchmark on daily
warehouse bars, enforcing:
  - Volatility R-sizing and per-position notional caps
  - Correlated cluster and GICS sector concentration caps
  - Aggregate open-risk budget
  - Intrabar protective stops (with overnight gap-through-stop fill pricing),
    +1R breakeven ratchet, and chandelier trailing stops
  - Horizon exits with +1R winner-hold suppression
  - Decomposed round-trip spread + slippage costs (`CostModel`)
  - Both `near_close` (15:35-16:00 ET target window) and `next_open` (1-day
    delay stress test with adverse-gap guard) execution modes
"""

from dataclasses import asdict, dataclass, field
import math
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from price.config import ETF_SYMBOLS
from price.cost_model import CostModel
from price.risk_limits import check_sector_concentration_cap
from price.strategies import (
    BENCHMARK_SYMBOL,
    RETIRED_LIVE_STRATEGIES,
    STRATEGY_NAMES,
    CandidateEntry,
    MarketSnapshot,
    StrategyParameters,
    build_symbol_panel,
    classify_macro_regime,
    compute_volatility_sized_qty,
    evaluate_strategy,
    row_to_symbol_metrics,
    snapshot_from_panel,
    strategy_universe,
)
from price.validation import (
    correlated_null_sharpe_dispersion,
    deflated_sharpe,
    effective_trials_from_correlations,
    load_registered_trial_count,
    mean_pairwise_correlation,
    probabilistic_sharpe,
)
from price.warehouse import load_from_warehouse

TRADING_DAYS_PER_YEAR = 252.0


@dataclass(frozen=True)
class BacktestConfig:
    """Portfolio simulation configuration."""

    initial_equity: float = 100_000.0
    max_open_positions: int = 5
    max_position_weight: float = 0.25
    risk_fraction_per_trade: float = 0.005
    max_aggregate_open_risk_pct: float = 0.03
    max_positions_per_sector: int = 2
    max_positions_per_cluster: int = 2
    trail_atr_multiple: float = 3.0
    breakeven_trigger_r: float = 1.0
    etf_leg_cost_bps: float = 2.0
    stock_leg_cost_bps: float = 5.0
    execution_timing: str = "live_delayed"  # "live_delayed" | "near_close" | "next_open"
    adverse_gap_atr_mult: float = 1.0
    delayed_entry_premium_atr_mult: float = 0.25
    delayed_entry_premium_cap_bps: float = 100.0
    delayed_adverse_atr_mult: float = 1.0
    delayed_adverse_cap_bps: float = 200.0
    delayed_fill_probability: float = 1.0
    delayed_fill_seed: int = 42
    effective_hypothesis_trials: int = 10
    min_cross_trial_sharpe_dispersion: float = 0.015
    missing_bar_liquidation_grace: int = 3
    warmup_bars: int = 205
    oos_split_fraction: float = 0.60


@dataclass
class OpenLot:
    """Mutable open position state inside the portfolio simulator."""

    symbol: str
    strategy: str
    sleeve: str
    cluster: str
    qty: int
    entry_date: pd.Timestamp
    entry_price: float
    entry_atr: float
    stop_atr_mult: float
    stop_price: float
    r_per_share: float
    highest_price: float
    exit_horizon: int
    bars_held: int = 0
    stage: str = "initial"
    last_known_close: float = 0.0
    missing_bar_streak: int = 0

    def current_open_risk_dollars(self) -> float:
        at_risk_per_share = max(0.0, self.entry_price - self.stop_price)
        return float(self.qty) * at_risk_per_share

    def unrealized_r(self, price: float) -> float:
        if self.r_per_share <= 0:
            return 0.0
        return (price - self.entry_price) / self.r_per_share


@dataclass(frozen=True)
class SimulatedTrade:
    """Completed round-trip trade record."""

    symbol: str
    strategy: str
    sleeve: str
    cluster: str
    qty: int
    entry_date: str
    exit_date: str
    entry_price: float
    exit_price: float
    net_pnl: float
    net_return_pct: float
    r_multiple: float
    bars_held: int
    exit_reason: str


@dataclass
class BacktestSummary:
    """Scalar performance and risk summary over a return window."""

    days: int = 0
    cagr: float = 0.0
    total_return: float = 0.0
    annual_vol: float = 0.0
    sharpe: float = 0.0
    sortino: float = 0.0
    max_drawdown: float = 0.0
    calmar: float = 0.0
    psr: float = 0.0
    avg_exposure_pct: float = 0.0
    annual_turnover: float = 0.0
    trade_count: int = 0
    win_rate: float = 0.0
    profit_factor: float = 0.0
    payoff_ratio: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class BacktestResult:
    """Full output of a single strategy simulation."""

    strategy: str
    execution_timing: str
    equity_curve: pd.DataFrame
    trades: List[SimulatedTrade]
    full_summary: BacktestSummary
    in_sample_summary: BacktestSummary
    out_of_sample_summary: BacktestSummary
    regime_breakdown: Dict[str, dict] = field(default_factory=dict)
    dsr_out_of_sample: Optional[float] = None
    registered_trials_used: Optional[int] = None
    effective_trials_used: Optional[float] = None
    mean_trial_correlation: Optional[float] = None
    fill_haircut_oos_sharpe: Optional[float] = None
    readiness_verdict: str = "HOLD"
    readiness_reasons: List[str] = field(default_factory=list)


def _leg_cost_fraction(symbol: str, cfg: BacktestConfig) -> float:
    bps = cfg.etf_leg_cost_bps if symbol in ETF_SYMBOLS else cfg.stock_leg_cost_bps
    return max(0.0, float(bps)) / 10_000.0


def compute_performance_metrics(
    curve: pd.DataFrame,
    trades: Sequence[SimulatedTrade],
    initial_equity: float,
) -> BacktestSummary:
    """Compute portfolio return, drawdown, risk-adjusted, and trade statistics."""
    if curve is None or len(curve) < 2:
        return BacktestSummary()

    eq = curve["equity"].to_numpy(dtype=float)
    rets = curve["daily_ret"].to_numpy(dtype=float)
    rets = rets[np.isfinite(rets)]
    n = len(rets)
    if n < 2 or eq[0] <= 0:
        return BacktestSummary(days=len(curve))

    total_ret = float(eq[-1] / eq[0] - 1.0)
    years = max(n / TRADING_DAYS_PER_YEAR, 1.0 / TRADING_DAYS_PER_YEAR)
    cagr = float((eq[-1] / eq[0]) ** (1.0 / years) - 1.0) if eq[-1] > 0 else -1.0

    mean_d = float(np.mean(rets))
    std_d = float(np.std(rets, ddof=1))
    ann_vol = std_d * math.sqrt(TRADING_DAYS_PER_YEAR)
    sharpe = (mean_d / std_d) * math.sqrt(TRADING_DAYS_PER_YEAR) if std_d > 1e-12 else 0.0

    downside = rets[rets < 0.0]
    downside_dev = float(np.sqrt(np.mean(np.minimum(rets, 0.0) ** 2))) * math.sqrt(TRADING_DAYS_PER_YEAR)
    sortino = (mean_d * TRADING_DAYS_PER_YEAR / downside_dev) if downside_dev > 1e-12 and len(downside) > 0 else 0.0

    running_max = np.maximum.accumulate(eq)
    drawdowns = np.where(running_max > 0, eq / running_max - 1.0, 0.0)
    max_dd = float(abs(np.min(drawdowns)))
    calmar = (cagr / max_dd) if max_dd > 1e-9 else 0.0

    if std_d > 1e-12 and n >= 10:
        z = (rets - mean_d) / std_d
        skew = float(np.mean(z ** 3))
        kurt = float(np.mean(z ** 4))
        daily_sr = mean_d / std_d
        psr = probabilistic_sharpe(daily_sr, benchmark_sr=0.0, n_obs=n, skewness=skew, kurtosis=kurt)
    else:
        psr = 0.0

    avg_exp = float(curve["exposure_pct"].mean()) if "exposure_pct" in curve.columns else 0.0
    total_traded = float(curve["traded_notional"].sum()) if "traded_notional" in curve.columns else 0.0
    avg_eq = float(np.mean(eq)) if len(eq) > 0 else initial_equity
    # Single-sided annualized portfolio turnover (`traded_notional` sums both buys and sells).
    ann_turnover = (0.5 * total_traded / max(avg_eq, 1.0)) / years

    start_d = str(curve["date"].iloc[0])[:10]
    end_d = str(curve["date"].iloc[-1])[:10]
    window_trades = [t for t in trades if start_d <= t.exit_date <= end_d]
    t_count = len(window_trades)
    if t_count > 0:
        wins = [t.net_pnl for t in window_trades if t.net_pnl > 0]
        losses = [abs(t.net_pnl) for t in window_trades if t.net_pnl < 0]
        win_rate = len(wins) / t_count
        gross_win = sum(wins)
        gross_loss = sum(losses)
        pf = (gross_win / gross_loss) if gross_loss > 1e-9 else (float("inf") if gross_win > 0 else 0.0)
        avg_win = (gross_win / len(wins)) if wins else 0.0
        avg_loss = (gross_loss / len(losses)) if losses else 0.0
        payoff = (avg_win / avg_loss) if avg_loss > 1e-9 else 0.0
    else:
        win_rate = 0.0
        pf = 0.0
        payoff = 0.0

    return BacktestSummary(
        days=n,
        cagr=round(cagr, 6),
        total_return=round(total_ret, 6),
        annual_vol=round(ann_vol, 6),
        sharpe=round(sharpe, 4),
        sortino=round(sortino, 4),
        max_drawdown=round(max_dd, 6),
        calmar=round(calmar, 4),
        psr=round(psr, 4),
        avg_exposure_pct=round(avg_exp, 4),
        annual_turnover=round(ann_turnover, 4),
        trade_count=t_count,
        win_rate=round(win_rate, 4),
        profit_factor=round(pf if math.isfinite(pf) else 99.0, 4),
        payoff_ratio=round(payoff, 4),
    )


def _compute_regime_breakdown(curve: pd.DataFrame) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    if curve is None or curve.empty or "regime" not in curve.columns:
        return out
    for reg in ("bull", "neutral", "bear"):
        sub = curve[curve["regime"] == reg]
        if sub.empty:
            out[reg] = {"days": 0, "ann_return": 0.0, "sharpe": 0.0, "avg_exposure_pct": 0.0}
            continue
        r = sub["daily_ret"].to_numpy(dtype=float)
        r = r[np.isfinite(r)]
        n = len(r)
        mean_r = float(np.mean(r)) if n > 0 else 0.0
        std_r = float(np.std(r, ddof=1)) if n > 1 else 0.0
        sr = (mean_r / std_r) * math.sqrt(TRADING_DAYS_PER_YEAR) if std_r > 1e-12 else 0.0
        out[reg] = {
            "days": n,
            "ann_return": round(mean_r * TRADING_DAYS_PER_YEAR, 4),
            "sharpe": round(sr, 4),
            "avg_exposure_pct": round(float(sub["exposure_pct"].mean()), 4),
        }
    return out


def run_portfolio_backtest(
    strategy_name: str,
    raw_frames: Mapping[str, pd.DataFrame],
    config: Optional[BacktestConfig] = None,
    params: Optional[StrategyParameters] = None,
    vix_series: Optional[pd.DataFrame] = None,
    panel: Optional[Mapping[str, pd.DataFrame]] = None,
) -> BacktestResult:
    """Run an event-driven daily portfolio simulation for `strategy_name`."""
    cfg = config or BacktestConfig()
    p = params or StrategyParameters()
    if cfg.execution_timing not in ("live_delayed", "near_close", "next_open"):
        raise ValueError(f"Unsupported execution_timing={cfg.execution_timing!r}")

    sym_panel = dict(panel) if panel is not None else build_symbol_panel(raw_frames, params=p)
    spy_df = sym_panel.get(BENCHMARK_SYMBOL)
    if spy_df is None or len(spy_df) <= cfg.warmup_bars + 5:
        empty_curve = pd.DataFrame(columns=["date", "equity", "daily_ret", "exposure_pct", "traded_notional", "regime"])
        return BacktestResult(
            strategy=strategy_name,
            execution_timing=cfg.execution_timing,
            equity_curve=empty_curve,
            trades=[],
            full_summary=BacktestSummary(),
            in_sample_summary=BacktestSummary(),
            out_of_sample_summary=BacktestSummary(),
        )

    dates = list(spy_df.index[cfg.warmup_bars :])
    cash = float(cfg.initial_equity)
    open_lots: Dict[str, OpenLot] = {}
    trades: List[SimulatedTrade] = []
    curve_rows: List[dict] = []

    pending_exits: Dict[str, str] = {}
    pending_entries: List[CandidateEntry] = []
    fill_rng = np.random.default_rng(int(cfg.delayed_fill_seed))

    def _close_lot(lot: OpenLot, raw_px: float, day: pd.Timestamp, reason: str) -> Tuple[float, float]:
        nonlocal cash
        cost_frac = _leg_cost_fraction(lot.symbol, cfg)
        fill_px = raw_px * (1.0 - cost_frac)
        proceeds = float(lot.qty) * fill_px
        cash += proceeds
        pnl = (fill_px - lot.entry_price) * float(lot.qty)
        ret_pct = (fill_px / lot.entry_price - 1.0) if lot.entry_price > 0 else 0.0
        r_mult = (fill_px - lot.entry_price) / lot.r_per_share if lot.r_per_share > 0 else 0.0
        trades.append(
            SimulatedTrade(
                symbol=lot.symbol,
                strategy=lot.strategy,
                sleeve=lot.sleeve,
                cluster=lot.cluster,
                qty=lot.qty,
                entry_date=str(lot.entry_date)[:10],
                exit_date=str(day)[:10],
                entry_price=round(lot.entry_price, 4),
                exit_price=round(fill_px, 4),
                net_pnl=round(pnl, 2),
                net_return_pct=round(ret_pct, 6),
                r_multiple=round(r_mult, 4),
                bars_held=lot.bars_held,
                exit_reason=reason,
            )
        )
        return proceeds, pnl

    def _try_enter_candidates(
        candidates: Sequence[CandidateEntry],
        snap_metrics: Mapping[str, object],
        day: pd.Timestamp,
        use_open_price: bool,
        check_delayed_drift: bool = False,
    ) -> float:
        nonlocal cash
        traded = 0.0
        current_equity = cash + sum(
            lot.qty * (
                snap_metrics[sym].open_adj if (use_open_price and sym in snap_metrics)
                else (
                    snap_metrics[sym].close_adj
                    if sym in snap_metrics
                    else (lot.last_known_close if lot.last_known_close > 0 else lot.entry_price)
                )
            )
            for sym, lot in open_lots.items()
        )
        max_notional = current_equity * cfg.max_position_weight

        for cand in candidates:
            if len(open_lots) >= cfg.max_open_positions:
                break
            if cand.symbol in open_lots:
                continue
            m = snap_metrics.get(cand.symbol)
            if m is None:
                continue
            ref_px = float(m.open_adj if use_open_price else m.close_adj)
            if ref_px <= 0 or not math.isfinite(ref_px):
                continue

            # Falling-knife overnight gap guard in next_open execution mode
            if use_open_price and cand.atr > 0:
                gap_down = cand.close_adj - ref_px
                if gap_down > cfg.adverse_gap_atr_mult * cand.atr:
                    continue

            # Live-parity adverse drift + winner-capture limit-price guards (`paper_trade.py`)
            if check_delayed_drift and cand.atr > 0 and cand.close_adj > 0:
                if cfg.delayed_adverse_atr_mult > 0:
                    adv_bps = (cand.atr / cand.close_adj) * 10_000.0 * cfg.delayed_adverse_atr_mult
                    if cfg.delayed_adverse_cap_bps > 0:
                        adv_bps = min(adv_bps, cfg.delayed_adverse_cap_bps)
                    adverse_move_bps = ((cand.close_adj - ref_px) / cand.close_adj) * 10_000.0
                    if adverse_move_bps > adv_bps:
                        continue
                if cfg.delayed_entry_premium_atr_mult >= 0:
                    prem_bps = (cand.atr / cand.close_adj) * 10_000.0 * cfg.delayed_entry_premium_atr_mult
                    if cfg.delayed_entry_premium_cap_bps > 0:
                        prem_bps = min(prem_bps, cfg.delayed_entry_premium_cap_bps)
                    limit_px = cand.close_adj * (1.0 + prem_bps / 10_000.0)
                    if ref_px > limit_px:
                        continue
                if cfg.delayed_fill_probability < 1.0:
                    if float(fill_rng.random()) > max(0.0, float(cfg.delayed_fill_probability)):
                        continue

            cost_frac = _leg_cost_fraction(cand.symbol, cfg)
            fill_px = ref_px * (1.0 + cost_frac)

            # Cluster & sector concentration guards
            cluster_count = sum(1 for l in open_lots.values() if l.cluster == cand.cluster)
            if cluster_count >= cfg.max_positions_per_cluster:
                continue
            open_pos_records = [{"symbol": s} for s in open_lots]
            if not check_sector_concentration_cap(
                cand.symbol, open_pos_records, max_per_sector=cfg.max_positions_per_sector
            ):
                continue

            sizing_px = cand.close_adj if check_delayed_drift and cand.close_adj > 0 else fill_px
            qty = compute_volatility_sized_qty(
                price=sizing_px,
                atr=cand.atr,
                stop_atr_mult=cand.stop_atr_mult,
                max_notional=max_notional,
                equity=current_equity,
                risk_fraction=cfg.risk_fraction_per_trade,
                conviction=cand.conviction,
            )
            if qty <= 0:
                continue

            r_per_share = cand.stop_atr_mult * cand.atr
            proposed_risk = float(qty) * r_per_share
            current_open_risk = sum(l.current_open_risk_dollars() for l in open_lots.values())
            if current_open_risk + proposed_risk > cfg.max_aggregate_open_risk_pct * current_equity:
                allowed_risk = max(0.0, cfg.max_aggregate_open_risk_pct * current_equity - current_open_risk)
                qty = int(math.floor(allowed_risk / r_per_share)) if r_per_share > 0 else 0
                if qty <= 0:
                    continue

            notional_needed = float(qty) * fill_px
            if notional_needed > cash:
                qty = int(math.floor(cash / fill_px))
                if qty <= 0:
                    continue
                notional_needed = float(qty) * fill_px

            cash -= notional_needed
            traded += notional_needed
            open_lots[cand.symbol] = OpenLot(
                symbol=cand.symbol,
                strategy=cand.strategy,
                sleeve=cand.sleeve,
                cluster=cand.cluster,
                qty=qty,
                entry_date=day,
                entry_price=fill_px,
                entry_atr=cand.atr,
                stop_atr_mult=cand.stop_atr_mult,
                stop_price=fill_px - r_per_share,
                r_per_share=r_per_share,
                highest_price=fill_px,
                exit_horizon=cand.exit_horizon,
                bars_held=0,
                last_known_close=float(m.close_adj),
                missing_bar_streak=0,
            )
        return traded

    prev_equity = float(cfg.initial_equity)
    prev_snap: Optional[MarketSnapshot] = None

    for day in dates:
        snap = snapshot_from_panel(sym_panel, day, vix_series=vix_series)
        traded_today = 0.0

        # Phase A (next_open mode): execute queued exits & entries at today's open
        if cfg.execution_timing == "next_open":
            for sym, reason in list(pending_exits.items()):
                lot = open_lots.get(sym)
                m = snap.metrics.get(sym)
                if lot is not None and m is not None:
                    proceeds, _ = _close_lot(lot, m.open_adj, day, reason)
                    traded_today += proceeds
                    del open_lots[sym]
            pending_exits.clear()

            if pending_entries:
                traded_today += _try_enter_candidates(
                    pending_entries, snap.metrics, day, use_open_price=True
                )
                pending_entries = []

        # Phase B: intrabar protective stops + trailing ratchet + delisting liquidation
        for sym in list(open_lots.keys()):
            lot = open_lots[sym]
            m = snap.metrics.get(sym)
            if cfg.execution_timing == "live_delayed":
                # Causal parity with live 15:40 ET scan: only completed `t-1` (`prev_snap`)
                # bars are observable in the warehouse when deciding stale-symbol liquidation.
                if prev_snap is not None:
                    if sym not in prev_snap.metrics:
                        lot.missing_bar_streak += 1
                        if (
                            cfg.missing_bar_liquidation_grace > 0
                            and lot.missing_bar_streak >= cfg.missing_bar_liquidation_grace
                        ):
                            liq_px = lot.last_known_close if lot.last_known_close > 0 else lot.entry_price
                            proceeds, _ = _close_lot(lot, liq_px, day, "stale_or_delisted_symbol")
                            traded_today += proceeds
                            del open_lots[sym]
                            continue
                    else:
                        lot.missing_bar_streak = 0
                if m is None:
                    continue
            else:
                if m is None:
                    lot.missing_bar_streak += 1
                    if (
                        cfg.missing_bar_liquidation_grace > 0
                        and lot.missing_bar_streak >= cfg.missing_bar_liquidation_grace
                    ):
                        liq_px = lot.last_known_close if lot.last_known_close > 0 else lot.entry_price
                        proceeds, _ = _close_lot(lot, liq_px, day, "stale_or_delisted_symbol")
                        traded_today += proceeds
                        del open_lots[sym]
                    continue
                lot.missing_bar_streak = 0

            lot.last_known_close = float(m.close_adj)

            # Only check intrabar stop on bars strictly after entry (or same day if entered at open)
            entered_earlier = (lot.entry_date < day) or (cfg.execution_timing == "next_open" and lot.entry_date == day)
            if entered_earlier and m.low_adj <= lot.stop_price:
                stop_raw_px = min(m.open_adj, lot.stop_price)
                proceeds, _ = _close_lot(lot, stop_raw_px, day, f"protective_stop({lot.stage})")
                traded_today += proceeds
                del open_lots[sym]
                continue

            if lot.entry_date < day:
                lot.bars_held += 1
            lot.highest_price = max(lot.highest_price, m.high_adj, m.close_adj)
            peak_r = lot.unrealized_r(lot.highest_price)
            if peak_r >= cfg.breakeven_trigger_r:
                chandelier = lot.highest_price - cfg.trail_atr_multiple * lot.entry_atr
                new_stop = max(lot.stop_price, lot.entry_price, chandelier)
                if new_stop > lot.stop_price:
                    lot.stop_price = new_stop
                    lot.stage = "trailing" if chandelier > lot.entry_price else "breakeven"

        # Phase C: evaluate horizon exits + strategy decision
        if cfg.execution_timing == "live_delayed":
            # Exact live architecture (`t-1` completed daily bar -> `t` 15:40 ET near-close fill):
            # Warehouse at 15:40 ET on `day` holds bars through `prev_snap.as_of` (`t-1`).
            if prev_snap is not None:
                horizon_exits_delayed: Dict[str, str] = {}
                for sym, lot in open_lots.items():
                    m_now = snap.metrics.get(sym)
                    if m_now is None:
                        continue
                    if lot.exit_horizon > 0 and lot.bars_held >= lot.exit_horizon:
                        if lot.unrealized_r(m_now.close_adj) < cfg.breakeven_trigger_r:
                            horizon_exits_delayed[sym] = f"horizon_reached({lot.bars_held}>={lot.exit_horizon})"

                effective_snap = prev_snap
                if snap.blackout and not prev_snap.blackout:
                    effective_snap = MarketSnapshot(
                        as_of=prev_snap.as_of,
                        metrics=prev_snap.metrics,
                        vix_close=prev_snap.vix_close,
                        vix_sma=prev_snap.vix_sma,
                        blackout=True,
                    )

                open_sleeves = {sym: lot.sleeve for sym, lot in open_lots.items()}
                plan = evaluate_strategy(
                    strategy_name,
                    effective_snap,
                    open_symbols=list(open_lots.keys()),
                    open_sleeves=open_sleeves,
                    params=p,
                )

                combined_exits_delayed: Dict[str, str] = dict(horizon_exits_delayed)
                for st_ex in plan.exits:
                    combined_exits_delayed.setdefault(st_ex.symbol, st_ex.reason)

                for sym, reason in combined_exits_delayed.items():
                    lot = open_lots.get(sym)
                    m_now = snap.metrics.get(sym)
                    if lot is not None and m_now is not None:
                        proceeds, _ = _close_lot(lot, m_now.close_adj, day, reason)
                        traded_today += proceeds
                        del open_lots[sym]

                if plan.entries and not snap.blackout:
                    traded_today += _try_enter_candidates(
                        plan.entries,
                        snap.metrics,
                        day,
                        use_open_price=False,
                        check_delayed_drift=True,
                    )
        else:
            horizon_exits: Dict[str, str] = {}
            for sym, lot in open_lots.items():
                m = snap.metrics.get(sym)
                if m is None:
                    continue
                if lot.exit_horizon > 0 and lot.bars_held >= lot.exit_horizon:
                    if lot.unrealized_r(m.close_adj) < cfg.breakeven_trigger_r:
                        horizon_exits[sym] = f"horizon_reached({lot.bars_held}>={lot.exit_horizon})"

            open_sleeves = {sym: lot.sleeve for sym, lot in open_lots.items()}
            plan = evaluate_strategy(
                strategy_name,
                snap,
                open_symbols=list(open_lots.keys()),
                open_sleeves=open_sleeves,
                params=p,
            )

            combined_exits: Dict[str, str] = dict(horizon_exits)
            for st_ex in plan.exits:
                combined_exits.setdefault(st_ex.symbol, st_ex.reason)

            if cfg.execution_timing == "near_close":
                for sym, reason in combined_exits.items():
                    lot = open_lots.get(sym)
                    m = snap.metrics.get(sym)
                    if lot is not None and m is not None:
                        proceeds, _ = _close_lot(lot, m.close_adj, day, reason)
                        traded_today += proceeds
                        del open_lots[sym]

                if plan.entries:
                    traded_today += _try_enter_candidates(
                        plan.entries, snap.metrics, day, use_open_price=False
                    )
            else:
                pending_exits = combined_exits
                pending_entries = list(plan.entries)

        prev_snap = snap

        # Phase D: mark portfolio equity at today's close
        pos_value = 0.0
        for sym, lot in open_lots.items():
            m = snap.metrics.get(sym)
            px = m.close_adj if m is not None else (
                lot.last_known_close if lot.last_known_close > 0 else lot.entry_price
            )
            pos_value += float(lot.qty) * px

        equity_eod = cash + pos_value
        daily_ret = (equity_eod / prev_equity - 1.0) if prev_equity > 0 else 0.0
        prev_equity = equity_eod
        exposure_pct = (pos_value / equity_eod) if equity_eod > 0 else 0.0
        spy_m = snap.metrics.get(BENCHMARK_SYMBOL)
        macro_reg, _ = classify_macro_regime(spy_m, snap.vix_close, snap.vix_sma, p)

        curve_rows.append(
            {
                "date": day,
                "equity": equity_eod,
                "daily_ret": daily_ret,
                "exposure_pct": exposure_pct,
                "traded_notional": traded_today,
                "open_count": len(open_lots),
                "regime": macro_reg,
            }
        )

    curve_df = pd.DataFrame(curve_rows)
    n_rows = len(curve_df)
    split_idx = max(2, min(n_rows - 2, int(round(n_rows * cfg.oos_split_fraction))))
    is_curve = curve_df.iloc[:split_idx].reset_index(drop=True)
    oos_curve = curve_df.iloc[split_idx:].reset_index(drop=True)

    return BacktestResult(
        strategy=strategy_name,
        execution_timing=cfg.execution_timing,
        equity_curve=curve_df,
        trades=trades,
        full_summary=compute_performance_metrics(curve_df, trades, cfg.initial_equity),
        in_sample_summary=compute_performance_metrics(is_curve, trades, cfg.initial_equity),
        out_of_sample_summary=compute_performance_metrics(
            oos_curve,
            trades,
            float(oos_curve["equity"].iloc[0]) if not oos_curve.empty else cfg.initial_equity,
        ),
        regime_breakdown=_compute_regime_breakdown(curve_df),
    )


def run_benchmark_backtest(
    raw_frames: Mapping[str, pd.DataFrame],
    config: Optional[BacktestConfig] = None,
    params: Optional[StrategyParameters] = None,
    panel: Optional[Mapping[str, pd.DataFrame]] = None,
) -> BacktestResult:
    """Buy-and-hold SPY benchmark over the identical post-warmup evaluation window."""
    cfg = config or BacktestConfig()
    p = params or StrategyParameters()
    sym_panel = dict(panel) if panel is not None else build_symbol_panel(raw_frames, params=p)
    spy_df = sym_panel.get(BENCHMARK_SYMBOL)
    if spy_df is None or len(spy_df) <= cfg.warmup_bars + 5:
        empty_curve = pd.DataFrame(columns=["date", "equity", "daily_ret", "exposure_pct", "traded_notional", "regime"])
        return BacktestResult(
            strategy="spy_buy_and_hold",
            execution_timing=cfg.execution_timing,
            equity_curve=empty_curve,
            trades=[],
            full_summary=BacktestSummary(),
            in_sample_summary=BacktestSummary(),
            out_of_sample_summary=BacktestSummary(),
        )

    sub = spy_df.iloc[cfg.warmup_bars :].copy()
    closes = sub["close_adj"].to_numpy(dtype=float)
    cost_frac = _leg_cost_fraction(BENCHMARK_SYMBOL, cfg)
    entry_px = closes[0] * (1.0 + cost_frac)
    shares = cfg.initial_equity / entry_px

    rows: List[dict] = []
    prev_eq = cfg.initial_equity
    for idx, (day, row) in enumerate(sub.iterrows()):
        eq = shares * float(row["close_adj"])
        d_ret = (eq / prev_eq - 1.0) if idx > 0 else (eq / cfg.initial_equity - 1.0)
        prev_eq = eq
        spy_m = row_to_symbol_metrics(BENCHMARK_SYMBOL, row)
        reg, _ = classify_macro_regime(spy_m, params=p)
        rows.append(
            {
                "date": day,
                "equity": eq,
                "daily_ret": d_ret,
                "exposure_pct": 1.0,
                "traded_notional": cfg.initial_equity if idx == 0 else 0.0,
                "open_count": 1,
                "regime": reg,
            }
        )

    curve_df = pd.DataFrame(rows)
    n_rows = len(curve_df)
    split_idx = max(2, min(n_rows - 2, int(round(n_rows * cfg.oos_split_fraction))))
    is_curve = curve_df.iloc[:split_idx].reset_index(drop=True)
    oos_curve = curve_df.iloc[split_idx:].reset_index(drop=True)

    return BacktestResult(
        strategy="spy_buy_and_hold",
        execution_timing=cfg.execution_timing,
        equity_curve=curve_df,
        trades=[],
        full_summary=compute_performance_metrics(curve_df, [], cfg.initial_equity),
        in_sample_summary=compute_performance_metrics(is_curve, [], cfg.initial_equity),
        out_of_sample_summary=compute_performance_metrics(
            oos_curve, [], float(oos_curve["equity"].iloc[0]) if not oos_curve.empty else cfg.initial_equity
        ),
        regime_breakdown=_compute_regime_breakdown(curve_df),
    )


def _attach_dsr_and_readiness(
    primary_results: Dict[str, BacktestResult],
    next_open_results: Dict[str, BacktestResult],
    benchmark: BacktestResult,
    config: Optional[BacktestConfig] = None,
    haircut_results: Optional[Dict[str, BacktestResult]] = None,
) -> None:
    """Compute correlation-clustered `N_eff` DSR against `trial_registry.yaml` and readiness verdicts."""
    cfg = config or BacktestConfig()
    n_trials = load_registered_trial_count(
        fallback_count=max(int(cfg.effective_hypothesis_trials), len(STRATEGY_NAMES))
    )

    daily_oos_sharpes: Dict[str, Tuple[float, int, float, float]] = {}
    oos_return_map: Dict[str, pd.Series] = {}
    for name, res in primary_results.items():
        curve = res.equity_curve
        if len(curve) < 10:
            continue
        split_idx = max(2, min(len(curve) - 2, int(round(len(curve) * cfg.oos_split_fraction))))
        oos_frame = curve.iloc[split_idx:]
        oos_r = oos_frame["daily_ret"].to_numpy(dtype=float)
        oos_r = oos_r[np.isfinite(oos_r)]
        if len(oos_r) < 10:
            continue
        oos_return_map[name] = pd.Series(
            oos_frame["daily_ret"].to_numpy(dtype=float),
            index=pd.to_datetime(oos_frame["date"], utc=True).dt.normalize(),
        )
        std_r = float(np.std(oos_r, ddof=1))
        if std_r <= 1e-12:
            daily_oos_sharpes[name] = (0.0, len(oos_r), 0.0, 3.0)
            continue
        mean_r = float(np.mean(oos_r))
        z = (oos_r - mean_r) / std_r
        daily_oos_sharpes[name] = (
            mean_r / std_r,
            len(oos_r),
            float(np.mean(z ** 3)),
            float(np.mean(z ** 4)),
        )

    if len(oos_return_map) >= 2:
        oos_ret_df = pd.DataFrame(oos_return_map).dropna(how="all")
        corr_df = oos_ret_df.corr().fillna(0.0)
        corr_mat = corr_df.to_numpy(dtype=float)
        np.fill_diagonal(corr_mat, 1.0)
        rho_bar = mean_pairwise_correlation(corr_mat)
        effective_n = effective_trials_from_correlations(corr_mat, n_trials=n_trials)
    else:
        rho_bar = 0.0
        effective_n = float(n_trials)

    trial_srs = [vals[0] for vals in daily_oos_sharpes.values()]
    bench_oos_dd = benchmark.out_of_sample_summary.max_drawdown

    for name, res in primary_results.items():
        res.registered_trials_used = n_trials
        res.effective_trials_used = round(effective_n, 3)
        res.mean_trial_correlation = round(rho_bar, 4)
        if haircut_results and name in haircut_results:
            res.fill_haircut_oos_sharpe = round(haircut_results[name].out_of_sample_summary.sharpe, 4)

        if name in daily_oos_sharpes and trial_srs:
            obs_sr, n_obs, skew, kurt = daily_oos_sharpes[name]
            theo_null_disp = correlated_null_sharpe_dispersion(n_obs, mean_correlation=rho_bar)
            dispersion_floor = max(float(cfg.min_cross_trial_sharpe_dispersion), theo_null_disp)
            # When historical registry entries lack daily OOS curves (`len(trial_srs) < n_trials`),
            # use the correlated theoretical null dispersion `sqrt((1 - rho_bar) / T)` rather than
            # extrapolating a small-sample cross-strategy dispersion across all `n_trials`.
            sharpe_pool = trial_srs if len(trial_srs) >= n_trials else []
            res.dsr_out_of_sample = round(
                deflated_sharpe(
                    trial_sharpes=sharpe_pool,
                    n_trials=n_trials,
                    effective_n_trials=effective_n,
                    observed_sr=obs_sr,
                    n_obs=n_obs,
                    skewness=skew,
                    kurtosis=kurt,
                    benchmark_sr=0.0,
                    min_sharpe_dispersion=dispersion_floor,
                ),
                4,
            )

        oos = res.out_of_sample_summary
        next_open_oos = next_open_results[name].out_of_sample_summary if name in next_open_results else None
        reasons: List[str] = []

        if name in RETIRED_LIVE_STRATEGIES:
            reasons.append("strategy_retired_single_stock_survivorship_bias")
        if oos.days < 120:
            reasons.append(f"insufficient_oos_days({oos.days}<120)")
        if oos.sharpe < 0.65:
            reasons.append(f"oos_sharpe_below_floor({oos.sharpe:.2f}<0.65)")
        if oos.cagr <= 0.0:
            reasons.append(f"non_positive_oos_cagr({oos.cagr:.2%})")
        if bench_oos_dd > 0 and oos.max_drawdown > max(bench_oos_dd * 1.05, 0.20):
            reasons.append(f"oos_drawdown_exceeds_guard({oos.max_drawdown:.1%})")
        if next_open_oos is not None and next_open_oos.total_return <= 0.0:
            reasons.append(f"next_open_delay_unprofitable({next_open_oos.total_return:.2%})")
        if res.dsr_out_of_sample is not None and res.dsr_out_of_sample < 0.85:
            reasons.append(f"oos_dsr_below_hurdle({res.dsr_out_of_sample:.2f}<0.85)")

        res.readiness_reasons = reasons if reasons else ["all_pre_registered_gates_passed"]
        res.readiness_verdict = "PASS" if not reasons else "HOLD"


def load_frames_from_warehouse(symbols: Sequence[str]) -> Dict[str, pd.DataFrame]:
    """Load 1d warehouse frames for all available symbols."""
    frames: Dict[str, pd.DataFrame] = {}
    for sym in symbols:
        df = load_from_warehouse(sym, "1d")
        if df is not None and not df.empty:
            frames[sym] = df
    return frames


def evaluate_strategy_suite(
    raw_frames: Optional[Mapping[str, pd.DataFrame]] = None,
    config: Optional[BacktestConfig] = None,
    params: Optional[StrategyParameters] = None,
    vix_series: Optional[pd.DataFrame] = None,
) -> Dict[str, object]:
    """Evaluate strategies + SPY benchmark under realizable `live_delayed`, fill-haircut stress, `near_close`, and `next_open`."""
    cfg = config or BacktestConfig()
    p = params or StrategyParameters()

    if raw_frames is None:
        all_syms = sorted(set(strategy_universe("hierarchical")) | {BENCHMARK_SYMBOL})
        raw_frames = load_frames_from_warehouse(all_syms)

    panel = build_symbol_panel(raw_frames, params=p)
    live_cfg = BacktestConfig(**{**asdict(cfg), "execution_timing": "live_delayed", "delayed_fill_probability": 1.0})
    haircut_cfg = BacktestConfig(**{**asdict(cfg), "execution_timing": "live_delayed", "delayed_fill_probability": 0.90})
    near_cfg = BacktestConfig(**{**asdict(cfg), "execution_timing": "near_close"})
    open_cfg = BacktestConfig(**{**asdict(cfg), "execution_timing": "next_open"})

    benchmark = run_benchmark_backtest(raw_frames, config=live_cfg, params=p, panel=panel)
    live_results: Dict[str, BacktestResult] = {}
    haircut_results: Dict[str, BacktestResult] = {}
    near_results: Dict[str, BacktestResult] = {}
    open_results: Dict[str, BacktestResult] = {}

    for name in STRATEGY_NAMES:
        live_results[name] = run_portfolio_backtest(
            name, raw_frames, config=live_cfg, params=p, vix_series=vix_series, panel=panel
        )
        haircut_results[name] = run_portfolio_backtest(
            name, raw_frames, config=haircut_cfg, params=p, vix_series=vix_series, panel=panel
        )
        near_results[name] = run_portfolio_backtest(
            name, raw_frames, config=near_cfg, params=p, vix_series=vix_series, panel=panel
        )
        open_results[name] = run_portfolio_backtest(
            name, raw_frames, config=open_cfg, params=p, vix_series=vix_series, panel=panel
        )

    _attach_dsr_and_readiness(
        live_results, open_results, benchmark, config=live_cfg, haircut_results=haircut_results
    )
    _attach_dsr_and_readiness(near_results, open_results, benchmark, config=near_cfg)

    return {
        "benchmark": benchmark,
        "live_delayed": live_results,
        "live_delayed_haircut": haircut_results,
        "near_close": near_results,
        "next_open": open_results,
        "symbols_loaded": sorted(panel.keys()),
    }
