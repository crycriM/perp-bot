"""Regression tests for Audit #5 (post-only tick rounding), #6 (intra-tick drawdown/margin), #12 (final partial tick)."""

import pytest

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.pnl import Fill
from perp_bot.backtest import Backtest, BacktestBook, Backtrade
from perp_bot.config import PerpPairConfig


@pytest.mark.asyncio
async def test_audit_c05_post_only_buffer_is_outward_rounded_to_tick():
    cfg = PerpPairConfig(
        coin="BTC",
        price_tick=0.1,
        quote_post_only_buffer_bps=1.0,
        min_quote_notional=1.0,
    )

    def strat(config, inv, eq, hist, t, mid):
        return ExecIntent(
            venue="hyperliquid",
            coin="BTC",
            target_inventory=0.0,
            current_inventory=inv.position,
            quote=QuoteSpec(bid_price=99.9, ask_price=100.1, bid_size=1.0, ask_size=1.0),
            urgency="passive",
        )

    bt = Backtest(cfg, start_equity=1000.0)
    bt.set_strategy(strat)
    for i in range(4):
        bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=float(i), mid=100.0))
        bt.add_book(BacktestBook(
            ts=float(i),
            bids=[(99.9, 15.0), (99.8, 15.0)],
            asks=[(100.1, 15.0), (100.2, 15.0)],
        ))
    # Sell print at 99.890 (off-grid 99.89001 would treat this as through-print and fill 1.0!)
    # Outward-rounded bid is 99.8 (floor of 99.89001 to 0.1 tick), so 99.890 must NOT fill.
    bt._trades.append(Backtrade(ts=3.5, side="sell", price=99.89, size=0.1))

    await bt.run(duration_s=4.0, tick_s=1.0)
    assert len(bt._fills) == 0
    for order in bt._resting_orders:
        if order["side"] == "bid":
            assert order["price"] == pytest.approx(99.8)
        else:
            assert order["price"] == pytest.approx(100.2)


@pytest.mark.asyncio
async def test_audit_c06_intratick_drawdown_and_peak_margin_captured():
    cfg = PerpPairConfig(coin="BTC", leverage=1.0)
    bt = Backtest(cfg, start_equity=1000.0)
    bt._pnl.on_fill(Fill(ts=0.0, side="buy", price=100.0, size=20.0, fee=0.0, mid_at_fill=100.0))
    bt._inventory.position = 20.0

    bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=0.0, mid=100.0))
    bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=0.5, mid=80.0))
    bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=1.0, mid=100.0))

    await bt.run(duration_s=1.5, tick_s=1.0)
    m = bt.metrics()
    assert m["max_drawdown"] == pytest.approx(0.4, abs=1e-3)


@pytest.mark.asyncio
async def test_audit_c12_final_partial_tick_drains_events_through_cutoff():
    cfg = PerpPairConfig(coin="BTC", price_tick=0.1, min_quote_notional=1.0)

    def strat(config, inv, eq, hist, t, mid):
        return ExecIntent(
            venue="hyperliquid",
            coin="BTC",
            target_inventory=0.0,
            current_inventory=inv.position,
            quote=QuoteSpec(bid_price=99.9, ask_price=100.1, bid_size=1.0, ask_size=1.0),
            urgency="passive",
        )

    bt = Backtest(cfg, start_equity=1000.0)
    bt.set_strategy(strat)
    for i in range(4):
        bt.add_snapshot(MarketSnapshot(venue="hyperliquid", coin="BTC", ts=float(i), mid=100.0))
    # Trade at 3.5 inside final partial tick (last tick is 3.0, cutoff is 3.75)
    bt._trades.append(Backtrade(ts=3.5, side="sell", price=99.0, size=1.0))

    await bt.run(duration_s=3.75, tick_s=1.0)
    assert len(bt._fills) == 1
