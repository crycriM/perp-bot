"""Tests for the Lighter L2/trades capture harness (synthetic fixtures)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from aiohttp import WSMsgType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from capture_lighter_lob import (
    MarketMux,
    _backfill_covers_gap,
    _book_silence_failure,
    _capture_duration,
    _fetch_gap_trades,
    _fault_verified,
    _ping_kind,
    _retry_schedule,
    _validate_fault_window,
    parse_order_book_message,
    resolve_markets,
    rest_trades_to_events,
    trades_to_events,
)


BOOK_MSG = {
    "channel": "order_book:0",
    "last_updated_at": 1790608177458063,
    "offset": 13394388,
    "order_book": {
        "code": 0,
        "nonce": 26738175516,
        "begin_nonce": 26738175500,
        "asks": [{"price": "2671.37", "size": "4.4516"}],
        "bids": [{"price": "2671.20", "size": "1.2"}],
    },
}


class TestOrderBookParser:
    def test_parses_symbol_and_levels(self):
        parsed = parse_order_book_message(BOOK_MSG)
        assert parsed["coin"] == "ETH"
        assert parsed["ts_ms"] == 1790608177458  # venue µs -> loader-ms
        assert parsed["bids"] == [["2671.20", "1.2"]]
        assert parsed["asks"] == [["2671.37", "4.4516"]]
        # nonce is the global book sequence; offset is a per-gateway-node counter
        assert (parsed["nonce"], parsed["begin_nonce"]) == (26738175516, 26738175500)

    def test_ignores_unknown_channel(self):
        assert parse_order_book_message({"channel": "connected"}) is None


def test_resolve_markets_includes_rwa_symbols_and_normalizes_names():
    assert resolve_markets(("eth", "CRCL", "natgas")) == {
        "ETH": 0,
        "CRCL": 121,
        "NATGAS": 158,
    }


def test_resolve_markets_covers_the_2026_11_12_research_universe():
    # Ids from public orderBookDetails, 2026-11-12 (all status=active, perp).
    assert resolve_markets(("near", "aave", "ena", "avax", "vvv", "hype", "coin", "xau", "qqq")) == {
        "NEAR": 10, "AAVE": 27, "ENA": 29, "AVAX": 9, "VVV": 69,
        "HYPE": 24, "COIN": 109, "XAU": 92, "QQQ": 129,
    }


def test_daily_capture_includes_cross_venue_equity_perps():
    runner = Path(__file__).resolve().parents[1] / "scripts/run_lighter_daily_capture.sh"
    symbols = runner.read_text().split("symbols=(", 1)[1].split(")", 1)[0].split()
    markets = resolve_markets(tuple(symbols))
    assert len(markets) == len(symbols)
    assert markets["NVDA"] == 110
    assert markets["TSLA"] == 112


def test_planned_capture_end_caps_runtime_duration():
    now = 1000.0
    assert _capture_duration(86400.0, planned_end_ts=now + 5.0, now_ts=now) == 5.0
    with pytest.raises(ValueError, match="planned_end_ts"):
        _capture_duration(60.0, planned_end_ts=now - 1.0, now_ts=now)


def test_connected_book_silence_fails_after_calibration_gap_limit():
    assert _book_silence_failure("ETH", 1_000, 6_001) is not None
    assert _book_silence_failure("ETH", 1_000, 6_000) is None


def test_resolve_markets_covers_the_mid_band_extension():
    # 25th-75th volume-percentile crypto, chosen by the user 2026-11-12.
    assert resolve_markets(("ondo", "crv", "ethfi", "zro", "sui", "aero")) == {
        "ONDO": 38, "CRV": 36, "ETHFI": 64, "ZRO": 60, "SUI": 16, "AERO": 65,
    }


def test_retry_requires_sustained_snapshot_and_jitters_even_at_cap(monkeypatch):
    import random

    monkeypatch.setattr(random, "uniform", lambda low, high: low)
    assert _retry_schedule(False, 4, ready_s=30) == (0, 1)
    assert _retry_schedule(False, 4, ready_s=29) == (2, 8)
    assert _retry_schedule(True, 4, ready_s=30) == (0.5, 2)
    assert _retry_schedule(True, 20, ready_s=0) == (10, 20)
    monkeypatch.setattr(random, "uniform", lambda low, high: high)
    assert _retry_schedule(True, 20, ready_s=0) == (20, 20)


def test_rolling_limit_releases_only_expired_slots():
    import capture_lighter_lob as lob

    budget = lob._RollingLimit(90)
    assert budget.acquire(0) == 0
    assert all(budget.acquire(1) == 0 for _ in range(89))
    assert budget.acquire(59) == 1
    assert budget.acquire(60) == 0
    assert budget.acquire(60) == 1


def test_rejected_handshake_preserves_backoff_and_limits_across_markets(tmp_path, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    import aiohttp
    import capture_lighter_lob as lob

    ws = MagicMock()
    ws.__aenter__.return_value = ws
    ws.send_str = AsyncMock()
    ws.receive = AsyncMock(return_value=aiohttp.WSMessage(WSMsgType.CLOSE, 1000, "connection rejected"))
    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", lambda *a, **k: ws)
    monkeypatch.setattr(lob, "_disk_usage_pct", lambda *_: 25)
    monkeypatch.setattr(lob, "MAX_CONNECTS_PER_MINUTE", 5, raising=False)
    retries = []

    def retry(failed, backoff, ready_s=0):
        retries.append((failed, backoff))
        return (0.001 if len(retries) < 6 else 1), backoff * 2

    monkeypatch.setattr(lob, "_retry_schedule", retry)
    asyncio.run(lob.capture({"BTC": 1, "ETH": 0}, 0.25, tmp_path / "out"))
    assert retries == [(True, 1)] * 4 + [(True, 2)]
    assert ws.send_str.await_count == 10


def test_recognizes_application_and_websocket_pings():
    assert _ping_kind(WSMsgType.TEXT, {"type": "ping"}) == "application"
    assert _ping_kind(WSMsgType.PING, None) == "websocket"
    assert _ping_kind(WSMsgType.TEXT, {"type": "update/order_book"}) is None


def test_backfill_must_reach_past_gap_start_when_api_page_is_full():
    full_page = [{"timestamp": 1100 + i} for i in range(100)]
    assert _backfill_covers_gap(full_page, gap_started_ms=1000) is False
    full_page[0]["timestamp"] = 999
    assert _backfill_covers_gap(full_page, gap_started_ms=1000) is True
    assert _backfill_covers_gap(full_page[:20], gap_started_ms=1000) is True


def test_fault_gate_requires_successor_snapshots_and_one_covered_gap():
    stats = {
        "ETH": {
            "connections": 4, "snapshots_ready": 4, "genuine_gaps": 1,
            "backfills": 1, "unrecovered_gaps": 0,
        },
    }
    assert _fault_verified(stats, sockets_per_market=2) is True
    stats["ETH"]["backfills"] = 0
    assert _fault_verified(stats, sockets_per_market=2) is False


def test_fault_window_must_leave_time_to_recover():
    _validate_fault_window(duration=90, after=40, gap=3)
    with pytest.raises(ValueError, match="fault window"):
        _validate_fault_window(duration=40, after=40, gap=3)


@pytest.mark.asyncio
async def test_gap_backfill_paginates_public_trades_when_recent_page_is_too_new():
    class Response:
        def __init__(self, payload):
            self.payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

        def raise_for_status(self):
            return None

        async def json(self):
            return self.payload

    class Session:
        def __init__(self, payloads):
            self.payloads = iter(payloads)
            self.calls = []

        def get(self, url, **kwargs):
            self.calls.append((url, kwargs["params"]))
            return Response(next(self.payloads))

    too_new = [{"trade_id": i, "timestamp": 2000 + i} for i in range(100)]
    session = Session([
        {"trades": too_new},
        {"trades": too_new, "next_cursor": "older"},
        {"trades": [{"trade_id": -1, "timestamp": 999}]},
    ])
    trades, pages, covered = await _fetch_gap_trades(session, market_id=1, gap_ms=1000)
    assert covered is True
    assert pages == 3
    assert trades[-1]["trade_id"] == -1
    assert session.calls[-1][1]["cursor"] == "older"


class TestRestTrades:
    def test_trades_csv_row_shape(self):
        rest = [
            {
                "trade_id": 32381439439,
                "market_id": 0,
                "size": "0.0900",
                "price": "2671.14",
                "timestamp": 1790608177123,
                "is_maker_ask": True,
            }
        ]
        events = rest_trades_to_events(rest)
        row = events[0]
        assert row["coin"] == "ETH"
        assert row["side"] == "B"  # maker on ask -> buyer is the aggressor
        assert row["px"] == 2671.14
        assert row["sz"] == 0.09
        assert row["time"] == 1790608177123
        assert row["tid"] == 32381439439

    def test_taker_sell_side(self):
        row = {"trade_id": 1, "market_id": 1, "size": "0.02", "price": "80000.1",
               "timestamp": 5, "is_maker_ask": False}
        events = rest_trades_to_events([row])
        assert events[0]["coin"] == "BTC"
        assert events[0]["side"] == "A"


# --- 2026-09-29: WS deltas must be folded into a book; trades from WS, deduped ---

from capture_lighter_lob import BookState, ws_trades_to_events  # noqa: E402


def _msg(kind, bids=(), asks=(), ts_us=1790608177458063, offset=1,
         nonce=None, begin_nonce=None):
    return {
        "type": f"{kind}/order_book",
        "channel": "order_book:0",
        "last_updated_at": ts_us,
        "offset": offset,
        "order_book": {
            "nonce": nonce,
            "begin_nonce": begin_nonce,
            "bids": [{"price": p, "size": s} for p, s in bids],
            "asks": [{"price": p, "size": s} for p, s in asks],
        },
    }


class TestBookState:
    def test_delta_before_fresh_snapshot_is_ignored(self):
        book = BookState()
        accepted = book.apply(parse_order_book_message(
            _msg("update", bids=[("100", "2")], asks=[("101", "3")])
        ))
        assert accepted is False
        assert book.top(20) == ([], [])

    def test_socket_is_ready_only_after_a_fresh_snapshot_builds_both_sides(self):
        book = BookState()
        book.apply(parse_order_book_message(
            _msg("subscribed", bids=[("100", "2")], offset=1)
        ))
        assert book.has_snapshot is True
        assert book.ready is False
        book.apply(parse_order_book_message(
            _msg("update", asks=[("101", "3")], offset=2)
        ))
        assert book.ready is True

    def test_snapshot_then_one_sided_delta_keeps_other_side(self):
        book = BookState()
        book.apply(parse_order_book_message(_msg("subscribed", bids=[("99", "1"), ("100", "2")],
                                                 asks=[("101", "3"), ("102", "4")])))
        book.apply(parse_order_book_message(_msg("update", asks=[("101", "0"), ("100.5", "5")])))
        bids, asks = book.top(20)
        assert bids == [("100", "2"), ("99", "1")]          # best first, untouched by an asks-only delta
        assert asks == [("100.5", "5"), ("102", "4")]       # size 0 removed the 101 level

    def test_snapshot_resets_state(self):
        book = BookState()
        book.apply(parse_order_book_message(_msg("subscribed", bids=[("99", "1")], asks=[("101", "1")])))
        book.apply(parse_order_book_message(_msg("subscribed", bids=[("98", "1")], asks=[("103", "1")])))
        assert book.top(20) == ([("98", "1")], [("103", "1")])

    def test_top_n_limit(self):
        book = BookState()
        book.apply(parse_order_book_message(_msg(
            "subscribed", bids=[(str(90 + i), "1") for i in range(10)], asks=[(str(200 + i), "1") for i in range(10)])))
        bids, asks = book.top(3)
        assert [p for p, _ in bids] == ["99", "98", "97"]
        assert [p for p, _ in asks] == ["200", "201", "202"]

    def test_full_book_event_from_state(self):
        book = BookState()
        parsed = parse_order_book_message(_msg("subscribed", bids=[("99", "1")], asks=[("101", "2")]))
        book.apply(parsed)
        event = book.to_hl_event("ETH", parsed["ts_ms"])
        assert event["data"]["levels"] == [[{"px": "99", "sz": "1"}], [{"px": "101", "sz": "2"}]]
        assert event["data"]["time"] == 1790608177458


def test_dual_socket_mux_emits_each_book_nonce_once():
    mux = MarketMux("ETH")
    primary, standby = BookState(), BookState()
    # Same global nonce reaches both sockets with unrelated per-node offsets.
    assert mux.book_event(primary, parse_order_book_message(_msg(
        "subscribed", bids=[("99", "1")], asks=[("101", "1")], offset=10, nonce=100,
    ))) is not None
    assert mux.book_event(standby, parse_order_book_message(_msg(
        "subscribed", bids=[("99", "1")], asks=[("101", "1")], offset=5000, nonce=100,
    ))) is None

    event = mux.book_event(standby, parse_order_book_message(_msg(
        "update", bids=[("100", "2")], offset=5001, nonce=101, begin_nonce=100,
    )))
    assert event["data"]["levels"][0][0] == {"px": "100", "sz": "2"}


def test_mux_keeps_emitting_after_failover_to_lower_offset_gateway():
    """2026-10-07 17:34 UTC: after a 1012 restart every BTC socket sat on a
    gateway whose offsets were below the dead socket's; books froze for 89 s."""
    mux = MarketMux("BTC")
    dead, successor = BookState(), BookState()
    assert mux.book_event(dead, parse_order_book_message(_msg(
        "subscribed", bids=[("99", "1")], asks=[("101", "1")], offset=9_000_000, nonce=100,
    ))) is not None
    assert mux.book_event(successor, parse_order_book_message(_msg(
        "subscribed", bids=[("99", "1")], asks=[("102", "1")], offset=6_000_000, nonce=105,
    ))) is not None
    assert mux.book_event(successor, parse_order_book_message(_msg(
        "update", bids=[("100", "1")], offset=6_000_001, nonce=106, begin_nonce=105,
    ))) is not None


