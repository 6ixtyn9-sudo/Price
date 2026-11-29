import sys
import types

sys.modules.setdefault("dotenv", types.SimpleNamespace(load_dotenv=lambda *a, **k: None))

from price import universe as u
from price.config import ETF_SYMBOLS, is_crypto, is_equity, is_futures


def test_symbol_shape_guards():
    assert is_crypto("BTC/USD")
    assert not is_crypto("SPY")
    assert is_equity("SPY")
    assert is_equity("CL")
    assert is_equity("ZS")
    assert not is_equity("BTC/USD")
    assert is_futures("FUT/ES")
    assert not is_equity("FUT/ES")


def test_universe_tiers():
    etf = u.get_universe("etf")
    assert set(etf) == set(ETF_SYMBOLS)
    allowlist = u.get_universe("allowlist")
    assert "SPY" in allowlist
    assert all(is_equity(s) for s in allowlist)


def test_is_equity_symbol_helper():
    assert u.is_equity_symbol("AAPL")
    assert not u.is_equity_symbol("BTC/USD")


def test_get_symbol_sector():
    assert u.get_symbol_sector("KLAC") == "SEMI_TECH"
    assert u.get_symbol_sector("LRCX") == "SEMI_TECH"
    assert u.get_symbol_sector("JPM") == "FIN"
    assert u.get_symbol_sector("UNKNOWN_XYZ") is None
