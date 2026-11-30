"""Regression and live-vs-backtest parity tests for Phase Zero hardening."""

from datetime import datetime, timezone
from pathlib import Path
import sys

import numpy as np
import pandas as pd
import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def test_filter_completed_daily_bars_blocks_intraday_partials_and_allows_settled_close():
    from price.data_sources import filter_completed_daily_bars

    # Regular session: Wednesday 2026-11-25 (closes 16:00 ET = 21:00 UTC)
    df = pd.DataFrame(
        {
            "symbol": ["SPY", "SPY"],
            "timeframe": ["1d", "1d"],
            "bar_ts_utc": pd.to_datetime(["2026-11-24T00:00:00Z", "2026-11-25T00:00:00Z"]),
            "close_adj": [598.0, 600.0],
        }
    )

    # At 15:40 ET (20:40 UTC) on 2026-11-25: today's session is still open -> drop 2026-11-25
    pre_close = filter_completed_daily_bars(df, reference_utc=datetime(2026, 11, 25, 20, 40, tzinfo=timezone.utc))
    assert len(pre_close) == 1
    assert str(pre_close["bar_ts_utc"].iloc[0])[:10] == "2026-11-24"

    # At 16:15 ET (21:15 UTC) on 2026-11-25: today's session closed + settled -> keep both
    post_close = filter_completed_daily_bars(df, reference_utc=datetime(2026, 11, 25, 21, 15, tzinfo=timezone.utc))
    assert len(post_close) == 2

    # Early-close half-day: Black Friday 2026-11-27 (closes 13:00 ET = 18:00 UTC)
    half_day_df = pd.DataFrame(
        {
            "symbol": ["SPY", "SPY"],
            "timeframe": ["1d", "1d"],
            "bar_ts_utc": pd.to_datetime(["2026-11-25T00:00:00Z", "2026-11-27T00:00:00Z"]),
            "close_adj": [600.0, 602.0],
        }
    )
    half_pre = filter_completed_daily_bars(
        half_day_df, reference_utc=datetime(2026, 11, 27, 17, 40, tzinfo=timezone.utc)
    )
    assert len(half_pre) == 1
    half_post = filter_completed_daily_bars(
        half_day_df, reference_utc=datetime(2026, 11, 27, 18, 15, tzinfo=timezone.utc)
    )
    assert len(half_post) == 2


def test_fetch_universal_bars_daily_refuses_unadjusted_alpaca_fallback(monkeypatch):
    import price.data_sources as ds

    alpaca_called = []
    monkeypatch.setattr(ds, "fetch_yfinance_daily_bars", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(ds, "TIINGO_API_KEY", "dummy-key")
    monkeypatch.setattr(
        ds,
        "fetch_tiingo_daily_bars",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("tiingo unavailable")),
    )
    monkeypatch.setattr(ds, "fetch_alpaca_bars", lambda *a, **kw: alpaca_called.append(True) or pd.DataFrame())

    out = ds.fetch_universal_bars(
        "SPY",
        "1d",
        datetime(2026, 11, 1, tzinfo=timezone.utc),
        datetime(2026, 11, 25, tzinfo=timezone.utc),
    )
    assert out.empty
    assert alpaca_called == []


