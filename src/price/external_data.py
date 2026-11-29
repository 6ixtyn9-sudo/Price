"""Equity macro context (VIX, DXY, breadth) and FOMC/NFP/CPI/OPEX blackout calendar.

All fetchers return tz-aware UTC DataFrames with a ``bar_ts_utc`` column, cache
to ``localdata/external/``, and fail open to empty DataFrames / NaN columns on
network or provider errors.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from price.config import DATA_DIR, is_equity

EXTERNAL_DIR = DATA_DIR / "external"
EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)


def _cache_path(name: str) -> Path:
    return EXTERNAL_DIR / f"{name}.parquet"


def _read_cached(name: str, max_age_hours: Optional[float]) -> Optional[pd.DataFrame]:
    p = _cache_path(name)
    if not p.exists():
        return None
    if max_age_hours is not None:
        mtime = datetime.fromtimestamp(p.stat().st_mtime, tz=timezone.utc)
        age_h = (datetime.now(timezone.utc) - mtime).total_seconds() / 3600.0
        if age_h > max_age_hours:
            return None
    try:
        return pd.read_parquet(p, use_threads=False)
    except Exception:
        return None


def _write_cache(name: str, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    try:
        df.to_parquet(_cache_path(name), index=False)
    except Exception:
        pass


# ── VIX / DXY daily bars (yfinance) ───────────────────────────────────
def _fetch_yf_daily(ticker: str, cache_name: str, lookback_days: int = 365 * 12) -> pd.DataFrame:
    cached = _read_cached(cache_name, max_age_hours=24)
    if cached is not None and not cached.empty and "bar_ts_utc" in cached.columns:
        span_days = int((cached["bar_ts_utc"].max() - cached["bar_ts_utc"].min()).days)
        if span_days >= int(lookback_days * 0.70):
            return cached
    stale_fallback = _read_cached(cache_name, max_age_hours=None)
    try:
        import yfinance as yf
    except ImportError:
        return stale_fallback if stale_fallback is not None else pd.DataFrame()
    try:
        end = datetime.now(timezone.utc)
        start = end - pd.Timedelta(days=lookback_days)
        h = yf.download(
            ticker, start=start.date(), end=end.date(),
            progress=False, auto_adjust=True, interval="1d",
        )
        if h is None or h.empty:
            return stale_fallback if stale_fallback is not None else pd.DataFrame()
        if isinstance(h.columns, pd.MultiIndex):
            h.columns = [c[0] for c in h.columns]
        h = h.reset_index()
        date_col = "Date" if "Date" in h.columns else "Datetime"
        # Shift daily bar effective stamp to 21:00 UTC (post US close) so
        # intraday bars cannot backward-merge today's unclosed daily value.
        h["bar_ts_utc"] = pd.to_datetime(h[date_col], utc=True).dt.tz_convert("UTC") + pd.Timedelta(hours=21)
        h["close_adj"] = pd.to_numeric(h["Close"], errors="coerce")
        h["high_adj"] = pd.to_numeric(h["High"], errors="coerce")
        h["low_adj"] = pd.to_numeric(h["Low"], errors="coerce")
        out = h[["bar_ts_utc", "close_adj", "high_adj", "low_adj"]].dropna(subset=["close_adj"])
        out = out.sort_values("bar_ts_utc").reset_index(drop=True)
        _write_cache(cache_name, out)
        return out
    except Exception:
        return stale_fallback if stale_fallback is not None else pd.DataFrame()


def fetch_vix_daily(lookback_days: int = 365 * 12) -> pd.DataFrame:
    return _fetch_yf_daily("^VIX", "vix_daily", lookback_days=lookback_days)


def fetch_dxy_daily(lookback_days: int = 365 * 12) -> pd.DataFrame:
    return _fetch_yf_daily("DX-Y.NYB", "dxy_daily", lookback_days=lookback_days)


# ── Macro event blackout calendar (FOMC / NFP / CPI / OPEX) ───────────
_FOMC_DATES = {
    # 2016–2023 historical FOMC rate-decision & emergency announcement dates
    "2016-01-27", "2016-03-16", "2016-04-27", "2016-06-15", "2016-07-27",
    "2016-09-21", "2016-11-02", "2016-12-14",
    "2017-02-01", "2017-03-15", "2017-05-03", "2017-06-14", "2017-07-26",
    "2017-09-20", "2017-11-01", "2017-12-13",
    "2018-01-31", "2018-03-21", "2018-05-02", "2018-06-13", "2018-08-01",
    "2018-09-26", "2018-11-08", "2018-12-19",
    "2019-01-30", "2019-03-20", "2019-05-01", "2019-06-19", "2019-07-31",
    "2019-09-18", "2019-10-30", "2019-12-11",
    "2020-01-29", "2020-03-03", "2020-03-15", "2020-04-29", "2020-06-10",
    "2020-07-29", "2020-09-16", "2020-11-05", "2020-12-16",
    "2021-01-27", "2021-03-17", "2021-04-28", "2021-06-16", "2021-07-28",
    "2021-09-22", "2021-11-03", "2021-12-15",
    "2022-01-26", "2022-03-16", "2022-05-04", "2022-06-15", "2022-07-27",
    "2022-09-21", "2022-11-02", "2022-12-14",
    "2023-02-01", "2023-03-22", "2023-05-03", "2023-06-14", "2023-07-26",
    "2023-09-20", "2023-11-01", "2023-12-13",
    # 2024–2027 scheduled FOMC dates
    "2024-01-31", "2024-03-20", "2024-05-01", "2024-06-12", "2024-07-31",
    "2024-09-18", "2024-11-07", "2024-12-18",
    "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30",
    "2025-09-17", "2025-10-29", "2025-12-10",
    "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29",
    "2026-09-16", "2026-11-04", "2026-12-09",
    "2027-01-27",
}


def _nfp_dates(start_year: int = 2016, end_year: int = 2028) -> set:
    out: set = set()
    for y in range(start_year, end_year + 1):
        for m in range(1, 13):
            d = pd.Timestamp(year=y, month=m, day=1)
            while d.day_of_week != 4:
                d += pd.Timedelta(days=1)
            if d.month == 1 and d.day == 1:
                d += pd.Timedelta(days=7)
            elif d.month == 7 and d.day in (3, 4):
                d -= pd.Timedelta(days=1)
            out.add(d.strftime("%Y-%m-%d"))
    return out


def _opex_dates(start_year: int = 2016, end_year: int = 2028) -> set:
    out: set = set()
    for y in range(start_year, end_year + 1):
        for m in range(1, 13):
            d = pd.Timestamp(year=y, month=m, day=1)
            fridays_seen = 0
            while d.month == m:
                if d.day_of_week == 4:
                    fridays_seen += 1
                    if fridays_seen == 3:
                        out.add(d.strftime("%Y-%m-%d"))
                        break
                d += pd.Timedelta(days=1)
    return out


def _cpi_windows(start_year: int = 2016, end_year: int = 2028) -> set:
    out: set = set()
    for y in range(start_year, end_year + 1):
        for m in range(1, 13):
            for day in (12, 13, 14):
                try:
                    out.add(pd.Timestamp(year=y, month=m, day=day).strftime("%Y-%m-%d"))
                except ValueError:
                    continue
    return out


_BLACKOUT_CACHE: Optional[set] = None


def _blackout_dates() -> set:
    global _BLACKOUT_CACHE
    if _BLACKOUT_CACHE is None:
        _BLACKOUT_CACHE = set(_FOMC_DATES) | _nfp_dates() | _opex_dates() | _cpi_windows()
    return _BLACKOUT_CACHE


def is_blackout(ts: pd.Timestamp) -> bool:
    if ts is None or pd.isna(ts):
        return False
    d = pd.Timestamp(ts).tz_convert("UTC").date().isoformat()
    return d in _blackout_dates()


def attach_blackout_flag(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty or "bar_ts_utc" not in df.columns:
        return df
    out = df.copy()
    out["feat_event_blackout"] = out["bar_ts_utc"].apply(is_blackout).astype(int)
    return out


# ── Cross-market breadth & macro context attachment ───────────────────
_BREADTH_ETFS = [
    "SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "XLV", "XLI", "XLP",
    "XLY", "XLU", "XLB", "XLRE", "XLC", "KRE", "SMH", "KWEB", "GDX",
]

_BREADTH_ETF_CACHE: dict = {}
_BREADTH_PCT_CACHE: dict = {}


def _load_breadth_etf(sym: str) -> pd.DataFrame:
    if sym in _BREADTH_ETF_CACHE:
        return _BREADTH_ETF_CACHE[sym]
    try:
        from price.warehouse import load_from_warehouse
        bars = load_from_warehouse(sym, "1d")
    except Exception:
        bars = pd.DataFrame()
    _BREADTH_ETF_CACHE[sym] = bars
    return bars


def compute_breadth_pct(
    reference_date: pd.Timestamp,
    lookback: int = 20,
    intraday: bool = False,
) -> float:
    if reference_date is None or pd.isna(reference_date):
        return float("nan")
    ref = pd.Timestamp(reference_date)
    key = (ref.date().isoformat(), lookback, intraday)
    if key in _BREADTH_PCT_CACHE:
        return _BREADTH_PCT_CACHE[key]

    if intraday:
        cutoff = ref.tz_convert("UTC").normalize() - pd.Timedelta(nanoseconds=1)
    else:
        cutoff = ref

    above = 0
    counted = 0
    for sym in _BREADTH_ETFS:
        try:
            bars = _load_breadth_etf(sym)
            if bars is None or bars.empty:
                continue
            c = bars["close_adj"] if "close_adj" in bars.columns else bars.get("close_raw")
            if c is None:
                continue
            hist = bars[bars["bar_ts_utc"] <= cutoff]
            if len(hist) < lookback:
                continue
            tail = c.loc[hist.index].tail(lookback)
            sma = tail.mean()
            last = tail.iloc[-1]
            counted += 1
            if pd.notna(sma) and pd.notna(last) and last > sma:
                above += 1
        except Exception:
            continue
    pct = above / counted if counted > 0 else float("nan")
    _BREADTH_PCT_CACHE[key] = pct
    return pct


def reset_breadth_cache() -> None:
    _BREADTH_ETF_CACHE.clear()
    _BREADTH_PCT_CACHE.clear()


def _is_intraday_frame(df: pd.DataFrame) -> bool:
    if df is None or df.empty or "bar_ts_utc" not in df.columns or len(df) < 2:
        return False
    try:
        med = df["bar_ts_utc"].sort_values().diff().dropna().median()
        return pd.notna(med) and med <= pd.Timedelta(hours=2)
    except Exception:
        return False


def _daily_effective_ts(ts: pd.Timestamp, intraday: bool) -> pd.Timestamp:
    if intraday:
        return ts.tz_convert("UTC").normalize() - pd.Timedelta(nanoseconds=1)
    return ts


def _attach_macro_context(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy().sort_values("bar_ts_utc").reset_index(drop=True)
    intraday = _is_intraday_frame(out)

    vix = fetch_vix_daily()
    if not vix.empty:
        v = vix.sort_values("bar_ts_utc").copy()
        v["vix_sma20"] = v["close_adj"].rolling(20, min_periods=10).mean()
        v["feat_vix_ext"] = (v["close_adj"] / v["vix_sma20"]) - 1.0
        v = v[["bar_ts_utc", "feat_vix_ext", "close_adj"]].rename(columns={"close_adj": "feat_vix_close"})
        out["_macro_lookup_ts"] = out["bar_ts_utc"].apply(lambda t: _daily_effective_ts(t, intraday))
        out = pd.merge_asof(
            out.sort_values("_macro_lookup_ts"),
            v.sort_values("bar_ts_utc"),
            left_on="_macro_lookup_ts",
            right_on="bar_ts_utc",
            direction="backward",
            tolerance=pd.Timedelta(days=7),
        )
        if "bar_ts_utc_y" in out.columns:
            out = out.drop(columns=["bar_ts_utc_y"])
        if "bar_ts_utc_x" in out.columns:
            out = out.rename(columns={"bar_ts_utc_x": "bar_ts_utc"})
        out = out.drop(columns=["_macro_lookup_ts"], errors="ignore")
    else:
        out["feat_vix_ext"] = np.nan
        out["feat_vix_close"] = np.nan

    dxy = fetch_dxy_daily()
    if not dxy.empty:
        d = dxy.sort_values("bar_ts_utc").copy()
        d["dxy_sma20"] = d["close_adj"].rolling(20, min_periods=10).mean()
        d["feat_dxy_slope"] = (d["close_adj"] / d["dxy_sma20"]) - 1.0
        d = d[["bar_ts_utc", "feat_dxy_slope"]]
        out["_macro_lookup_ts"] = out["bar_ts_utc"].apply(lambda t: _daily_effective_ts(t, intraday))
        out = pd.merge_asof(
            out.sort_values("_macro_lookup_ts"),
            d.sort_values("bar_ts_utc"),
            left_on="_macro_lookup_ts",
            right_on="bar_ts_utc",
            direction="backward",
            tolerance=pd.Timedelta(days=7),
        )
        if "bar_ts_utc_y" in out.columns:
            out = out.drop(columns=["bar_ts_utc_y"])
        if "bar_ts_utc_x" in out.columns:
            out = out.rename(columns={"bar_ts_utc_x": "bar_ts_utc"})
        out = out.drop(columns=["_macro_lookup_ts"], errors="ignore")
    else:
        out["feat_dxy_slope"] = np.nan

    try:
        out["_mdate"] = out["bar_ts_utc"].dt.tz_convert("UTC").dt.date
        breadth_map: dict = {}
        for d in out["_mdate"].unique():
            ref_ts = (
                pd.Timestamp(d, tz="UTC") - pd.Timedelta(nanoseconds=1)
                if intraday
                else pd.Timestamp(d, tz="UTC") + pd.Timedelta(hours=23)
            )
            breadth_map[d] = compute_breadth_pct(ref_ts, lookback=20, intraday=intraday)
        out["feat_breadth_pct"] = out["_mdate"].map(breadth_map).astype(float)
        out = out.drop(columns=["_mdate"])
    except Exception:
        out["feat_breadth_pct"] = np.nan

    return out.sort_values("bar_ts_utc").reset_index(drop=True)


def attach_lane_externals(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Attach equity macro features (VIX, DXY, breadth, blackout) onto an OHLCV frame."""
    if df.empty:
        return df
    out = df
    try:
        if is_equity(symbol):
            out = _attach_macro_context(out)
    except Exception:
        pass
    if "feat_event_blackout" not in out.columns:
        try:
            out = attach_blackout_flag(out)
        except Exception:
            out["feat_event_blackout"] = 0
    return out
