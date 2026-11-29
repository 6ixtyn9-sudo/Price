"""Tests for equity macro context states (VIX, DXY, breadth) and blackout calendar."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from price.external_data import _daily_effective_ts, compute_breadth_pct, is_blackout, reset_breadth_cache  # noqa: E402
from price.features import STATE_LABELS, bin_features, compute_price_features  # noqa: E402


def _synth_equity_frame(n=400):
    ts = pd.date_range("2025-03-01", periods=n, freq="1h", tz="UTC")
    np.random.seed(7)
    close = 400.0 + np.cumsum(np.random.randn(n) * 0.2)
    df = pd.DataFrame({
        "bar_ts_utc": ts,
        "open_raw": close - 0.05, "high_raw": close + 0.15,
        "low_raw": close - 0.15, "close_raw": close,
        "volume_raw": 1000 + np.abs(np.random.randn(n)) * 300,
    })
    for c in ["open", "high", "low", "close"]:
        df[c + "_adj"] = df[c + "_raw"]
    return df


def test_equity_macro_state_labels_in_vocab():
    for s in ["state_vix", "state_breadth", "state_dxy"]:
        assert s in STATE_LABELS, f"{s} missing from STATE_LABELS"


def test_fallback_values_when_externals_absent():
    df = _synth_equity_frame()
    feat = compute_price_features(df)
    binned = bin_features(feat)
    expect = {
        "state_vix": "vix_mid",
        "state_breadth": "breadth_mixed",
        "state_dxy": "dxy_flat",
    }
    for col, fb in expect.items():
        assert col in binned.columns
        assert binned[col].iloc[-1] == fb


def test_breadth_state_bins():
    df = _synth_equity_frame()
    feat = compute_price_features(df)
    feat["feat_breadth_pct"] = np.nan
    feat.loc[feat.index[-3], "feat_breadth_pct"] = 0.20
    feat.loc[feat.index[-2], "feat_breadth_pct"] = 0.55
    feat.loc[feat.index[-1], "feat_breadth_pct"] = 0.85
    binned = bin_features(feat)
    assert binned["state_breadth"].iloc[-3] == "breadth_weak"
    assert binned["state_breadth"].iloc[-2] == "breadth_mixed"
    assert binned["state_breadth"].iloc[-1] == "breadth_strong"


def test_vix_state_bins():
    df = _synth_equity_frame()
    feat = compute_price_features(df)
    feat["feat_vix_ext"] = np.nan
    feat.loc[feat.index[-3], "feat_vix_ext"] = -0.10
    feat.loc[feat.index[-2], "feat_vix_ext"] = 0.05
    feat.loc[feat.index[-1], "feat_vix_ext"] = 0.35
    binned = bin_features(feat)
    assert binned["state_vix"].iloc[-3] == "vix_low"
    assert binned["state_vix"].iloc[-2] == "vix_mid"
    assert binned["state_vix"].iloc[-1] == "vix_high"


def test_blackout_flag_present_in_features():
    df = _synth_equity_frame()
    feat = compute_price_features(df)
    assert "feat_event_blackout" in feat.columns
    assert set(feat["feat_event_blackout"].dropna().unique()).issubset({0, 1})


def test_is_blackout_known_dates():
    assert is_blackout(pd.Timestamp("2025-01-29 18:00", tz="UTC")) is True
    assert is_blackout(pd.Timestamp("2025-02-07 13:30", tz="UTC")) is True
    assert is_blackout(pd.Timestamp("2025-06-25 15:00", tz="UTC")) is False
    assert is_blackout(pd.Timestamp("2025-01-17 19:00", tz="UTC")) is True


def test_vix_daily_timestamp_post_market_close():
    morning = pd.Timestamp("2026-02-09 10:00", tz="UTC")
    ref = _daily_effective_ts(morning, intraday=True)
    assert ref < pd.Timestamp("2026-02-09", tz="UTC")
    ref_daily = _daily_effective_ts(pd.Timestamp("2026-02-09 23:00", tz="UTC"), intraday=False)
    assert ref_daily >= pd.Timestamp("2026-02-09", tz="UTC")


def test_intraday_breadth_excludes_current_day(tmp_path):
    import price.warehouse as wh
    old_wh = wh.WAREHOUSE_DIR
    wh.WAREHOUSE_DIR = tmp_path
    try:
        spy_part = tmp_path / "symbol=SPY" / "timeframe=1d"
        spy_part.mkdir(parents=True)
        n = 40
        closes = [100 + i * 0.5 for i in range(n)]
        dates = pd.date_range("2026-01-01", periods=n, freq="D", tz="UTC")
        df = pd.DataFrame({
            "bar_ts_utc": dates,
            "open_raw": closes, "high_raw": [c + 1 for c in closes],
            "low_raw": [c - 1 for c in closes], "close_raw": closes,
            "volume_raw": [1000] * n,
            "open_adj": closes, "high_adj": [c + 1 for c in closes],
            "low_adj": [c - 1 for c in closes], "close_adj": closes,
        })
        df.to_parquet(spy_part / "data.parquet")
        qqq_part = tmp_path / "symbol=QQQ" / "timeframe=1d"
        qqq_part.mkdir(parents=True)
        df.to_parquet(qqq_part / "data.parquet")

        reset_breadth_cache()
        latest_day = dates[-1]
        ref_intraday = latest_day + pd.Timedelta(hours=14)
        pct_intraday = compute_breadth_pct(ref_intraday, lookback=20, intraday=True)
        ref_prior_day_2359 = latest_day.normalize() - pd.Timedelta(seconds=1)
        pct_prior_eod = compute_breadth_pct(ref_prior_day_2359, lookback=20, intraday=True)
        assert pct_intraday == pct_prior_eod
    finally:
        reset_breadth_cache()
        wh.WAREHOUSE_DIR = old_wh