def test_book_rejects_a_delta_that_skips_nonces():
    book = BookState()
    book.apply(parse_order_book_message(_msg(
        "subscribed", bids=[("99", "1")], asks=[("101", "1")], nonce=100, begin_nonce=0,
    )))
    assert book.apply(parse_order_book_message(_msg(
        "update", bids=[("100", "1")], nonce=105, begin_nonce=100,
    )))
    with pytest.raises(ValueError, match="nonce"):
        book.apply(parse_order_book_message(_msg(
            "update", asks=[("100.5", "1")], nonce=110, begin_nonce=107,
        )))
    assert book.top(20) == ([("100", "1"), ("99", "1")], [("101", "1")])  # gap not applied


class TestWsTrades:
    MSG = {"type": "update/trade", "channel": "trade:1", "trades": [
        {"trade_id": 7, "market_id": 1, "size": "0.02", "price": "80000.1", "timestamp": 5, "is_maker_ask": False},
        {"trade_id": 8, "market_id": 1, "size": "0.01", "price": "80000.2", "timestamp": 6, "is_maker_ask": True},
    ]}

    def test_dedupes_by_trade_id_and_emits_tid(self):
        seen: set = set()
        first = ws_trades_to_events(self.MSG, seen)
        again = ws_trades_to_events(self.MSG, seen)
        assert [t["tid"] for t in first] == [7, 8]
        assert again == []
        assert first[0]["coin"] == "BTC" and first[0]["side"] == "A"

    def test_ignores_non_trade_channels(self):
        assert ws_trades_to_events({"channel": "order_book:0"}, set()) == []

    def test_rest_backfill_and_ws_share_trade_id_dedupe(self):
        seen = {7}
        assert [t["tid"] for t in trades_to_events(self.MSG["trades"], seen)] == [8]
        assert ws_trades_to_events(self.MSG, seen) == []

    def test_duplicate_trade_ids_inside_one_page_are_emitted_once(self):
        seen: set = set()
        duplicated = [self.MSG["trades"][0], self.MSG["trades"][0]]
        assert [t["tid"] for t in trades_to_events(duplicated, seen)] == [7]


