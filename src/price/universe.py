"""US Equity & ETF universe builder and sector mapping."""

import json
import re
import time
from typing import Dict, List, Optional

from price.config import (
    ALPACA_API_KEY,
    ALPACA_SECRET_KEY,
    DATA_DIR,
    ETF_SYMBOLS,
    get_allowlist_symbols,
    is_equity,
)

UNIVERSSE_CACHE = DATA_DIR / "universe_cache.json"
UNIVERSE_CACHE_TTL_HOURS = 24


def _get_trading_client():
    if not ALPACA_API_KEY or not ALPACA_SECRET_KEY:
        raise ValueError("ALPACA_API_KEY / ALPACA_SECRET_KEY missing - set in .env")
    from alpaca.trading.client import TradingClient
    return TradingClient(ALPACA_API_KEY, ALPACA_SECRET_KEY, paper=True)


def fetch_alpaca_assets(asset_class: Optional[str] = "us_equity") -> List[Dict]:
    client = _get_trading_client()
    from alpaca.trading.enums import AssetClass, AssetStatus
    from alpaca.trading.requests import GetAssetsRequest

    req_kwargs = {"status": AssetStatus.ACTIVE, "asset_class": AssetClass.US_EQUITY}
    assets = client.get_all_assets(GetAssetsRequest(**req_kwargs))

    out = []
    for a in assets:
        out.append({
            "symbol": a.symbol,
            "name": a.name,
            "asset_class": str(a.asset_class),
            "exchange": str(a.exchange) if a.exchange else None,
            "tradable": bool(a.tradable),
            "marginable": bool(getattr(a, "marginable", False)),
            "shortable": bool(getattr(a, "shortable", False)),
            "fractionable": bool(getattr(a, "fractionable", False)),
            "status": str(a.status),
        })
    return out


