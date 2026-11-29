# Price

Quantitative research and paper-trading engine for US equities and ETFs.

## Current State

`Price` runs pre-specified, low-degree-of-freedom daily US-equity strategies on top of a look-ahead-free warehouse, statistical validation, and broker-stop execution substrate:

- **Strategies (`src/price/strategies.py`):**
  - `dual_sleeve` — combines skip-week risk-adjusted cross-sectional ETF trend with bull-regime oversold ETF pullbacks that exit on short-term mean-reversion recovery.
  - `hierarchical` — three-tier top-down conditioning (`SPY` macro regime → top-half Sector ETF relative strength → uptrending large-cap leader pullback with anti-earnings-shock gap filter).
  - `etf_momentum` — low-turnover cross-sectional dual momentum across macro/sector ETFs with uptrending defensive haven (`GLD` / `IEF` / `TLT`) or cash rotation in confirmed `SPY` bear regimes.
- **Near-close execution gate (`scripts/paper_trade.py`):** `--near-close-minutes` restricts daily entries and strategy rebalance exits to the final minutes before NYSE regular/early close (avoiding opening-bell spread bleed), while broker GTC stops and urgent protective exits remain active across the session.
- **Live entry gate:** `localdata/HALT_TRADING.flag` remains set until real-bar walk-forward evaluation (`scripts/evaluate_strategies.py`) clears pre-registered out-of-sample gates in Codespaces; open broker positions (`SPG`) continue trailing-stop and RTH exit management.

## Core Modules (`src/price/`)

- `strategies.py` — Unified indicator panel and point-in-time decision logic for `dual_sleeve`, `hierarchical`, and `etf_momentum`, plus the live execution adapter (`scan_strategy_signals`).
- `backtest.py` — Event-driven daily portfolio simulator modeling volatility R-sizing, cluster/sector caps, aggregate open-risk budgets, intrabar gap-through-stop fills, `+1R` chandelier trails, decomposed costs, `near_close` vs `next_open` delay stress tests, and `N=3` Deflated Sharpe Ratio readiness gates.
- `data_sources.py` / `warehouse.py` — US equity/ETF bar router (`yfinance`, `Tiingo`, `Alpaca`) and adjusted Parquet partitions.
- `features.py` / `external_data.py` — Price features, look-ahead-free expanding state bins, cross-asset alignment, macro context (`VIX`, `DXY`, breadth), and FOMC/NFP/CPI/OPEX blackout calendar.
- `validation.py` / `regime.py` — Newey-West HAC, chronological/walk-forward splits, Probabilistic & Deflated Sharpe Ratio, and `SMA` macro regime gate.
- `trading.py` / `stops.py` / `stop_manager.py` / `position_manager.py` / `risk_limits.py` — Alpaca paper execution, GTC trailing stops, profit protection, risk/sector/cluster caps, and `attribution.py` P&L reconstruction.

## Operator Commands

```bash
# Ingest 5 years of daily bars (if missing) and evaluate all three strategies vs SPY:
PYTHONPATH=src python3 scripts/evaluate_strategies.py --ingest-missing --days 1825 --json-out localdata/strategy_evaluation.json

# Dry-run live daily strategy scan:
PYTHONPATH=src python3 scripts/paper_trade.py --strategy dual_sleeve --near-close-minutes 25 --dry-run

# Realized P&L attribution & open positions:
PYTHONPATH=src python3 scripts/attribute_pnl.py --sync-broker

# Full unit & integration test suite:
PYTHONPATH=src pytest -q
```
