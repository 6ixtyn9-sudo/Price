"""Workflow-compatible book sync stub after the 2026-11 substrate reset.

Leaves localdata/monitored_slices.csv untouched (no combinatorial auto-promotion)
so live_capture_equities.yml continues ingesting bars and managing open stops
while new entries remain frozen.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from price.config import DATA_DIR
from price.risk_limits import is_halt_flag_set

MONITORED_COLUMNS = (
    "symbol,timeframe,slice_combination,side,source_note,"
    "bin_mode,exit_horizon,stop_atr_mult,valid_regimes\n"
)


def main() -> int:
    book_path = DATA_DIR / "monitored_slices.csv"
    if not book_path.exists():
        book_path.parent.mkdir(parents=True, exist_ok=True)
        book_path.write_text(MONITORED_COLUMNS)
    state = "HALTED" if is_halt_flag_set() else "ACTIVE"
    print(f"sync_monitored: combinatorial auto-promotion disabled (state={state}); {Path(book_path).name} unchanged.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