def test_loader_dedupes_on_lighter_trade_id(tmp_path):
    """Old tapes carry `trade_id`, not `tid`: distinct same-ms equal-size fills must survive."""
    import json
    from perp_bot.hl_lob import load_lob_capture

    book = {"channel": "l2Book", "data": {"coin": "ETH", "time": 1000,
            "levels": [[{"px": "99", "sz": "1"}], [{"px": "101", "sz": "1"}]]}}
    book2 = {**book, "data": {**book["data"], "time": 3000}}
    row = {"coin": "ETH", "side": "B", "px": 100.0, "sz": 0.1, "time": 2000}
    trades = {"channel": "trades", "data": [{**row, "trade_id": 1}, {**row, "trade_id": 2}, {**row, "trade_id": 1}]}
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in (book, trades, book2)) + "\n")
    assert len(load_lob_capture(path, "ETH").trades) == 2


def test_loader_reads_gzipped_capture(tmp_path):
    """Multi-week captures write events.jsonl.gz (~17x smaller); replay must not care."""
    import gzip
    import json
    from perp_bot.hl_lob import load_lob_capture

    book = {"channel": "l2Book", "data": {"coin": "ETH", "time": 1000,
            "levels": [[{"px": "99", "sz": "1"}], [{"px": "101", "sz": "1"}]]}}
    book2 = {**book, "data": {**book["data"], "time": 3000}}
    trades = {"channel": "trades", "data": [{"coin": "ETH", "side": "B", "px": 100.0, "sz": 0.1,
                                             "time": 2000, "tid": 1}]}
    path = tmp_path / "events.jsonl.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("\n".join(json.dumps(r) for r in (book, trades, book2)) + "\n")
    data = load_lob_capture(path, "ETH")
    assert (len(data.books), len(data.trades)) == (2, 1)


