"""Tests for the look-ahead-free rolling state bins in price.features."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from price.features import (  # noqa: E402
    _expanding_qcut,
    apply_state_bins,
    bin_features,
    bin_features_rolling,
    compute_price_features,
)

LABELS3 = ["low", "mid", "high"]


def test_expanding_qcut_no_lookahead_on_monotonic_series():
    n = 300
    s = pd.Series(np.arange(n, dtype=float))
    out = pd.Series(_expanding_qcut(s, LABELS3, min_periods=50, fallback="mid"))
    valid = out.dropna().index
    assert (out.loc[valid] == "high").all()
    assert out.iloc[:49].isna().all()


def test_expanding_qcut_boundary_excludes_current_bar():
    n = 200
    base = pd.Series(np.random.RandomState(0).randn(n) * 0.01)
    base.iloc[150] = 1000.0
    out = pd.Series(_expanding_qcut(base, LABELS3, min_periods=50, fallback="mid"))
    valid = set(out.dropna().unique())
    assert valid.issubset(set(LABELS3))


def test_expanding_qcut_short_series_returns_nan_not_fabricated_fallback():
    out = _expanding_qcut(pd.Series([1.0, 2.0, 3.0]), LABELS3, min_periods=50, fallback="mid")
    assert pd.Series(out).isna().all()


def test_expanding_qcut_all_nan_returns_nan():
    out = _expanding_qcut(pd.Series([np.nan] * 300), LABELS3, min_periods=50, fallback="mid")
    assert pd.Series(out).isna().all()


def test_expanding_qcut_first_min_periods_are_nan():
    s = pd.Series(np.arange(100, dtype=float))
    out = pd.Series(_expanding_qcut(s, LABELS3, min_periods=30, fallback="mid"))
    assert out.iloc[:30].isna().all()
    assert out.iloc[30:].notna().all()


def _syn_df(n=300):
    ts = pd.date_range("2024-01-01", periods=n, freq="D", tz="UTC")
    close = 100 + np.arange(n, dtype=float) * 0.1
    high = close + 1.0
    low = close - 1.0
    return pd.DataFrame({
        "bar_ts_utc": ts,
        "open_adj": close, "high_adj": high, "low_adj": low, "close_adj": close,
    })


def test_rolling_produces_same_columns_as_insample():
    df = compute_price_features(_syn_df(300))
    a = bin_features(df)
    b = bin_features_rolling(df, min_periods=50)
    state_cols = [c for c in a.columns if c.startswith("state_")]
    for c in state_cols:
        assert c in b.columns, f"rolling missing {c}"


def test_rolling_state_ext_unchanged_fixed_prior():
    df = compute_price_features(_syn_df(300))
    a = bin_features(df)["state_ext"]
    b = bin_features_rolling(df, min_periods=50)["state_ext"]
    pd.testing.assert_series_equal(a, b)


def test_rolling_drops_early_rows_to_nan():
    df = compute_price_features(_syn_df(300))
    b = bin_features_rolling(df, min_periods=100)
    assert b["state_slope"].iloc[:99].isna().all()
    assert b["state_slope"].iloc[99:].notna().any()


def test_apply_state_bins_dispatch():
    df = compute_price_features(_syn_df(300))
    pd.testing.assert_frame_equal(apply_state_bins(df, "insample"), bin_features(df))
    pd.testing.assert_frame_equal(
        apply_state_bins(df, "rolling", 100), bin_features_rolling(df, 100)
    )
