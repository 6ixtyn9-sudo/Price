"""Unit and integration tests for pre-specified daily strategies (price.strategies)."""

import numpy as np
import pandas as pd
import pytest

from price.position_manager import split_filter
from price.risk_limits import RiskLimits, risk_group_key
from price.strategies import (
    STRATEGY_NAMES,
    MarketSnapshot,
    StrategyParameters,
    SymbolMetrics,
    classify_macro_regime,
    compute_indicator_frame,
    compute_volatility_sized_qty,
    evaluate_dual_sleeve,
    evaluate_etf_momentum,
    evaluate_hierarchical,
    format_strategy_slice,
    scan_strategy_signals,
)
from price.validation import parse_slice_combination


def _make_daily_bars(symbol: str, closes: np.ndarray, start: str = "2023-01-02") -> pd.DataFrame:
    dates = pd.bdate_range(start=start, periods=len(closes), tz="UTC")
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame(
        {
            "symbol": symbol,
            "timeframe": "1d",
            "bar_ts_utc": dates,
            "open_adj": c * 0.999,
            "high_adj": c * 1.006,
            "low_adj": c * 0.994,
            "close_adj": c,
            "volume_raw": 1_000_000,
        }
    )


def _metric(
    symbol: str,
    *,
    close: float = 110.0,
    sma_rec: float = 109.0,
    sma_pb: float = 108.0,
    sma_med: float = 105.0,
    sma_def: float = 103.0,
    sma_long: float = 100.0,
    atr: float = 2.0,
    vol: float = 0.012,
    ret_day: float = 0.002,
    ret_short: float = 0.005,
    ret_med_skip: float = 0.08,
    ret_long_skip: float = 0.16,
    ret_med_raw: float = 0.09,
    mom_score: float = 6.0,
    atr_ext: float = 0.5,
) -> SymbolMetrics:
    ts = pd.Timestamp("2026-06-15 20:00:00", tz="UTC")
    return SymbolMetrics(
        symbol=symbol,
        bar_ts_utc=ts,
        open_adj=close,
        high_adj=close + atr * 0.5,
        low_adj=close - atr * 0.5,
        close_adj=close,
        sma_recovery=sma_rec,
        sma_pullback=sma_pb,
        sma_medium=sma_med,
        sma_defensive=sma_def,
        sma_long=sma_long,
        atr=atr,
        daily_vol=vol,
        ret_day=ret_day,
        ret_short=ret_short,
        ret_medium_skip=ret_med_skip,
        ret_long_skip=ret_long_skip,
        ret_medium_raw=ret_med_raw,
        momentum_score=mom_score,
        atr_extension=atr_ext,
    )


def test_indicator_frame_strictly_causal_no_lookahead():
    rng = np.random.default_rng(42)
    closes = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, 260))
    base = compute_indicator_frame(_make_daily_bars("SPY", closes))

    shocked_closes = closes.copy()
    shocked_closes[230:] *= 0.40  # massive future crash after index 229
    shocked = compute_indicator_frame(_make_daily_bars("SPY", shocked_closes))

    cols = [c for c in base.columns if c not in ("bar_ts_utc", "bar_date")]
    pd.testing.assert_frame_equal(base.iloc[:230][cols], shocked.iloc[:230][cols])


def test_strategy_slice_integrates_with_risk_group_and_position_manager():
    label = format_strategy_slice("dual_sleeve", "pullback", "semi_tech")
    assert risk_group_key("XLK", label) == "cluster=semi_tech"
    assert risk_group_key("SMH", format_strategy_slice("dual_sleeve", "trend", "semi_tech")) == "cluster=semi_tech"

    stable, transient = split_filter(parse_slice_combination(label))
    assert stable == {}
    assert set(transient.keys()) == {"strategy", "sleeve", "cluster"}


def test_classify_macro_regime_and_vix_panic():
    bull_spy = _metric("SPY", close=520.0, sma_med=505.0, sma_long=480.0)
    bear_spy = _metric("SPY", close=430.0, sma_med=450.0, sma_long=480.0)
    assert classify_macro_regime(bull_spy) == ("bull", False)
    assert classify_macro_regime(bear_spy) == ("bear", False)
    assert classify_macro_regime(bull_spy, vix_close=42.0, vix_sma=22.0) == ("bull", True)


