"""Tests for the event-driven daily portfolio backtester and evaluation suite."""

import json
from pathlib import Path
import sys

import numpy as np
import pandas as pd

from price.backtest import (
    BacktestConfig,
    evaluate_strategy_suite,
    run_benchmark_backtest,
    run_portfolio_backtest,
)
from price.strategies import STRATEGY_NAMES


def _synthetic_multi_regime_universe(n_days: int = 560) -> dict:
    """Construct a deterministic bull -> bear -> bull multi-asset daily market."""
    rng = np.random.default_rng(11)
    dates = pd.bdate_range("2022-01-03", periods=n_days, tz="UTC")

    # SPY: bull (0..260), bear (260..390), bull (390..560)
    spy_rets = np.concatenate(
        [
            rng.normal(0.0009, 0.008, 260),
            rng.normal(-0.0016, 0.012, 130),
            rng.normal(0.0011, 0.008, n_days - 390),
        ]
    )
    # GLD trends up during the equity bear window
    gld_rets = np.concatenate(
        [
            rng.normal(0.0003, 0.006, 260),
            rng.normal(0.0013, 0.007, 130),
            rng.normal(0.0004, 0.006, n_days - 390),
        ]
    )

    specs = {
        "SPY": spy_rets,
        "GLD": gld_rets,
        "IEF": rng.normal(0.0002, 0.004, n_days),
        "XLK": spy_rets * 1.25 + rng.normal(0.0002, 0.005, n_days),
        "XLF": spy_rets * 1.05 + rng.normal(0.0001, 0.005, n_days),
        "XLI": spy_rets * 1.10 + rng.normal(0.0001, 0.005, n_days),
        "XLV": spy_rets * 0.80 + rng.normal(0.0001, 0.004, n_days),
        "XLE": spy_rets * 0.90 + rng.normal(0.0, 0.008, n_days),
        "AAPL": spy_rets * 1.30 + rng.normal(0.0003, 0.009, n_days),
        "MSFT": spy_rets * 1.20 + rng.normal(0.0003, 0.008, n_days),
        "JPM": spy_rets * 1.10 + rng.normal(0.0002, 0.008, n_days),
    }

    frames = {}
    for sym, r in specs.items():
        close = 100.0 * np.cumprod(1.0 + r)
        frames[sym] = pd.DataFrame(
            {
                "symbol": sym,
                "timeframe": "1d",
                "bar_ts_utc": dates,
                "open_adj": close * 0.999,
                "high_adj": close * 1.008,
                "low_adj": close * 0.992,
                "close_adj": close,
                "volume_raw": 1_500_000,
            }
        )
    return frames


def test_portfolio_backtest_runs_near_close_and_next_open_with_stops_and_costs():
    frames = _synthetic_multi_regime_universe()
    cfg_close = BacktestConfig(initial_equity=100_000.0, execution_timing="near_close")
    cfg_open = BacktestConfig(initial_equity=100_000.0, execution_timing="next_open")

    res_close = run_portfolio_backtest("dual_sleeve", frames, config=cfg_close)
    res_open = run_portfolio_backtest("dual_sleeve", frames, config=cfg_open)
    bench = run_benchmark_backtest(frames, config=cfg_close)

    assert len(res_close.equity_curve) == len(bench.equity_curve)
    assert res_close.full_summary.days > 300
    assert res_close.full_summary.trade_count > 0
    assert res_open.full_summary.days == res_close.full_summary.days
    # Bear protection should yield lower max drawdown than unhedged SPY buy-and-hold
    assert res_close.full_summary.max_drawdown < bench.full_summary.max_drawdown


def test_evaluate_strategy_suite_attaches_dsr_and_regime_breakdown():
    frames = _synthetic_multi_regime_universe()
    suite = evaluate_strategy_suite(raw_frames=frames)

    assert set(suite["near_close"].keys()) == set(STRATEGY_NAMES)
    assert set(suite["next_open"].keys()) == set(STRATEGY_NAMES)
    for name in STRATEGY_NAMES:
        res = suite["near_close"][name]
        assert res.dsr_out_of_sample is not None
        assert 0.0 <= res.dsr_out_of_sample <= 1.0
        assert res.readiness_verdict in ("PASS", "HOLD")
        assert set(res.regime_breakdown.keys()) == {"bull", "neutral", "bear"}


