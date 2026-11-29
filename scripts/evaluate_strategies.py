"""Evaluate the pre-specified daily equity strategies on warehouse bars.

Runs `dual_sleeve`, `hierarchical`, and `etf_momentum` head-to-head against a
cost-matched `SPY` buy-and-hold benchmark under both `near_close` (15:35-16:00 ET
target execution window) and `next_open` (1-day execution delay stress test),
reporting full-sample, out-of-sample, regime-stratified, and Deflated Sharpe
Ratio (`N=3` hypothesis family) diagnostics.

Usage:
    PYTHONPATH=src python3 scripts/evaluate_strategies.py
    PYTHONPATH=src python3 scripts/evaluate_strategies.py --ingest-missing --days 1825
    PYTHONPATH=src python3 scripts/evaluate_strategies.py --json-out localdata/strategy_evaluation.json
"""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from price.backtest import BacktestConfig, BacktestResult, evaluate_strategy_suite
from price.external_data import fetch_vix_daily
from price.strategies import BENCHMARK_SYMBOL, STRATEGY_NAMES, strategy_universe
from price.warehouse import load_from_warehouse


def _maybe_ingest_missing(days: int) -> None:
    needed = sorted(set(strategy_universe("hierarchical")) | {BENCHMARK_SYMBOL})
    missing = [sym for sym in needed if load_from_warehouse(sym, "1d").empty]
    if not missing:
        print(f"All {len(needed)} strategy symbols present in 1d warehouse.")
        return
    print(f"Ingesting {len(missing)} missing 1d symbol(s) ({days}d lookback)...")
    sys.path.insert(0, os.path.dirname(__file__))
    from capture_bars import capture_bars

    capture_bars(
        target_symbols=missing,
        target_timeframes=["1d"],
        days_lookback=days,
        use_universal_router=True,
        post_process=False,
        include_open_positions=False,
    )


def _fmt_pct(val: float) -> str:
    return f"{val * 100:6.2f}%"


def _print_summary_table(title: str, rows: list) -> None:
    print(f"\n{title}")
    print("=" * 108)
    header = (
        f"{'Strategy':<18} {'Days':>5} {'CAGR':>8} {'AnnVol':>8} {'Sharpe':>7} "
        f"{'Sortino':>8} {'MaxDD':>8} {'Calmar':>7} {'Exp%':>7} {'Turn/yr':>8} "
        f"{'Trades':>6} {'Win%':>6} {'PF':>6}"
    )
    print(header)
    print("-" * 108)
    for label, s in rows:
        print(
            f"{label:<18} {s.days:5d} {_fmt_pct(s.cagr):>8} {_fmt_pct(s.annual_vol):>8} "
            f"{s.sharpe:7.2f} {s.sortino:8.2f} {_fmt_pct(s.max_drawdown):>8} "
            f"{s.calmar:7.2f} {_fmt_pct(s.avg_exposure_pct):>7} {s.annual_turnover:7.2f}x "
            f"{s.trade_count:6d} {_fmt_pct(s.win_rate):>6} {s.profit_factor:6.2f}"
        )