def build_universe(
    include_etfs: bool = True,
    include_stocks: bool = True,
    min_price: Optional[float] = None,
    exchanges: Optional[List[str]] = None,
    tradable_only: bool = True,
    max_symbols: Optional[int] = None,
    use_cache: bool = True,
) -> Dict[str, List[str]]:
    if use_cache and UNIVERSSE_CACHE.exists():
        age_hours = (time.time() - UNIVERSSE_CACHE.stat().st_mtime) / 3600
        if age_hours < UNIVERSE_CACHE_TTL_HOURS:
            with open(UNIVERSSE_CACHE) as f:
                cached = json.load(f)
                if "equities" in cached and cached["equities"]:
                    return cached

    try:
        equity_assets = fetch_alpaca_assets("us_equity")
    except Exception:
        equity_assets = []

    if exchanges is None:
        exchanges = ["NYSE", "NASDAQ", "AMEX", "ARCA", "BATS", "NYSEARCA", "NMS"]

    equities: List[str] = []
    etfs: List[str] = ETF_SYMBOLS.copy() if include_etfs else []
    equities.extend(etfs)
    stocks: List[str] = []

    if include_stocks and equity_assets:
        bad_name_terms = [
            "acquisition", "spac", "blank check",
            "warrant", "right", "unit",
            " - ", " wt", " rt", " ut",
        ]
        bad_suffix_re = re.compile(r"(W|R|U|P|WS|WT|RT|UN)$")
        for a in equity_assets:
            sym = a["symbol"]
            name = (a.get("name") or "").lower()
            if tradable_only and not a["tradable"]:
                continue
            if any(c in sym for c in [".", "/", " ", "+"]):
                continue
            if not re.match(r"^[A-Z]{1,5}$", sym) and sym not in etfs:
                continue
            if len(sym) >= 3 and bad_suffix_re.search(sym) and sym not in etfs:
                if any(t in name for t in bad_name_terms) or len(sym) >= 4:
                    continue
            if any(term in name for term in bad_name_terms):
                continue
            if sym not in etfs and not a.get("marginable", True):
                continue
            if len(sym) > 5 and sym not in etfs:
                continue
            exch = a.get("exchange")
            if exchanges and exch and exch not in exchanges:
                continue
            if sym in equities:
                continue
            equities.append(sym)
            if sym not in etfs:
                stocks.append(sym)

    if max_symbols and len(equities) > max_symbols:
        remaining = max_symbols - len(etfs)
        stocks_sorted = sorted(set(stocks))
        equities = etfs + stocks_sorted[:max(0, remaining)]
        stocks = stocks_sorted[:max(0, remaining)]

    equities_sorted = sorted(set(equities))
    universe = {
        "equities": equities_sorted,
        "etfs": sorted(set(etfs)),
        "stocks": sorted([s for s in equities_sorted if s not in etfs]),
        "all": equities_sorted,
        "meta": {
            "count_equities": len(equities_sorted),
            "count_etfs": len(etfs),
            "count_stocks": len([s for s in equities_sorted if s not in etfs]),
            "source": "alpaca /v2/assets",
            "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    }

    UNIVERSSE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    with open(UNIVERSSE_CACHE, "w") as f:
        json.dump(universe, f, indent=2)

    return universe


def get_universe(tier: str = "allowlist", max_symbols: Optional[int] = None) -> List[str]:
    if tier == "etf":
        return ETF_SYMBOLS.copy()
    if tier == "allowlist":
        return get_allowlist_symbols()

    u = build_universe(
        include_etfs=True,
        include_stocks=True,
        max_symbols=max_symbols,
        use_cache=True,
    )
    if tier == "etf_plus":
        return u["etfs"] + sorted(u["stocks"])[:100]
    if tier == "sp500":
        return u["etfs"] + sorted(u["stocks"])[:500]
    return [s for s in u.get("equities", u.get("all", [])) if is_equity(s)]


def is_equity_symbol(symbol: str) -> bool:
    return is_equity(symbol)


EQUITY_SECTOR_MAP: Dict[str, str] = {
    "KLAC": "SEMI_TECH", "LRCX": "SEMI_TECH", "AMAT": "SEMI_TECH", "ASML": "SEMI_TECH",
    "NVDA": "SEMI_TECH", "AMD": "SEMI_TECH", "INTC": "SEMI_TECH", "TSM": "SEMI_TECH",
    "AVGO": "SEMI_TECH", "TXN": "SEMI_TECH", "QCOM": "SEMI_TECH", "SMCI": "SEMI_TECH",
    "AAPL": "SEMI_TECH", "MSFT": "SEMI_TECH", "ORCL": "SEMI_TECH", "CRM": "SEMI_TECH",
    "ADBE": "SEMI_TECH", "ACN": "SEMI_TECH", "NOW": "SEMI_TECH", "PANW": "SEMI_TECH",
    "CRWD": "SEMI_TECH", "ADI": "SEMI_TECH", "MU": "SEMI_TECH",
    "SMH": "SEMI_TECH", "SOXX": "SEMI_TECH", "XLK": "SEMI_TECH", "QQQ": "SEMI_TECH",
    "JPM": "FIN", "BAC": "FIN", "GS": "FIN", "MS": "FIN", "C": "FIN", "SCHW": "FIN",
    "V": "FIN", "MA": "FIN", "BLK": "FIN", "AXP": "FIN", "KRE": "FIN", "KBE": "FIN", "XLF": "FIN",
    "XLE": "NRG", "XOP": "NRG", "OIH": "NRG", "USO": "NRG", "CVX": "NRG", "XOM": "NRG",
    "COP": "NRG", "EOG": "NRG", "SLB": "NRG",
    "XLV": "HLTH", "XBI": "HLTH", "IBB": "HLTH", "HUM": "HLTH", "UNH": "HLTH", "ABBV": "HLTH",
    "JNJ": "HLTH", "LLY": "HLTH", "MRK": "HLTH", "PFE": "HLTH", "TMO": "HLTH", "ABT": "HLTH", "DHR": "HLTH",
    "XLB": "IND", "XLI": "IND", "IYT": "IND", "XME": "IND", "HON": "IND", "FDX": "IND",
    "GE": "IND", "CAT": "IND", "CSX": "IND", "LIN": "IND", "DE": "IND", "ETN": "IND",
    "WMT": "CONS", "CMG": "CONS", "SBUX": "CONS", "XLY": "CONS", "XLP": "CONS", "XRT": "CONS",
    "AMZN": "CONS", "TSLA": "CONS", "HD": "CONS", "PG": "CONS", "COST": "CONS", "MCD": "CONS",
    "PEP": "CONS", "KO": "CONS", "NKE": "CONS",
    "META": "COMM", "GOOGL": "COMM", "GOOG": "COMM", "NFLX": "COMM", "DIS": "COMM",
    "CMCSA": "COMM", "VZ": "COMM", "XLC": "COMM",
    "XLU": "UTIL_REIT", "XLRE": "UTIL_REIT", "IYR": "UTIL_REIT", "SPG": "UTIL_REIT", "PLD": "UTIL_REIT", "NEE": "UTIL_REIT",
}


def get_symbol_sector(symbol: str) -> Optional[str]:
    return EQUITY_SECTOR_MAP.get(str(symbol).upper().strip())
