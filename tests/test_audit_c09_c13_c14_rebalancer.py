"""Regression tests for Audit #9 (mixed-leverage capacity guard), #13 (single-snapshot SDK reads), #14 (obsolete calibration helpers)."""

import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import perp_bot.lob_calibration as lob_cal
from perp_bot.config import PerpPairConfig
from perp_bot.rebalancer import BasketRebalancer, RebalanceConfig
from perp_bot.rebalancer_feeds import hl_cycle_providers


@pytest.mark.asyncio
async def test_audit_c09_mixed_leverage_rotation_blocked_when_margin_rises_above_budget():
    # Equity 100; leg A 10x ($120 -> 0); leg B 1x (0 -> $100)
    # Gross drops 120 -> 100, but required margin rises 12 -> 100 against 83.33 budget.
    cfg_a = PerpPairConfig(coin="A", account_id="acct1", leverage=10.0, target_inventory=0.0)
    cfg_b = PerpPairConfig(coin="B", account_id="acct1", leverage=1.0, target_inventory=1.0)
    positions = {"A": (1.2, 100.0), "B": (0.0, 100.0)}
    prices = {"A": 100.0, "B": 100.0}

    async def pos_prov(acct, coin):
        return positions[coin]

    async def price_prov(coin):
        return prices[coin]

    sent = []

    async def send_intent(intent):
        sent.append(intent)
        return {"status": "ok"}

    reb = BasketRebalancer(
        configs=[cfg_a, cfg_b],
        position_provider=pos_prov,
        price_provider=price_prov,
        intent_sender=send_intent,
        cfg=RebalanceConfig(imbalance_pct_threshold=0.05, max_gross_notional_multiple=5.0, reference_leverage=6.0),
    )
    records = await reb.rebalance_cycle()
    assert len(sent) == 0
    assert any(r.trigger == "capacity_guard_skip" for r in records)


@pytest.mark.asyncio
async def test_audit_c13_single_cycle_snapshot_minimizes_sdk_calls():
    info = SimpleNamespace(
        user_state=MagicMock(return_value={
            "assetPositions": [
                {"position": {"coin": "BTC", "szi": "0.1"}},
                {"position": {"coin": "ETH", "szi": "1.0"}},
            ]
        }),
        spot_user_state=MagicMock(return_value={
            "balances": [{"coin": "USDC", "total": "1000.0"}]
        }),
        all_mids=MagicMock(return_value={"BTC": "50000.0", "ETH": "3000.0"}),
    )
    addresses = {"acct1": "0x1", "acct2": "0x2"}
    pos_prov, price_prov, reset_cycle = hl_cycle_providers(info, addresses)

    # Read 4 (account, coin) pairs + 2 coins within one cycle
    for acct in ("acct1", "acct2"):
        for coin in ("BTC", "ETH"):
            await pos_prov(acct, coin)
            await price_prov(coin)

    # Must be 1 user_state + 1 spot_user_state per account (2 each) and 1 all_mids total = 5 calls
    assert info.user_state.call_count == 2
    assert info.spot_user_state.call_count == 2
    assert info.all_mids.call_count == 1

    # Next cycle refreshes
    reset_cycle()
    await price_prov("BTC")
    assert info.all_mids.call_count == 2


def test_audit_c14_obsolete_calibration_helpers_removed():
    assert not hasattr(lob_cal, "candidate_passes")
    assert not hasattr(lob_cal, "rank_candidate")