def _serialize_result(res: BacktestResult) -> dict:
    return {
        "strategy": res.strategy,
        "execution_timing": res.execution_timing,
        "full": res.full_summary.to_dict(),
        "in_sample": res.in_sample_summary.to_dict(),
        "out_of_sample": res.out_of_sample_summary.to_dict(),
        "regime_breakdown": res.regime_breakdown,
        "dsr_out_of_sample": res.dsr_out_of_sample,
        "readiness_verdict": res.readiness_verdict,
        "readiness_reasons": res.readiness_reasons,
        "recent_trades": [asdict(t) for t in res.trades[-15:]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate pre-specified equity strategies on 1d warehouse bars.")
    parser.add_argument("--ingest-missing", action="store_true", help="Fetch 1d bars for any missing strategy symbols before evaluating.")
    parser.add_argument("--days", type=int, default=1825, help="Lookback days when --ingest-missing is set (default: 1825).")
    parser.add_argument("--initial-equity", type=float, default=100_000.0, help="Starting capital (default: 100000).")
    parser.add_argument("--etf-cost-bps", type=float, default=2.0, help="Per-leg spread+slippage cost in bps for ETFs (default: 2.0 -> 4 bps RT).")
    parser.add_argument("--stock-cost-bps", type=float, default=5.0, help="Per-leg spread+slippage cost in bps for stocks (default: 5.0 -> 10 bps RT).")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to write full JSON evaluation report.")
    args = parser.parse_args()

    if args.ingest_missing:
        _maybe_ingest_missing(args.days)

    cfg = BacktestConfig(
        initial_equity=args.initial_equity,
        etf_leg_cost_bps=args.etf_cost_bps,
        stock_leg_cost_bps=args.stock_cost_bps,
    )

    vix_df = None
    try:
        vix_df = fetch_vix_daily()
    except Exception:  # noqa: BLE001
        vix_df = None

    suite = evaluate_strategy_suite(config=cfg, vix_series=vix_df)
    loaded = suite["symbols_loaded"]
    bench: BacktestResult = suite["benchmark"]
    near_map = suite["near_close"]
    open_map = suite["next_open"]

    if bench.full_summary.days == 0:
        print(
            "Insufficient 1d warehouse history (need >210 daily bars including SPY).\n"
            "Run with --ingest-missing in Codespaces:\n"
            "  PYTHONPATH=src python3 scripts/evaluate_strategies.py --ingest-missing --days 1825"
        )
        return 1

    start_d = str(bench.equity_curve["date"].iloc[0])[:10]
    end_d = str(bench.equity_curve["date"].iloc[-1])[:10]
    print(f"Loaded {len(loaded)} symbols | Evaluation window: {start_d} -> {end_d} ({bench.full_summary.days} trading days)")

    full_rows = [("spy_buy_and_hold", bench.full_summary)] + [
        (name, near_map[name].full_summary) for name in STRATEGY_NAMES
    ]
    _print_summary_table("FULL-SAMPLE PERFORMANCE (NEAR-CLOSE EXECUTION, NET OF COSTS)", full_rows)

    oos_rows = [("spy_buy_and_hold", bench.out_of_sample_summary)] + [
        (name, near_map[name].out_of_sample_summary) for name in STRATEGY_NAMES
    ]
    _print_summary_table("OUT-OF-SAMPLE PERFORMANCE (TRAILING 40% CHRONOLOGICAL WINDOW)", oos_rows)

    print("\nOUT-OF-SAMPLE ROBUSTNESS, NEXT-OPEN DELAY STRESS & DEPLOYMENT VERDICT")
    print("=" * 108)
    print(
        f"{'Strategy':<18} {'OOS Sharpe':>10} {'NextOpen SR':>12} {'NextOpen Ret':>13} "
        f"{'DSR (N=3)':>10} {'Verdict':>9}  Gate Notes"
    )
    print("-" * 108)
    for name in STRATEGY_NAMES:
        nr = near_map[name]
        op = open_map[name]
        dsr_str = f"{nr.dsr_out_of_sample:.3f}" if nr.dsr_out_of_sample is not None else "n/a"
        notes = ", ".join(nr.readiness_reasons)
        print(
            f"{name:<18} {nr.out_of_sample_summary.sharpe:10.2f} "
            f"{op.out_of_sample_summary.sharpe:12.2f} "
            f"{_fmt_pct(op.out_of_sample_summary.total_return):>13} "
            f"{dsr_str:>10} {nr.readiness_verdict:>9}  {notes}"
        )

    print("\nMACRO REGIME ATTRIBUTION (ANNUALIZED RETURN / SHARPE / EXPOSURE)")
    print("=" * 108)
    for label, res in [("spy_buy_and_hold", bench)] + [(n, near_map[n]) for n in STRATEGY_NAMES]:
        parts = []
        for reg in ("bull", "neutral", "bear"):
            rb = res.regime_breakdown.get(reg, {})
            parts.append(
                f"{reg}: {rb.get('ann_return', 0.0)*100:+5.1f}% "
                f"(SR {rb.get('sharpe', 0.0):4.2f}, exp {rb.get('avg_exposure_pct', 0.0)*100:4.0f}%, n={rb.get('days', 0)})"
            )
        print(f"  {label:<18} | " + " | ".join(parts))

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "window_start": start_d,
            "window_end": end_d,
            "symbols_loaded": loaded,
            "config": asdict(cfg),
            "benchmark": _serialize_result(bench),
            "near_close": {k: _serialize_result(v) for k, v in near_map.items()},
            "next_open": {k: _serialize_result(v) for k, v in open_map.items()},
        }
        out_path.write_text(json.dumps(payload, indent=2))
        print(f"\nWrote JSON evaluation report to {out_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