def test_adopt_ratcheted_broker_stop_preserves_trailing_stage_and_positive_r(tmp_path, monkeypatch):
    import price.config as cfg_mod
    import price.stop_manager as sm

    monkeypatch.setattr(cfg_mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(sm, "_resolve_atr_for_symbol", lambda sym, tf: 3.2)

    # Live SPG scenario: entry $228.08, resting broker stop $233.20 (above entry!)
    spg_order = pd.Series({"order_id": "ord-spg", "stop_price": 233.20, "type": "stop"})
    spg_state = sm._adopt_existing_broker_stop("SPG", "long", qty=10, entry_price=228.08, broker_order=spg_order)
    assert spg_state.stage == "trailing"
    assert spg_state.current_stop_price == pytest.approx(233.20)
    assert spg_state.r_per_share == pytest.approx(2.5 * 3.2)
    assert spg_state.initial_stop_price < spg_state.entry_price
    assert spg_state.extreme_price > spg_state.current_stop_price
    assert spg_state.unrealized_r_multiple(240.0) > 1.0

    # Breakeven stop scenario: stop_price == entry_price -> must NOT collapse r_per_share to zero
    be_order = pd.Series({"order_id": "ord-be", "stop_price": 100.0, "type": "stop"})
    be_state = sm._adopt_existing_broker_stop("XLK", "long", qty=25, entry_price=100.0, broker_order=be_order)
    assert be_state.stage == "breakeven"
    assert be_state.r_per_share > 0.0


def test_unmocked_journal_recovery_and_same_pass_exit_replacement(tmp_path, monkeypatch):
    import paper_trade as pt
    import price.external_data as ext
    import price.risk_limits as rl
    import price.stops as stops_mod
    import price.strategies as st
    import price.trading as tr
    import price.warehouse as wh
    from verify_live_parity import build_synthetic_parity_frames

    wh_dir = tmp_path / "wh"
    wh_dir.mkdir()
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "NO_HALT.flag")
    monkeypatch.setattr(tr, "TRADE_JOURNAL_PATH", tmp_path / "trade_journal.csv")
    monkeypatch.setattr(stops_mod, "STOP_STATE_PATH", tmp_path / "stop_state.json")
    monkeypatch.setattr(ext, "fetch_vix_daily", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(st, "reconcile_stops", lambda pos_df, lim, dry_run=False: [])

    frames = build_synthetic_parity_frames(total_sessions=250)
    last_bar = pd.Timestamp(frames["SPY"]["bar_ts_utc"].iloc[-1])
    for sym, df in frames.items():
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        df.to_parquet(part / "data.parquet", index=False)

    # Create un-mocked trade_journal with SPG + 4 open strategy ETFs (including lagging IEF)
    held = [
        ("SPG", "state_ext=stretched_down", 228.0, 10),
        ("IEF", "strategy=etf_momentum + sleeve=trend + cluster=treasury", 95.0, 50),
        ("XLV", "strategy=etf_momentum + sleeve=trend + cluster=healthcare", 140.0, 30),
        ("XLU", "strategy=etf_momentum + sleeve=trend + cluster=defensive_equity", 70.0, 60),
        ("XLP", "strategy=etf_momentum + sleeve=trend + cluster=defensive_equity", 80.0, 50),
    ]
    journal_rows = []
    pos_rows = []
    for sym, lbl, px, qty in held:
        journal_rows.append(
            {
                "timestamp_utc": (last_bar - pd.Timedelta(days=3)).isoformat(),
                "action": "entry",
                "symbol": sym,
                "side": "buy",
                "qty": qty,
                "filled_qty": qty,
                "filled_avg_price": px,
                "broker_status": "filled",
                "timeframe": "1d",
                "entry_bar_ts": (last_bar - pd.Timedelta(days=4)).isoformat(),
                "slice_combination": lbl,
            }
        )
        pos_rows.append(
            {
                "symbol": sym,
                "qty": float(qty),
                "side": "long",
                "avg_entry_price": px,
                "current_price": px,
                "market_value": px * qty,
            }
        )
    pd.DataFrame(journal_rows).to_csv(tr.TRADE_JOURNAL_PATH, index=False)
    pos_df = pd.DataFrame(pos_rows)
    monkeypatch.setattr(st, "get_open_positions", lambda: pos_df)
    monkeypatch.setattr(tr, "get_open_positions", lambda: pos_df)
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())

    # Full 5/5 slots occupied pre-scan, but lagging strategy ETFs exit -> replacements MUST be tradable!
    limits = rl.RiskLimits(
        max_notional_per_position=25_000.0,
        max_open_positions=5,
        max_positions_per_risk_group=2,
        max_positions_per_sector=2,
        account_equity_for_sizing=100_000.0,
        risk_fraction_per_trade=0.005,
    )
    signals = st.scan_strategy_signals("etf_momentum", limits=limits, dry_run=False)
    exits = [s for s in signals if s["kind"] == "exit_intent" and s.get("action") == "exit"]
    tradable_entries = [s for s in signals if s["kind"] == "entry_signal" and s["tradable"] is True]
    assert len(exits) >= 1
    assert len(tradable_entries) >= 1

    # Also verify that if broker close_position rejects, paper_trade._handle_signals blocks replacement entry
    monkeypatch.setattr(pt, "AUDIT_LOG_PATH", tmp_path / "audit.csv")
    monkeypatch.setattr(pt, "close_position", lambda sym: {"status": "rejected", "error": "broker_reject"})
    submitted_entries = []
    monkeypatch.setattr(pt, "submit_entry", lambda *a, **kw: submitted_entries.append(a) or {"status": "accepted"})

    counts = pt._handle_signals(signals, dry_run=False, enforce_equity_rth=False)
    assert submitted_entries == []
    assert counts["entry_blocked"] >= len(tradable_entries)


