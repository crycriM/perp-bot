"""Tests for the Lighter L2/trades capture harness (synthetic fixtures)."""

from __future__ import annotations

import sys
from pathlib import Path

from aiohttp import WSMsgType

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from capture_lighter_lob import (
    MarketMux,
    _backfill_covers_gap,
    _ping_kind,
    _retry_schedule,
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

    def test_ignores_unknown_channel(self):
        assert parse_order_book_message({"channel": "connected"}) is None


def test_resolve_markets_includes_rwa_symbols_and_normalizes_names():
    assert resolve_markets(("eth", "CRCL", "natgas")) == {
        "ETH": 0,
        "CRCL": 121,
        "NATGAS": 158,
    }


def test_regular_close_reconnects_immediately_but_failure_backs_off():
    assert _retry_schedule(failed=False, backoff=4) == (0, 1)
    assert _retry_schedule(failed=True, backoff=4) == (4, 8)
    assert _retry_schedule(failed=True, backoff=20) == (20, 20)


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


def _msg(kind, bids=(), asks=(), ts_us=1790608177458063, offset=1):
    return {
        "type": f"{kind}/order_book",
        "channel": "order_book:0",
        "last_updated_at": ts_us,
        "offset": offset,
        "order_book": {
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


def test_dual_socket_mux_emits_each_book_offset_once():
    mux = MarketMux("ETH")
    primary, standby = BookState(), BookState()
    snapshot = parse_order_book_message(
        _msg("subscribed", bids=[("99", "1")], asks=[("101", "1")], offset=10)
    )
    assert mux.book_event(primary, snapshot) is not None
    assert mux.book_event(standby, snapshot) is None

    update = parse_order_book_message(
        _msg("update", bids=[("100", "2")], offset=11)
    )
    event = mux.book_event(standby, update)
    assert event["data"]["levels"][0][0] == {"px": "100", "sz": "2"}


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
