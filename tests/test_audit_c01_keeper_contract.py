"""Regression tests for Audit #1: Keeper & OpmsClient flat vs missing/absent account contract."""

from unittest.mock import AsyncMock, MagicMock
import time

import pytest

from mm_core.risk_policy import Decision
from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper
from perp_bot.opms_client import OpmsClient, Position


def _json_resp(payload: dict, status: int = 200):
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=payload)
    cm = AsyncMock()
    cm.__aenter__.return_value = resp
    cm.__aexit__.return_value = None
    return cm


@pytest.mark.asyncio
async def test_opms_client_raises_on_account_not_found_404():
    client = OpmsClient("http://opms", "ws://opms", "hyperliquid", "BTC", PerpPairConfig(coin="BTC"), account_id="ghost")
    mock_session = MagicMock()
    mock_session.closed = False
    mock_session.get = lambda url: _json_resp({"detail": "Account not found: hyperliquid/ghost"}, status=404)
    client._session = mock_session

    with pytest.raises(RuntimeError, match="404"):
        await client.get_positions()


@pytest.mark.asyncio
async def test_keeper_missing_position_does_not_fabricate_equity_or_emergency_flatten_stale_inventory():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.get_positions.return_value = {}
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    keeper._inventory.position = 0.05  # stale local inventory
    await keeper._on_snapshot({"ts": 1000.0, "mid": 100.0})

    await keeper._tick()

    # Must NOT have fabricated $1 equity or sent an emergency flatten intent
    assert keeper._equity != 1.0
    assert keeper._tick_errors == 1
    assert client.send_intent.await_count == 0


@pytest.mark.asyncio
async def test_keeper_healthy_flat_position_adopts_equity_and_margin_and_clears_stale_inventory():
    cfg = PerpPairConfig(coin="BTC", max_market_data_age_s=60.0)
    client = AsyncMock()
    client.get_positions.return_value = {
        "BTC": Position(coin="BTC", position=0.0, equity=100.0, margin_available=100.0),
    }
    client.send_intent = AsyncMock()

    keeper = Keeper(client, cfg, shadow_mode=False)
    keeper._inventory.position = 0.05  # stale local inventory
    await keeper._on_snapshot({"ts": 1000.0, "mid": 100.0})

    await keeper._tick()

    assert keeper._inventory.position == 0.0
    assert keeper._equity == 100.0
    assert keeper._margin_available == 100.0
    assert keeper._last_decision != Decision.EMERGENCY_EXIT


@pytest.mark.asyncio
async def test_connected_hyperliquid_flat_response_is_adopted_by_keeper():
    cfg = PerpPairConfig(coin="ETH", max_market_data_age_s=60.0)
    client = OpmsClient(
        "http://opms", "ws://opms", "hyperliquid", "ETH", cfg, account_id="main"
    )
    session = MagicMock()
    session.closed = False
    session.get = lambda url: _json_resp(
        {"venue": "hyperliquid", "coin": "ETH", "side": "long", "quantity": "0",
         "entry_price": "0", "unrealized_pnl": "0", "margin_available": "250"}
        if "/positions/" in url else {"equity": "300"}
    )
    client._session = session
    client.send_intent = AsyncMock()
    keeper = Keeper(client, cfg, shadow_mode=False)
    await keeper._on_snapshot({"ts": time.time(), "mid": 3000.0})

    await keeper._tick()

    assert keeper._inventory.position == pytest.approx(0.0)
    assert keeper._equity == pytest.approx(300.0)
    assert keeper._margin_available == pytest.approx(250.0)
    assert keeper._last_decision != Decision.EMERGENCY_EXIT
