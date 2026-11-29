"""Descriptive price-state feature extraction, look-ahead-free binning, and cross-asset alignment."""

from typing import Dict, List
import numpy as np
import pandas as pd

from price.warehouse import load_from_warehouse

STATE_LABELS: Dict[str, tuple] = {
    "state_ext": ("stretched_down", "neutral", "stretched_up"),
    "state_slope": ("downtrend", "flat", "uptrend"),
    "state_vol": ("low_vol", "mid_vol", "high_vol"),
    "state_volume": ("vol_quiet", "vol_normal", "vol_surge"),
    "state_session": ("morning", "lunch", "afternoon"),
    "state_dow": ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"),
    "state_ret_1": ("ret_down", "ret_flat", "ret_up"),
    "state_ret_3": ("ret_down", "ret_flat", "ret_up"),
    "state_ret_5": ("ret_down", "ret_flat", "ret_up"),
    "state_ret_10": ("ret_down", "ret_flat", "ret_up"),
    "state_ret_20": ("ret_down", "ret_flat", "ret_up"),
    "state_atr_ext": ("atr_down", "atr_neutral", "atr_up"),
    "state_vol_regime": ("vol_regime_low", "vol_regime_mid", "vol_regime_high"),
    "state_trend_strength": ("weak_trend", "mod_trend", "strong_trend"),
    "state_gap": ("gap_down", "gap_flat", "gap_up"),
    "state_gap_open": (
        "gap_open_big_down",
        "gap_open_down",
        "gap_open_flat",
        "gap_open_up",
        "gap_open_big_up",
    ),
    "state_relvol": (
        "relvol_quiet",
        "relvol_normal",
        "relvol_elevated",
        "relvol_high",
        "relvol_extreme",
    ),
    "state_range_pos": ("range_low", "range_mid", "range_high"),
    "state_ret_day": ("ret_day_down", "ret_day_flat", "ret_day_up"),
    "state_vol_day": ("vol_day_low", "vol_day_mid", "vol_day_high"),
    "state_vix": ("vix_low", "vix_mid", "vix_high"),
    "state_breadth": ("breadth_weak", "breadth_mixed", "breadth_strong"),
    "state_dxy": ("dxy_weak", "dxy_flat", "dxy_strong"),
}

DEFAULT_ROLLING_MIN_PERIODS = 200