def test_sigterm_closes_the_segment_cleanly(tmp_path, monkeypatch):
    """2026-11-14: a service restart killed the capture mid-gzip (no summary, truncated stream).
    SIGTERM must end the capture early but leave a closed gzip and a summary."""
    import asyncio
    import gzip
    import os
    import signal
    import time

    import aiohttp
    import capture_lighter_lob
    from capture_lighter_lob import capture

    def refuse(*args, **kwargs):
        raise aiohttp.ClientConnectionError("offline test")

    monkeypatch.setattr(capture_lighter_lob, "_disk_usage_pct", lambda *_: 25.0)
    monkeypatch.setattr(aiohttp.ClientSession, "ws_connect", refuse)
    previous = signal.signal(signal.SIGTERM, lambda *_: None)  # red state must not kill pytest
    out = tmp_path / "seg"

    async def run():
        asyncio.get_running_loop().call_later(0.5, os.kill, os.getpid(), signal.SIGTERM)
        return await asyncio.wait_for(capture({"ETH": 0}, 60, out), timeout=8)

    started = time.monotonic()
    try:
        summary = asyncio.run(run())
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert time.monotonic() - started < 8
    assert summary["stopped_early"] is True
    assert summary["book_coverage_schema"] == {"version": 1, "max_gap_s": 5.0}
    assert (out / "summary.json").exists()
    with gzip.open(out / "events.jsonl.gz", "rt") as stream:
        stream.read()  # raises EOFError if the gzip stream was not closed


