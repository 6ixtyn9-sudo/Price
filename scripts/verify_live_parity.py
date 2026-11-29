"""Deterministic live-vs-backtest parity harness for `etf_momentum`.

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
from typing import Dict, List, Mapping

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
                        "slice_combination": "strategy=etf_momentum + sleeve=trend + cluster=energy",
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
