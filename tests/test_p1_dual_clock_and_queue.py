"""P1 dual-clock (venue_ts/rx_ts) replay and _visible_queue strict trade-through tests."""

import asyncio
import json

import pytest

from mm_core.contracts import ExecIntent, QuoteSpec
from mm_core.inventory import Caps

from perp_bot.backtest import Backtest, BacktestBook, Backtrade
from perp_bot.config import PerpPairConfig
from perp_bot.hl_lob import load_lob_capture


def _write_events(path, events):
    path.write_text("".join(json.dumps(event) + "\n" for event in events))


def _l2(time_ms, bid, ask, coin="ETH", received_at_ms=None, bid_sz="10", ask_sz="10"):
    rec = {
        "channel": "l2Book",
        "data": {
            "coin": coin,
            "time": time_ms,
            "levels": [
                [{"px": str(bid), "sz": bid_sz, "n": 1}],
                [{"px": str(ask), "sz": ask_sz, "n": 1}],
            ],
        },
    }
    if received_at_ms is not None:
        rec["received_at_ms"] = received_at_ms
    return rec


def _trades(rows, received_at_ms=None):
    rec = {"channel": "trades", "data": rows}
    if received_at_ms is not None:
        rec["received_at_ms"] = received_at_ms
    return rec


def _cfg(**kwargs):
    defaults = dict(
        coin="ETH",
        caps=Caps(max_position=100.0, critical_position=200.0),
        maker_fee_bps=0.0,
        taker_fee_bps=0.0,
        place_latency_s=0.0,
        cancel_latency_s=0.0,
        min_quote_notional=1.0,
    )
    defaults.update(kwargs)
    return PerpPairConfig(**defaults)


def _fixed_quote(bid, ask, size=1.0):
    def strategy(config, inventory, equity, mid_history, ts, mid):
        return ExecIntent(
            venue="hyperliquid",
            coin=config.coin,
            target_inventory=inventory.position,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=bid, ask_price=ask, bid_size=size, ask_size=size),
        )
    return strategy


# --- Part A.1: Dataclass coherence ---

def test_backtest_book_and_backtrade_dual_clock_defaults():
    b_plain = BacktestBook(ts=1.5, bids=((100.0, 1.0),), asks=((101.0, 1.0),))
    assert b_plain.venue_ts == 1.5
    assert b_plain.rx_ts == 1.5
    assert b_plain.exchange_ts is None

    b_ex = BacktestBook(ts=1.7, bids=((100.0, 1.0),), asks=((101.0, 1.0),), exchange_ts=1.5)
    assert b_ex.venue_ts == 1.5
    assert b_ex.rx_ts == 1.7
    assert b_ex.exchange_ts == 1.5

    b_v = BacktestBook(ts=1.7, bids=((100.0, 1.0),), asks=((101.0, 1.0),), venue_ts=1.4)
    assert b_v.venue_ts == 1.4
    assert b_v.exchange_ts == 1.4
    assert b_v.rx_ts == 1.7

    b_skew = BacktestBook(
        ts=1.3, bids=((100.0, 1.0),), asks=((101.0, 1.0),),
        exchange_ts=1.5, venue_ts=1.5, rx_ts=1.3,
    )
    assert b_skew.venue_ts == 1.5
    assert b_skew.rx_ts == 1.3
    assert b_skew.ts == 1.3

    t_plain = Backtrade(ts=2.0, side="buy", price=101.0, size=1.0)
    assert t_plain.venue_ts == 2.0
    assert t_plain.rx_ts == 2.0

    t_v = Backtrade(ts=2.0, side="buy", price=101.0, size=1.0, venue_ts=1.8)
    assert t_v.venue_ts == 1.8
    assert t_v.rx_ts == 1.8

    t_dual = Backtrade(ts=2.0, side="buy", price=101.0, size=1.0, venue_ts=1.8, rx_ts=2.3)
    assert t_dual.venue_ts == 1.8
    assert t_dual.rx_ts == 2.3


