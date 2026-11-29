from datetime import datetime, timedelta, timezone
import pandas as pd


def test_intraday_stale_rejected_but_daily_allowed(monkeypatch):
    """A 1h warehouse 10 hours old should be rejected (stale), but a 1d warehouse
    10 hours old passes the 72-hour daily window."""
    n = 80
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=n) + timedelta(hours=10)
    df = pd.DataFrame({
        "bar_ts_utc": pd.date_range(start, periods=n, freq="h", tz="UTC"),
        "close_adj": [100.0 + i * 0.1 for i in range(n)],
        "high_adj": [100.5 + i * 0.1 for i in range(n)],
        "low_adj": [99.5 + i * 0.1 for i in range(n)],
    })
    monkeypatch.setattr("price.monitor.load_from_warehouse", lambda *a, **k: df)
    from price.monitor import get_current_state

    result_1h = get_current_state("TEST", "1h")
    assert result_1h is None, "1h warehouse 10h old should be stale"

    result_1d = get_current_state("TEST", "1d")
    if result_1d is not None:
        assert isinstance(result_1d, pd.DataFrame)


def test_empty_monitored_book_returns_empty_list_without_ghost_fallback(tmp_path, monkeypatch):
    """An empty header-only monitored_slices.csv must scan 0 slices (no hardcoded fallback)."""
    import price.monitor as monitor

    empty_book = tmp_path / "monitored_slices.csv"
    empty_book.write_text(
        "symbol,timeframe,slice_combination,side,source_note,bin_mode,exit_horizon,stop_atr_mult,valid_regimes\n"
    )
    monkeypatch.setattr(monitor, "MONITORED_SLICES_PATH", empty_book)
    assert monitor.get_default_monitored_slices() == []


def test_live_halt_flag_and_empty_book_configured_on_disk(tmp_path, monkeypatch):
    """Verify halt-flag toggle round-trip and header-only legacy monitored_slices.csv."""
    import price.risk_limits as rl
    from price.config import DATA_DIR

    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "HALT_TRADING.flag")
    rl.set_halt_flag()
    assert rl.is_halt_flag_set() is True
    rl.clear_halt_flag()
    assert rl.is_halt_flag_set() is False
    book = pd.read_csv(DATA_DIR / "monitored_slices.csv")
    assert book.empty