def test_etf_momentum_deduplicates_correlated_clusters_and_rotates_in_bear():
    # QQQ, XLK, SMH all belong to semi_tech -> only top one (SMH) may enter
    snap_bull = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-15", tz="UTC"),
        metrics={
            "SPY": _metric("SPY", mom_score=4.0),
            "SMH": _metric("SMH", mom_score=10.0),
            "XLK": _metric("XLK", mom_score=9.5),
            "QQQ": _metric("QQQ", mom_score=9.0),
            "XLF": _metric("XLF", mom_score=7.5),
            "XLI": _metric("XLI", mom_score=6.5),
            "XLE": _metric("XLE", mom_score=5.5),
        },
    )
    plan = evaluate_etf_momentum(snap_bull)
    picked = [c.symbol for c in plan.entries]
    assert picked == ["SMH", "XLF", "XLI", "XLE"]

    # Confirmed bear regime: exits risk ETFs, enters uptrending GLD, skips downtrending TLT
    snap_bear = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-16", tz="UTC"),
        metrics={
            "SPY": _metric("SPY", close=420.0, sma_med=440.0, sma_long=470.0),
            "GLD": _metric("GLD", close=230.0, sma_def=210.0, ret_med_raw=0.08, mom_score=5.0),
            "TLT": _metric("TLT", close=85.0, sma_def=94.0, ret_med_raw=-0.07, mom_score=-3.0),
        },
    )
    bear_plan = evaluate_etf_momentum(snap_bear, open_symbols={"SMH", "XLF"})
    assert {e.symbol for e in bear_plan.exits} == {"SMH", "XLF"}
    assert [c.symbol for c in bear_plan.entries] == ["GLD"]

    # Joint equity + bond + gold bear -> 100% cash (0 entries)
    snap_joint_selloff = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-17", tz="UTC"),
        metrics={
            "SPY": _metric("SPY", close=420.0, sma_med=440.0, sma_long=470.0),
            "GLD": _metric("GLD", close=180.0, sma_def=195.0, ret_med_raw=-0.05),
            "IEF": _metric("IEF", close=90.0, sma_def=96.0, ret_med_raw=-0.04),
            "TLT": _metric("TLT", close=82.0, sma_def=94.0, ret_med_raw=-0.09),
        },
    )
    cash_plan = evaluate_etf_momentum(snap_joint_selloff, open_symbols={"GLD"})
    assert [e.symbol for e in cash_plan.exits] == ["GLD"]
    assert cash_plan.entries == []


def test_dual_sleeve_combines_trend_with_uptrend_pullback_and_exits_on_recovery():
    snap = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-15", tz="UTC"),
        metrics={
            "SPY": _metric("SPY", mom_score=5.0),
            "XLK": _metric("XLK", mom_score=9.0),
            "XLI": _metric("XLI", mom_score=7.0),
            "GLD": _metric("GLD", mom_score=6.5),
            # XLF is in a primary uptrend (close 104 > sma_long 95, sma_med 102 > 95)
            # experiencing an orderly oversold pullback (atr_ext = -1.8, close < sma_rec 106)
            "XLF": _metric(
                "XLF",
                close=104.0,
                sma_rec=106.0,
                sma_pb=107.6,
                sma_med=102.0,
                sma_long=95.0,
                atr=2.0,
                atr_ext=-1.8,
                ret_day=-0.012,
                ret_short=-0.028,
                mom_score=3.5,
            ),
        },
    )
    plan = evaluate_dual_sleeve(snap)
    by_sleeve = {c.symbol: c.sleeve for c in plan.entries}
    assert by_sleeve["XLK"] == "trend"
    assert by_sleeve["XLF"] == "pullback"

    # Next day XLF recovers above its 5-day SMA -> strategy emits recovery exit
    snap_recovered = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-16", tz="UTC"),
        metrics={
            **snap.metrics,
            "XLF": _metric("XLF", close=107.0, sma_rec=106.2, sma_pb=107.4, sma_med=102.5, sma_long=95.2),
        },
    )
    plan_exit = evaluate_dual_sleeve(
        snap_recovered,
        open_symbols={"XLK", "XLF"},
        open_sleeves={"XLK": "trend", "XLF": "pullback"},
    )
    exits = {e.symbol: e.reason for e in plan_exit.exits}
    assert "XLF" in exits
    assert "recovered" in exits["XLF"]
    assert "XLK" not in exits