def test_ws_trades_captures_liquidation_trades_deduped_and_tagged():
    seen: set = set()
    msg = {
        "type": "update/trade",
        "channel": "trade:0",
        "trades": [
            {"trade_id": 100, "market_id": 0, "size": "0.1", "price": "2000.0", "timestamp": 1000, "is_maker_ask": False},
        ],
        "liquidation_trades": [
            {"trade_id": 100, "market_id": 0, "size": "0.1", "price": "2000.0", "timestamp": 1000, "is_maker_ask": False},
            {"trade_id": 101, "market_id": 0, "size": "0.2", "price": "1999.0", "timestamp": 1005, "is_maker_ask": True},
        ],
    }
    events = ws_trades_to_events(msg, seen)
    assert [(e["tid"], e.get("liquidation")) for e in events] == [
        (100, None),
        (101, True),
    ]
    assert ws_trades_to_events(msg, seen) == []


def test_market_mux_respects_book_depth_and_liquidation_trades():
    mux = MarketMux("ETH", book_depth=2)
    book = BookState()
    msg = _msg(
        "subscribed",
        bids=[("100", "1"), ("99", "1"), ("98", "1")],
        asks=[("101", "1"), ("102", "1"), ("103", "1")],
        nonce=1,
    )
    ev = mux.book_event(book, parse_order_book_message(msg))
    assert len(ev["data"]["levels"][0]) == 2
    assert len(ev["data"]["levels"][1]) == 2

    trade_ev = mux.trade_event(
        [{"trade_id": 1, "market_id": 0, "size": "0.5", "price": "100", "timestamp": 1000, "is_maker_ask": True}],
        liquidation_trades=[
            {"trade_id": 1, "market_id": 0, "size": "0.5", "price": "100", "timestamp": 1000, "is_maker_ask": True},
            {"trade_id": 2, "market_id": 0, "size": "0.3", "price": "99", "timestamp": 1001, "is_maker_ask": False},
        ],
    )
    assert [(t["tid"], t.get("liquidation")) for t in trade_ev["data"]] == [(1, None), (2, True)]