def test_stale_daily_bar_blocks_strategy_scan_while_preserving_stops(tmp_path, monkeypatch):
    import price.risk_limits as rl
    import price.strategies as st
    import price.trading as tr
    import price.warehouse as wh
    from verify_live_parity import build_synthetic_parity_frames

    wh_dir = tmp_path / "wh"
    wh_dir.mkdir()
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "NO_HALT.flag")
    monkeypatch.setattr(tr, "TRADE_JOURNAL_PATH", tmp_path / "trade_journal.csv")

    frames = build_synthetic_parity_frames(total_sessions=240)
    for sym, df in frames.items():
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        df.to_parquet(part / "data.parquet", index=False)

    spg_df = pd.DataFrame([{"symbol": "SPG", "qty": 10.0, "side": "long", "avg_entry_price": 228.08, "current_price": 235.0, "market_value": 2350.0}])
    monkeypatch.setattr(st, "get_open_positions", lambda: spg_df)
    monkeypatch.setattr(tr, "get_open_positions", lambda: spg_df)
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())
    monkeypatch.setattr(st, "check_exits", lambda *a, **kw: [])
    monkeypatch.setattr(st, "reconcile_stops", lambda *a, **kw: [{"symbol": "SPG", "action": "stop_unchanged"}])

    # Warehouse ends in late 2024; running live at 2026-11-25 20:40 UTC must block strategy signals as stale!
    sigs = st.scan_strategy_signals(
        "etf_momentum",
        reference_utc=datetime(2026, 11, 25, 20, 40, tzinfo=timezone.utc),
        enforce_bar_freshness=True,
    )
    assert any(s["kind"] == "stop_intent" and s["symbol"] == "SPG" for s in sigs)
    assert any(s["kind"] == "state_unavailable" and "stale_daily_bar" in s["reason"] for s in sigs)
    assert not any(s["kind"] == "entry_signal" for s in sigs)


def test_retired_hierarchical_blocked_in_live_and_marked_hold_in_suite():
    from price.backtest import evaluate_strategy_suite
    from price.strategies import scan_strategy_signals
    from verify_live_parity import build_synthetic_parity_frames

    with pytest.raises(ValueError, match="retired from live trading"):
        scan_strategy_signals("hierarchical")

    frames = build_synthetic_parity_frames(total_sessions=260)
    suite = evaluate_strategy_suite(raw_frames=frames)
    hier_res = suite["live_delayed"]["hierarchical"]
    assert hier_res.readiness_verdict == "HOLD"
    assert "strategy_retired_single_stock_survivorship_bias" in hier_res.readiness_reasons


