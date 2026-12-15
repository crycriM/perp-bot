"""Tests for scripts/basket_config.py single-account flat ETH/SOL topology (P3)."""

import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from basket_config import get_single_account_configs
from mm_core.risk_policy import Decision
from perp_bot.keeper import build_intent
from perp_bot.topology import validate_account_topology


def test_single_account_configs_topology_and_hardened_params():
    configs = get_single_account_configs()
    assert validate_account_topology(configs) == configs

    by_coin = {cfg.coin: cfg for cfg in configs}
    assert set(by_coin) == {"ETH", "SOL"}

    eth = by_coin["ETH"]
    assert eth.account_id == "e2_mm1"
    assert eth.exchange == "hyperliquid"
    assert eth.target_inventory == 0.0
    assert eth.quote_size == pytest.approx(0.015)
    assert eth.size_step == pytest.approx(0.0001)
    assert eth.min_quote_notional == pytest.approx(10.0)
    assert eth.caps.max_position == pytest.approx(0.1)
    assert eth.caps.critical_position == pytest.approx(0.15)
    assert eth.leverage == 6
    assert eth.pricing_model == "fixed"
    assert eth.fixed_half_spread_bps == pytest.approx(8.0)
    assert eth.maker_fee_bps == pytest.approx(1.5)
    assert eth.min_edge_bps == pytest.approx(2.0)
    assert eth.price_tick == pytest.approx(0.1)
    assert eth.max_market_data_age_s == pytest.approx(15.0)

    sol = by_coin["SOL"]
    assert sol.account_id == "e2_mm1"
    assert sol.exchange == "hyperliquid"
    assert sol.target_inventory == 0.0
    assert sol.quote_size == pytest.approx(0.3)
    assert sol.size_step == pytest.approx(0.01)
    assert sol.min_quote_notional == pytest.approx(10.0)
    assert sol.caps.max_position == pytest.approx(1.5)
    assert sol.caps.critical_position == pytest.approx(3.0)
    assert sol.leverage == 6
    assert sol.pricing_model == "fixed"
    assert sol.fixed_half_spread_bps == pytest.approx(8.0)
    assert sol.maker_fee_bps == pytest.approx(1.5)
    assert sol.min_edge_bps == pytest.approx(2.0)
    assert sol.price_tick == pytest.approx(0.001)
    assert sol.max_market_data_age_s == pytest.approx(15.0)


@pytest.mark.parametrize("coin,mid", [("ETH", 1410.0), ("SOL", 56.30)])
@pytest.mark.parametrize("decision", [Decision.QUOTE, Decision.WIDEN])
def test_single_account_configs_quote_and_widen_above_min_notional(coin, mid, decision):
    by_coin = {cfg.coin: cfg for cfg in get_single_account_configs("e2_mm1")}
    cfg = by_coin[coin]
    hist = [(0.0, mid), (5.0, mid * 1.0002), (10.0, mid * 0.9998)]

    intent = build_intent(cfg, decision, "passive", mid, 0.0, hist, cfg.caps.max_position)
    assert intent is not None
    assert intent.quote is not None

    # Prices must sit tightly inside Hyperliquid's oracle band (not 50%+ legacy candle spreads)
    # and round outward onto the venue tick grid.
    expected_bps = cfg.fixed_half_spread_bps * (cfg.widen_factor if decision == Decision.WIDEN else 1.0)
    bid_bps = (mid - intent.quote.bid_price) / mid * 1e4
    ask_bps = (intent.quote.ask_price - mid) / mid * 1e4
    assert expected_bps - 1.0 <= bid_bps <= expected_bps + 2.0
    assert expected_bps - 1.0 <= ask_bps <= expected_bps + 2.0
    for px in (intent.quote.bid_price, intent.quote.ask_price):
        ticks = px / cfg.price_tick
        assert ticks == pytest.approx(round(ticks), abs=1e-9)

    for side_size in (intent.quote.bid_size, intent.quote.ask_size):
        steps = side_size / cfg.size_step
        assert steps == pytest.approx(round(steps), abs=1e-9)
        assert side_size * mid >= 10.0
