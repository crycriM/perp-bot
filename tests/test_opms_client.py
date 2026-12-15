import asyncio

import aiohttp
import pytest
from unittest.mock import AsyncMock, MagicMock

from perp_bot.opms_client import OpmsClient, Position


def make_client():
    return OpmsClient(
        base_url="http://localhost:8080",
        ws_base_url="ws://localhost:8080",
        exchange="hyperliquid",
        coin="BTC",
        pair_config=MagicMock(),
        account_id="default",
    )


def json_response(data, status=200):
    resp = MagicMock()
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    resp.status = status
    resp.json = AsyncMock(return_value=data)
    return resp


@pytest.mark.asyncio
async def test_get_positions_hits_real_endpoints_and_merges_equity():
    client = make_client()

    position_resp = json_response({
        "venue": "hyperliquid", "coin": "BTC-USD", "side": "long",
        "quantity": "1.5", "entry_price": "50000", "unrealized_pnl": "10",
        "margin_available": "750.0",
    })
    equity_resp = json_response({"exchange": "hyperliquid", "account_id": "default", "equity": "1000.0"})

    calls = []
    def fake_get(url):
        calls.append(url)
        return equity_resp if "equity" in url else position_resp

    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = fake_get
    client._session = mock_session

    positions = await client.get_positions()

    assert calls[0] == "http://localhost:8080/api/v1/positions/hyperliquid/BTC-USD?account_id=default"
    assert calls[1] == "http://localhost:8080/api/v1/accounts/hyperliquid/default/equity"
    assert "BTC" in positions
    assert positions["BTC"].position == pytest.approx(1.5)
    assert positions["BTC"].equity == pytest.approx(1000.0)
    assert positions["BTC"].margin_available == pytest.approx(750.0)


@pytest.mark.asyncio
async def test_get_positions_bad_margin_health_fails_closed(caplog):
    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = lambda url: (
        json_response({"equity": "500.0"})
        if "equity" in url else
        json_response({
            "side": "long",
            "quantity": "2.0",
            "entry_price": "1",
            "unrealized_pnl": "0",
            "margin_available": "not-a-number",
        })
    )
    client._session = mock_session

    positions = await client.get_positions()

    assert positions["BTC"].margin_available == 0.0
    assert "failing closed" in caplog.text


@pytest.mark.asyncio
async def test_get_positions_short_side_is_negative():
    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = lambda url: (
        json_response({"exchange": "hyperliquid", "account_id": "default", "equity": "500.0"})
        if "equity" in url else
        json_response({
            "side": "short", "quantity": "2.0", "entry_price": "1",
            "unrealized_pnl": "0", "margin_available": "400.0",
        })
    )
    client._session = mock_session

    positions = await client.get_positions()
    assert positions["BTC"].position == pytest.approx(-2.0)


@pytest.mark.asyncio
async def test_get_positions_flat_on_404():
    """No open position -> flat, not an error."""
    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = lambda url: json_response({}, status=404)
    client._session = mock_session

    positions = await client.get_positions()
    assert positions == {}


@pytest.mark.asyncio
async def test_resnapshot_positions_calls_get_positions():
    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = lambda url: (
        json_response({"equity": "1000.0"}) if "equity" in url else
        json_response({
            "side": "long", "quantity": "0.0", "entry_price": "0",
            "unrealized_pnl": "0", "margin_available": "1000.0",
        })
    )
    client._session = mock_session

    await client.resnapshot_positions()
    assert "BTC" in client._positions