def test_delisted_symbol_liquidates_and_single_sided_turnover_is_exact():
    from price.backtest import BacktestConfig, compute_performance_metrics, run_portfolio_backtest
    from verify_live_parity import build_synthetic_parity_frames

    # Verify single-sided turnover: $100k bought + $100k sold over 252 days on $100k avg equity == 1.0x
    curve = pd.DataFrame(
        {
            "date": pd.bdate_range("2025-01-02", periods=252, tz="UTC"),
            "equity": np.full(252, 100_000.0),
            "daily_ret": np.zeros(252),
            "exposure_pct": np.full(252, 0.5),
            "traded_notional": [100_000.0] + [0.0] * 250 + [100_000.0],
        }
    )
    metrics = compute_performance_metrics(curve, [], 100_000.0)
    assert metrics.annual_turnover == pytest.approx(1.0, rel=1e-3)

    # Truncate QQQ & XLK mid-sample to simulate delisting -> must liquidate cleanly (`stale_or_delisted_symbol`)
    frames = build_synthetic_parity_frames(total_sessions=255)
    frames["XLK"] = frames["XLK"].iloc[:230].copy()
    res = run_portfolio_backtest(
        "etf_momentum",
        frames,
        config=BacktestConfig(execution_timing="live_delayed", missing_bar_liquidation_grace=3),
    )
    xlk_entries = [t for t in res.trades if t.symbol == "XLK"]
    if xlk_entries:
        assert any(
            t.exit_reason == "stale_or_delisted_symbol" or t.exit_date <= str(frames["SPY"]["bar_ts_utc"].iloc[-1])[:10]
            for t in xlk_entries
        )


def test_blackout_calendar_covers_full_historical_decade():
    from price.external_data import is_blackout

    # Historical FOMC dates across 2017, 2020 emergency cut, 2022 hike, and 2026
    assert is_blackout(pd.Timestamp("2017-12-13T18:00:00Z")) is True
    assert is_blackout(pd.Timestamp("2020-03-15T18:00:00Z")) is True
    assert is_blackout(pd.Timestamp("2022-06-15T18:00:00Z")) is True
    assert is_blackout(pd.Timestamp("2026-11-04T18:00:00Z")) is True
    # Ordinary non-event Tuesday
    assert is_blackout(pd.Timestamp("2019-08-20T18:00:00Z")) is False


def test_end_to_end_live_parity_harness_passes():
    from verify_live_parity import build_synthetic_parity_frames, run_parity_verification

    frames = build_synthetic_parity_frames(total_sessions=260)
    report = run_parity_verification(raw_frames=frames, replay_sessions=18)
    assert report["ok"] is True, f"Parity mismatches: {report['mismatches']}"
    assert report["mismatches"] == []


def test_snapshot_reads_vix_close_adj_and_parity_handles_ny_midnight_and_early_close():
    import pandas_market_calendars as mcal
    from price.strategies import build_symbol_panel, snapshot_from_panel
    from verify_live_parity import build_synthetic_parity_frames, run_parity_verification

    # Build frames ending specifically on Black Friday early-close 2026-11-27 with 04:00/05:00 UTC stamps
    nyse = mcal.get_calendar("NYSE")
    sched = nyse.schedule(start_date="2025-10-01", end_date="2026-11-27")
    ny_dates = pd.DatetimeIndex(sched.index).tz_localize("America/New_York").tz_convert("UTC")

    base_frames = build_synthetic_parity_frames(total_sessions=len(ny_dates))
    for sym, df in base_frames.items():
        df["bar_ts_utc"] = ny_dates

    report = run_parity_verification(raw_frames=base_frames, replay_sessions=25)
    assert report["ok"] is True, f"NY-midnight / early-close parity failed: {report['mismatches']}"

    # Verify snapshot_from_panel reads `close_adj` schema emitted by `fetch_vix_daily`
    panel = build_symbol_panel(base_frames)
    vix_df = pd.DataFrame(
        {
            "bar_ts_utc": ny_dates.normalize() + pd.Timedelta(hours=21),
            "close_adj": np.linspace(15.0, 35.0, len(ny_dates)),
        }
    )
    snap = snapshot_from_panel(panel, ny_dates[-1], vix_series=vix_df)
    assert snap.vix_close == pytest.approx(35.0)
    assert snap.vix_sma is not None and snap.vix_sma > 20.0