# --- Part A.2: load_lob_capture dual clock ---

def test_load_lob_capture_preserves_distinct_venue_and_rx_ts_on_books_and_trades(tmp_path):
    path = tmp_path / "dual_clock.jsonl"
    _write_events(path, [
        _l2(1000, 100.0, 101.0, received_at_ms=1150),
        # Negative clock skew: received_at_ms < venue time must not collapse to max()
        _l2(2000, 100.5, 101.5, received_at_ms=1950),
        # Duplicate tid: earlier receipt must win even if seen later in file
        _trades([{"coin": "ETH", "side": "B", "px": "101.0", "sz": "1", "time": 1200, "tid": 10}],
                received_at_ms=1500),
        _trades([{"coin": "ETH", "side": "B", "px": "101.0", "sz": "1", "time": 1200, "tid": 10}],
                received_at_ms=1350),
        # Late-received trade whose venue_ts is inside [1.0, 2.0] but rx_ts > last book rx_ts
        _trades([{"coin": "ETH", "side": "A", "px": "100.0", "sz": "2", "time": 1980, "tid": 11}],
                received_at_ms=2250),
        # Out-of-span trade (venue_ts > max book venue_ts) must still be dropped
        _trades([{"coin": "ETH", "side": "A", "px": "100.0", "sz": "3", "time": 2100, "tid": 12}],
                received_at_ms=2150),
    ])

    replay = load_lob_capture(path, "ETH")

    assert [(b.venue_ts, b.rx_ts, b.ts, b.exchange_ts) for b in replay.books] == [
        (1.0, 1.15, 1.15, 1.0),
        (2.0, 1.95, 1.95, 2.0),
    ]
    assert [(t.venue_ts, t.rx_ts, t.ts, t.size) for t in replay.trades] == [
        (1.2, 1.35, 1.2, 1.0),
        (1.98, 2.25, 1.98, 2.0),
    ]


# --- Part A.3: Dual-clock replay & cancel race uncertainty ---

def test_decision_does_not_see_book_before_its_rx_ts():
    bt = Backtest(_cfg(), start_equity=1000.0, decision_interval_s=0.125, quote_refresh_s=10.0)
    seen_mids: list[tuple[float, float]] = []

    def strategy(config, inventory, equity, mid_history, ts, mid):
        seen_mids.append((ts, mid))
        return None

    bt.set_strategy(strategy)
    # Three early books so len(mid_history) > 2 by t=0.25
    bt.add_book(BacktestBook(ts=0.0, venue_ts=0.0, rx_ts=0.0, bids=((99.0, 5.0),), asks=((101.0, 5.0),)))
    bt.add_book(BacktestBook(ts=0.125, venue_ts=0.125, rx_ts=0.125, bids=((99.0, 5.0),), asks=((101.0, 5.0),)))
    bt.add_book(BacktestBook(ts=0.25, venue_ts=0.25, rx_ts=0.25, bids=((99.0, 5.0),), asks=((101.0, 5.0),)))
    # Jump book matched at venue_ts=0.300, only received locally at rx_ts=0.550
    bt.add_book(BacktestBook(ts=0.55, venue_ts=0.30, rx_ts=0.55, bids=((109.0, 5.0),), asks=((111.0, 5.0),)))
    asyncio.run(bt.run(duration_s=0.75, tick_s=0.125))

    by_ts = dict(seen_mids)
    assert by_ts[0.375] == pytest.approx(100.0)
    assert by_ts[0.5] == pytest.approx(100.0)
    assert by_ts[0.625] == pytest.approx(110.0)


