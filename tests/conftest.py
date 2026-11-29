"""Ensure `src/` and `scripts/` are importable under bare `pytest` invocations,
and isolate unit tests from live operational HALT_TRADING.flag on disk."""

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
for rel in ("src", "scripts"):
    target = str(ROOT / rel)
    if target not in sys.path:
        sys.path.insert(0, target)


@pytest.fixture(autouse=True)
def _isolate_live_halt_flag(tmp_path, monkeypatch):
    import price.risk_limits as rl

    monkeypatch.setattr(rl, "HALT_FLAG_PATH", tmp_path / "HALT_TRADING.flag")
