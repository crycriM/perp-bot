"""Regression tests for Audit #10: snapshot-ahead and duplicate fill accounting."""

import time
from unittest.mock import AsyncMock

import pytest

from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper
from perp_bot.opms_client import Position


@pytest.mark.asyncio
async def test_snapshot_ahead_of_fill_does_not_inflate_turnover_pnl_or_inventory():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.send_intent = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)

    t0 = time.time()
    await keeper._on_snapshot({"ts": t0, "mid": 110.0})

    # Snapshot arrives BEFORE the fill event
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=1.0, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()
    assert keeper._inventory.position == pytest.approx(1.0)

    # Now the delayed fill arrives: buy 1.0 @ 100.0
    await keeper._on_fill({
        "ts": t0 - 1.0, "side": "buy", "price": 100.0, "size": 1.0, "fee": 0.0, "fill_id": "f1",
    })
    assert keeper._inventory.position == pytest.approx(1.0)

    # Mid moves to 120 and second reconcile runs
    await keeper._on_snapshot({"ts": t0 + 1.0, "mid": 120.0})
    await keeper._tick()

    b = keeper.pnl_explain()
    assert keeper._inventory.position == pytest.approx(1.0)
    assert keeper._pnl.position == pytest.approx(1.0)
    assert b.realized_pnl == pytest.approx(0.0)
    assert b.unrealized_pnl == pytest.approx(20.0)
    assert b.total_pnl == pytest.approx(20.0)
    assert sum(f.price * f.size for f in b.fills) == pytest.approx(100.0)


@pytest.mark.asyncio
async def test_duplicate_fill_id_is_ignored():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    t0 = time.time()
    await keeper._on_snapshot({"ts": t0, "mid": 100.0})

    fill = {"ts": t0, "side": "buy", "price": 100.0, "size": 1.0, "fee": 0.0, "fill_id": "dup-1"}
    await keeper._on_fill(fill)
    await keeper._on_fill(fill)

    assert keeper._inventory.position == pytest.approx(1.0)
    assert keeper._pnl.position == pytest.approx(1.0)
    assert len(keeper.pnl_explain().fills) == 1