@pytest.mark.asyncio
async def test_send_intent_serializes_exec_intent():
    """send_intent must POST an ExecIntent as a dict to /api/v1/intents
    with a client_id (redelivery must not double-start)."""
    from mm_core.contracts import ExecIntent, QuoteSpec

    client = make_client()

    captured = {}
    resp_mock = json_response({"status": "ok"})

    def fake_post(url, json=None):
        captured["url"] = url
        captured["payload"] = json
        return resp_mock

    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.post = fake_post
    client._session = mock_session

    intent = ExecIntent(
        venue="hl", coin="BTC",
        target_inventory=0.0, current_inventory=2.0,
        quote=QuoteSpec(bid_price=1.0, ask_price=2.0, bid_size=1.0, ask_size=1.0),
        urgency="normal",
    )
    await client.send_intent(intent)

    assert captured["url"].endswith("/api/v1/intents")
    p = captured["payload"]
    assert p["venue"] == "hl" and p["coin"] == "BTC"
    assert p["account_id"] == "default"
    assert p["current_inventory"] == 2.0
    assert p["quote"]["bid_price"] == 1.0
    assert p["client_id"], "client_id must be generated when missing"


@pytest.mark.asyncio
async def test_md_ws_loop_dispatches_market_data_only():
    client = make_client()
    received = []
    async def on_snapshot(data):
        received.append(data)
    client.on_snapshot(on_snapshot)

    msg_data = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_data.json.return_value = {"type": "market_data", "data": {"mid": 100.0, "ts": 1.0}}
    msg_other = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_other.json.return_value = {"type": "something_else", "data": {}}
    msg_close = MagicMock(type=aiohttp.WSMsgType.CLOSED)

    ws_cm = MagicMock()
    ws_cm.__aenter__ = AsyncMock(return_value=_AsyncIter([msg_data, msg_other, msg_close]))
    ws_cm.__aexit__ = AsyncMock(return_value=False)

    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.ws_connect = lambda url: ws_cm
    client._session = mock_session

    task = asyncio.create_task(client._md_ws_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert received == [{"mid": 100.0, "ts": 1.0}]


@pytest.mark.asyncio
async def test_fills_ws_loop_filters_by_symbol_and_account():
    client = make_client()
    received = []

    async def on_fill(data):
        received.append(data)

    client.on_fill(on_fill)

    msg_match = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_match.json.return_value = {
        "type": "fill",
        "data": {
            "coin": "BTC-USD",
            "account_id": "default",
            "ts": 1.0,
            "side": "buy",
            "price": 100.0,
            "size": 0.5,
            "fee": 0.1,
            "fill_id": "order-1:0.5",
        },
    }
    msg_other_account = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_other_account.json.return_value = {
        "type": "fill",
        "data": {
            "coin": "BTC-USD",
            "account_id": "other",
            "ts": 2.0,
            "side": "sell",
            "price": 101.0,
            "size": 0.7,
            "fee": 0.2,
        },
    }
    msg_missing_account = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_missing_account.json.return_value = {
        "type": "fill",
        "data": {
            "coin": "BTC-USD",
            "ts": 3.0,
            "side": "sell",
            "price": 102.0,
            "size": 0.8,
            "fee": 0.3,
        },
    }
    msg_base_symbol = MagicMock(type=aiohttp.WSMsgType.TEXT)
    msg_base_symbol.json.return_value = {
        "type": "fill",
        "data": {
            "coin": "BTC",
            "account_id": "default",
            "ts": 4.0,
            "side": "sell",
            "price": 103.0,
            "size": 0.9,
            "fee": 0.4,
            "fill_id": "order-2:0.9",
        },
    }
    msg_close = MagicMock(type=aiohttp.WSMsgType.CLOSED)

    urls = []
    ws_cm = MagicMock()
    ws_cm.__aenter__ = AsyncMock(
        return_value=_AsyncIter([
            msg_match,
            msg_other_account,
            msg_missing_account,
            msg_base_symbol,
            msg_close,
        ])
    )
    ws_cm.__aexit__ = AsyncMock(return_value=False)

    mock_session = AsyncMock()
    mock_session.closed = False

    def fake_connect(url):
        urls.append(url)
        return ws_cm

    mock_session.ws_connect = fake_connect
    client._session = mock_session

    task = asyncio.create_task(client._fills_ws_loop())
    await asyncio.sleep(0.05)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert urls == ["ws://localhost:8080/ws/fills/hyperliquid?account_id=default"]
    assert received == [{
        "ts": 1.0,
        "side": "buy",
        "price": 100.0,
        "size": 0.5,
        "fee": 0.1,
        "fill_id": "order-1:0.5",
    }, {
        "ts": 4.0,
        "side": "sell",
        "price": 103.0,
        "size": 0.9,
        "fee": 0.4,
        "fill_id": "order-2:0.9",
    }]


class _AsyncIter:
    """Minimal async-iterable stand-in for an aiohttp ClientWebSocketResponse."""
    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


@pytest.mark.asyncio
async def test_send_intent_refuses_invalid_intent_and_http_errors():
    from mm_core.contracts import ExecIntent, QuoteSpec

    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.post = lambda url, json=None: json_response({"detail": "nope"}, status=422)
    client._session = mock_session

    crossed = ExecIntent("hl", "BTC", 0.0, QuoteSpec(2.0, 1.0, 1.0, 1.0))
    with pytest.raises(ValueError, match="quote_crossed"):
        await client.send_intent(crossed)
    ok = ExecIntent("hl", "BTC", 0.0, QuoteSpec(1.0, 2.0, 1.0, 1.0))
    with pytest.raises(RuntimeError, match="422"):
        await client.send_intent(ok)


@pytest.mark.asyncio
async def test_send_intent_raises_typed_409_and_422_errors():
    from mm_core.contracts import ExecIntent, QuoteSpec
    from perp_bot.opms_client import OpmsIntentRejectedError, OpmsUnreconciledError

    ok = ExecIntent("hl", "BTC", 0.0, QuoteSpec(1.0, 2.0, 1.0, 1.0))

    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    client._session = mock_session

    mock_session.post = lambda url, json=None: json_response({"detail": "stop_unconfirmed"}, status=409)
    with pytest.raises(OpmsUnreconciledError, match="409"):
        await client.send_intent(ok)

    mock_session.post = lambda url, json=None: json_response({"detail": "post_only_unsupported"}, status=422)
    with pytest.raises(OpmsIntentRejectedError, match="422"):
        await client.send_intent(ok)

    mock_session.post = lambda url, json=None: json_response({"detail": "server_error"}, status=500)
    with pytest.raises(RuntimeError, match="500") as exc_info:
        await client.send_intent(ok)
    assert not isinstance(exc_info.value, (OpmsUnreconciledError, OpmsIntentRejectedError))


@pytest.mark.asyncio
async def test_get_positions_rejects_unknown_side():
    client = make_client()
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.get = lambda url: (
        json_response({"equity": "500.0"}) if "equity" in url else
        json_response({"side": "LONG", "quantity": "2.0", "margin_available": "400.0"})
    )
    client._session = mock_session
    with pytest.raises(ValueError, match="malformed OPMS position"):
        await client.get_positions()


@pytest.mark.asyncio
async def test_ws_loop_survives_bad_message_and_callback_error():
    client = make_client()
    received = []

    async def on_snapshot(data):
        if data.get("boom"):
            raise RuntimeError("callback bug")
        received.append(data)
    client.on_snapshot(on_snapshot)

    def text(payload):
        m = MagicMock(type=aiohttp.WSMsgType.TEXT)
        m.json.return_value = payload
        return m
    bad_json = MagicMock(type=aiohttp.WSMsgType.TEXT)
    bad_json.json.side_effect = ValueError("not json")
    msgs = [bad_json, text({"type": "market_data", "data": {"boom": 1}}),
            text({"type": "market_data", "data": {"mid": 5.0}}), MagicMock(type=aiohttp.WSMsgType.CLOSED)]

    ws_cm = MagicMock()
    ws_cm.__aenter__ = AsyncMock(return_value=_AsyncIter(msgs))
    ws_cm.__aexit__ = AsyncMock(return_value=False)
    mock_session = AsyncMock()
    mock_session.closed = False
    mock_session.ws_connect = lambda url: ws_cm
    client._session = mock_session

    task = asyncio.create_task(client._md_ws_loop())
    await asyncio.sleep(0.05)
    assert not task.done()  # the loop is alive and past both bad messages
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert received == [{"mid": 5.0}]