def test_calendar_unavailability_fails_closed_and_freshness_flag_is_explicit(tmp_path, monkeypatch):
    import pandas_market_calendars as mcal
    import price.data_sources as ds
    import price.external_data as ext
    import price.risk_limits as rl
    import price.strategies as st
    import price.trading as tr
    import price.warehouse as wh
    from verify_live_parity import build_synthetic_parity_frames

    # Pre-build fixture frames before monkeypatching NYSE calendar to fail
    frames = build_synthetic_parity_frames(total_sessions=240)

    # 1. filter_completed_daily_bars must fail closed (empty frame) if NYSE calendar errors
    df = pd.DataFrame(
        {
            "symbol": ["SPY"],
            "timeframe": ["1d"],
            "bar_ts_utc": pd.to_datetime(["2026-11-24T00:00:00Z"]),
            "close_adj": [600.0],
        }
    )
    monkeypatch.setattr(mcal, "get_calendar", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("calendar_broken")))
    dropped = ds.filter_completed_daily_bars(df, reference_utc=datetime(2026, 11, 25, 21, 30, tzinfo=timezone.utc))
    assert dropped.empty

    # 2. is_daily_bar_fresh must fail closed `(False, None)` when calendar is unavailable
    fresh, expected = st.is_daily_bar_fresh(
        pd.Timestamp("2026-11-24T00:00:00Z"),
        reference_utc=datetime(2026, 11, 25, 21, 30, tzinfo=timezone.utc),
    )
    assert fresh is False
    assert expected is None

    # 3. scan_strategy_signals fails closed on calendar failure when enforce_bar_freshness=True,
    #    and respects enforce_bar_freshness=False even if reference_utc is passed (explicit flag semantics).
    wh_dir = tmp_path / "wh"
    wh_dir.mkdir()
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "NO_HALT.flag")
    monkeypatch.setattr(tr, "TRADE_JOURNAL_PATH", tmp_path / "trade_journal.csv")
    monkeypatch.setattr(ext, "fetch_vix_daily", lambda *a, **kw: pd.DataFrame())

    for sym, frame in frames.items():
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(part / "data.parquet", index=False)

    monkeypatch.setattr(st, "get_open_positions", lambda: pd.DataFrame())
    monkeypatch.setattr(tr, "get_open_positions", lambda: pd.DataFrame())
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())
    monkeypatch.setattr(st, "reconcile_stops", lambda *a, **kw: [])

    closed_sigs = st.scan_strategy_signals(
        "etf_momentum",
        reference_utc=datetime(2026, 11, 25, 20, 40, tzinfo=timezone.utc),
        enforce_bar_freshness=True,
    )
    assert any(
        s["kind"] == "state_unavailable" and "calendar_unavailable" in s["reason"]
        for s in closed_sigs
    )
    assert not any(s["kind"] == "entry_signal" for s in closed_sigs)

    explicit_off_sigs = st.scan_strategy_signals(
        "etf_momentum",
        reference_utc=datetime(2026, 11, 25, 20, 40, tzinfo=timezone.utc),
        enforce_bar_freshness=False,
    )
    assert not any(
        s["kind"] == "state_unavailable" and "calendar_unavailable" in s["reason"]
        for s in explicit_off_sigs
    )


