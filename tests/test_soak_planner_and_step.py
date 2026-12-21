"""Tests for WP-A1 (shared order planner + golden), A2 (rate budget), and A3 (shared decision step)."""

from __future__ import annotations

import asyncio
import dataclasses

import pytest

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.inventory import Caps
from mm_core.regime import GateConfig
from mm_core.risk_policy import Decision, RiskConfig

from perp_bot.backtest import (
    Backtest,
    BacktestBook,
    Backtrade,
    Strategy,
    plan_quote_orders,
)
from perp_bot.config import PerpPairConfig


def _golden_config() -> PerpPairConfig:
    return PerpPairConfig(
        coin="ETH",
        pricing_model="glft",
        gamma=0.02,
        kappa=0.5,
        arrival_rate_per_s=0.5,
        sigma_bps_sqrt_s=1.0,
        quote_size=0.01,
        price_tick=0.01,
        size_step=0.0001,
        min_quote_notional=10.0,
        quote_post_only_buffer_bps=1.0,
        quote_reprice_bps=2.0,
        maker_fee_bps=0.0,
        taker_fee_bps=4.5,
        min_edge_bps=3.0,
        cancel_latency_s=1.026,
        place_latency_s=0.716,
        max_market_data_age_s=2.0,
        caps=Caps(max_position=0.05, critical_position=0.10),
        risk=RiskConfig(gate=GateConfig(regime_stop=False), toxic_markout_bps=-1.0),
    )


