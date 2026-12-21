import asyncio

import pytest

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.inventory import Caps
from perp_bot.backtest import Backtest, BacktestBook, Backtrade
from perp_bot.config import PerpPairConfig
from perp_bot.hl_lob import LobReplayData
from perp_bot.lob_calibration import replay_candidate


def _fixed_bid_ask(bid: float, ask: float, size: float = 1.0):
    def strategy(config, inventory, equity, mid_history, ts, mid):
        return ExecIntent(
            venue="hyperliquid",
            coin=config.coin,
            target_inventory=inventory.position,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=bid, ask_price=ask, bid_size=size, ask_size=size),
        )
    return strategy


def test_metrics_includes_gross_notional_and_default_unchanged():
    cfg = PerpPairConfig(coin="BTC", caps=Caps(max_position=10.0, critical_position=20.0))
    bt = Backtest(cfg, start_equity=1000.0)
    bt.set_strategy(_fixed_bid_ask(bid=99.0, ask=101.0, size=1.0))
    for i in range(10):
        bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=float(i), mid=100.0))
    bt.load_trades([
        Backtrade(ts=4.5, side="buy", price=102.0, size=1.0),
        Backtrade(ts=6.5, side="sell", price=98.0, size=1.0),
    ])
    asyncio.run(bt.run(duration_s=10.0, tick_s=1.0))

    m = bt.metrics()
    assert m["n_fills"] == 2
    assert m["gross_notional"] == pytest.approx(101.0 + 99.0)
    assert m["gross_notional"] == pytest.approx(bt.pnl_explain().gross_traded_notional)


def test_reflex_cancel_uses_book_event_and_is_opt_in():
    cfg = PerpPairConfig(
        coin="BTC", caps=Caps(max_position=10.0, critical_position=20.0),
        place_latency_s=0.0, cancel_latency_s=0.0,
    )
    bt = Backtest(cfg, reflex_trigger="mid_k1", reflex_tau_s=0.02)
    bt._resting_orders = [{
        "side": "bid", "price": 99.0, "size": 1.0, "queue_ahead": 0.0,
        "active_at": 0.0, "placed_mid": 100.0,
    }]
    bt.add_book(BacktestBook(0.0, ((99.5, 1.0),), ((100.5, 1.0),)))
    bt.add_book(BacktestBook(1.0, ((99.4, 1.0),), ((100.4, 1.0),)))
    asyncio.run(bt.run(duration_s=1.0, tick_s=1.0))
    assert bt._resting_orders[0]["cancel_at"] == pytest.approx(1.02)


def test_reflex_touch_fires_when_nothing_better_rests():
    cfg = PerpPairConfig(
        coin="BTC", caps=Caps(max_position=10.0, critical_position=20.0),
        place_latency_s=0.0, cancel_latency_s=0.0,
    )
    bt = Backtest(cfg, reflex_trigger="touch", reflex_tau_s=0.02, reflex_venue_cancel_delay_s=0.3)
    bt._resting_orders = [
        {"side": "bid", "price": 99.5, "size": 1.0, "queue_ahead": 5.0, "active_at": 0.0, "placed_mid": 100.0},
        {"side": "ask", "price": 101.0, "size": 1.0, "queue_ahead": 5.0, "active_at": 0.0, "placed_mid": 100.0},
    ]
    bt.add_book(BacktestBook(0.0, ((99.8, 1.0),), ((100.2, 1.0),)))  # better levels ahead on both sides
    bt.add_book(BacktestBook(1.0, ((99.4, 1.0),), ((101.5, 1.0),)))  # both better levels pulled
    asyncio.run(bt.run(duration_s=1.0, tick_s=1.0))
    assert [o["cancel_at"] for o in bt._resting_orders] == [pytest.approx(1.32), pytest.approx(1.32)]


def test_reflex_is_off_by_default():
    cfg = PerpPairConfig(coin="BTC", caps=Caps(max_position=10.0, critical_position=20.0))
    bt = Backtest(cfg)
    assert bt._reflex_trigger is None