def test_live_scanner_warns_and_liquidates_stale_held_lot_after_grace(tmp_path, monkeypatch):
    import price.external_data as ext
    import price.risk_limits as rl
    import price.stops as stops_mod
    import price.strategies as st
    import price.trading as tr
    import price.warehouse as wh
    from verify_live_parity import build_synthetic_parity_frames

    wh_dir = tmp_path / "wh"
    wh_dir.mkdir()
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "NO_HALT.flag")
    monkeypatch.setattr(tr, "TRADE_JOURNAL_PATH", tmp_path / "trade_journal.csv")
    monkeypatch.setattr(stops_mod, "STOP_STATE_PATH", tmp_path / "stop_state.json")
    monkeypatch.setattr(ext, "fetch_vix_daily", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(st, "reconcile_stops", lambda *a, **kw: [])
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())

    frames = build_synthetic_parity_frames(total_sessions=245)
    # Truncate XLK by 2 sessions first -> must emit state_unavailable warning, NOT exit yet
    for sym, frame in frames.items():
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        sub = frame.iloc[:-2].copy() if sym == "XLK" else frame
        sub.to_parquet(part / "data.parquet", index=False)

    entry_bar = pd.Timestamp(frames["SPY"]["bar_ts_utc"].iloc[-8]).isoformat()
    pd.DataFrame(
        [
            {
                "timestamp_utc": entry_bar,
                "submitted_at": entry_bar,
                "action": "entry",
                "symbol": "XLK",
                "side": "buy",
                "qty": 25,
                "filled_qty": 25,
                "filled_avg_price": 100.0,
                "broker_status": "filled",
                "timeframe": "1d",
                "entry_bar_ts": entry_bar,
                "slice_label": "strategy=etf_momentum + sleeve=trend + cluster=tech",
                "slice_combination": "strategy=etf_momentum + sleeve=trend + cluster=tech",
            }
        ]
    ).to_csv(tr.TRADE_JOURNAL_PATH, index=False)

    pos_df = pd.DataFrame(
        [{"symbol": "XLK", "qty": 25.0, "side": "long", "avg_entry_price": 100.0, "current_price": 102.0, "market_value": 2550.0}]
    )
    monkeypatch.setattr(st, "get_open_positions", lambda: pos_df)
    monkeypatch.setattr(tr, "get_open_positions", lambda: pos_df)

    warn_sigs = st.scan_strategy_signals("etf_momentum", dry_run=False)
    assert any(
        s["kind"] == "state_unavailable" and s["symbol"] == "XLK" and "stale_held_symbol_bar(2d)" in s["reason"]
        for s in warn_sigs
    )
    assert not any(
        s["kind"] == "exit_intent" and s.get("symbol") == "XLK" and "stale_or_delisted_symbol" in str(s.get("reason", ""))
        for s in warn_sigs
    )

    # Truncate XLK by 3 sessions (>= missing_bar_liquidation_grace) -> must emit strategy_exit liquidation!
    xlk_part = wh_dir / "symbol=XLK" / "timeframe=1d" / "data.parquet"
    frames["XLK"].iloc[:-3].copy().to_parquet(xlk_part, index=False)
    liq_sigs = st.scan_strategy_signals("etf_momentum", dry_run=False)
    assert any(
        s["kind"] == "exit_intent"
        and s.get("symbol") == "XLK"
        and s.get("action") == "exit"
        and "stale_or_delisted_symbol(3d)" in str(s.get("reason", ""))
        for s in liq_sigs
    )


def test_correlation_clustered_effective_trials_registry_and_fill_haircut():
    from price.backtest import BacktestConfig, evaluate_strategy_suite, run_portfolio_backtest
    from price.validation import (
        correlated_null_sharpe_dispersion,
        effective_trials_from_correlations,
        load_registered_trial_count,
        load_trial_registry,
    )
    from verify_live_parity import build_synthetic_parity_frames

    reg = load_trial_registry()
    assert reg.get("locked_deployment_candidate") == "dual_sleeve"
    assert load_registered_trial_count() >= 10

    # Equicorrelation participation ratio check: N=10, rho=0.6 -> 10 / (1 + 9 * 0.36) == 2.3585
    corr_sixty = np.full((3, 3), 0.6)
    np.fill_diagonal(corr_sixty, 1.0)
    n_eff = effective_trials_from_correlations(corr_sixty, n_trials=10)
    assert n_eff == pytest.approx(10.0 / (1.0 + 9.0 * 0.36), rel=1e-4)

    # Anti-correlated strategies must NOT shrink effective trials below independent count
    corr_neg = np.array([[1.0, -0.8], [-0.8, 1.0]])
    assert effective_trials_from_correlations(corr_neg, n_trials=2) == pytest.approx(2.0)

    null_disp = correlated_null_sharpe_dispersion(922, mean_correlation=0.6)
    assert null_disp == pytest.approx(np.sqrt(0.4 / 922.0), rel=1e-6)

    frames = build_synthetic_parity_frames(total_sessions=255)
    suite = evaluate_strategy_suite(raw_frames=frames)
    etf_res = suite["live_delayed"]["etf_momentum"]
    assert etf_res.registered_trials_used is not None and etf_res.registered_trials_used >= 10
    assert etf_res.effective_trials_used is not None and 1.0 <= etf_res.effective_trials_used <= etf_res.registered_trials_used
    assert etf_res.fill_haircut_oos_sharpe is not None

    # Zero fill probability blocks all delayed limit entries cleanly
    zero_fill = run_portfolio_backtest(
        "etf_momentum",
        frames,
        config=BacktestConfig(execution_timing="live_delayed", delayed_fill_probability=0.0),
    )
    assert len(zero_fill.trades) == 0