def _golden_inputs():
    books = []
    for i in range(120):
        mid = 2000.0 + (0.6 if (i // 4) % 2 == 0 else -0.6)
        books.append(
            BacktestBook(
                ts=1000.0 + i * 0.25,
                bids=((mid - 0.1, 1.0), (mid - 0.5, 2.0)),
                asks=((mid + 0.1, 1.0), (mid + 0.5, 2.0)),
            )
        )
    trades = [
        Backtrade(ts=1002.2, side="sell", price=1998.0, size=0.05),
        Backtrade(ts=1004.2, side="buy", price=2002.0, size=0.05),
        Backtrade(ts=1008.2, side="sell", price=1998.0, size=0.05),
        Backtrade(ts=1014.2, side="buy", price=2002.0, size=0.05),
        Backtrade(ts=1020.2, side="sell", price=1998.0, size=0.05),
    ]
    funding = [{"ts": 1015.0, "rate": 1e-4}]
    return books, trades, funding


def test_golden_replay_metrics_and_fills_unchanged():
    cfg = _golden_config()
    books, trades, funding = _golden_inputs()
    bt = Backtest(
        cfg,
        start_equity=300.0,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
        flatten_at_end=True,
    )
    bt.set_strategy(Strategy(cfg))
    for book in books:
        bt.add_book(book)
    bt.load_trades(trades)
    bt.load_funding(funding)
    asyncio.run(bt.run(duration_s=30.0, tick_s=0.25))

    expected_metrics = {
        "fee_pnl": -0.017990101260000002,
        "final_equity": 299.99401329874,
        "funding_pnl": -0.0019994,
        "gross_notional": 119.94200280000001,
        "liquidations": None,
        "markout_pnl": -0.023999999999996365,
        "markout_ratio": 0.6315324134009961,
        "max_drawdown": 0.00017326443663984878,
        "max_initial_margin_fraction": 0.1333573304536789,
        "n_fills": 4,
        "net_edge_bps": -0.49913300763935864,
        "net_pnl": -0.005986701259985239,
        "proposed_quotes_total": 20,
        "proposed_quotes_within_depth": 0,
        "depth_coverage_ratio": 0.0,
        "ambiguous_cancel_races": 0,
        "spread_capture": 0.03800280000000157,
    }
    actual = bt.metrics()
    assert actual.keys() == expected_metrics.keys()
    for k, v in expected_metrics.items():
        if v is None:
            assert actual[k] is None
        elif isinstance(v, int):
            assert actual[k] == v
        else:
            assert actual[k] == pytest.approx(v, rel=1e-12, abs=1e-12)
    assert [(f.side, f.price, f.size) for f in bt._fills] == [
        ("bid", 1998.8, 0.01),
        ("bid", 1998.8, 0.01),
        ("ask", 2000.0, 0.01),
        ("bid", 1998.8, 0.01),
    ]


def test_plan_quote_orders_clamps_snaps_filters_and_flags_reduce_only():
    cfg = PerpPairConfig(
        coin="ETH",
        price_tick=0.1,
        quote_post_only_buffer_bps=10.0,  # 10 bps
        min_quote_notional=15.0,
        max_market_data_age_s=2.0,
        quote_reprice_bps=2.0,
        maker_fee_bps=0.0,
        min_edge_bps=1.0,
    )
    intent = ExecIntent(
        venue="lighter",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.02,
        quote=QuoteSpec(bid_price=2001.0, ask_price=2001.0, bid_size=0.01, ask_size=0.005),
    )
    plan = plan_quote_orders(
        intent,
        cfg,
        mid=2000.0,
        ts=100.0,
        last_market_ts=99.5,
        best_bid=1999.0,
        best_ask=2001.0,
        resting_orders=[],
        last_quote_ts=-float("inf"),
        quote_refresh_s=5.0,
    )
    # bid clamped to <= 1999 * (1 - 0.001) = 1997.001 -> snapped down to 1997.0; notional 19.97 >= 15 -> kept
    # ask clamped to >= 2001 * (1 + 0.001) = 2003.001 -> snapped up to 2003.1; notional 2003.1 * 0.005 = 10.0155 < 15 -> dropped
    assert len(plan.desired) == 1
    bid = plan.desired[0]
    assert bid.side == "bid"
    assert bid.price == pytest.approx(1997.0)
    assert bid.size == pytest.approx(0.01)
    assert bid.reduce_only is False
    assert plan.needs_refresh is True
    assert plan.cancel_resting is False
    assert plan.place_orders == plan.desired

    # Stale data drops desired orders and requests cancelling resting orders
    stale_plan = plan_quote_orders(
        intent,
        cfg,
        mid=2000.0,
        ts=103.0,
        last_market_ts=99.5,
        best_bid=1999.0,
        best_ask=2001.0,
        resting_orders=[{"side": "bid", "price": 1997.0, "size": 0.01}],
        last_quote_ts=99.5,
        quote_refresh_s=5.0,
    )
    assert stale_plan.desired == ()
    assert stale_plan.needs_refresh is True
    assert stale_plan.cancel_resting is True
    assert stale_plan.place_orders == ()


def test_plan_quote_orders_rate_budget_defers_when_creates_or_cancels_exceeded():
    cfg = PerpPairConfig(
        coin="ETH",
        price_tick=0.01,
        quote_reprice_bps=2.0,
        maker_fee_bps=0.0,
        min_edge_bps=1.0,
    )
    intent = ExecIntent(
        venue="lighter",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1998.0, ask_price=2002.0, bid_size=0.01, ask_size=0.01),
    )
    resting = [
        {"side": "bid", "price": 1995.0, "size": 0.01},
        {"side": "ask", "price": 2005.0, "size": 0.01},
    ]

    # Cancel budget exceeded (3 cancels in last 60s, cap=4, need 2 -> 5 > 4)
    deferred_cancel = plan_quote_orders(
        intent,
        cfg,
        mid=2000.0,
        ts=100.0,
        last_market_ts=100.0,
        best_bid=1999.0,
        best_ask=2001.0,
        resting_orders=resting,
        last_quote_ts=90.0,
        quote_refresh_s=5.0,
        max_creates_per_min=10,
        max_cancels_per_min=4,
        create_timestamps=[],
        cancel_timestamps=[50.0, 60.0, 70.0],
    )
    assert deferred_cancel.deferred_by_rate_budget is True
    assert deferred_cancel.needs_refresh is False
    assert deferred_cancel.cancel_resting is False
    assert deferred_cancel.place_orders == ()

    # Create budget exceeded on refresh (3 creates in last 60s, cap=4, need 2 -> 5 > 4)
    deferred_create = plan_quote_orders(
        intent,
        cfg,
        mid=2000.0,
        ts=100.0,
        last_market_ts=100.0,
        best_bid=1999.0,
        best_ask=2001.0,
        resting_orders=resting,
        last_quote_ts=90.0,
        quote_refresh_s=5.0,
        max_creates_per_min=4,
        max_cancels_per_min=10,
        create_timestamps=[50.0, 60.0, 70.0],
        cancel_timestamps=[],
    )
    assert deferred_create.deferred_by_rate_budget is True
    assert deferred_create.cancel_resting is False
    assert deferred_create.place_orders == ()

    # Once old events age out (> 60s), refresh proceeds
    allowed = plan_quote_orders(
        intent,
        cfg,
        mid=2000.0,
        ts=111.0,
        last_market_ts=111.0,
        best_bid=1999.0,
        best_ask=2001.0,
        resting_orders=resting,
        last_quote_ts=90.0,
        quote_refresh_s=5.0,
        max_creates_per_min=4,
        max_cancels_per_min=4,
        create_timestamps=[50.0, 60.0, 70.0],  # 50.0 aged out (111 - 50 = 61 >= 60) -> 2 in window
        cancel_timestamps=[50.0, 60.0, 70.0],
    )
    assert allowed.deferred_by_rate_budget is False
    assert allowed.needs_refresh is True
    assert allowed.cancel_resting is True


def test_backtest_applies_rate_budget_when_configured():
    cfg = PerpPairConfig(
        coin="ETH",
        price_tick=0.01,
        quote_reprice_bps=1.0,
        maker_fee_bps=0.0,
        min_edge_bps=1.0,
        caps=Caps(max_position=1.0, critical_position=2.0),
    )

    def moving_strategy(config, inventory, equity, mid_history, ts, mid):
        return ExecIntent(
            venue="lighter",
            coin="ETH",
            target_inventory=0.0,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=mid - 1.0, ask_price=mid + 1.0, bid_size=0.01, ask_size=0.01),
        )

    def _run(max_creates, max_cancels):
        bt = Backtest(
            cfg,
            start_equity=300.0,
            decision_interval_s=1.0,
            quote_refresh_s=1.0,
            max_creates_per_min=max_creates,
            max_cancels_per_min=max_cancels,
        )
        bt.set_strategy(moving_strategy)
        for i in range(15):
            # Move mid by 1.0 every second so every tick wants to reprice
            mid = 2000.0 + i * 1.0
            bt.add_book(BacktestBook(ts=100.0 + i, bids=((mid - 0.5, 1.0),), asks=((mid + 0.5, 1.0),)))
        # Trade at t=105.5 at price 2000.0: if quotes kept resting at initial 1999/2001, no fill;
        # actually put trade at 2001.5 (fills ask at 2001.0 only if initial ask at 2001.0 stayed resting!)
        bt.load_trades([Backtrade(ts=105.5, side="buy", price=2001.5, size=0.02)])
        bt.load_funding([])
        asyncio.run(bt.run(duration_s=15.0, tick_s=1.0))
        return bt

    unthrottled = _run(None, None)
    throttled = _run(2, 2)  # Only initial 2 creates fit in 60s; refreshes are deferred so ask stays at 2003.0
    assert len(throttled._create_timestamps) <= 2
    assert len(throttled._cancel_timestamps) <= 2
    assert len(unthrottled._create_timestamps) > 2
    assert [f.price for f in throttled._fills] == []  # 2001.5 doesn't reach 2003.0

    # Now test with a trade at 2003.2: throttled kept ask resting at 2003.0 -> fills;
    # unthrottled moved ask to 2004/2005/2006 -> no fill!
    def _run_with_trade(max_creates, max_cancels):
        bt = Backtest(
            cfg,
            start_equity=300.0,
            decision_interval_s=1.0,
            quote_refresh_s=1.0,
            max_creates_per_min=max_creates,
            max_cancels_per_min=max_cancels,
        )
        bt.set_strategy(moving_strategy)
        for i in range(15):
            mid = 2000.0 + i * 1.0
            bt.add_book(BacktestBook(ts=100.0 + i, bids=((mid - 0.5, 1.0),), asks=((mid + 0.5, 1.0),)))
        bt.load_trades([Backtrade(ts=105.5, side="buy", price=2003.2, size=0.02)])
        bt.load_funding([])
        asyncio.run(bt.run(duration_s=15.0, tick_s=1.0))
        return bt

    assert _run_with_trade(None, None).metrics()["n_fills"] == 0
    assert _run_with_trade(2, 2).metrics()["n_fills"] == 1


