import json
import os
import re
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*args, **kwargs):
        return False

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent.parent
DATA_DIR = BASE_DIR / "localdata"
WAREHOUSE_DIR = DATA_DIR / "warehouse"
ALLOWLIST_CACHE_PATH = DATA_DIR / "explicit_allowlist.json"
SYMBOL_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,14}(/[A-Z0-9][A-Z0-9.\-]{0,14})?$")

DATA_DIR.mkdir(parents=True, exist_ok=True)
WAREHOUSE_DIR.mkdir(parents=True, exist_ok=True)

ALPACA_API_KEY = os.getenv("ALPACA_API_KEY")
ALPACA_SECRET_KEY = os.getenv("ALPACA_SECRET_KEY")
TIINGO_API_KEY = os.getenv("TIINGO_API_KEY")

UNIVERSE_TIER = os.getenv("UNIVERSE_TIER", "allowlist")

EXPLICIT_ALLOWLIST = [
    "SPY", "QQQ", "IWM", "DIA", "XLK", "XLF", "XLE", "GLD", "TLT", "USO",
    "AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "GOOG", "TSLA", "AVGO",
    "JPM", "UNH", "V", "MA", "HD", "PG", "COST", "XOM", "JNJ", "LLY", "ABBV",
    "BAC", "WFC", "GS", "MS", "BLK", "AXP", "SCHW", "C",
    "MRK", "PFE", "TMO", "ABT", "DHR", "AMGN", "GILD", "VRTX", "REGN", "ZTS",
    "CAT", "GE", "HON", "UNP", "RTX", "LMT", "MM", "BA", "GD", "NOC", "UPS",
    "FDX", "CSX", "NSC", "AMD", "INTC", "QCOM", "TXN", "ADI", "AMAT", "LRCX",
    "MU", "KLAC", "MPWR", "ORCL", "CRM", "ADBE", "INTU", "NOW", "SNPS", "CDNS",
    "ADSK", "PANW", "FTNT", "CRWD", "ZS", "MCD", "NKE", "LOW", "TJX", "SBUX",
    "DG", "DLTR", "KO", "PEP", "WMT", "PM", "MDLZ", "STZ", "KMB", "GIS", "KHC",
    "CVX", "EOG", "COP", "SLB", "MPC", "PSX", "VLO", "OXY", "HAL",
    "LIN", "APD", "SHW", "FCX", "NEM", "DOW", "DD", "PPG", "ALB", "CTVA", "FMC",
    "NEE", "DUK", "SO", "D", "AEP", "EXC", "XEL", "ED", "AWK", "WEC", "EIX",
    "AMT", "PLD", "CCI", "EQIX", "PSA", "SPG", "AVB", "EQR", "WELL", "VTR",
    "NFLX", "DIS", "CMCSA", "T", "VZ", "TMUS", "PYPL", "ICE", "CME",
    "PGR", "CB", "MMC", "AON", "AFL", "MET", "TRV", "ALL",
    "DE", "MTD", "ITW", "EMR", "ROK", "PH", "ISRG", "SYK", "MDT", "BSX", "HUM",
    "TGT", "ROST", "BBY", "UAL", "DAL", "AAL", "HII", "LHX",
    "ADP", "PAYX", "CPRT", "FICO", "CTAS", "CBOE", "BKNG", "MAR", "HLT", "MGM",
    "WYNN", "LVS", "WMB", "KMI", "ET", "EPD", "TRGP", "OKE",
    "GOLD", "AEM", "FNV", "WPM", "SPGI",
]

UNIVERSE_MAX_SYMBOLS = os.getenv("UNIVERSE_MAX_SYMBOLS")
try:
    UNIVERSE_MAX_SYMBOLS = int(UNIVERSE_MAX_SYMBOLS) if UNIVERSE_MAX_SYMBOLS else None
except (ValueError, TypeError):
    UNIVERSE_MAX_SYMBOLS = None

ETF_SYMBOLS = [
    "SPY", "QQQ", "IWM", "DIA", "GLD",
    "IEF", "TLT", "USO", "XLK", "XLF",
    "XLE", "XLI", "XLV", "XLY", "XLP",
    "XLU", "XLRE", "XLC", "XME", "XOP",
    "XRT", "SMH", "SOXX", "IYT", "IYR",
    "IBB", "XBI", "KRE", "KBE",
]


def is_futures(symbol: str) -> bool:
    """Syntactic guard for canonical FUT/* identifiers (kept so execution/warehouse guards fail closed)."""
    return str(symbol or "").strip().upper().startswith("FUT/")


def is_crypto(symbol: str) -> bool:
    """Syntactic guard for BASE/QUOTE pair identifiers (kept so execution/warehouse guards fail closed)."""
    s = str(symbol or "").strip().upper()
    return "/" in s and not s.startswith("FUT/")


def is_equity(symbol: str) -> bool:
    return not is_crypto(symbol) and not is_futures(symbol)


def _coerce_symbol_list(value) -> list:
    if not isinstance(value, list):
        return []
    out = []
    for s in value:
        symbol = str(s).strip().upper()
        if not symbol:
            continue
        if not SYMBOL_PATTERN.fullmatch(symbol):
            raise ValueError(f"Invalid symbol in generated allowlist: {symbol!r}")
        if is_equity(symbol):
            out.append(symbol)
    return out


def _load_generated_allowlist() -> dict:
    if not ALLOWLIST_CACHE_PATH.exists():
        return {}
    try:
        with open(ALLOWLIST_CACHE_PATH) as f:
            payload = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}

    if isinstance(payload, list):
        return {"equities": _coerce_symbol_list(payload)}
    if not isinstance(payload, dict):
        return {}

    return {
        "equities": _coerce_symbol_list(payload.get("equities", [])),
        "all": _coerce_symbol_list(payload.get("all", [])),
    }


def get_allowlist_symbols() -> list:
    generated = _load_generated_allowlist()
    if generated:
        combined = generated.get("all", []) + generated.get("equities", [])
        if combined:
            return sorted(set(combined))
    return sorted(set(EXPLICIT_ALLOWLIST))


def _load_universe_symbols():
    try:
        cache_path = DATA_DIR / "universe_cache.json"
        if cache_path.exists():
            with open(cache_path) as f:
                u = json.load(f)
                if UNIVERSE_TIER == "etf":
                    return ETF_SYMBOLS
                if UNIVERSE_TIER == "allowlist":
                    return get_allowlist_symbols()
                syms = [s for s in u.get("equities", u.get("all", ETF_SYMBOLS)) if is_equity(s)]
                if UNIVERSE_MAX_SYMBOLS:
                    return syms[:UNIVERSE_MAX_SYMBOLS]
                return syms
    except Exception:
        pass
    if UNIVERSE_TIER == "etf":
        return ETF_SYMBOLS
    if UNIVERSE_TIER == "allowlist":
        return get_allowlist_symbols()
    return sorted(set(EXPLICIT_ALLOWLIST))


SYMBOLS = _load_universe_symbols()

TIMEFRAMES = ["15m", "1h", "1d"]

PRIMARY_SOURCES = {
    "15m": "alpaca",
    "1h": "yfinance",
    "1d": "yfinance",
}

ALPACA_RATE_LIMIT = 200
CHUNKS_DAYS = 90