def test_late_print_cannot_save_resting_order_matched_before_cancel():
    """Match at +0.240 s, print rx_ts=+0.410 s, cancel effective at +0.300 s -> MUST FILL."""
    bt = Backtest(
        _cfg(cancel_latency_s=0.05, place_latency_s=0.0),
        start_equity=1000.0,
        decision_interval_s=0.05,
        quote_refresh_s=10.0,
    )
    seen_positions: list[tuple[float, float]] = []

    def strategy(config, inventory, equity, mid_history, ts, mid):
        seen_positions.append((round(ts, 3), inventory.position))
        if ts < 0.249:
            return ExecIntent(
                venue="hyperliquid",
                coin="ETH",
                target_inventory=inventory.position,
                current_inventory=inventory.position,
                quote=QuoteSpec(bid_price=99.0, ask_price=None, bid_size=1.0, ask_size=0.0),
            )
        # Cancel requested at t=0.250 -> cancel_at=0.300
        return ExecIntent(
            venue="hyperliquid",
            coin="ETH",
            target_inventory=inventory.position,
            current_inventory=inventory.position,
            quote=None,
        )

    bt.set_strategy(strategy)
    for ts in (0.0, 0.05, 0.10):
        bt.add_book(BacktestBook(ts=ts, venue_ts=ts, rx_ts=ts, bids=((99.0, 0.0 + 1e-6),), asks=((101.0, 5.0),)))
    # Venue jumps down at venue_ts=0.200 (received locally at 0.350) -> mid_at_fill must be 98.0
    bt.add_book(BacktestBook(ts=0.35, venue_ts=0.20, rx_ts=0.35, bids=((97.0, 5.0),), asks=((99.0, 5.0),)))
    bt.load_trades([
        Backtrade(ts=0.24, side="sell", price=98.5, size=1.0, venue_ts=0.24, rx_ts=0.41),
    ])
    asyncio.run(bt.run(duration_s=0.55, tick_s=0.05))

    assert bt.metrics()["n_fills"] == 1
    assert bt._fills[0].side == "bid"
    assert bt._fills[0].price == pytest.approx(99.0)
    assert bt.pnl_explain().fills[0].ts == pytest.approx(0.24)
    assert bt.pnl_explain().fills[0].mid_at_fill == pytest.approx(98.0)

    # Local strategy must NOT observe the fill before rx_ts=0.41
    pre_rx = [pos for ts, pos in seen_positions if ts < 0.41]
    post_rx = [pos for ts, pos in seen_positions if ts >= 0.41]
    assert pre_rx and all(pos == pytest.approx(0.0) for pos in pre_rx)
    assert any(ts >= 0.35 for ts, _ in seen_positions)
    assert post_rx and all(pos == pytest.approx(1.0) for pos in post_rx)


def test_clock_uncertainty_must_be_non_negative():
    with pytest.raises(ValueError):
        Backtest(_cfg(), clock_uncertainty_s=-0.01)


def test_clock_uncertainty_slack_and_ambiguous_cancel_race_counter():
    def _run_case(trade_ts, uncertainty, cancel_at=0.300):
        bt = Backtest(_cfg(), start_equity=1000.0, clock_uncertainty_s=uncertainty)
        bt._pnl.mark(0.0, 100.0)
        bt._resting_orders = [{
            "side": "bid", "price": 99.0, "size": 1.0, "queue_ahead": 0.0,
            "active_at": 0.0, "cancel_at": cancel_at,
        }]
        fills = bt._fill_rule(trade_ts, Backtrade(ts=trade_ts, side="sell", price=98.0, size=1.0))
        return fills, bt.metrics()["ambiguous_cancel_races"]

    # u=0.0: strict positive slack saves order
    fills, amb = _run_case(0.301, 0.0)
    assert fills == [] and amb == 0

    # u=0.0: exact tie fills and counts ambiguous
    fills, amb = _run_case(0.300, 0.0)
    assert len(fills) == 1 and amb == 1

    # u=0.0: clearly before cancel fills and is NOT ambiguous
    fills, amb = _run_case(0.250, 0.0)
    assert len(fills) == 1 and amb == 0

    # u=0.050: cancel_at=0.300 -> latest_removal=0.350, earliest_removal=0.250
    # trade at 0.401: earliest_match=0.351 > 0.350 -> positive slack -> SAVED
    fills, amb = _run_case(0.401, 0.050)
    assert fills == [] and amb == 0

    # trade at 0.400: earliest_match=0.350 == 0.350 -> zero slack tie -> FILL & ambiguous
    fills, amb = _run_case(0.400, 0.050)
    assert len(fills) == 1 and amb == 1

    # trade at 0.320: overlaps [0.250, 0.350] -> FILL & ambiguous
    fills, amb = _run_case(0.320, 0.050)
    assert len(fills) == 1 and amb == 1

    # trade at 0.150: latest_match=0.200 < 0.250 -> clear lost race -> FILL, not ambiguous
    fills, amb = _run_case(0.150, 0.050)
    assert len(fills) == 1 and amb == 0