def test_evaluate_strategies_cli_writes_json_report(tmp_path, monkeypatch):
    import sys
    import evaluate_strategies as cli
    import price.warehouse as wh

    wh_dir = tmp_path / "wh"
    monkeypatch.setattr(wh, "WAREHOUSE_DIR", wh_dir)
    frames = _synthetic_multi_regime_universe()
    for sym, df in frames.items():
        part = wh_dir / f"symbol={sym}" / "timeframe=1d"
        part.mkdir(parents=True, exist_ok=True)
        df.to_parquet(part / "data.parquet", index=False)

    out_json = tmp_path / "strategy_eval.json"
    monkeypatch.setattr(cli, "fetch_vix_daily", lambda: pd.DataFrame())
    monkeypatch.setattr(
        sys,
        "argv",
        ["evaluate_strategies.py", "--json-out", str(out_json)],
    )
    rc = cli.main()
    assert rc == 0
    payload = json.loads(out_json.read_text())
    assert "benchmark" in payload
    assert set(payload["near_close"].keys()) == set(STRATEGY_NAMES)


def test_probe_native_stack_catches_child_sigsegv_without_crashing(tmp_path, monkeypatch):
    import signal
    import evaluate_strategies as cli

    monkeypatch.setattr(
        cli,
        "_NATIVE_PROBE_SNIPPET",
        "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)",
    )
    rc = cli._probe_native_stack(Path(sys.executable))
    assert rc == -int(signal.SIGSEGV)


def test_ensure_clean_runtime_bootstraps_venv_on_native_fault(tmp_path, monkeypatch):
    import evaluate_strategies as cli

    fake_repo = tmp_path / "repo"
    fake_repo.mkdir()
    target_py = fake_repo / ".venv" / "bin" / "python"
    monkeypatch.delenv("PRICE_EVAL_BOOTSTRAPPED", raising=False)
    monkeypatch.setattr(cli, "REPO_ROOT", fake_repo)
    monkeypatch.setattr(
        cli,
        "_probe_native_stack",
        lambda py_bin: 0 if Path(py_bin) == target_py else -11,
    )

    bootstrapped = {}

    def _fake_bootstrap(venv_dir, lock_path):
        target_py.parent.mkdir(parents=True, exist_ok=True)
        target_py.write_text("#!/bin/sh\n")
        bootstrapped["venv_dir"] = venv_dir
        return target_py

    exec_calls = {}

    def _fake_execve(path, argv, env):
        exec_calls["path"] = path
        exec_calls["argv"] = argv
        exec_calls["env"] = env

    monkeypatch.setattr(cli, "_bootstrap_isolated_venv", _fake_bootstrap)
    monkeypatch.setattr(cli.os, "execve", _fake_execve)

    cli._ensure_clean_runtime()
    assert bootstrapped["venv_dir"] == fake_repo / ".venv"
    assert exec_calls["path"] == str(target_py)
    assert exec_calls["env"]["PRICE_EVAL_BOOTSTRAPPED"] == "1"


def test_needs_symbol_backfill_detects_short_and_corrupt_partitions(tmp_path):
    import evaluate_strategies as cli

    wh_dir = tmp_path / "wh"
    corrupt_part = wh_dir / "symbol=SPY" / "timeframe=1d"
    corrupt_part.mkdir(parents=True)
    bad_parquet = corrupt_part / "data.parquet"
    bad_parquet.write_bytes(b"corrupt")

    def _failing_loader(sym, tf):
        raise ValueError("parquet magic bytes invalid")

    assert cli._needs_symbol_backfill("SPY", 1825, _failing_loader, wh_dir) is True
    assert not bad_parquet.exists()

    short_df = pd.DataFrame({"bar_ts_utc": pd.bdate_range("2025-01-02", periods=60, tz="UTC")})
    assert cli._needs_symbol_backfill("QQQ", 1825, lambda s, t: short_df, wh_dir) is True

    long_df = pd.DataFrame({"bar_ts_utc": pd.bdate_range("2021-01-04", periods=1260, tz="UTC")})
    assert cli._needs_symbol_backfill("QQQ", 1825, lambda s, t: long_df, wh_dir) is False


def test_bootstrap_venv_falls_back_to_modern_wheels_without_lockfile_python(tmp_path, monkeypatch):
    import evaluate_strategies as cli

    assert "pandas_market_calendars" in cli._NATIVE_PROBE_SNIPPET
    assert "date_range" in cli._NATIVE_PROBE_SNIPPET
    assert any(pkg.startswith("pandas==2.3.") for pkg in cli._MODERN_PYTHON_PACKAGES)

    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))

        class _Res:
            returncode = 0

        return _Res()

    monkeypatch.setattr(cli, "_find_lockfile_compatible_python", lambda: None)
    monkeypatch.setattr(cli.subprocess, "run", _fake_run)

    venv_dir = tmp_path / ".venv"
    lock_path = tmp_path / "requirements.lock"
    lock_path.write_text("# lock\n")
    out_py = cli._bootstrap_isolated_venv(venv_dir, lock_path)

    assert out_py == venv_dir / "bin" / "python"
    pip_install_cmds = [c for c, _ in calls if "install" in c and "--prefer-binary" in c]
    assert len(pip_install_cmds) == 1
    assert "pandas==2.3.3" in pip_install_cmds[0]
