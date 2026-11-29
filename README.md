# Price

Quantitative research and paper-trading substrate for US equities and ETFs.

## Current State (2026-11-29 Substrate Reset)

The combinatorial 233k-trial rule-mining engine (`discovery.py`, `ml_discovery.py`, sharded refresh pipelines) and the parked crypto/futures lanes have been stripped out. `Price` now retains only the audited US-equity core substrate:

- **Live entry freeze active:** `localdata/HALT_TRADING.flag` is set and `localdata/monitored_slices.csv` is empty (0 slices; `monitor.get_default_monitored_slices()` fails closed on an empty book with no hardcoded fallback).
- **Open position protection preserved:** `capture_bars.py` continues ingesting bars for `live_symbols` plus any open equity positions in `stop_state.json` / Alpaca (`SPG`), and `paper_trade.py` continues running broker GTC trailing-stop reconciliation and NYSE-RTH exit management until open lots close.
- **Test suite:** `620 passed` (`PYTHONPATH=src pytest -q`).

## Core Modules (`src/price/`)

- `data_sources.py` — US equity/ETF bar router: `yfinance` (primary for `1d`/`1h`), `Tiingo` (`1d` fallback), `Alpaca` (`15m` RTH). Rate-limited with exponential backoff.
- `warehouse.py` — Parquet partitions at `localdata/warehouse/symbol=X/timeframe=Y/` with corporate split/dividend adjustment propagation onto intraday bars.
- `features.py` — Look-ahead-free price features, expanding-window state binning (`bin_features_rolling`, `_expanding_qcut`), and backward `merge_asof` cross-asset state alignment.
- `external_data.py` — Equity macro context (`VIX`, `DXY`, warehouse universe breadth) with post-close intraday timestamps, plus FOMC / NFP / CPI / OPEX blackout calendar.
- `validation.py` — Newey-West HAC (`t`-stat / `p`-value), chronological train/valid, walk-forward windows, Deflated Sharpe Ratio, BH-FDR / Bonferroni multiple-testing, and cost-adjusted return helpers.
- `regime.py` — `SMA-50/200` macro regime classifier (`bull` / `bear` / `chop`) and deployment gate.
- `monitor.py` — Scans `localdata/monitored_slices.csv` against live warehouse state, sizes via `sizing.py`, and enforces `risk_limits.py`. Returns `[]` when the book is empty.
- `trading.py` / `lane_guard.py` — Alpaca paper execution (limit entries, GTC protective stops, cancel-settle polling, journal reconciliation) confined strictly to US equities/ETFs.
- `stops.py` / `stop_manager.py` / `profit_protection.py` / `exit_watchdog.py` / `position_manager.py` — ATR initial stops, `+1R` breakeven ratchet, chandelier trailing stops, giveback/EOD profit locks, and NYSE RTH exit orchestration.
- `risk_limits.py` / `allocation.py` / `leverage.py` / `cost_model.py` / `shadow_gate.py` — Kill switch (`HALT_TRADING.flag`), correlated risk-group & GICS sector caps, aggregate open-risk budget, decomposed spread/slippage cost model, and live OOS shadow demotion gate.
- `attribution.py` — FIFO round-trip reconstruction from confirmed fills, broker order backfill, era-split P&L, and slippage diagnostics.

## Operator Commands

```bash
PYTHONPATH=src python3 scripts/paper_trade.py --dry-run        # inspect stop/exit reconciliation & scan state
PYTHONPATH=src python3 scripts/attribute_pnl.py --sync-broker  # realized P&L, open positions, era breakdown
PYTHONPATH=src python3 scripts/roi_watchdog.py                 # audit unmatched lots / stop coverage
PYTHONPATH=src python3 scripts/system_health.py                # warehouse & journal health check
PYTHONPATH=src pytest -q                                       # run full unit test suite
```