def test_backtest_run_retains_cancelled_order_through_uncertainty_window():
    bt = Backtest(
        _cfg(cancel_latency_s=0.05, place_latency_s=0.0),
        start_equity=1000.0,
        decision_interval_s=0.05,
        quote_refresh_s=10.0,
        clock_uncertainty_s=0.05,
    )

    def strategy(config, inventory, equity, mid_history, ts, mid):
        if ts < 0.249:
            return ExecIntent(
                venue="hyperliquid",
                coin="ETH",
                target_inventory=inventory.position,
                current_inventory=inventory.position,
                quote=QuoteSpec(bid_price=99.0, ask_price=None, bid_size=1.0, ask_size=0.0),
            )
        return ExecIntent(
            venue="hyperliquid",
            coin="ETH",
            target_inventory=inventory.position,
            current_inventory=inventory.position,
            quote=None,
        )

    bt.set_strategy(strategy)
    for ts in (0.0, 0.05, 0.10):
        bt.add_book(BacktestBook(ts=ts, bids=((99.0, 1.0),), asks=((101.0, 5.0),)))
    # Cancel effective at 0.300; with u=0.050 trade at 0.340 still overlaps [0.250, 0.350]
    bt.load_trades([Backtrade(ts=0.34, side="sell", price=98.0, size=1.0)])
    asyncio.run(bt.run(duration_s=0.5, tick_s=0.05))

    m = bt.metrics()
    assert m["n_fills"] == 1
    assert m["ambiguous_cancel_races"] == 1


def test_mid_at_fill_falls_back_to_current_mid_without_prior_book():
    bt = Backtest(_cfg(), start_equity=1000.0, decision_interval_s=0.1, quote_refresh_s=10.0)
    bt.set_strategy(_fixed_quote(bid=99.0, ask=101.0, size=1.0))
    # Snapshot-only (no BacktestBooks)
    from mm_core.contracts import MarketSnapshot
    for ts in (0.0, 0.1, 0.2, 0.3, 0.4):
        bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="ETH", ts=ts, mid=100.0))
    bt.load_trades([Backtrade(ts=0.35, side="sell", price=98.0, size=1.0)])
    asyncio.run(bt.run(duration_s=0.5, tick_s=0.1))

    assert bt.pnl_explain().fills[0].mid_at_fill == pytest.approx(100.0)


# --- Part B: _visible_queue, strict_trade_through & depth coverage ---

