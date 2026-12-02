"""Regression tests for Audit #2 (price/time provenance) and Audit #3 (startup equity admission)."""

import time
from unittest.mock import AsyncMock

import pytest

from mm_core.risk_policy import Decision
from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper
from perp_bot.opms_client import Position


@pytest.mark.asyncio
async def test_keeper_uses_latest_mid_after_rest_await():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    cfg.risk.regime_stop = False
    cfg.fixed_half_spread_bps = 20.0
    client = AsyncMock()
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    now = time.time()
    await keeper._on_snapshot({"ts": now, "mid": 100.0})

    async def _slow_positions():
        # Newer mid arrives while REST get_positions is in flight
        await keeper._on_snapshot({"ts": now + 0.5, "mid": 105.0})
        return {"BTC": Position(coin="BTC", position=0.0, equity=1000.0, margin_available=1000.0)}

    client.get_positions.side_effect = _slow_positions

    await keeper._tick()

    assert client.send_intent.await_count == 1
    intent = client.send_intent.call_args[0][0]
    assert intent.quote is not None
    import math
    assert math.sqrt(intent.quote.bid_price * intent.quote.ask_price) == pytest.approx(105.0, abs=0.5)


@pytest.mark.asyncio
async def test_keeper_rejects_stale_source_timestamp_even_when_just_received():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=10.0)
    cfg.risk.regime_stop = False
    client = AsyncMock()
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.0, equity=1000.0, margin_available=1000.0),
    }
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": time.time() - 3600.0, "mid": 100.0})

    await keeper._tick()

    assert keeper._last_decision == Decision.STOP_QUOTING


@pytest.mark.asyncio
@pytest.mark.parametrize("regime_stop", [True, False])
@pytest.mark.parametrize("equity", [0.0, -5.0])
async def test_keeper_fails_closed_on_nonpositive_startup_equity(regime_stop, equity):
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    cfg.risk.regime_stop = regime_stop
    client = AsyncMock()
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.1, equity=equity, margin_available=0.0),
    }
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": time.time(), "mid": 100.0})

    await keeper._tick()

    assert keeper._last_decision == Decision.STOP_QUOTING
    if client.send_intent.await_count:
        intent = client.send_intent.call_args[0][0]
        assert intent.quote is None
        assert intent.target_inventory == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_keeper_preserves_emergency_exit_after_confirmed_positive_peak_loss():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    now = time.time()
    await keeper._on_snapshot({"ts": now, "mid": 100.0})

    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.1, equity=1000.0, margin_available=1000.0),
    }
    await keeper._tick()

    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.1, equity=0.0, margin_available=0.0),
    }
    await keeper._tick()

    assert keeper._last_decision == Decision.EMERGENCY_EXIT


@pytest.mark.asyncio
async def test_keeper_suppresses_identical_failed_emergency_for_unchanged_position():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.send_intent = AsyncMock(return_value={"status": "failed"})
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.006, equity=1000.0, margin_available=1000.0),
    }
    keeper = Keeper(client, cfg, shadow_mode=False)
    keeper._risk.evaluate = lambda **_kwargs: (Decision.EMERGENCY_EXIT, "emergency")
    await keeper._on_snapshot({"ts": time.time(), "mid": 100.0})

    await keeper._tick()
    await keeper._tick()

    assert client.send_intent.await_count == 1

    # A changed authoritative position is a new actionable request.
    client.get_positions.return_value["BTC"].position = 0.007
    await keeper._tick()
    assert client.send_intent.await_count == 2


@pytest.mark.asyncio
async def test_failed_emergency_retries_after_cooldown_and_recovers(monkeypatch):
    import perp_bot.keeper as keeper_module

    class Clock:
        wall = time.time()
        mono = time.monotonic()

        def time(self):
            return self.wall

        def monotonic(self):
            return self.mono

    clock = Clock()
    monkeypatch.setattr(keeper_module, "time", clock)
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    # This is the StrategyResponse.error_message shape passed through OPMS
    # /intents; notional depends on price and may become executable later.
    client.send_intent = AsyncMock(side_effect=[
        {"status": "failed", "error_message": "Order notional 8.91 below minimum 10"},
        {"status": "accepted"},
    ])
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.006, equity=1000.0, margin_available=1000.0),
    }
    keeper = Keeper(client, cfg, shadow_mode=False)
    keeper._risk.evaluate = lambda **_kwargs: (Decision.EMERGENCY_EXIT, "emergency")
    await keeper._on_snapshot({"ts": clock.wall, "mid": 100.0})

    await keeper._tick()
    await keeper._tick()
    assert client.send_intent.await_count == 1

    clock.wall += 31.0
    clock.mono += 31.0
    await keeper._tick()

    assert client.send_intent.await_count == 2


@pytest.mark.asyncio
async def test_explicit_minimum_rejection_waits_for_position_change(monkeypatch):
    import perp_bot.keeper as keeper_module

    class Clock:
        wall = time.time()
        mono = time.monotonic()

        def time(self):
            return self.wall

        def monotonic(self):
            return self.mono

    clock = Clock()
    monkeypatch.setattr(keeper_module, "time", clock)
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.send_intent = AsyncMock(return_value={
        "status": "failed", "error_message": "Order size 0.0000 below minimum 0.0001",
    })
    position = Position(coin="BTC", position=0.006, equity=1000.0, margin_available=1000.0)
    client.get_positions.return_value = {"BTC": position}
    keeper = Keeper(client, cfg, shadow_mode=False)
    keeper._risk.evaluate = lambda **_kwargs: (Decision.EMERGENCY_EXIT, "emergency")
    await keeper._on_snapshot({"ts": clock.wall, "mid": 100.0})

    await keeper._tick()
    clock.wall += 600.0
    clock.mono += 600.0
    await keeper._tick()
    assert client.send_intent.await_count == 1

    position.position = 0.007
    await keeper._tick()
    assert client.send_intent.await_count == 2
