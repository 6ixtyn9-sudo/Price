"""Tests for the NYSE near-close execution window gate in paper_trade.py."""

from datetime import datetime, timezone
import pandas as pd

import paper_trade


def test_is_nyse_near_close_regular_early_close_and_opening_bell():
    # Regular session (2026-06-15 EDT -> close 20:00 UTC)
    # 09:35 ET (13:35 UTC) opening bell -> RTH open True, near_close False
    ts_open_bell = datetime(2026, 6, 15, 13, 35, tzinfo=timezone.utc)
    assert paper_trade.is_nyse_rth_open(ts_open_bell) is True
    assert paper_trade.is_nyse_near_close(ts_open_bell, window_minutes=25) is False

    # 15:40 ET (19:40 UTC) -> inside final 25 minutes before 16:00 ET close
    ts_near_close = datetime(2026, 6, 15, 19, 40, tzinfo=timezone.utc)
    assert paper_trade.is_nyse_near_close(ts_near_close, window_minutes=25) is True

    # 16:02 ET (20:02 UTC) -> after close -> False
    ts_after_close = datetime(2026, 6, 15, 20, 2, tzinfo=timezone.utc)
    assert paper_trade.is_nyse_near_close(ts_after_close, window_minutes=25) is False

    # NYSE early-close session: Friday after Thanksgiving 2026-11-27 closes at 13:00 ET (18:00 UTC)
    ts_early_close_window = datetime(2026, 11, 27, 17, 45, tzinfo=timezone.utc)  # 12:45 ET
    assert paper_trade.is_nyse_near_close(ts_early_close_window, window_minutes=25) is True
    ts_early_close_morning = datetime(2026, 11, 27, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
    assert paper_trade.is_nyse_near_close(ts_early_close_morning, window_minutes=25) is False


def test_handle_signals_blocks_midday_entry_and_defers_strategy_exit_but_allows_urgent_exit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(paper_trade, "AUDIT_LOG_PATH", tmp_path / "audit.csv")
    closed = []
    monkeypatch.setattr(
        paper_trade,
        "close_position",
        lambda sym: (closed.append(sym) or {"order_id": "exit-1", "status": "accepted"}),
    )
    monkeypatch.setattr(
        paper_trade,
        "submit_entry",
        lambda **kw: (_ for _ in ()).throw(AssertionError("midday entry should be blocked")),
    )

    # 11:00 ET (15:00 UTC on 2026-06-15): RTH is open, but outside final 25m near-close window
    ts_midday = datetime(2026, 6, 15, 15, 0, tzinfo=timezone.utc)
    signals = [
        {
            "kind": "entry_signal",
            "symbol": "XLK",
            "timeframe": "1d",
            "slice_combination": "strategy=dual_sleeve + sleeve=trend + cluster=semi_tech",
            "matched": True,
            "tradable": True,
            "suggested_qty": 10,
            "suggested_side": "buy",
            "close_adj": 220.0,
        },
        {
            "kind": "exit_intent",
            "symbol": "XLF",
            "action": "exit",
            "reason": "strategy_exit (dual_sleeve): pullback_mean_reversion_recovered",
        },
        {
            "kind": "exit_intent",
            "symbol": "SPG",
            "action": "exit",
            "watchdog_exit": True,
            "reason": "watchdog_hard_loss_stop",
        },
    ]

    counts = paper_trade._handle_signals(
        signals,
        dry_run=False,
        enforce_equity_rth=True,
        near_close_minutes=25,
        now_utc=ts_midday,
    )
    assert counts["entry_blocked"] == 1
    assert counts["exit_deferred"] == 1
    assert counts["exit_submitted"] == 1
    assert closed == ["SPG"]

    audit = pd.read_csv(tmp_path / "audit.csv")
    assert "outside_near_close_window" in set(audit["reason"].dropna())