def test_visible_queue_returns_none_beyond_captured_depth():
    bt = Backtest(_cfg())
    assert bt._visible_queue("bid", 99.0) is None

    bt._current_book = BacktestBook(ts=0.0, bids=(), asks=())
    assert bt._visible_queue("bid", 99.0) is None
    assert bt._visible_queue("ask", 101.0) is None

    bt._current_book = BacktestBook(
        ts=0.0,
        bids=((100.0, 4.0), (99.0, 6.0)),
        asks=((101.0, 3.0), (102.0, 7.0)),
    )
    # Within captured depth
    assert bt._visible_queue("bid", 100.0) == pytest.approx(4.0)
    assert bt._visible_queue("bid", 99.0) == pytest.approx(6.0)
    assert bt._visible_queue("bid", 99.5) == pytest.approx(0.0)
    assert bt._visible_queue("bid", 100.5) == pytest.approx(0.0)
    assert bt._visible_queue("ask", 101.0) == pytest.approx(3.0)
    assert bt._visible_queue("ask", 102.0) == pytest.approx(7.0)
    assert bt._visible_queue("ask", 101.5) == pytest.approx(0.0)
    assert bt._visible_queue("ask", 100.5) == pytest.approx(0.0)
    # Beyond captured depth -> UNKNOWN (None), never 0.0
    assert bt._visible_queue("bid", 98.5) is None
    assert bt._visible_queue("ask", 102.5) is None


def test_beyond_depth_quote_requires_strict_trade_through():
    bt = Backtest(_cfg(), start_equity=1000.0, decision_interval_s=0.5, quote_refresh_s=10.0)
    # Depth only reaches bid 99.0, ask 101.0; quote sits at bid 98.0 (beyond depth)
    bt.set_strategy(_fixed_quote(bid=98.0, ask=102.0, size=1.0))
    for ts in (0.0, 0.5, 1.0, 1.5, 2.0):
        bt.add_book(BacktestBook(ts=ts, bids=((99.0, 5.0),), asks=((101.0, 5.0),)))
    bt.load_trades([
        Backtrade(ts=1.6, side="sell", price=98.0, size=10.0),   # at_price: MUST NOT fill
        Backtrade(ts=1.8, side="buy", price=102.5, size=1.0),    # strict through: MUST fill
    ])
    asyncio.run(bt.run(duration_s=2.5, tick_s=0.5))

    assert [(f.side, f.price, f.size) for f in bt._fills] == [("ask", 102.0, 1.0)]


def test_strict_trade_through_blocks_at_price_even_with_zero_queue_ahead():
    bt = Backtest(_cfg(), start_equity=1000.0, strict_trade_through=True)
    bt._resting_orders = [
        {"side": "bid", "price": 99.5, "size": 1.0, "queue_ahead": 0.0, "active_at": 0.0},
    ]
    assert bt._fill_rule(1.0, Backtrade(ts=1.0, side="sell", price=99.5, size=10.0)) == []
    fills = bt._fill_rule(1.1, Backtrade(ts=1.1, side="sell", price=99.4, size=1.0))
    assert [(f.side, f.price, f.size) for f in fills] == [("bid", 99.5, 1.0)]


def test_depth_coverage_metrics_report_ratio_and_empty_none():
    empty_bt = Backtest(_cfg())
    empty_bt._pnl.mark(0.0, 100.0)
    m_empty = empty_bt.metrics()
    assert m_empty["proposed_quotes_total"] == 0
    assert m_empty["proposed_quotes_within_depth"] == 0
    assert m_empty["depth_coverage_ratio"] is None
    assert m_empty["ambiguous_cancel_races"] == 0

    bt = Backtest(_cfg(), start_equity=1000.0, decision_interval_s=0.5, quote_refresh_s=10.0)
    # Bid at 99.0 is within captured depth; ask at 103.0 is beyond captured depth (max ask 101.0)
    bt.set_strategy(_fixed_quote(bid=99.0, ask=103.0, size=1.0))
    for ts in (0.0, 0.5, 1.0, 1.5):
        bt.add_book(BacktestBook(ts=ts, bids=((99.0, 5.0),), asks=((101.0, 5.0),)))
    asyncio.run(bt.run(duration_s=2.0, tick_s=0.5))

    m = bt.metrics()
    assert m["proposed_quotes_total"] == 2
    assert m["proposed_quotes_within_depth"] == 1
    assert m["depth_coverage_ratio"] == pytest.approx(0.5)