def test_hierarchical_enforces_top_half_sector_and_rejects_earnings_shock_gap():
    snap = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-15", tz="UTC"),
        metrics={
            "SPY": _metric("SPY", mom_score=5.0),
            # Sector ETFs: XLK & XLF strong (top half); XLE & XLV weak (bottom half)
            "XLK": _metric("XLK", mom_score=9.0),
            "XLF": _metric("XLF", mom_score=7.0),
            "XLV": _metric("XLV", mom_score=2.0),
            "XLE": _metric("XLE", mom_score=1.0),
            # KLAC (SEMI_TECH -> XLK): orderly pullback -> ALLOWED
            "KLAC": _metric(
                "KLAC",
                close=780.0,
                sma_rec=795.0,
                sma_pb=810.0,
                sma_med=760.0,
                sma_long=700.0,
                atr=18.0,
                vol=0.02,
                ret_day=-0.025,
                ret_short=-0.045,
                atr_ext=-1.67,
            ),
            # NVDA (SEMI_TECH -> XLK): -11% single-day earnings shock (> 4 * 0.02 vol) -> REJECTED
            "NVDA": _metric(
                "NVDA",
                close=118.0,
                sma_rec=128.0,
                sma_pb=130.0,
                sma_med=122.0,
                sma_long=105.0,
                atr=4.5,
                vol=0.02,
                ret_day=-0.11,
                ret_short=-0.11,
                atr_ext=-2.67,
            ),
            # UNH (HLTH -> XLV lagging bottom-half sector): orderly pullback -> REJECTED by Tier 2
            "UNH": _metric(
                "UNH",
                close=510.0,
                sma_rec=520.0,
                sma_pb=526.0,
                sma_med=505.0,
                sma_long=480.0,
                atr=10.0,
                vol=0.015,
                ret_day=-0.015,
                ret_short=-0.03,
                atr_ext=-1.6,
            ),
        },
    )
    plan = evaluate_hierarchical(snap)
    symbols = [c.symbol for c in plan.entries]
    assert symbols == ["KLAC"]


def test_volatility_sized_qty_respects_both_rails():
    # Notional cap = $20,000 -> 200 sh @ $100; Risk budget = 0.5% * $100k = $500 / (2 * $2.50 ATR = $5) = 100 sh
    qty = compute_volatility_sized_qty(
        price=100.0, atr=2.5, stop_atr_mult=2.0, max_notional=20_000.0, equity=100_000.0, risk_fraction=0.005
    )
    assert qty == 100


def test_scan_strategy_signals_protects_legacy_spg_and_honors_halt_flag(tmp_path, monkeypatch):
    import price.risk_limits as rl
    import price.strategies as st
    import price.warehouse as wh

    wh_dir = tmp_path / "wh"
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    rng = np.random.default_rng(7)
    for sym, drift in [("SPY", 0.0014), ("XLK", 0.0022), ("XLF", 0.0017), ("GLD", 0.0011)]:
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        closes = 100.0 * np.cumprod(1.0 + drift + rng.normal(0.0, 0.004, 251))
        _make_daily_bars(sym, closes).to_parquet(part / "data.parquet", index=False)

    # Legacy SPG open position (not owned by dual_sleeve)
    spg_df = pd.DataFrame(
        [
            {
                "symbol": "SPG",
                "qty": 10.0,
                "side": "long",
                "avg_entry_price": 228.08,
                "current_price": 238.00,
                "market_value": 2380.0,
                "unrealized_pl": 99.20,
            }
        ]
    )
    monkeypatch.setattr(st, "get_open_positions", lambda: spg_df)
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())
    monkeypatch.setattr(st, "get_today_realized_pnl", lambda: 0.0)
    monkeypatch.setattr(
        st,
        "_load_open_strategy_context",
        lambda: ({"SPG": "cross_USO_state_slope=flat + state_ext=stretched_down"}, {}),
    )
    monkeypatch.setattr(
        st,
        "reconcile_stops",
        lambda pos_df, lim, dry_run=False: [{"symbol": "SPG", "action": "stop_unchanged"}],
    )
    monkeypatch.setattr(
        st,
        "check_exits",
        lambda pos_df, labels, exit_policy=None: [{"symbol": "SPG", "action": "hold", "reason": "trailing"}],
    )

    # Activate HALT_TRADING.flag -> entries must be blocked while SPG stop & hold still run
    halt_file = tmp_path / "HALT_TRADING.flag"
    halt_file.write_text("halted")
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", halt_file)

    limits = RiskLimits(max_notional_per_position=10_000.0, max_open_positions=5, account_equity_for_sizing=100_000.0)
    signals = scan_strategy_signals("dual_sleeve", limits=limits, dry_run=False)

    # SPG was NOT force-exited by dual_sleeve, and its stop_intent was emitted
    exits = [s for s in signals if s["kind"] == "exit_intent" and s.get("action") == "exit"]
    assert exits == []
    stops = [s for s in signals if s["kind"] == "stop_intent"]
    assert len(stops) == 1 and stops[0]["symbol"] == "SPG"

    entries = [s for s in signals if s["kind"] == "entry_signal"]
    assert len(entries) >= 1
    assert all(s["tradable"] is False for s in entries)
    assert all(any("halt flag" in r for r in s["risk_check"]["reasons"]) for s in entries)


@pytest.mark.parametrize("name", STRATEGY_NAMES)
def test_all_registered_strategies_dispatch_cleanly(name):
    snap = MarketSnapshot(
        as_of=pd.Timestamp("2026-06-15", tz="UTC"),
        metrics={"SPY": _metric("SPY")},
    )
    plan = st_eval = None
    from price.strategies import evaluate_strategy

    plan = evaluate_strategy(name, snap)
    assert plan.strategy == name
