"""Deterministic live-vs-backtest parity harness for the locked live strategy (`dual_sleeve`).

Verifies that the live execution path (`scan_strategy_signals` + `position_manager`
+ `trade_journal` + `risk_limits`) matches `run_portfolio_backtest(...,
execution_timing="live_delayed")` across:
  - Un-mocked `trade_journal.csv` + `claiming_entry_rows` open-context recovery
  - Exemption of `strategy=` lots from legacy `profit_protection` / `watchdog` exits
    while preserving legacy protection on non-strategy open lots (`SPG`)
  - Same-pass exit-before-entry slot, notional, and risk-group netting
  - Day-by-day chronological `t-1` completed-bar signal and share-sizing parity

Usage:
    PYTHONPATH=src python3 scripts/verify_live_parity.py
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import faulthandler
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import TYPE_CHECKING, Dict, List, Mapping, Tuple

if TYPE_CHECKING:
    import pandas as pd
    from price.strategies import StrategyParameters

for _thread_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_thread_var, "1")
os.environ.setdefault("ARROW_IO_THREADS", "2")
sys.modules.setdefault("bottleneck", None)
sys.modules.setdefault("numexpr", None)
try:
    faulthandler.enable()
except Exception:  # noqa: BLE001
    pass

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def build_synthetic_parity_frames(total_sessions: int = 260) -> Dict[str, "pd.DataFrame"]:
    """Build deterministic multi-regime daily bars using real NYSE trading dates."""
    import numpy as np
    import pandas as pd
    import pandas_market_calendars as mcal

    nyse = mcal.get_calendar("NYSE")
    sched = nyse.schedule(start_date="2024-01-02", end_date="2026-06-30")
    # Stamp at midnight America/New_York converted to UTC (04:00/05:00 UTC),
    # matching real Yahoo Finance daily equity bars across EDT/EST.
    dates = pd.DatetimeIndex(sched.index[:total_sessions]).tz_localize("America/New_York").tz_convert("UTC")
    n = len(dates)

    rng = np.random.default_rng(19)
    first_leg = min(150, n // 2)
    second_leg = min(60, max(10, (n - first_leg) // 2))
    third_leg = n - first_leg - second_leg

    spy_rets = np.concatenate(
        [
            rng.normal(0.0011, 0.006, first_leg),
            rng.normal(-0.0020, 0.010, second_leg),
            rng.normal(0.0012, 0.006, third_leg),
        ]
    )
    gld_rets = np.concatenate(
        [
            rng.normal(0.0003, 0.005, first_leg),
            rng.normal(0.0016, 0.006, second_leg),
            rng.normal(0.0002, 0.005, third_leg),
        ]
    )
    series_map = {
        "SPY": spy_rets,
        "QQQ": spy_rets * 1.25 + rng.normal(0.0003, 0.004, n),
        "XLK": spy_rets * 1.30 + rng.normal(0.0004, 0.004, n),
        "XLF": spy_rets * 1.05 + rng.normal(0.0002, 0.004, n),
        "XLI": spy_rets * 1.10 + rng.normal(0.0002, 0.004, n),
        "XLE": rng.normal(0.0006, 0.009, n),
        "GLD": gld_rets,
        "IEF": rng.normal(0.0002, 0.003, n),
        "TLT": rng.normal(0.0001, 0.005, n),
    }

    frames: Dict[str, pd.DataFrame] = {}
    for sym, rets in series_map.items():
        close = 100.0 * np.cumprod(1.0 + rets)
        frames[sym] = pd.DataFrame(
            {
                "symbol": sym,
                "timeframe": "1d",
                "bar_ts_utc": dates,
                "open_raw": close * 0.999,
                "high_raw": close * 1.006,
                "low_raw": close * 0.994,
                "close_raw": close,
                "volume_raw": 2_000_000.0,
                "open_adj": close * 0.999,
                "high_adj": close * 1.006,
                "low_adj": close * 0.994,
                "close_adj": close,
                "adj_factor": 1.0,
                "split_factor": 1.0,
                "dividend_cash": 0.0,
            }
        )
    return frames


def _replay_stateful_live_vs_engine(
    engine_frames: Mapping[str, "pd.DataFrame"],
    wh_dir: Path,
    vix_df: "pd.DataFrame",
    params: "StrategyParameters",
) -> Tuple[List[str], int, int]:
    """Run stateful day-by-day live execution (`scan_strategy_signals` + journal + stops)
    and compare trade-for-trade against `run_portfolio_backtest(execution_timing='live_delayed')`.
    """
    import math
    import pandas as pd

    from price.backtest import BacktestConfig, run_portfolio_backtest
    from price.config import ETF_SYMBOLS
    import price.risk_limits as rl
    import price.stops as stops_mod
    import price.strategies as st
    from price.strategies import (
        BENCHMARK_SYMBOL,
        LOCKED_DEPLOYMENT_STRATEGY,
        build_symbol_panel,
        scan_strategy_signals,
        snapshot_from_panel,
    )
    import price.trading as tr

    engine_cfg = BacktestConfig(
        initial_equity=100_000.0,
        max_open_positions=5,
        max_position_weight=0.25,
        risk_fraction_per_trade=0.005,
        max_aggregate_open_risk_pct=0.03,
        max_positions_per_sector=2,
        max_positions_per_cluster=2,
        trail_atr_multiple=3.0,
        breakeven_trigger_r=1.0,
        etf_leg_cost_bps=2.0,
        stock_leg_cost_bps=5.0,
        execution_timing="live_delayed",
        missing_bar_liquidation_grace=params.missing_bar_liquidation_grace,
    )

    engine_panel = build_symbol_panel(engine_frames, params=params)
    bt_res = run_portfolio_backtest(
        LOCKED_DEPLOYMENT_STRATEGY,
        engine_frames,
        config=engine_cfg,
        params=params,
        vix_series=vix_df,
        panel=engine_panel,
    )

    sim_dates = list(engine_panel[BENCHMARK_SYMBOL].index[engine_cfg.warmup_bars :])
    if len(sim_dates) < 2:
        return ["insufficient_stateful_sim_dates"], 0, 0

    # Reset operational files & clear warehouse directory before stateful replay
    Path(tr.TRADE_JOURNAL_PATH).unlink(missing_ok=True)
    stops_mod.STOP_STATE_PATH.unlink(missing_ok=True)
    rl.COOLDOWN_JOURNAL_PATH.unlink(missing_ok=True)
    stops_mod.STOPOUT_JOURNAL_PATH.unlink(missing_ok=True)
    for child in wh_dir.glob("symbol=*"):
        for pq in child.rglob("*.parquet"):
            pq.unlink(missing_ok=True)

    live_cash = float(engine_cfg.initial_equity)
    live_open_lots: Dict[str, dict] = {}
    live_trades: List[dict] = []
    journal_rows: List[dict] = []
    stale_warnings_seen = 0

    def _leg_cost(sym: str) -> float:
        bps = engine_cfg.etf_leg_cost_bps if sym in ETF_SYMBOLS else engine_cfg.stock_leg_cost_bps
        return max(0.0, float(bps)) / 10_000.0

    def _flush_journal() -> None:
        if journal_rows:
            pd.DataFrame(journal_rows).to_csv(tr.TRADE_JOURNAL_PATH, index=False)
        else:
            Path(tr.TRADE_JOURNAL_PATH).unlink(missing_ok=True)

    def _current_pos_df(snap_metrics: Mapping[str, object]) -> "pd.DataFrame":
        if not live_open_lots:
            return pd.DataFrame()
        rows = []
        for sym, lot in live_open_lots.items():
            cur_px = (
                float(snap_metrics[sym].close_adj)
                if sym in snap_metrics
                else float(lot["last_known_close"])
            )
            rows.append(
                {
                    "symbol": sym,
                    "qty": float(lot["qty"]),
                    "side": "long",
                    "avg_entry_price": float(lot["entry_price"]),
                    "current_price": cur_px,
                    "market_value": float(lot["qty"]) * cur_px,
                }
            )
        return pd.DataFrame(rows)

    current_snap_metrics: Mapping[str, object] = {}
    st.get_open_positions = lambda: _current_pos_df(current_snap_metrics)
    tr.get_open_positions = lambda: _current_pos_df(current_snap_metrics)
    st.get_open_orders = lambda: pd.DataFrame()

    for idx in range(1, len(sim_dates)):
        sig_day = pd.Timestamp(sim_dates[idx - 1]).normalize()
        day = pd.Timestamp(sim_dates[idx]).normalize()
        snap_today = snapshot_from_panel(engine_panel, day, vix_series=vix_df)
        current_snap_metrics = snap_today.metrics

        # Step 1: Intraday resting broker stops & high-water ratchets on `day`
        stop_states = stops_mod.load_stop_states()
        for sym in list(live_open_lots.keys()):
            lot = live_open_lots[sym]
            m_now = snap_today.metrics.get(sym)
            if m_now is None:
                continue
            lot["last_known_close"] = float(m_now.close_adj)
            st_state = stop_states.get(sym)
            if st_state is None:
                continue

            if lot["entry_date"] < day and m_now.low_adj <= st_state.current_stop_price:
                stop_raw_px = min(float(m_now.open_adj), float(st_state.current_stop_price))
                fill_px = stop_raw_px * (1.0 - _leg_cost(sym))
                live_cash += float(lot["qty"]) * fill_px
                live_trades.append(
                    {
                        "symbol": sym,
                        "qty": int(lot["qty"]),
                        "entry_date": str(lot["entry_date"])[:10],
                        "exit_date": str(day)[:10],
                        "exit_kind": "stop",
                    }
                )
                journal_rows.append(
                    {
                        "timestamp_utc": datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc).isoformat(),
                        "submitted_at": datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc).isoformat(),
                        "filled_at": datetime(day.year, day.month, day.day, 14, 30, tzinfo=timezone.utc).isoformat(),
                        "action": "exit",
                        "symbol": sym,
                        "side": "sell",
                        "qty": int(lot["qty"]),
                        "filled_qty": int(lot["qty"]),
                        "filled_avg_price": fill_px,
                        "broker_status": "filled",
                        "timeframe": "1d",
                        "slice_label": lot["slice_combination"],
                        "slice_combination": lot["slice_combination"],
                    }
                )
                del live_open_lots[sym]
                stop_states.pop(sym, None)
                continue

            st_state.extreme_price = max(float(st_state.extreme_price), float(m_now.high_adj), float(m_now.close_adj))
            peak_r = st_state.unrealized_r_multiple(st_state.extreme_price)
            if peak_r is not None and peak_r >= engine_cfg.breakeven_trigger_r:
                chandelier = float(st_state.extreme_price) - engine_cfg.trail_atr_multiple * float(lot["entry_atr"])
                new_stop = max(float(st_state.current_stop_price), float(st_state.entry_price), chandelier)
                if new_stop > float(st_state.current_stop_price):
                    st_state.current_stop_price = new_stop
                    st_state.stage = "trailing" if chandelier > float(st_state.entry_price) else "breakeven"

        stops_mod.save_stop_states(stop_states)
        _flush_journal()

        # Step 2: Update warehouse through completed `t-1` (`sig_day`) and run `scan_strategy_signals`
        for sym, df in engine_frames.items():
            part = wh_dir / f"symbol={sym}" / "timeframe=1d"
            part.mkdir(parents=True, exist_ok=True)
            bar_dates = pd.to_datetime(df["bar_ts_utc"], utc=True).dt.normalize()
            trunc = df.loc[bar_dates <= sig_day].copy()
            pq_file = part / "data.parquet"
            if trunc.empty:
                pq_file.unlink(missing_ok=True)
            else:
                trunc.to_parquet(pq_file, index=False)

        mtm_equity = live_cash + sum(
            float(lot["qty"]) * (
                float(snap_today.metrics[s].close_adj)
                if s in snap_today.metrics
                else float(lot["last_known_close"])
            )
            for s, lot in live_open_lots.items()
        )
        day_limits = rl.RiskLimits(
            max_notional_per_position=mtm_equity * engine_cfg.max_position_weight,
            max_open_positions=engine_cfg.max_open_positions,
            max_positions_per_risk_group=engine_cfg.max_positions_per_cluster,
            max_positions_per_sector=engine_cfg.max_positions_per_sector,
            account_equity_for_sizing=mtm_equity,
            risk_fraction_per_trade=engine_cfg.risk_fraction_per_trade,
            max_aggregate_open_risk_pct=engine_cfg.max_aggregate_open_risk_pct,
        )
        fill_ref_utc = datetime(day.year, day.month, day.day, 15, 0, tzinfo=timezone.utc)
        live_sigs = scan_strategy_signals(
            LOCKED_DEPLOYMENT_STRATEGY,
            limits=day_limits,
            dry_run=False,
            reference_utc=fill_ref_utc,
            enforce_bar_freshness=True,
            params=params,
        )

        stale_warnings_seen += sum(
            1 for s in live_sigs
            if s.get("kind") == "state_unavailable" and "stale_held_symbol_bar" in str(s.get("reason", ""))
        )

        # Step 3a: Execute near-close exits emitted by `scan_strategy_signals`
        stop_states = stops_mod.load_stop_states()
        for sig in live_sigs:
            if sig.get("kind") != "exit_intent" or sig.get("action") != "exit":
                continue
            sym = str(sig["symbol"]).upper()
            lot = live_open_lots.get(sym)
            if lot is None:
                continue
            is_stale_liq = "stale_or_delisted_symbol" in str(sig.get("reason", ""))
            if sym in snap_today.metrics and not is_stale_liq:
                raw_px = float(snap_today.metrics[sym].close_adj)
            elif is_stale_liq:
                raw_px = float(lot["last_known_close"])
            else:
                continue
            fill_px = raw_px * (1.0 - _leg_cost(sym))
            live_cash += float(lot["qty"]) * fill_px
            live_trades.append(
                {
                    "symbol": sym,
                    "qty": int(lot["qty"]),
                    "entry_date": str(lot["entry_date"])[:10],
                    "exit_date": str(day)[:10],
                    "exit_kind": "stale" if is_stale_liq else "strategy",
                }
            )
            journal_rows.append(
                {
                    "timestamp_utc": fill_ref_utc.isoformat(),
                    "submitted_at": fill_ref_utc.isoformat(),
                    "filled_at": fill_ref_utc.isoformat(),
                    "action": "exit",
                    "symbol": sym,
                    "side": "sell",
                    "qty": int(lot["qty"]),
                    "filled_qty": int(lot["qty"]),
                    "filled_avg_price": fill_px,
                    "broker_status": "filled",
                    "timeframe": "1d",
                    "slice_label": lot["slice_combination"],
                    "slice_combination": lot["slice_combination"],
                }
            )
            del live_open_lots[sym]
            stop_states.pop(sym, None)

        # Step 3b: Execute tradable near-close entries behind `paper_trade.py` drift/premium guards
        for sig in live_sigs:
            if sig.get("kind") != "entry_signal" or not sig.get("tradable"):
                continue
            sym = str(sig["symbol"]).upper()
            if len(live_open_lots) >= engine_cfg.max_open_positions or sym in live_open_lots:
                continue
            m_now = snap_today.metrics.get(sym)
            if m_now is None:
                continue
            ref_px = float(m_now.close_adj)
            sig_close = float(sig["close_adj"])
            sig_atr = float(sig["sizing_atr"])
            if ref_px <= 0 or not math.isfinite(ref_px):
                continue

            if sig_atr > 0 and sig_close > 0:
                adv_bps = min(
                    (sig_atr / sig_close) * 10_000.0 * engine_cfg.delayed_adverse_atr_mult,
                    engine_cfg.delayed_adverse_cap_bps,
                )
                if ((sig_close - ref_px) / sig_close) * 10_000.0 > adv_bps:
                    continue
                prem_bps = min(
                    (sig_atr / sig_close) * 10_000.0 * engine_cfg.delayed_entry_premium_atr_mult,
                    engine_cfg.delayed_entry_premium_cap_bps,
                )
                if ref_px > sig_close * (1.0 + prem_bps / 10_000.0):
                    continue

            fill_px = ref_px * (1.0 + _leg_cost(sym))
            qty = int(sig["suggested_qty"])
            if float(qty) * fill_px > live_cash:
                qty = int(math.floor(live_cash / fill_px))
            if qty <= 0:
                continue

            live_cash -= float(qty) * fill_px
            r_per_share = float(sig["stop_atr_mult"]) * sig_atr
            live_open_lots[sym] = {
                "symbol": sym,
                "qty": qty,
                "entry_date": day,
                "entry_price": fill_px,
                "entry_atr": sig_atr,
                "last_known_close": ref_px,
                "slice_combination": str(sig["slice_combination"]),
            }
            stop_states[sym] = stops_mod.StopState(
                symbol=sym,
                side="long",
                qty=qty,
                entry_price=fill_px,
                initial_stop_price=fill_px - r_per_share,
                current_stop_price=fill_px - r_per_share,
                r_per_share=r_per_share,
                stage="initial",
                extreme_price=fill_px,
            )
            journal_rows.append(
                {
                    "timestamp_utc": fill_ref_utc.isoformat(),
                    "submitted_at": fill_ref_utc.isoformat(),
                    "filled_at": fill_ref_utc.isoformat(),
                    "action": "entry",
                    "symbol": sym,
                    "side": "buy",
                    "qty": qty,
                    "filled_qty": qty,
                    "filled_avg_price": fill_px,
                    "broker_status": "filled",
                    "timeframe": "1d",
                    "entry_bar_ts": str(sig["bar_ts_utc"]),
                    "exit_horizon": int(sig["exit_horizon"]),
                    "stop_atr_mult": float(sig["stop_atr_mult"]),
                    "slice_label": str(sig["slice_combination"]),
                    "slice_combination": str(sig["slice_combination"]),
                }
            )

        stops_mod.save_stop_states(stop_states)
        _flush_journal()

    errs: List[str] = []
    if len(live_trades) != len(bt_res.trades):
        errs.append(f"stateful_trade_count_mismatch:live={len(live_trades)}!=bt={len(bt_res.trades)}")
    else:
        for t_idx, (lv_t, bt_t) in enumerate(zip(live_trades, bt_res.trades)):
            bt_kind = (
                "stop"
                if bt_t.exit_reason.startswith("protective_stop")
                else ("stale" if bt_t.exit_reason == "stale_or_delisted_symbol" else "strategy")
            )
            if (
                lv_t["symbol"] != bt_t.symbol
                or lv_t["entry_date"] != bt_t.entry_date
                or lv_t["exit_date"] != bt_t.exit_date
                or lv_t["exit_kind"] != bt_kind
                or abs(int(lv_t["qty"]) - int(bt_t.qty)) > 1
            ):
                errs.append(
                    f"stateful_trade_mismatch[{t_idx}]:live={lv_t}!=bt="
                    f"{{'symbol':{bt_t.symbol!r},'qty':{bt_t.qty},'entry_date':{bt_t.entry_date!r},"
                    f"'exit_date':{bt_t.exit_date!r},'exit_kind':{bt_kind!r}}}"
                )

    if not bt_res.equity_curve.empty:
        bt_final_open = int(bt_res.equity_curve["open_count"].iloc[-1])
        if len(live_open_lots) != bt_final_open:
            errs.append(f"stateful_open_count_mismatch:live={len(live_open_lots)}!=bt={bt_final_open}")
        final_snap = snapshot_from_panel(engine_panel, pd.Timestamp(sim_dates[-1]).normalize(), vix_series=vix_df)
        live_final_eq = live_cash + sum(
            float(lot["qty"]) * (
                float(final_snap.metrics[s].close_adj)
                if s in final_snap.metrics
                else float(lot["last_known_close"])
            )
            for s, lot in live_open_lots.items()
        )
        bt_final_eq = float(bt_res.equity_curve["equity"].iloc[-1])
        if abs(live_final_eq - bt_final_eq) / engine_cfg.initial_equity > 0.001:
            errs.append(f"stateful_final_equity_mismatch:live={live_final_eq:.2f}!=bt={bt_final_eq:.2f}")

    return errs, len(sim_dates) - 1, stale_warnings_seen


def run_parity_verification(
    raw_frames: Mapping[str, "pd.DataFrame"] | None = None,
    replay_sessions: int = 25,
) -> Dict[str, object]:
    """Execute end-to-end parity checks and return a structured verification report."""
    import pandas as pd

    import price.position_manager as pm
    from price.profit_protection import ProfitPolicy
    import price.risk_limits as rl
    from price.roi_guards import WatchdogConfig
    import price.stops as stops_mod
    import price.strategies as st
    from price.strategies import (
        BENCHMARK_SYMBOL,
        LOCKED_DEPLOYMENT_STRATEGY,
        StrategyParameters,
        build_symbol_panel,
        compute_volatility_sized_qty,
        evaluate_strategy,
        is_blackout,
        scan_strategy_signals,
        snapshot_from_panel,
        strategy_universe,
    )
    import price.trading as tr
    import price.warehouse as wh

    frames = dict(raw_frames) if raw_frames is not None else {}
    if not frames:
        for sym in sorted(set(strategy_universe(LOCKED_DEPLOYMENT_STRATEGY)) | {BENCHMARK_SYMBOL}):
            df = wh.load_from_warehouse(sym, "1d")
            if df is not None and not df.empty:
                frames[sym] = df
    used_synthetic = False
    if BENCHMARK_SYMBOL not in frames or len(frames[BENCHMARK_SYMBOL]) < 230:
        frames = build_synthetic_parity_frames(total_sessions=260)
        used_synthetic = True

    params = StrategyParameters()
    panel = build_symbol_panel(frames, params=params)
    spy_panel = panel[BENCHMARK_SYMBOL]
    eval_dates = list(spy_panel.index[-max(replay_sessions + 2, 6) :])

    mismatches: List[str] = []
    checks_passed: List[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        wh_dir = tmp_dir / "warehouse"
        wh_dir.mkdir(parents=True, exist_ok=True)

        orig_wh_dir = wh.WAREHOUSE_DIR
        orig_halt = rl.HALT_FLAG_PATH
        orig_cooldown = rl.COOLDOWN_JOURNAL_PATH
        orig_journal = tr.TRADE_JOURNAL_PATH
        orig_stop_path = stops_mod.STOP_STATE_PATH
        orig_stopout = stops_mod.STOPOUT_JOURNAL_PATH
        orig_get_pos = st.get_open_positions
        orig_pm_pos = tr.get_open_positions
        orig_get_ord = st.get_open_orders
        orig_reconcile = st.reconcile_stops
        orig_vix = None

        try:
            wh.WAREHOUSE_DIR = wh_dir
            rl.HALT_FLAG_PATH = tmp_dir / "NO_HALT.flag"
            rl.COOLDOWN_JOURNAL_PATH = tmp_dir / "cooldown_journal.json"
            tr.TRADE_JOURNAL_PATH = tmp_dir / "trade_journal.csv"
            stops_mod.STOP_STATE_PATH = tmp_dir / "stop_state.json"
            stops_mod.STOPOUT_JOURNAL_PATH = tmp_dir / "stopout_journal.json"
            st.reconcile_stops = lambda pos_df, lim, dry_run=False: []

            import price.external_data as ext
            orig_vix = ext.fetch_vix_daily
            cached_vix = ext._read_cached("vix_daily", max_age_hours=None) if (raw_frames is None and not used_synthetic) else None
            vix_for_replay = cached_vix if cached_vix is not None else pd.DataFrame()
            ext.fetch_vix_daily = lambda *a, **kw: vix_for_replay

            # Write truncated frames up to eval_dates[-2] (`t-1`) by normalized session date
            # (real yfinance daily bars are stamped at 04:00/05:00 UTC = 00:00 ET).
            prev_day = pd.Timestamp(eval_dates[-2]).normalize()
            exec_day = pd.Timestamp(eval_dates[-1]).normalize()
            for sym, df in frames.items():
                part = wh_dir / f"symbol={sym}" / "timeframe=1d"
                part.mkdir(parents=True, exist_ok=True)
                bar_dates = pd.to_datetime(df["bar_ts_utc"], utc=True).dt.normalize()
                trunc = df.loc[bar_dates <= prev_day].copy()
                trunc.to_parquet(part / "data.parquet", index=False)

            # Check A: Un-mocked journal boot + legacy exit exemption + same-pass slot netting
            journal_df = pd.DataFrame(
                [
                    {
                        "timestamp_utc": (prev_day - pd.Timedelta(days=5)).isoformat(),
                        "action": "entry",
                        "symbol": "SPG",
                        "side": "buy",
                        "qty": 10,
                        "filled_qty": 10,
                        "filled_avg_price": 200.0,
                        "broker_status": "filled",
                        "timeframe": "1d",
                        "entry_bar_ts": (prev_day - pd.Timedelta(days=6)).isoformat(),
                        "slice_combination": "state_ext=stretched_down",
                    },
                    {
                        "timestamp_utc": (prev_day - pd.Timedelta(days=4)).isoformat(),
                        "action": "entry",
                        "symbol": "XLE",
                        "side": "buy",
                        "qty": 20,
                        "filled_qty": 20,
                        "filled_avg_price": 100.0,
                        "broker_status": "filled",
                        "timeframe": "1d",
                        "entry_bar_ts": (prev_day - pd.Timedelta(days=5)).isoformat(),
                        "slice_combination": f"strategy={LOCKED_DEPLOYMENT_STRATEGY} + sleeve=trend + cluster=energy",
                    },
                ]
            )
            journal_df.to_csv(tr.TRADE_JOURNAL_PATH, index=False)

            stops_mod.save_stop_states(
                {
                    "SPG": stops_mod.StopState(
                        symbol="SPG",
                        side="long",
                        qty=10,
                        entry_price=200.0,
                        initial_stop_price=190.0,
                        current_stop_price=190.0,
                        r_per_share=10.0,
                        stage="initial",
                        extreme_price=208.0,
                    ),
                    "XLE": stops_mod.StopState(
                        symbol="XLE",
                        side="long",
                        qty=20,
                        entry_price=100.0,
                        initial_stop_price=95.0,
                        current_stop_price=95.0,
                        r_per_share=5.0,
                        stage="initial",
                        extreme_price=104.0,
                    ),
                }
            )

            # Copy SPY bars to SPG so legacy SPG has >60 warehouse bars for check_exits
            spg_part = wh_dir / "symbol=SPG" / "timeframe=1d"
            spg_part.mkdir(parents=True, exist_ok=True)
            spy_dates = pd.to_datetime(frames[BENCHMARK_SYMBOL]["bar_ts_utc"], utc=True).dt.normalize()
            spg_bars = frames[BENCHMARK_SYMBOL].loc[spy_dates <= prev_day].copy()
            spg_bars["symbol"] = "SPG"
            spg_bars.to_parquet(spg_part / "data.parquet", index=False)

            pos_df = pd.DataFrame(
                [
                    {
                        "symbol": "SPG",
                        "qty": 10.0,
                        "side": "long",
                        "avg_entry_price": 200.0,
                        "current_price": 208.0,  # +0.8R -> triggers legacy take_profit_r=0.5
                        "market_value": 2080.0,
                    },
                    {
                        "symbol": "XLE",
                        "qty": 20.0,
                        "side": "long",
                        "avg_entry_price": 100.0,
                        "current_price": 104.0,  # +0.8R -> MUST NOT trigger legacy take_profit_r=0.5!
                        "market_value": 2080.0,
                    },
                ]
            )
            st.get_open_positions = lambda: pos_df
            tr.get_open_positions = lambda: pos_df
            st.get_open_orders = lambda: pd.DataFrame()

            aggressive_legacy_policy = pm.ExitPolicy(
                horizon_bars=20,
                respect_r_multiple_gate=True,
                profit_policy=ProfitPolicy(take_profit_r=0.5),
                pure_horizon_exits=True,
                watchdog=WatchdogConfig(loser_stop_fraction=0.1),
            )
            # 15:00 UTC is in-session before both 13:00 ET (18:00 UTC) early closes
            # and 16:00 ET (20:00/21:00 UTC) regular closes.
            ref_near_close = datetime(
                exec_day.year, exec_day.month, exec_day.day, 15, 0, tzinfo=timezone.utc
            )
            boot_signals = scan_strategy_signals(
                LOCKED_DEPLOYMENT_STRATEGY,
                limits=rl.RiskLimits(
                    max_notional_per_position=25_000.0,
                    max_open_positions=2,
                    account_equity_for_sizing=100_000.0,
                    risk_fraction_per_trade=0.005,
                ),
                dry_run=False,
                exit_policy=aggressive_legacy_policy,
                reference_utc=ref_near_close,
                enforce_bar_freshness=True,
            )

            spg_exits = [
                s for s in boot_signals
                if s["kind"] == "exit_intent" and s.get("symbol") == "SPG" and s.get("action") == "exit"
            ]
            xle_legacy_profit_exits = [
                s for s in boot_signals
                if s["kind"] == "exit_intent"
                and s.get("symbol") == "XLE"
                and "take_profit" in str(s.get("reason", ""))
            ]
            if not spg_exits:
                mismatches.append("legacy_spg_missing_profit_policy_exit")
            if xle_legacy_profit_exits:
                mismatches.append(f"strategy_lot_contaminated_by_legacy_exit:{xle_legacy_profit_exits}")
            else:
                checks_passed.append("unmocked_journal_boot_and_legacy_exit_isolation")

            # Check B: Chronological step-by-step replay parity (`t-1` signal + `qty` sizing)
            st.get_open_positions = lambda: pd.DataFrame()
            tr.get_open_positions = lambda: pd.DataFrame()
            Path(tr.TRADE_JOURNAL_PATH).unlink(missing_ok=True)
            stops_mod.STOP_STATE_PATH.unlink(missing_ok=True)

            limits = rl.RiskLimits(
                max_notional_per_position=25_000.0,
                max_open_positions=5,
                max_positions_per_risk_group=2,
                max_positions_per_sector=2,
                account_equity_for_sizing=100_000.0,
                risk_fraction_per_trade=0.005,
                max_aggregate_open_risk_pct=0.03,
            )

            compared_days = 0
            for idx in range(1, len(eval_dates)):
                sig_day = pd.Timestamp(eval_dates[idx - 1]).normalize()
                fill_day = pd.Timestamp(eval_dates[idx]).normalize()
                for sym, df in frames.items():
                    part = wh_dir / f"symbol={sym}" / "timeframe=1d"
                    bar_dates = pd.to_datetime(df["bar_ts_utc"], utc=True).dt.normalize()
                    trunc = df.loc[bar_dates <= sig_day].copy()
                    trunc.to_parquet(part / "data.parquet", index=False)

                # Noon UTC on fill_day is always before NYSE 13:00/16:00 ET close,
                # so expected completed session is strictly `sig_day`.
                fill_ref_utc = datetime(
                    fill_day.year, fill_day.month, fill_day.day, 15, 0, tzinfo=timezone.utc
                )
                live_sigs = scan_strategy_signals(
                    LOCKED_DEPLOYMENT_STRATEGY,
                    limits=limits,
                    dry_run=False,
                    reference_utc=fill_ref_utc,
                    enforce_bar_freshness=True,
                )

                snap_prev = snapshot_from_panel(panel, sig_day, vix_series=vix_for_replay)
                if is_blackout(pd.Timestamp(fill_ref_utc)):
                    snap_prev = st.MarketSnapshot(
                        as_of=snap_prev.as_of,
                        metrics=snap_prev.metrics,
                        vix_close=snap_prev.vix_close,
                        vix_sma=snap_prev.vix_sma,
                        blackout=True,
                    )
                expected_plan = evaluate_strategy(LOCKED_DEPLOYMENT_STRATEGY, snap_prev, params=params)

                live_entries = [s for s in live_sigs if s["kind"] == "entry_signal"]
                exp_syms = [c.symbol for c in expected_plan.entries]
                got_syms = [s["symbol"] for s in live_entries]
                if got_syms != exp_syms:
                    mismatches.append(f"day={fill_day.date()}:entry_symbols_mismatch:{got_syms}!={exp_syms}")
                    continue

                for cand, sig_row in zip(expected_plan.entries, live_entries):
                    exp_qty = compute_volatility_sized_qty(
                        price=cand.close_adj,
                        atr=cand.atr,
                        stop_atr_mult=cand.stop_atr_mult,
                        max_notional=limits.max_notional_per_position,
                        equity=limits.account_equity_for_sizing,
                        risk_fraction=limits.risk_fraction_per_trade,
                        conviction=cand.conviction,
                    )
                    if int(sig_row["suggested_qty"]) != int(exp_qty):
                        mismatches.append(
                            f"day={fill_day.date()}:{cand.symbol}:qty_mismatch:{sig_row['suggested_qty']}!={exp_qty}"
                        )
                compared_days += 1

            if compared_days > 0 and not [m for m in mismatches if m.startswith("day=")]:
                checks_passed.append(f"chronological_signal_and_sizing_parity({compared_days}_sessions)")

            # Check C: Stateful multi-session sequential engine parity vs `run_portfolio_backtest(live_delayed)`
            target_active = max(int(replay_sessions) * 2, 16)
            spy_all_idx = spy_panel.index
            window_len = min(len(spy_all_idx), 205 + target_active + 1)
            start_cut = pd.Timestamp(spy_all_idx[-window_len]).normalize()
            stateful_frames = {}
            for sym, df in frames.items():
                bar_dates = pd.to_datetime(df["bar_ts_utc"], utc=True).dt.normalize()
                sliced = df.loc[bar_dates >= start_cut].copy()
                if not sliced.empty:
                    stateful_frames[sym] = sliced

            stateful_errs, stateful_days, _ = _replay_stateful_live_vs_engine(
                stateful_frames, wh_dir, vix_for_replay, params
            )
            if stateful_errs:
                mismatches.extend(stateful_errs)
            elif stateful_days > 0:
                checks_passed.append(f"stateful_sequential_engine_parity({stateful_days}_sessions)")

            # Check D: Held stale/delisted symbol liquidation parity (`missing_bar_liquidation_grace=3`)
            delist_total = 235 if int(replay_sessions) < 20 else 250
            delist_frames = build_synthetic_parity_frames(total_sessions=delist_total)
            delist_frames["XLK"] = delist_frames["XLK"].iloc[:225].copy()
            delist_errs, delist_days, stale_warns = _replay_stateful_live_vs_engine(
                delist_frames, wh_dir, pd.DataFrame(), params
            )
            if delist_errs:
                mismatches.extend([f"delist_parity:{e}" for e in delist_errs])
            elif delist_days > 0:
                checks_passed.append(
                    f"stale_held_symbol_liquidation_parity({delist_days}_sessions,warnings={stale_warns})"
                )

        finally:
            wh.WAREHOUSE_DIR = orig_wh_dir
            rl.HALT_FLAG_PATH = orig_halt
            rl.COOLDOWN_JOURNAL_PATH = orig_cooldown
            tr.TRADE_JOURNAL_PATH = orig_journal
            stops_mod.STOP_STATE_PATH = orig_stop_path
            stops_mod.STOPOUT_JOURNAL_PATH = orig_stopout
            st.get_open_positions = orig_get_pos
            tr.get_open_positions = orig_pm_pos
            st.get_open_orders = orig_get_ord
            st.reconcile_stops = orig_reconcile
            if orig_vix is not None:
                import price.external_data as ext
                ext.fetch_vix_daily = orig_vix

    return {
        "ok": len(mismatches) == 0,
        "strategy": LOCKED_DEPLOYMENT_STRATEGY,
        "used_synthetic_frames": used_synthetic,
        "checks_passed": checks_passed,
        "mismatches": mismatches,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify 1:1 parity between live strategy scanner and backtest.")
    parser.add_argument("--sessions", type=int, default=25, help="Number of trailing NYSE sessions to replay.")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to write parity JSON report.")
    args = parser.parse_args()

    report = run_parity_verification(replay_sessions=args.sessions)
    print(json.dumps(report, indent=2))
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from evaluate_strategies import _ensure_clean_runtime

    _ensure_clean_runtime(Path(__file__).resolve())
    sys.exit(main())