def test_drop_every_second_fill_drops_even_fills_and_keeps_order_resting():
    cfg = PerpPairConfig(
        coin="BTC",
        caps=Caps(max_position=10.0, critical_position=20.0),
        place_latency_s=0.0,
        cancel_latency_s=0.0,
    )

    def run_once(*, drop_every_second_fill: bool):
        bt = Backtest(
            cfg,
            start_equity=1000.0,
            decision_interval_s=1.0,
            quote_refresh_s=1000.0,
            drop_every_second_fill=drop_every_second_fill,
        )
        bt.set_strategy(_fixed_bid_ask(bid=99.0, ask=101.0, size=1.0))
        for i in range(12):
            bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=float(i), mid=100.0))
        bt.load_trades([
            Backtrade(ts=3.5, side="buy", price=102.0, size=1.0),   # eligible #1 -> booked
            Backtrade(ts=5.5, side="sell", price=98.0, size=1.0),   # eligible #2 -> dropped
            Backtrade(ts=7.5, side="buy", price=102.0, size=1.0),   # eligible #3 -> booked
            Backtrade(ts=9.5, side="sell", price=98.0, size=1.0),   # eligible #4 -> dropped
        ])
        asyncio.run(bt.run(duration_s=12.0, tick_s=1.0))
        return bt

    base = run_once(drop_every_second_fill=False)
    stressed = run_once(drop_every_second_fill=True)

    assert base.metrics()["n_fills"] == 4
    assert [(f.side, f.price, f.size) for f in stressed._fills] == [
        ("ask", 101.0, 1.0),
        ("ask", 101.0, 1.0),
    ]
    assert stressed.metrics()["n_fills"] == 2
    assert stressed.metrics()["gross_notional"] == pytest.approx(202.0)
    # Bid stayed resting after eligible fill #4 was dropped at ts=9.5 (no refresh occurred).
    assert any(o["side"] == "bid" and o["size"] == pytest.approx(1.0) for o in stressed._resting_orders)


def test_eligibility_after_queue_and_reduce_only_clamps_consumes_trade_volume():
    cfg = PerpPairConfig(coin="BTC", caps=Caps(max_position=10.0, critical_position=20.0))
    bt = Backtest(cfg, start_equity=1000.0, drop_every_second_fill=True)

    bt._resting_orders = [
        {"side": "ask", "price": 100.0, "size": 1.0, "queue_ahead": 5.0},
    ]
    # Drains queue_ahead only -> NOT eligible (eligible count remains 0).
    assert bt._fill_rule(1.0, Backtrade(ts=1.0, side="buy", price=100.0, size=5.0)) == []
    assert bt._resting_orders[0]["queue_ahead"] == pytest.approx(0.0)

    # Eligible #1 -> booked.
    fills_1 = bt._fill_rule(2.0, Backtrade(ts=2.0, side="buy", price=100.0, size=1.0))
    assert len(fills_1) == 1
    assert fills_1[0].size == pytest.approx(1.0)

    # Reduce-only ask with zero position -> clamped to 0, NOT eligible (eligible count stays 1).
    # Then ask_a (size 1.0) is eligible #2 -> DROPPED, stays resting, consumes 1.0 of trade size (1.5 -> 0.5).
    # Then ask_b (size 1.0) sees remaining 0.5, is eligible #3 -> BOOKED for 0.5!
    bt._pnl.position = 0.0
    bt._resting_orders = [
        {"side": "ask", "price": 100.0, "size": 1.0, "queue_ahead": 0.0, "reduce_only": True},
        {"side": "ask", "price": 100.0, "size": 1.0, "queue_ahead": 0.0},
        {"side": "ask", "price": 100.0, "size": 1.0, "queue_ahead": 0.0},
    ]
    fills_2 = bt._fill_rule(3.0, Backtrade(ts=3.0, side="buy", price=100.0, size=1.5))
    assert [(f.price, f.size) for f in fills_2] == [(100.0, 0.5)]
    # First resting order left is the dropped ask (still full size 1.0), second is ask_b with 0.5 left.
    assert [o["size"] for o in bt._resting_orders] == [pytest.approx(1.0), pytest.approx(0.5)]


@pytest.mark.asyncio
async def test_replay_candidate_threads_drop_every_second_fill():
    books = tuple(
        BacktestBook(
            ts=float(i),
            bids=((99.5, 1.0), (99.0, 5.0)),
            asks=((100.5, 1.0), (101.0, 5.0)),
        )
        for i in range(12)
    )
    trades = (
        Backtrade(ts=4.5, side="buy", price=102.0, size=2.0),
        Backtrade(ts=7.5, side="sell", price=98.0, size=2.0),
    )
    data = LobReplayData(snapshots=(), books=books, trades=trades)
    common = dict(
        coin="SOL",
        gamma=0.02,
        kappa=0.4,
        quote_size=1.0,
        price_tick=0.01,
        start_equity=1000.0,
        tick_s=1.0,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
        max_position_multiple=5.0,
        policy=dict(
            pricing_model="fixed",
            fixed_half_spread_bps=50.0,
            min_edge_bps=0.0,
            maker_fee_bps=0.0,
            taker_fee_bps=0.0,
            place_latency_s=0.0,
            cancel_latency_s=0.0,
            min_quote_notional=1.0,
        ),
        flatten_at_end=False,
    )

    base = await replay_candidate(data, **common)
    halved = await replay_candidate(data, **common, drop_every_second_fill=True)

    assert base["n_fills"] == 2
    assert halved["n_fills"] == 1
    assert halved["gross_notional"] < base["gross_notional"]
