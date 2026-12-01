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

    # First position snapshot establishes a true startup baseline.
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.0, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()
    assert keeper._inventory.position == pytest.approx(0.0)

    # A later position snapshot includes a fill before its WS event arrives.
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=1.0, equity=1000.0, margin_available=1000.0),
    }
    await keeper._on_snapshot({"ts": t0 + 1.0, "mid": 110.0})
    await keeper._tick()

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


@pytest.mark.asyncio
async def test_startup_adoption_basis_survives_later_real_fill():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    t0 = time.time()
    await keeper._on_snapshot({"ts": t0, "mid": 100.0})
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=1.0, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()

    await keeper._on_snapshot({"ts": t0 + 1.0, "mid": 110.0})
    await keeper._on_fill({
        "ts": t0 + 1.0, "side": "buy", "price": 110.0, "size": 0.1, "fee": 0.0,
        "fill_id": "new-buy",
    })

    assert keeper._pnl.position == pytest.approx(1.1)
    assert keeper.pnl_explain().total_pnl == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_snapshot_ahead_fill_does_not_replay_funding_while_absorbing():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0, funding_interval_s=3600.0)
    client = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": 1000.0, "mid": 100.0})
    for ts in range(1000, 2001):
        keeper._accrue_funding(float(ts), 0.001, 100.0)

    class NoFundingRescan(list):
        def __iter__(self):
            raise AssertionError("fill reconciliation must not iterate funding cash flows")

    keeper._pnl.cash_flows = NoFundingRescan(keeper._pnl.cash_flows)

    await keeper._on_snapshot({"ts": 2001.0, "mid": 100.0})
    keeper._position_snapshot_seen = True  # model a runtime position snapshot
    keeper._reconcile_pnl_position(10.0)
    await keeper._on_fill({
        "ts": 1999.0, "side": "buy", "price": 100.0, "size": 10.0, "fee": 0.0,
        "fill_id": "snapshot-ahead-buy",
    })

    assert keeper._pnl.position == pytest.approx(10.0)
    assert keeper._pnl.explain(include_events=False).funding_pnl == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_startup_adoption_is_not_absorbed_when_opms_fill_clock_is_behind_market_clock():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": 100_000.0, "mid": 100.0})
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=1.0, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()

    await keeper._on_snapshot({"ts": 100_001.0, "mid": 110.0})
    await keeper._on_fill({
        "ts": 96_401.0, "side": "buy", "price": 110.0, "size": 0.1, "fee": 0.0,
        "fill_id": "cet-utc-buy",
    })

    assert keeper._pnl.position == pytest.approx(1.1)
    assert keeper.pnl_explain().total_pnl == pytest.approx(10.0)


