"""Evaluate the pre-specified daily equity strategies on warehouse bars.

Runs `dual_sleeve`, `hierarchical`, and `etf_momentum` head-to-head against a
cost-matched `SPY` buy-and-hold benchmark under both `near_close` (15:35-16:00 ET
target execution window) and `next_open` (1-day execution delay stress test),
reporting full-sample, out-of-sample, regime-stratified, and Deflated Sharpe
Ratio (`N=3` hypothesis family) diagnostics.

Includes a stdlib-only startup guard that detects native C-extension ABI mismatches
(such as global Codespaces NumPy/Pandas/PyArrow binary conflicts causing SIGSEGV)
and automatically switches to or builds an isolated `.venv` from `requirements.lock`.

Usage:
    PYTHONPATH=src python3 scripts/evaluate_strategies.py
    PYTHONPATH=src python3 scripts/evaluate_strategies.py --ingest-missing --days 1825
    PYTHONPATH=src python3 scripts/evaluate_strategies.py --json-out localdata/strategy_evaluation.json
"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import faulthandler
import glob
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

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

# Exposed at module scope so tests can monkeypatch `fetch_vix_daily`.
fetch_vix_daily = None

_NATIVE_PROBE_SNIPPET = (
    "import os, sys, tempfile\n"
    "sys.modules['bottleneck'] = None\n"
    "sys.modules['numexpr'] = None\n"
    "import numpy as np, pandas as pd, pyarrow.parquet, pandas_market_calendars, yfinance\n"
    "idx = pd.date_range('1990-01-01', periods=12, freq='B', tz='UTC')\n"
    "s = pd.Series(np.arange(12, dtype=float), index=idx).rolling(3).mean()\n"
    "with tempfile.NamedTemporaryFile(suffix='.parquet') as fh:\n"
    "    pd.DataFrame({'ts': idx, 'x': s.to_numpy()}).to_parquet(fh.name, index=False)\n"
    "    pd.read_parquet(fh.name, use_threads=False)\n"
)

# Prebuilt-wheel set for Python >= 3.13 (e.g. Codespaces Python 3.14), where
# pandas 2.2.3 has no cp314 wheel and sdist builds segfault in pandas_datetime.c.
_MODERN_PYTHON_PACKAGES = [
    "alpaca-py==0.43.5",
    "pandas==2.3.3",
    "duckdb==1.5.4",
    "pyarrow==24.0.0",
    "python-dotenv==1.2.2",
    "pandas_market_calendars==5.4.0",
    "requests==2.33.0",
    "yfinance==1.5.1",
    "numpy==2.4.6",
    "scipy==1.17.1",
    "pytest==9.0.3",
]


def _find_lockfile_compatible_python() -> Path | None:
    """Locate a Python 3.11 or 3.12 interpreter with `venv` + `ensurepip` if installed."""
    candidates: list[str] = []
    for name in ("python3.12", "python3.11"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    search_patterns = [
        "/usr/local/python/3.12*/bin/python3",
        "/opt/python/3.12*/bin/python3",
        "/home/codespace/.python/3.12*/bin/python3",
        os.path.expanduser("~/.pyenv/versions/3.12*/bin/python3"),
        "/usr/local/python/3.11*/bin/python3",
        "/opt/python/3.11*/bin/python3",
        "/home/codespace/.python/3.11*/bin/python3",
        os.path.expanduser("~/.pyenv/versions/3.11*/bin/python3"),
        "/usr/bin/python3.12",
        "/usr/bin/python3.11",
    ]
    for pattern in search_patterns:
        candidates.extend(sorted(glob.glob(pattern), reverse=True))
    candidates.append(sys.executable)

    seen: set[str] = set()
    check_code = (
        "import ensurepip, sys, venv; "
        "raise SystemExit(0 if sys.version_info[:2] in ((3, 11), (3, 12)) else 1)"
    )
    for raw in candidates:
        if not raw or raw in seen or not os.path.exists(raw):
            continue
        seen.add(raw)
        proc = subprocess.run(
            [raw, "-c", check_code],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if proc.returncode == 0:
            return Path(raw)
    return None


def _probe_native_stack(python_bin: Path) -> int:
    """Return 0 when `python_bin` imports and runs NumPy/Pandas/PyArrow/Calendars cleanly."""
    if not python_bin.exists():
        return 127
    env = os.environ.copy()
    env["PYTHONNOUSERSITE"] = "1"
    env.setdefault("OMP_NUM_THREADS", "1")
    env.setdefault("OPENBLAS_NUM_THREADS", "1")
    env.setdefault("MKL_NUM_THREADS", "1")
    env.setdefault("ARROW_IO_THREADS", "2")
    proc = subprocess.run(
        [str(python_bin), "-c", _NATIVE_PROBE_SNIPPET],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        check=False,
    )
    return int(proc.returncode)


def _bootstrap_isolated_venv(venv_dir: Path, lock_path: Path) -> Path:
    """Create or rebuild `.venv` using Python 3.12/3.11 + lockfile, or binary wheels on Python >= 3.13."""
    venv_python = venv_dir / "bin" / "python"
    if venv_dir.exists():
        shutil.rmtree(venv_dir)

    preferred_host = _find_lockfile_compatible_python()
    host_python = preferred_host if preferred_host is not None else Path(sys.executable)
    print(f"Creating isolated virtualenv at {venv_dir} using {host_python}...", flush=True)
    subprocess.run([str(host_python), "-m", "venv", str(venv_dir)], check=True)

    pip_env = os.environ.copy()
    pip_env["PYTHONNOUSERSITE"] = "1"
    subprocess.run([str(venv_python), "-m", "pip", "install", "--upgrade", "pip"], env=pip_env, check=True)

    if preferred_host is not None and lock_path.exists():
        lock_res = subprocess.run(
            [str(venv_python), "-m", "pip", "install", "--require-hashes", "-r", str(lock_path)],
            env=pip_env,
            check=False,
        )
        if lock_res.returncode == 0:
            return venv_python
        print("Lockfile install did not match interpreter ABI; installing prebuilt binary wheels...", flush=True)

    subprocess.run(
        [str(venv_python), "-m", "pip", "install", "--prefer-binary", *_MODERN_PYTHON_PACKAGES],
        env=pip_env,
        check=True,
    )
    return venv_python


def _ensure_clean_runtime(entry_script: Path | None = None) -> None:
    """Guarantee we execute inside a crash-free native NumPy/Pandas/PyArrow environment."""
    if os.environ.get("PRICE_EVAL_BOOTSTRAPPED") == "1":
        return

    script_target = (entry_script if entry_script is not None else Path(__file__)).resolve()
    venv_dir = REPO_ROOT / ".venv"
    venv_python = venv_dir / "bin" / "python"
    lock_path = REPO_ROOT / "requirements.lock"
    in_project_venv = Path(sys.prefix).resolve() == venv_dir.resolve()

    # Prefer project `.venv` immediately if already present and healthy.
    if venv_python.exists() and not in_project_venv:
        if _probe_native_stack(venv_python) == 0:
            env = os.environ.copy()
            env["PRICE_EVAL_BOOTSTRAPPED"] = "1"
            env["PYTHONNOUSERSITE"] = "1"
            env["PYTHONPATH"] = str(SRC_DIR)
            os.execve(str(venv_python), [str(venv_python), str(script_target), *sys.argv[1:]], env)

    active_python = venv_python if in_project_venv else Path(sys.executable)
    rc = _probe_native_stack(active_python)
    if rc == 0:
        return

    reason = f"signal {-rc}" if rc < 0 else f"exit code {rc}"
    print(
        f"Native stack probe failed in {active_python} ({reason} — e.g. Python 3.14 "
        "pandas==2.2.3 datetime C-ABI crash or global binary mismatch). Bootstrapping clean .venv...",
        flush=True,
    )
    target_python = _bootstrap_isolated_venv(venv_dir, lock_path)
    verify_rc = _probe_native_stack(target_python)
    if verify_rc != 0:
        raise RuntimeError(f"Fresh .venv at {target_python} failed native probe (rc={verify_rc}).")

    env = os.environ.copy()
    env["PRICE_EVAL_BOOTSTRAPPED"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = str(SRC_DIR)
    os.execve(str(target_python), [str(target_python), str(script_target), *sys.argv[1:]], env)


def _needs_symbol_backfill(sym: str, days: int, load_fn, warehouse_dir: Path) -> bool:
    """Return True if `sym` is missing, unreadable, or covers far less than `days`."""
    min_span_days = max(260, int(days * 0.72))
    try:
        df = load_fn(sym, "1d")
    except Exception as exc:  # noqa: BLE001
        print(f"   Quarantining unreadable 1d parquet for {sym} ({exc}); will re-ingest.", flush=True)
        part_dir = warehouse_dir / f"symbol={sym}" / "timeframe=1d"
        if part_dir.exists():
            for bad_file in part_dir.glob("*.parquet"):
                bad_file.unlink(missing_ok=True)
        return True

    if df.empty or "bar_ts_utc" not in df.columns:
        return True
    span_days = int((df["bar_ts_utc"].max() - df["bar_ts_utc"].min()).days)
    return span_days < min_span_days


def _maybe_ingest_missing(days: int) -> None:
    from price.config import WAREHOUSE_DIR
    from price.strategies import BENCHMARK_SYMBOL, strategy_universe
    from price.warehouse import load_from_warehouse

    needed = sorted(set(strategy_universe("hierarchical")) | {BENCHMARK_SYMBOL})
    print(f"Checking daily warehouse coverage across {len(needed)} symbols (target: {days}d)...", flush=True)
    missing = [sym for sym in needed if _needs_symbol_backfill(sym, days, load_from_warehouse, WAREHOUSE_DIR)]
    if not missing:
        print(f"All {len(needed)} strategy symbols already have full daily history.", flush=True)
        return

    print(f"Ingesting {len(missing)} missing/partial daily symbol(s) ({days}d lookback)...", flush=True)
    capture_script = REPO_ROOT / "scripts" / "capture_bars.py"
    batch_size = 20
    env = os.environ.copy()
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = str(SRC_DIR)

    total_batches = (len(missing) + batch_size - 1) // batch_size
    for idx in range(0, len(missing), batch_size):
        batch = missing[idx : idx + batch_size]
        batch_num = idx // batch_size + 1
        print(
            f"[Batch {batch_num}/{total_batches}] Capturing {', '.join(batch[:6])}"
            f"{' ...' if len(batch) > 6 else ''} ({len(batch)} symbols)",
            flush=True,
        )
        cmd = [
            sys.executable,
            str(capture_script),
            "--symbols",
            *batch,
            "--timeframes",
            "1d",
            "--days",
            str(days),
            "--skip-postprocess",
        ]
        res = subprocess.run(cmd, env=env, check=False)
        if res.returncode != 0:
            print(
                f"Warning: capture batch {batch_num}/{total_batches} exited with code {res.returncode}; continuing.",
                flush=True,
            )


def _load_vix_isolated(target_days: int = 365 * 12):
    """Fetch/read daily VIX in a child process when using the default fetcher."""
    global fetch_vix_daily
    from price.external_data import _read_cached, fetch_vix_daily as _default_fetch_vix

    if fetch_vix_daily is not None and fetch_vix_daily is not _default_fetch_vix:
        return fetch_vix_daily()

    lookback = max(int(target_days) + 400, 365 * 12)
    cached = _read_cached("vix_daily", max_age_hours=24)
    if cached is not None and not cached.empty and "bar_ts_utc" in cached.columns:
        span_days = int((cached["bar_ts_utc"].max() - cached["bar_ts_utc"].min()).days)
        if span_days >= int(lookback * 0.70):
            return cached

    env = os.environ.copy()
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONPATH"] = str(SRC_DIR)
    subprocess.run(
        [sys.executable, "-c", f"from price.external_data import fetch_vix_daily; fetch_vix_daily(lookback_days={lookback})"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    return _read_cached("vix_daily", max_age_hours=None)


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


def _serialize_result(res) -> dict:
    return {
        "strategy": res.strategy,
        "execution_timing": res.execution_timing,
        "full": res.full_summary.to_dict(),
        "in_sample": res.in_sample_summary.to_dict(),
        "out_of_sample": res.out_of_sample_summary.to_dict(),
        "regime_breakdown": res.regime_breakdown,
        "dsr_out_of_sample": res.dsr_out_of_sample,
        "registered_trials_used": res.registered_trials_used,
        "effective_trials_used": res.effective_trials_used,
        "mean_trial_correlation": res.mean_trial_correlation,
        "fill_haircut_oos_sharpe": res.fill_haircut_oos_sharpe,
        "readiness_verdict": res.readiness_verdict,
        "readiness_reasons": res.readiness_reasons,
        "recent_trades": [asdict(t) for t in res.trades[-15:]],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate pre-specified equity strategies on 1d warehouse bars.")
    parser.add_argument("--ingest-missing", action="store_true", help="Fetch 1d bars for any missing/partial strategy symbols before evaluating.")
    parser.add_argument("--days", type=int, default=1825, help="Lookback days when --ingest-missing is set (default: 1825).")
    parser.add_argument("--initial-equity", type=float, default=100_000.0, help="Starting capital (default: 100000).")
    parser.add_argument("--etf-cost-bps", type=float, default=2.0, help="Per-leg spread+slippage cost in bps for ETFs (default: 2.0 -> 4 bps RT).")
    parser.add_argument("--stock-cost-bps", type=float, default=5.0, help="Per-leg spread+slippage cost in bps for stocks (default: 5.0 -> 10 bps RT).")
    parser.add_argument("--json-out", type=str, default="", help="Optional path to write full JSON evaluation report.")
    args = parser.parse_args()

    from price.backtest import BacktestConfig, evaluate_strategy_suite
    from price.strategies import LOCKED_DEPLOYMENT_STRATEGY, RETIRED_LIVE_STRATEGIES, STRATEGY_NAMES

    if args.ingest_missing:
        _maybe_ingest_missing(args.days)

    cfg = BacktestConfig(
        initial_equity=args.initial_equity,
        etf_leg_cost_bps=args.etf_cost_bps,
        stock_leg_cost_bps=args.stock_cost_bps,
    )

    vix_df = None
    try:
        vix_df = _load_vix_isolated(target_days=args.days)
    except Exception:  # noqa: BLE001
        vix_df = None

    print("Building causal indicator panels and running portfolio simulations...", flush=True)
    suite = evaluate_strategy_suite(config=cfg, vix_series=vix_df)
    loaded = suite["symbols_loaded"]
    bench = suite["benchmark"]
    live_map = suite["live_delayed"]
    haircut_map = suite["live_delayed_haircut"]
    near_map = suite["near_close"]
    open_map = suite["next_open"]

    if bench.full_summary.days == 0:
        print(
            "Insufficient 1d warehouse history (need >210 daily bars including SPY).\n"
            "Run with --ingest-missing in Codespaces:\n"
            "  PYTHONPATH=src python3 scripts/evaluate_strategies.py --ingest-missing --days 1825",
            flush=True,
        )
        return 1

    start_d = str(bench.equity_curve["date"].iloc[0])[:10]
    end_d = str(bench.equity_curve["date"].iloc[-1])[:10]
    print(
        f"Loaded {len(loaded)} symbols | Evaluation window: {start_d} -> {end_d} ({bench.full_summary.days} trading days)\n"
        f"Locked Live Deployment Candidate: {LOCKED_DEPLOYMENT_STRATEGY} | Retired From Live: {', '.join(RETIRED_LIVE_STRATEGIES)}",
        flush=True,
    )

    full_rows = [("spy_buy_and_hold", bench.full_summary)] + [
        (name, live_map[name].full_summary) for name in STRATEGY_NAMES
    ]
    _print_summary_table(
        "FULL-SAMPLE PERFORMANCE (REALIZABLE LIVE-DELAYED: PRIOR CLOSE SIGNAL -> NEAR-CLOSE FILL, SINGLE-SIDED TURNOVER)",
        full_rows,
    )

    oos_rows = [("spy_buy_and_hold", bench.out_of_sample_summary)] + [
        (name, live_map[name].out_of_sample_summary) for name in STRATEGY_NAMES
    ]
    _print_summary_table(
        "OUT-OF-SAMPLE PERFORMANCE (TRAILING 40% CHRONOLOGICAL WINDOW, REALIZABLE LIVE-DELAYED)",
        oos_rows,
    )

    sample_live = live_map[LOCKED_DEPLOYMENT_STRATEGY]
    reg_n = sample_live.registered_trials_used or cfg.effective_hypothesis_trials
    eff_n = sample_live.effective_trials_used
    rho_val = sample_live.mean_trial_correlation
    n_trials_label = f"DSR(Neff={eff_n:.2f})" if eff_n is not None else f"DSR (N={reg_n})"
    corr_banner = (
        f" [Registry N={reg_n}, Mean OOS Corr={rho_val:.2f}, Neff={eff_n:.2f}]"
        if (eff_n is not None and rho_val is not None)
        else ""
    )
    print(f"\nOUT-OF-SAMPLE EXECUTION PARITY, FILL STRESS & DEPLOYMENT VERDICT (PRIMARY: LIVE-DELAYED){corr_banner}")
    print("=" * 130)
    print(
        f"{'Strategy':<18} {'LiveDel SR':>10} {'FillHairSR':>10} {'SameBar SR':>10} {'NextOpen SR':>11} {'NextOpen Ret':>12} "
        f"{n_trials_label:>15} {'Verdict':>8}  Gate Notes"
    )
    print("-" * 130)
    for name in STRATEGY_NAMES:
        lv = live_map[name]
        hc = haircut_map[name]
        nr = near_map[name]
        op = open_map[name]
        dsr_str = f"{lv.dsr_out_of_sample:.3f}" if lv.dsr_out_of_sample is not None else "n/a"
        tag = f"{name}*" if name == LOCKED_DEPLOYMENT_STRATEGY else name
        notes = ", ".join(lv.readiness_reasons)
        print(
            f"{tag:<18} {lv.out_of_sample_summary.sharpe:10.2f} "
            f"{hc.out_of_sample_summary.sharpe:10.2f} "
            f"{nr.out_of_sample_summary.sharpe:10.2f} "
            f"{op.out_of_sample_summary.sharpe:11.2f} "
            f"{_fmt_pct(op.out_of_sample_summary.total_return):>12} "
            f"{dsr_str:>15} {lv.readiness_verdict:>8}  {notes}"
        )

    print("\nMACRO REGIME ATTRIBUTION (REALIZABLE LIVE-DELAYED: ANNUALIZED RETURN / SHARPE / EXPOSURE)")
    print("=" * 108)
    for label, res in [("spy_buy_and_hold", bench)] + [(n, live_map[n]) for n in STRATEGY_NAMES]:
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
            "locked_deployment_strategy": LOCKED_DEPLOYMENT_STRATEGY,
            "retired_live_strategies": list(RETIRED_LIVE_STRATEGIES),
            "symbols_loaded": loaded,
            "config": asdict(cfg),
            "benchmark": _serialize_result(bench),
            "live_delayed": {k: _serialize_result(v) for k, v in live_map.items()},
            "live_delayed_haircut": {k: _serialize_result(v) for k, v in haircut_map.items()},
            "near_close": {k: _serialize_result(v) for k, v in near_map.items()},
            "next_open": {k: _serialize_result(v) for k, v in open_map.items()},
        }
        out_path.write_text(json.dumps(payload, indent=2))
        print(f"\nWrote JSON evaluation report to {out_path}", flush=True)

    return 0


if __name__ == "__main__":
    _ensure_clean_runtime()
    sys.exit(main())
