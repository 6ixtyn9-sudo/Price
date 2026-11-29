"""Equity-only broker submission confinement at the order choke point."""

from typing import Optional

LANE_ALIASES = {
    "eq": "equity",
    "equity": "equity",
    "equities": "equity",
    "crypto": "crypto",
    "fut": "futures",
    "futs": "futures",
    "futures": "futures",
}


def normalize_lane(lane: Optional[str]) -> str:
    key = str(lane or "").strip().lower()
    return LANE_ALIASES.get(key, key)


def lane_submission_block_reason(lane: Optional[str], symbol: str) -> Optional[str]:
    """Return None when the equity lane may submit this symbol, else a refusal reason."""
    sym = str(symbol or "").strip().upper()
    canon = normalize_lane(lane)

    if canon == "equity":
        if "/" in sym:
            return (
                f"lane_guard: equity lane may not submit non-equity symbol {sym!r} "
                "(pair/futures notation refused)"
            )
        return None

    if canon in ("crypto", "futures"):
        return (
            f"lane_guard: {canon} lane is disabled — Price operates on the US equity/ETF "
            f"substrate only; {sym!r} refused"
        )

    return (
        f"lane_guard: unrecognized lane {str(lane)!r}; failing closed, "
        f"{sym!r} refused"
    )