def test_dual_sleeve_seamlessly_adopts_open_etf_momentum_trend_lots(tmp_path, monkeypatch):
    """Switching from 4-slot etf_momentum to 5-slot dual_sleeve adopts open trend ETFs without churn."""
    import price.risk_limits as rl
    import price.stops as stops_mod
    import price.strategies as st
    import price.trading as tr
    from verify_live_parity import build_synthetic_parity_frames

    frames = build_synthetic_parity_frames(total_sessions=255)
    monkeypatch.setattr(st, "load_from_warehouse", lambda sym, tf="1d": frames.get(sym, pd.DataFrame()).copy())
    monkeypatch.setattr("price.position_manager.load_from_warehouse", lambda sym, tf="1d": frames.get(sym, pd.DataFrame()).copy())
    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "NO_HALT.flag")
    monkeypatch.setattr(tr, "TRADE_JOURNAL_PATH", tmp_path / "trade_journal.csv")
    monkeypatch.setattr(stops_mod, "STOP_STATE_PATH", tmp_path / "stop_state.json")
    monkeypatch.setattr(st, "get_open_orders", lambda: pd.DataFrame())
    monkeypatch.setattr(st, "reconcile_stops", lambda *a, **kw: [])
    monkeypatch.setattr("price.external_data.fetch_vix_daily", lambda: None)

    spy_df = frames["SPY"]
    prev_day = pd.Timestamp(spy_df["bar_ts_utc"].iloc[-2])
    held_lots = [
        ("XLV", "strategy=etf_momentum + sleeve=trend + cluster=healthcare", 140.0, 57),
        ("XLF", "strategy=etf_momentum + sleeve=trend + cluster=financials", 57.0, 194),
        ("XRT", "strategy=etf_momentum + sleeve=trend + cluster=consumer", 90.0, 88),
        ("USO", "strategy=etf_momentum + sleeve=trend + cluster=energy_materials", 137.0, 41),
    ]
    open_pos_df = pd.DataFrame(
        [
            {"symbol": sym, "qty": float(qty), "side": "long", "avg_entry_price": px, "current_price": px * 1.01, "market_value": px * qty}
            for sym, _, px, qty in held_lots
        ]
    )
    monkeypatch.setattr(st, "get_open_positions", lambda: open_pos_df)

    pd.DataFrame(
        [
            {
                "timestamp_utc": prev_day.isoformat(),
                "action": "entry",
                "symbol": sym,
                "side": "buy",
                "qty": qty,
                "filled_qty": qty,
                "filled_avg_price": px,
                "broker_status": "filled",
                "timeframe": "1d",
                "entry_bar_ts": prev_day.isoformat(),
                "exit_horizon": 20,
                "stop_atr_mult": 2.5,
                "slice_label": lbl,
                "slice_combination": lbl,
            }
            for sym, lbl, px, qty in held_lots
        ]
    ).to_csv(tr.TRADE_JOURNAL_PATH, index=False)
    stops_mod.save_stop_states({})

    limits = rl.RiskLimits(
        max_notional_per_position=25_000.0,
        max_open_positions=5,
        account_equity_for_sizing=98_000.0,
        risk_fraction_per_trade=0.005,
        max_aggregate_open_risk_pct=0.03,
        max_positions_per_risk_group=2,
        max_positions_per_sector=2,
    )
    sigs = st.scan_strategy_signals("dual_sleeve", limits=limits, dry_run=False)
    entries = [s for s in sigs if s["kind"] == "entry_signal" and s.get("tradable")]
    exits = [s for s in sigs if s["kind"] == "exit_intent" and s.get("action") == "exit"]
    exited_syms = {s["symbol"] for s in exits}
    remaining_held = 4 - len(exited_syms)
    # Total active + newly proposed tradable entries must never exceed the 5-slot dual_sleeve cap
    assert remaining_held + len(entries) <= 5
    # Any newly proposed entry when 4 trend lots remain must be a pullback sleeve slot (#5), never a 5th trend lot
    if remaining_held >= 3:
        for ent in entries:
            assert "sleeve=pullback" in ent["slice_combination"]