def test_shared_decision_step_parity_with_backtest(tmp_path):
    import json

    cfg = _golden_config()
    books, trades, funding = _golden_inputs()
    log_path = tmp_path / "bt-decisions.jsonl"

    bt = Backtest(
        cfg,
        start_equity=300.0,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
        flatten_at_end=False,
        decision_log_path=str(log_path),
    )
    bt.set_strategy(Strategy(cfg))
    for book in books:
        bt.add_book(book)
    bt.load_trades(trades)
    bt.load_funding(funding)
    asyncio.run(bt.run(duration_s=30.0, tick_s=0.25))

    bt_records = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert len(bt_records) > 10

    # Drive a fresh Backtest instance using ingest_book / ingest_fill / step_decision
    # along the exact same timeline, inventory and equity from bt._history / bt._pnl.fills.
    driver = Backtest(
        cfg,
        start_equity=300.0,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
    )
    driver.set_strategy(Strategy(cfg))

    bt_fills = list(bt._pnl.fills)
    fill_idx = 0
    book_idx = 0
    hist_by_ts = {row["ts"]: row for row in bt._history}
    bt_rec_by_ts = {rec["ts"]: rec for rec in bt_records}

    resting: list[dict] = []
    last_quote_ts = -float("inf")
    matched = 0

    for row in bt._history:
        t = row["ts"]
        while book_idx < len(books) and books[book_idx].ts <= t:
            driver.ingest_book(books[book_idx])
            book_idx += 1
        while fill_idx < len(bt_fills) and bt_fills[fill_idx].ts <= t:
            f = bt_fills[fill_idx]
            driver.ingest_fill(f.ts, f.side, f.price, f.size)
            fill_idx += 1
        resting = [o for o in resting if t < o.get("cancel_at", float("inf"))]

        if t in bt_rec_by_ts:
            rec = bt_rec_by_ts[t]
            step = driver.step_decision(
                ts=t,
                mid=row["mid"],
                position=row["position"],
                equity=row["equity"],
                resting_orders=resting,
                last_quote_ts=last_quote_ts,
            )
            assert dataclasses.asdict(step.intent) == rec["intent"]
            assert (step.decision.value if step.decision else None) == rec["decision"]
            assert step.urgency == rec["urgency"]
            if step.plan is not None:
                if step.plan.cancel_resting:
                    for o in resting:
                        o.setdefault("cancel_at", t + cfg.cancel_latency_s)
                    resting = [o for o in resting if t < o.get("cancel_at", float("inf"))]
                if not resting:
                    last_quote_ts = t
                    for order in step.plan.desired:
                        resting.append({
                            "side": order.side,
                            "price": order.price,
                            "size": order.size,
                            "reduce_only": order.reduce_only,
                        })
            elif step.intent is not None:
                for o in resting:
                    o.setdefault("cancel_at", t + cfg.cancel_latency_s)
                resting = [o for o in resting if t < o.get("cancel_at", float("inf"))]
            matched += 1

    assert matched == len(bt_records)
