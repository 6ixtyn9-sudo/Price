"""Tests for per-bar regime classification (attach_regime_labels)."""

import sys
from pathlib import Path

import numpy as np
import pandas as pd

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from price.regime import attach_regime_labels  # noqa: E402


def _series(closes, start="2024-01-01"):
    n = len(closes)
    return pd.DataFrame({
        "bar_ts_utc": pd.to_datetime(
            pd.date_range(start, periods=n, freq="D", tz="UTC")),
        "close_adj": closes,
    })


def test_labels_bull_on_uptrend(monkeypatch):
    s = _series(np.linspace(100, 200, 400))
    import price.regime as rm
    monkeypatch.setattr(rm, "load_from_warehouse", lambda *a, **k: s)
    labelled = attach_regime_labels(s.copy(), "SPY")
    assert "regime" in labelled.columns
    post_warmup = labelled["regime"].iloc[200:]
    assert (post_warmup == "bull").mean() > 0.95


def test_labels_bear_on_downtrend(monkeypatch):
    s = _series(np.linspace(200, 100, 400))
    import price.regime as rm
    monkeypatch.setattr(rm, "load_from_warehouse", lambda *a, **k: s)
    labelled = attach_regime_labels(s.copy(), "SPY")
    post_warmup = labelled["regime"].iloc[200:]
    assert (post_warmup == "bear").mean() > 0.95


def test_insufficient_history_returns_no_regime_column(monkeypatch):
    s = _series(np.linspace(100, 110, 30))
    import price.regime as rm
    monkeypatch.setattr(rm, "load_from_warehouse", lambda *a, **k: s)
    labelled = attach_regime_labels(s.copy(), "SPY")
    assert "regime" not in labelled.columns


def test_missing_regime_symbol_returns_df_unchanged(monkeypatch):
    s = _series(np.linspace(100, 200, 400))
    import price.regime as rm
    monkeypatch.setattr(rm, "load_from_warehouse", lambda *a, **k: pd.DataFrame())
    labelled = attach_regime_labels(s.copy(), "NOPE")
    assert "regime" not in labelled.columns


def test_no_overlap_in_time_gets_unavailable(monkeypatch):
    primary = _series(np.linspace(100, 200, 400), start="2024-01-01")
    regime = _series(np.linspace(100, 200, 400), start="2030-01-01")
    import price.regime as rm
    monkeypatch.setattr(rm, "load_from_warehouse", lambda *a, **k: regime)
    labelled = attach_regime_labels(primary, "SPY")
    assert (labelled["regime"] == "regime_unavailable").all()