def compute_price_features(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df

    df = df.sort_values("bar_ts_utc").reset_index(drop=True)

    close = df["close_adj"]
    high = df["high_adj"]
    low = df["low_adj"]

    for period in [10, 20, 50]:
        sma = close.rolling(period).mean()
        df[f"feat_ext_vs_ma_{period}"] = (close / sma) - 1.0

    high_low = high - low
    high_close_prev = (high - close.shift(1)).abs()
    low_close_prev = (low - close.shift(1)).abs()

    tr = pd.concat([high_low, high_close_prev, low_close_prev], axis=1).max(axis=1)
    atr = tr.rolling(14).mean()

    sma_20 = close.rolling(20).mean()
    df["feat_atr_norm_ext"] = (close - sma_20) / atr

    for ret_period in [1, 3, 5, 10, 20]:
        df[f"feat_ret_{ret_period}"] = close.pct_change(ret_period)

    ret_1 = df["feat_ret_1"]
    df["feat_realized_vol_20"] = ret_1.rolling(20).std()

    vol_60 = ret_1.rolling(60).std()
    df["feat_vol_regime"] = df["feat_realized_vol_20"] / vol_60

    def compute_slope(series):
        x = np.arange(len(series))
        y = series.values
        if len(y) < 20 or np.isnan(y).any():
            return np.nan
        slope, _ = np.polyfit(x, y, 1)
        return slope / y[-1]

    df["feat_trend_slope_20"] = close.rolling(20).apply(compute_slope, raw=False)

    def compute_trend_strength(series):
        x = np.arange(len(series))
        y = series.values
        if len(y) < 20 or np.isnan(y).any():
            return np.nan
        slope, intercept = np.polyfit(x, y, 1)
        y_pred = slope * x + intercept
        ss_res = np.sum((y - y_pred) ** 2)
        ss_tot = np.sum((y - np.mean(y)) ** 2)
        return 1 - (ss_res / ss_tot) if ss_tot > 0 else np.nan

    df["feat_trend_strength_20"] = close.rolling(20).apply(compute_trend_strength, raw=False)

    ts = df["bar_ts_utc"]
    is_daily = False
    median_gap = pd.Timedelta(days=1)
    if len(ts) >= 2:
        median_gap = ts.diff().dropna().median()
        is_daily = pd.notna(median_gap) and median_gap >= pd.Timedelta(hours=23)

    if is_daily:
        df["feat_dow"] = ts.dt.dayofweek
        df["feat_month"] = ts.dt.month
        df["feat_session_bucket"] = 2
    else:
        ny_time = ts.dt.tz_convert("America/New_York")
        df["feat_dow"] = ny_time.dt.dayofweek
        df["feat_month"] = ny_time.dt.month

        def get_session_bucket(hour, minute):
            time_val = hour + minute / 60.0
            if time_val < 11.5:
                return 0
            elif time_val < 13.5:
                return 1
            return 2

        df["feat_session_bucket"] = np.vectorize(get_session_bucket)(ny_time.dt.hour, ny_time.dt.minute)

    utc_hour = ts.dt.tz_convert("UTC").dt.hour

    bars_per_day = 1
    if not is_daily and len(ts) >= 2:
        if median_gap <= pd.Timedelta(minutes=20):
            bars_per_day = 26
        elif median_gap <= pd.Timedelta(minutes=70):
            bars_per_day = 7
        else:
            approx = pd.Timedelta(days=1) / median_gap if median_gap > pd.Timedelta(0) else 1
            bars_per_day = max(1, int(round(float(approx))))

    if bars_per_day <= 1:
        df["feat_ret_day_equiv"] = df["feat_ret_1"]
        df["feat_realized_vol_day_equiv"] = df["feat_realized_vol_20"]
    else:
        df["feat_ret_day_equiv"] = close.pct_change(bars_per_day)
        df["feat_realized_vol_day_equiv"] = ret_1.rolling(bars_per_day).std()

    if "volume_raw" in df.columns:
        vol_series = pd.to_numeric(df["volume_raw"], errors="coerce").astype(float)
    else:
        vol_series = pd.Series(np.nan, index=df.index, dtype=float)
    if bars_per_day > 1:
        vol_baseline = vol_series.groupby(utc_hour).transform(
            lambda s: s.rolling(30, min_periods=5).median()
        )
    else:
        vol_baseline = vol_series.rolling(20, min_periods=5).median()
    df["feat_volume_rel"] = (vol_series / vol_baseline).replace([np.inf, -np.inf], np.nan)

    df["feat_gap"] = (close / close.shift(1)) - 1.0
    if "open_adj" in df.columns:
        _gap_open = (df["open_adj"] / close.shift(1)) - 1.0
        df["feat_gap_open"] = _gap_open.replace([np.inf, -np.inf], np.nan)
    df["feat_range_position"] = (close - low) / (high - low + 1e-8)

    try:
        from price.external_data import attach_blackout_flag
        df = attach_blackout_flag(df)
    except Exception:
        df["feat_event_blackout"] = 0

    df["feat_atr"] = atr
    _atr_safe = atr.where(atr > 0)

    for h in [1, 2, 3, 5, 10, 20]:
        df[f"fwd_ret_{h}"] = close.shift(-h) / close - 1.0
        fwd_high_h = high.rolling(h).max().shift(-h)
        fwd_low_h = low.rolling(h).min().shift(-h)
        df[f"fwd_mfe_{h}"] = (fwd_high_h / close) - 1.0
        df[f"fwd_mae_{h}"] = (fwd_low_h / close) - 1.0
        df[f"fwd_mae_atr_{h}_long"] = ((close - fwd_low_h).clip(lower=0.0) / _atr_safe)
        df[f"fwd_mae_atr_{h}_short"] = ((fwd_high_h - close).clip(lower=0.0) / _atr_safe)

    df["label_eligible"] = ~df["fwd_ret_5"].isna()
    return df


def _bin_ext(val):
    if pd.isna(val):
        return np.nan
    if val < -0.015:
        return "stretched_down"
    if val > 0.015:
        return "stretched_up"
    return "neutral"


def _bin_volume(val):
    if pd.isna(val):
        return np.nan
    if val < 0.7:
        return "vol_quiet"
    if val > 1.5:
        return "vol_surge"
    return "vol_normal"


def _bin_relvol(val):
    if pd.isna(val):
        return np.nan
    if val >= 20.0:
        return "relvol_extreme"
    if val >= 5.0:
        return "relvol_high"
    if val >= 2.0:
        return "relvol_elevated"
    if val < 0.7:
        return "relvol_quiet"
    return "relvol_normal"


def _bin_gap_open(val):
    if pd.isna(val):
        return np.nan
    if val <= -0.05:
        return "gap_open_big_down"
    if val < -0.02:
        return "gap_open_down"
    if val >= 0.05:
        return "gap_open_big_up"
    if val > 0.02:
        return "gap_open_up"
    return "gap_open_flat"


def _bin_vix(val):
    if pd.isna(val):
        return np.nan
    if val < -0.05:
        return "vix_low"
    if val > 0.20:
        return "vix_high"
    return "vix_mid"


def _bin_breadth(val):
    if pd.isna(val):
        return np.nan
    if val < 0.40:
        return "breadth_weak"
    if val > 0.70:
        return "breadth_strong"
    return "breadth_mixed"


def _bin_dxy(val):
    if pd.isna(val):
        return np.nan
    if val < -0.01:
        return "dxy_weak"
    if val > 0.01:
        return "dxy_strong"
    return "dxy_flat"


def _qcut_state(series: pd.Series, labels: List[str], fallback: str):
    try:
        return pd.qcut(series, q=len(labels), labels=labels)
    except Exception:
        return fallback


def _expanding_qcut(series: pd.Series, labels: List[str], min_periods: int, fallback: str):
    """Time-respecting equal-frequency bins (look-ahead-free).

    For bar T, quantile boundaries use ONLY bars strictly before T ([0..T-1]).
    Bars before min_periods get NaN rather than fabricating fallback labels.
    """
    n = len(labels)
    s = pd.Series(series).astype(float)
    if s.dropna().shape[0] < max(min_periods, n):
        return pd.Series(np.nan, index=s.index, dtype=object)
    prior = s.shift(1)
    qs = [prior.expanding(min_periods=min_periods).quantile((i + 1) / n) for i in range(n - 1)]
    valid = s.notna()
    for q in qs:
        valid = valid & q.notna()
    result = pd.Series(np.nan, index=s.index, dtype=object)
    for i in range(n):
        lower = qs[i - 1] if i > 0 else pd.Series(-np.inf, index=s.index)
        upper = qs[i] if i < n - 1 else pd.Series(np.inf, index=s.index)
        mask = valid & (s >= lower) & (s < upper)
        result[mask] = labels[i]
    return result


_FALLBACK_STATE = {
    "state_ext": np.nan,
    "state_slope": "flat",
    "state_vol": "mid_vol",
    "state_volume": "vol_normal",
    "state_session": np.nan,
    "state_dow": np.nan,
    "state_ret_1": "ret_flat",
    "state_ret_3": "ret_flat",
    "state_ret_5": "ret_flat",
    "state_ret_10": "ret_flat",
    "state_ret_20": "ret_flat",
    "state_atr_ext": "atr_neutral",
    "state_vol_regime": "vol_regime_mid",
    "state_trend_strength": "mod_trend",
    "state_gap": "gap_flat",
    "state_gap_open": "gap_open_flat",
    "state_relvol": "relvol_normal",
    "state_range_pos": "range_mid",
    "state_ret_day": "ret_day_flat",
    "state_vol_day": "vol_day_mid",
    "state_vix": "vix_mid",
    "state_breadth": "breadth_mixed",
    "state_dxy": "dxy_flat",
}


def _attach_fixed_prior_states(df_binned: pd.DataFrame) -> None:
    df_binned["state_ext"] = (
        df_binned["feat_ext_vs_ma_20"].apply(_bin_ext)
        if "feat_ext_vs_ma_20" in df_binned.columns
        else np.nan
    )
    df_binned["state_volume"] = (
        df_binned["feat_volume_rel"].apply(_bin_volume)
        if "feat_volume_rel" in df_binned.columns and not df_binned["feat_volume_rel"].dropna().empty
        else "vol_normal"
    )
    df_binned["state_relvol"] = (
        df_binned["feat_volume_rel"].apply(_bin_relvol)
        if "feat_volume_rel" in df_binned.columns and not df_binned["feat_volume_rel"].dropna().empty
        else "relvol_normal"
    )
    df_binned["state_gap_open"] = (
        df_binned["feat_gap_open"].apply(_bin_gap_open)
        if "feat_gap_open" in df_binned.columns and not df_binned["feat_gap_open"].dropna().empty
        else "gap_open_flat"
    )

    session_map = {0: "morning", 1: "lunch", 2: "afternoon"}
    df_binned["state_session"] = (
        df_binned["feat_session_bucket"].map(session_map)
        if "feat_session_bucket" in df_binned.columns
        else np.nan
    )
    dow_map = {0: "Mon", 1: "Tue", 2: "Wed", 3: "Thu", 4: "Fri", 5: "Sat", 6: "Sun"}
    df_binned["state_dow"] = (
        df_binned["feat_dow"].map(dow_map)
        if "feat_dow" in df_binned.columns
        else np.nan
    )

    df_binned["state_vix"] = (
        df_binned["feat_vix_ext"].apply(_bin_vix)
        if "feat_vix_ext" in df_binned.columns and not df_binned["feat_vix_ext"].dropna().empty
        else "vix_mid"
    )
    df_binned["state_breadth"] = (
        df_binned["feat_breadth_pct"].apply(_bin_breadth)
        if "feat_breadth_pct" in df_binned.columns and not df_binned["feat_breadth_pct"].dropna().empty
        else "breadth_mixed"
    )
    df_binned["state_dxy"] = (
        df_binned["feat_dxy_slope"].apply(_bin_dxy)
        if "feat_dxy_slope" in df_binned.columns and not df_binned["feat_dxy_slope"].dropna().empty
        else "dxy_flat"
    )


_QUANTILE_SPECS = [
    ("feat_trend_slope_20", "state_slope", ["downtrend", "flat", "uptrend"], "flat"),
    ("feat_realized_vol_20", "state_vol", ["low_vol", "mid_vol", "high_vol"], "mid_vol"),
    ("feat_ret_1", "state_ret_1", ["ret_down", "ret_flat", "ret_up"], "ret_flat"),
    ("feat_ret_3", "state_ret_3", ["ret_down", "ret_flat", "ret_up"], "ret_flat"),
    ("feat_ret_5", "state_ret_5", ["ret_down", "ret_flat", "ret_up"], "ret_flat"),
    ("feat_ret_10", "state_ret_10", ["ret_down", "ret_flat", "ret_up"], "ret_flat"),
    ("feat_ret_20", "state_ret_20", ["ret_down", "ret_flat", "ret_up"], "ret_flat"),
    ("feat_atr_norm_ext", "state_atr_ext", ["atr_down", "atr_neutral", "atr_up"], "atr_neutral"),
    ("feat_vol_regime", "state_vol_regime", ["vol_regime_low", "vol_regime_mid", "vol_regime_high"], "vol_regime_mid"),
    ("feat_trend_strength_20", "state_trend_strength", ["weak_trend", "mod_trend", "strong_trend"], "mod_trend"),
    ("feat_gap", "state_gap", ["gap_down", "gap_flat", "gap_up"], "gap_flat"),
    ("feat_range_position", "state_range_pos", ["range_low", "range_mid", "range_high"], "range_mid"),
    ("feat_ret_day_equiv", "state_ret_day", ["ret_day_down", "ret_day_flat", "ret_day_up"], "ret_day_flat"),
    ("feat_realized_vol_day_equiv", "state_vol_day", ["vol_day_low", "vol_day_mid", "vol_day_high"], "vol_day_mid"),
]


def bin_features(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    df_binned = df.copy()
    _attach_fixed_prior_states(df_binned)
    for feat_col, state_col, labels, fallback in _QUANTILE_SPECS:
        if feat_col in df_binned.columns and not df_binned[feat_col].dropna().empty:
            df_binned[state_col] = _qcut_state(df_binned[feat_col], labels, fallback)
        elif state_col in ("state_slope", "state_vol"):
            df_binned[state_col] = fallback
    for state_col, fallback in _FALLBACK_STATE.items():
        if state_col not in df_binned.columns:
            df_binned[state_col] = fallback
    return df_binned


def bin_features_rolling(
    df: pd.DataFrame,
    min_periods: int = DEFAULT_ROLLING_MIN_PERIODS,
) -> pd.DataFrame:
    """Look-ahead-free variant of bin_features using expanding shift(1) quantiles."""
    if df.empty:
        return df
    df_binned = df.copy()
    _attach_fixed_prior_states(df_binned)
    for feat_col, state_col, labels, fallback in _QUANTILE_SPECS:
        if feat_col in df_binned.columns and not df_binned[feat_col].dropna().empty:
            df_binned[state_col] = _expanding_qcut(df_binned[feat_col], labels, min_periods, fallback)
        elif state_col in ("state_slope", "state_vol"):
            df_binned[state_col] = fallback
    for state_col, fallback in _FALLBACK_STATE.items():
        if state_col not in df_binned.columns:
            df_binned[state_col] = fallback
    return df_binned


def apply_state_bins(
    df: pd.DataFrame,
    bin_mode: str = "insample",
    rolling_min_periods: int = DEFAULT_ROLLING_MIN_PERIODS,
) -> pd.DataFrame:
    if bin_mode == "rolling":
        return bin_features_rolling(df, min_periods=rolling_min_periods)
    return bin_features(df)


def align_cross_asset_states(primary_df: pd.DataFrame, cond_state_df: pd.DataFrame, cond_symbol: str, fields: List[str]) -> pd.DataFrame:
    """Backward as-of merge of a conditioning symbol's binned state onto primary_df without look-ahead."""
    if primary_df.empty:
        return primary_df.copy()
    if "bar_ts_utc" not in primary_df.columns:
        raise ValueError("primary_df must contain a bar_ts_utc column.")
    if cond_state_df.empty or "bar_ts_utc" not in cond_state_df.columns:
        raise ValueError("cond_state_df must contain a non-empty bar_ts_utc column.")

    prefix = f"cross_{cond_symbol.upper()}_"
    rename = {f: f"{prefix}{f}" for f in fields}

    cond = cond_state_df[["bar_ts_utc", *fields]].rename(columns=rename)
    cond = cond.sort_values("bar_ts_utc").reset_index(drop=True)
    cond["_cond_ts"] = cond["bar_ts_utc"]

    primary = primary_df.copy()
    primary["_orig_order"] = range(len(primary))
    primary_sorted = primary.sort_values("bar_ts_utc").reset_index(drop=True)

    primary_sorted["bar_ts_utc"] = pd.to_datetime(primary_sorted["bar_ts_utc"]).astype("datetime64[us, UTC]")
    cond["bar_ts_utc"] = pd.to_datetime(cond["bar_ts_utc"]).astype("datetime64[us, UTC]")

    merged = pd.merge_asof(
        primary_sorted,
        cond,
        on="bar_ts_utc",
        direction="backward",
    )

    max_cross_staleness = pd.Timedelta(days=5)
    stale_mask = (primary_sorted["bar_ts_utc"] - merged["_cond_ts"]) > max_cross_staleness
    cross_cols = [c for c in merged.columns if c.startswith(prefix)]
    if stale_mask.any() and cross_cols:
        merged.loc[stale_mask, cross_cols] = np.nan

    merged = merged.sort_values("_orig_order").reset_index(drop=True)
    return merged.drop(columns=["_orig_order", "_cond_ts"], errors="ignore")


def attach_cross_asset_states(primary_df: pd.DataFrame, cond_symbol: str, timeframe: str, fields: List[str], bin_mode: str = "insample") -> pd.DataFrame:
    """Load conditioning symbol from warehouse, compute features/bins, and backward as-of merge onto primary_df."""
    cond_raw = load_from_warehouse(cond_symbol, timeframe)
    if cond_raw.empty:
        return primary_df.copy()
    cond_feat = compute_price_features(cond_raw)
    cond_binned = apply_state_bins(cond_feat, bin_mode=bin_mode)
    return align_cross_asset_states(primary_df, cond_binned, cond_symbol, fields)