@pytest.mark.asyncio
async def test_delayed_fill_is_absorbed_after_snapshot_even_when_opms_clock_is_ahead():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    keeper = Keeper(AsyncMock(), cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": 3000.0, "mid": 100.0})
    keeper._position_snapshot_seen = True  # this is a runtime reconcile, not startup adoption
    await keeper._on_snapshot({"ts": 3001.0, "mid": 100.0})
    keeper._reconcile_pnl_position(1.0)

    await keeper._on_snapshot({"ts": 3002.0, "mid": 101.0})
    await keeper._on_fill({
        "ts": 3003.0, "side": "buy", "price": 100.0, "size": 1.0, "fee": 0.0,
        "fill_id": "delayed-after-snapshot",
    })

    assert keeper._pnl.position == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_absorbed_fill_fee_is_added_once_and_existing_fee_is_preserved():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": 2000.0, "mid": 100.0})
    await keeper._on_fill({
        "ts": 2000.0, "side": "buy", "price": 100.0, "size": 0.1, "fee": 0.25,
        "fill_id": "prior-fee",
    })
    await keeper._on_snapshot({"ts": 2001.0, "mid": 100.0})
    keeper._reconcile_pnl_position(0.6)
    await keeper._on_fill({
        "ts": 2000.5, "side": "buy", "price": 100.0, "size": 0.5, "fee": 0.25,
        "fill_id": "absorbed-fee",
    })

    breakdown = keeper.pnl_explain()
    assert breakdown.position == pytest.approx(0.6)
    assert breakdown.fee_pnl == pytest.approx(-0.5)
    assert sum(fill.fee for fill in breakdown.fills) == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_new_fill_after_ambiguous_adjustment_keeps_authoritative_venue_sizing():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.send_intent = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": 4000.0, "mid": 100.0})

    # A same-side external adjustment creates a reconcile offset whose exact
    # relationship to the next fill cannot be established from the wire.
    keeper._position_snapshot_seen = True
    keeper._reconcile_pnl_position(1.0)
    await keeper._on_snapshot({"ts": 4001.0, "mid": 101.0})
    await keeper._on_fill({
        "ts": 4001.0, "side": "buy", "price": 101.0, "size": 0.25,
        "fee": None, "fill_id": "confirmed-after-ambiguous-adjustment",
    })

    # Until provenance can disambiguate the overlap, keep the confirmed event
    # in the record and size risk from the authoritative venue position.
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=1.25, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()

    assert "confirmed-after-ambiguous-adjustment" in keeper._seen_fill_ids
    assert any(fill.size == pytest.approx(0.25) for fill in keeper._recorded_fills)
    assert keeper._inventory.position == pytest.approx(1.25)


@pytest.mark.asyncio
async def test_genuine_fill_long_after_untracked_reconcile_is_not_absorbed():
    cfg = PerpPairConfig(coin="ETH", max_market_data_age_s=60.0)
    keeper = Keeper(AsyncMock(), cfg, shadow_mode=True)
    t0 = 1_796_000_000.0

    await keeper._on_snapshot({"ts": t0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.0, equity=1e4, margin_available=1e3)})

    await keeper._on_snapshot({"ts": t0 + 60.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.25, equity=1e4, margin_available=1e3)})

    await keeper._on_snapshot({"ts": t0 + 7200.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.25, equity=1e4, margin_available=1e3)})

    await keeper._on_fill({
        "ts": t0 + 7201.0, "side": "buy", "price": 101.0, "size": 0.25, "fee": 0.01, "fill_id": "g1",
    })
    assert keeper._inventory.position == pytest.approx(0.5)
    assert keeper._pnl.position == pytest.approx(0.5)

    await keeper._on_snapshot({"ts": t0 + 7205.0, "mid": 110.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.5, equity=1e4, margin_available=1e3)})
    assert keeper._pnl.explain(include_events=False).total_pnl == pytest.approx(4.74)


@pytest.mark.asyncio
async def test_expired_reconcile_is_retained_when_later_reconcile_absorbs():
    cfg = PerpPairConfig(coin="ETH", max_market_data_age_s=60.0)
    keeper = Keeper(AsyncMock(), cfg, shadow_mode=True)
    t0 = 1_796_000_000.0

    await keeper._on_snapshot({"ts": t0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.0, equity=1e4, margin_available=1e3)})

    await keeper._on_snapshot({"ts": t0 + 60.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.25, equity=1e4, margin_available=1e3)})

    await keeper._on_snapshot({"ts": t0 + 7200.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=0.75, equity=1e4, margin_available=1e3)})

    await keeper._on_fill({
        "ts": t0 + 7199.5, "side": "buy", "price": 100.0, "size": 0.5, "fee": 0.0, "fill_id": "delayed-2",
    })
    assert keeper._pnl.position == pytest.approx(0.75)
    assert keeper._inventory.position == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_startup_race_non_baseline_offset_expires_after_ttl():
    cfg = PerpPairConfig(coin="ETH", max_market_data_age_s=60.0)
    keeper = Keeper(AsyncMock(), cfg, shadow_mode=True)
    t0 = 1_796_000_000.0

    await keeper._on_snapshot({"ts": t0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=1.0, equity=1e4, margin_available=1e3)})
    await keeper._on_fill({
        "ts": t0 + 0.5, "side": "buy", "price": 100.0, "size": 1.0, "fee": 0.0, "fill_id": "pre",
    })
    await keeper._on_snapshot({"ts": t0 + 5.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=1.0, equity=1e4, margin_available=1e3)})

    await keeper._on_snapshot({"ts": t0 + 7200.0, "mid": 100.0})
    keeper._apply_positions({"ETH": Position(coin="ETH", position=1.0, equity=1e4, margin_available=1e3)})
    await keeper._on_fill({
        "ts": t0 + 7201.0, "side": "sell", "price": 100.0, "size": 0.5, "fee": 0.0, "fill_id": "genuine-sell",
    })
    assert keeper._inventory.position == pytest.approx(0.5)
    assert keeper._pnl.position == pytest.approx(0.5)
