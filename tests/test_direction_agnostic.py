"""Tests for direction-agnostic (long + short) validation and risk gating."""

import pandas as pd
import pytest

from price.risk_limits import RiskLimits, check_entry
from price.validation import apply_transaction_cost, direction_adjusted_returns


class TestDirectionAdjustedReturns:
    @pytest.fixture()
    def returns(self):
        return pd.Series([0.01, -0.02, 0.005, -0.01])

    def test_long_matches_apply_transaction_cost(self, returns):
        expected = apply_transaction_cost(returns, cost_bps=1.0, round_trip=True)
        got = direction_adjusted_returns(returns, side="long", cost_bps=1.0)
        pd.testing.assert_series_equal(got, expected, check_names=False)

    def test_short_negates_returns(self, returns):
        got = direction_adjusted_returns(returns, side="short", cost_bps=0.0)
        pd.testing.assert_series_equal(got, -returns, check_names=False)

    def test_short_adds_borrow_cost(self, returns):
        base = direction_adjusted_returns(returns, side="short", cost_bps=1.0, short_cost_bps=0.0)
        with_borrow = direction_adjusted_returns(returns, side="short", cost_bps=1.0, short_cost_bps=5.0)
        drag = (5.0 / 10000.0) * 2.0
        pd.testing.assert_series_equal(with_borrow, base - drag, check_names=False, atol=1e-12)

    def test_long_ignores_short_cost_bps(self, returns):
        without = direction_adjusted_returns(returns, side="long", cost_bps=1.0, short_cost_bps=0.0)
        with_borrow = direction_adjusted_returns(returns, side="long", cost_bps=1.0, short_cost_bps=10.0)
        pd.testing.assert_series_equal(without, with_borrow, check_names=False)

    def test_promotable_short_has_positive_mean(self):
        raw = pd.Series([-0.02, -0.01, -0.015, 0.005])
        assert raw.mean() < 0
        adj = direction_adjusted_returns(raw, side="short", cost_bps=0.0)
        assert adj.mean() > 0


class TestAllowShortsRiskGate:
    def _base_limits(self, **kwargs):
        return RiskLimits(
            max_notional_per_position=10000,
            max_open_positions=5,
            max_daily_realized_loss=1000,
            per_symbol_cooldown_seconds=0,
            **kwargs,
        )

    def test_short_blocked_by_default(self):
        limits = self._base_limits()
        assert limits.allow_shorts is False
        result = check_entry(
            symbol="SPY", qty=10, price=100.0,
            limits=limits, open_positions=[], today_realized_pnl=0.0,
            side="short",
        )
        assert not result.allowed
        assert any("shorts not enabled" in r for r in result.reasons)

    def test_short_allowed_when_enabled(self):
        limits = self._base_limits(allow_shorts=True)
        result = check_entry(
            symbol="SPY", qty=10, price=100.0,
            limits=limits, open_positions=[], today_realized_pnl=0.0,
            side="short",
        )
        assert result.allowed

    def test_long_unaffected_by_allow_shorts_false(self):
        limits = self._base_limits(allow_shorts=False)
        result = check_entry(
            symbol="SPY", qty=10, price=100.0,
            limits=limits, open_positions=[], today_realized_pnl=0.0,
            side="long",
        )
        assert result.allowed

    def test_side_in_details(self):
        limits = self._base_limits()
        result = check_entry(
            symbol="SPY", qty=10, price=100.0,
            limits=limits, open_positions=[], today_realized_pnl=0.0,
            side="short",
        )
        assert result.details["side"] == "short"


class TestBackwardCompatibility:
    def test_direction_adjusted_returns_default_is_long(self):
        r = pd.Series([0.01, -0.02])
        default = direction_adjusted_returns(r, cost_bps=1.0)
        explicit_long = direction_adjusted_returns(r, side="long", cost_bps=1.0)
        pd.testing.assert_series_equal(default, explicit_long, check_names=False)

    def test_check_entry_default_side_is_long(self):
        limits = RiskLimits(
            max_notional_per_position=10000,
            max_open_positions=5,
            max_daily_realized_loss=1000,
            per_symbol_cooldown_seconds=0,
            allow_shorts=False,
        )
        result = check_entry(
            symbol="SPY", qty=10, price=100.0,
            limits=limits, open_positions=[], today_realized_pnl=0.0,
        )
        assert result.allowed

    def test_risk_limits_to_dict_includes_allow_shorts(self):
        limits = RiskLimits()
        d = limits.to_dict()
        assert "allow_shorts" in d
        assert d["allow_shorts"] is False
