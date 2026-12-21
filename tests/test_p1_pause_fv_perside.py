"""TDD tests for Task T3: cancel-only pause_hold, fair-value anchoring, and per-side cancel."""

from __future__ import annotations

import asyncio
import json
import math

import pytest

from mm_core.contracts import ExecIntent, MarketSnapshot, QuoteSpec
from mm_core.inventory import Caps, PerpInventory
from mm_core.pnl import Fill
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
from perp_bot.keeper import (
    build_intent,
    build_pause_hold_intent,
    compute_fair_value,
)


def _base_config(**overrides) -> PerpPairConfig:
    params = dict(
        coin="ETH",
        exchange="hyperliquid",
        account_id="mm-test",
        pricing_model="fixed",
        fixed_half_spread_bps=4.0,
        quote_size=0.05,
        price_tick=0.01,
        size_step=0.0001,
        min_quote_notional=10.0,
        quote_post_only_buffer_bps=1.0,
        quote_reprice_bps=2.0,
        maker_fee_bps=0.0,
        taker_fee_bps=4.5,
        min_edge_bps=2.0,
        cancel_latency_s=0.0,
        place_latency_s=0.0,
        max_market_data_age_s=5.0,
        caps=Caps(max_position=0.5, critical_position=1.0),
        risk=RiskConfig(gate=GateConfig(regime_stop=False), toxic_markout_bps=-100.0),
    )
    params.update(overrides)
    return PerpPairConfig(**params)


def _feed_books(bt: Backtest, t0: float, n: int, mid: float = 2000.0, spread: float = 0.2, dt: float = 1.0):
    for i in range(n):
        bt.add_book(
            BacktestBook(
                ts=t0 + i * dt,
                bids=((mid - spread / 2.0, 1.0), (mid - 1.0, 2.0)),
                asks=((mid + spread / 2.0, 1.0), (mid + 1.0, 2.0)),
            )
        )


# ---------------------------------------------------------------------------
# Part A: Cancel-only pause_hold (no flatten)
# ---------------------------------------------------------------------------


def test_build_pause_hold_intent_is_cancel_only_and_stop_quoting_unchanged():
    cfg = _base_config(target_inventory=0.0)
    intent = build_pause_hold_intent(cfg, 0.15)
    assert intent.venue == "hyperliquid"
    assert intent.coin == "ETH"
    assert intent.account_id == "mm-test"
    assert intent.quote is None
    assert intent.current_inventory == pytest.approx(0.15)
    assert intent.target_inventory == pytest.approx(0.15)
    assert intent.urgency == "normal"
    assert intent.strategy_hint == "passive_aggressive"

    urgent = build_pause_hold_intent(cfg, -0.2, urgency="immediate")
    assert urgent.target_inventory == pytest.approx(-0.2)
    assert urgent.current_inventory == pytest.approx(-0.2)
    assert urgent.urgency == "immediate"

    # Existing Decision.STOP_QUOTING behavior for flat-target configs is untouched.
    stop_intent = build_intent(cfg, Decision.STOP_QUOTING, "immediate", 2000.0, 0.15, [], 0.5)
    assert stop_intent.quote is None
    assert stop_intent.target_inventory == pytest.approx(0.0)


def test_backtest_pause_hold_cancels_quotes_and_holds_inventory():
    cfg = _base_config(cancel_latency_s=1.0, place_latency_s=0.0)
    bt = Backtest(cfg, start_equity=1000.0, decision_interval_s=1.0, flatten_at_end=False)

    t0 = 1000.0
    _feed_books(bt, t0, 15, mid=2000.0, dt=1.0)
    # Seed open long inventory within max_position
    bt._pnl.on_fill(Fill(ts=t0, side="buy", price=2000.0, size=0.1, mid_at_fill=2000.0, label="maker"))

    def pause_after_t5(config, inventory, equity, mid_history, ts, mid):
        if ts >= t0 + 5.0:
            return build_pause_hold_intent(config, inventory.position)
        return ExecIntent(
            venue=config.exchange,
            coin=config.coin,
            account_id=config.account_id,
            target_inventory=0.0,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=1998.0, ask_price=2002.0, bid_size=0.05, ask_size=0.05),
        )

    bt.set_strategy(pause_after_t5)
    asyncio.run(bt.run(duration_s=15.0, tick_s=1.0))

    # Quotes were cancelled after cancel_latency_s, and ZERO taker close happened.
    assert bt._resting_orders == []
    assert bt._pnl.position == pytest.approx(0.1)
    assert len(bt._pnl.fills) == 1  # only the seeded fill


def test_backtest_pause_hold_still_flattens_at_end():
    cfg = _base_config(cancel_latency_s=0.0)
    bt = Backtest(cfg, start_equity=1000.0, decision_interval_s=1.0, flatten_at_end=True)
    t0 = 1000.0
    _feed_books(bt, t0, 10, mid=2000.0, dt=1.0)
    bt._pnl.on_fill(Fill(ts=t0, side="buy", price=2000.0, size=0.1, mid_at_fill=2000.0, label="maker"))
    bt.set_strategy(Strategy(cfg, pause_predicate=lambda ts, mid, hist, regime: True))
    asyncio.run(bt.run(duration_s=10.0, tick_s=1.0))

    assert bt._resting_orders == []
    assert bt._pnl.position == pytest.approx(0.0)


@pytest.mark.parametrize(
    ("pos", "equity", "expected_decision"),
    [
        (0.0, 10000.0, Decision.QUOTE),       # normal quoting paused with hold
        (1.2, 10000.0, Decision.DE_RISK),     # > critical_position -> DE_RISK overrides pause
        (0.2, 50.0, Decision.EMERGENCY_EXIT),  # severe drawdown -> EMERGENCY_EXIT overrides pause
    ],
)
def test_strategy_pause_predicate_never_bypasses_risk_exits(pos, equity, expected_decision):
    cfg = _base_config(
        caps=Caps(max_position=0.5, critical_position=1.0),
        risk=RiskConfig(gate=GateConfig(regime_stop=False), toxic_markout_bps=-100.0, max_drawdown_pct=5.0),
    )
    strat = Strategy(cfg, pause_predicate=lambda ts, mid, hist, regime: True)
    if expected_decision == Decision.EMERGENCY_EXIT:
        strat.risk._peak_equity = 1000.0

    inv = PerpInventory(position=pos, _caps=cfg.caps)
    hist = [(100.0, 2000.0), (101.0, 2000.0), (102.0, 2000.0)]
    intent = strat(cfg, inv, equity, hist, 102.0, 2000.0)

    assert strat.last_decision == expected_decision
    assert intent is not None
    assert intent.quote is None
    if expected_decision == Decision.QUOTE:
        assert intent.target_inventory == pytest.approx(pos)
        assert intent.current_inventory == pytest.approx(pos)
        assert intent.urgency == "normal"
    else:
        # DE_RISK and EMERGENCY_EXIT must flatten toward target (0.0), NOT hold pos.
        assert intent.target_inventory == pytest.approx(0.0)
        assert intent.current_inventory == pytest.approx(pos)


# ---------------------------------------------------------------------------
# Part B: Fair-value anchoring (Arms E/F)
# ---------------------------------------------------------------------------


def test_compute_fair_value_clips_to_half_base_half_spread():
    mid = 2000.0
    # Unclipped inside [-2, +2] bps
    assert compute_fair_value(mid, 1.5, 4.0) == pytest.approx(mid * math.exp(1.5 / 1e4))
    assert compute_fair_value(mid, -1.5, 4.0) == pytest.approx(mid * math.exp(-1.5 / 1e4))
    # Clipped at +/- 0.5 * 4.0 = +/- 2.0 bps
    assert compute_fair_value(mid, 10.0, 4.0) == pytest.approx(mid * math.exp(2.0 / 1e4))
    assert compute_fair_value(mid, -10.0, 4.0) == pytest.approx(mid * math.exp(-2.0 / 1e4))
    # Zero base_half_spread_bps -> returns mid
    assert compute_fair_value(mid, 5.0, 0.0) == pytest.approx(mid)

    with pytest.raises(ValueError):
        compute_fair_value(mid, 1.0, -1.0)
    with pytest.raises(ValueError):
        compute_fair_value(0.0, 1.0, 4.0)
    with pytest.raises(ValueError):
        compute_fair_value(mid, float("nan"), 4.0)


@pytest.mark.parametrize("pricing_model", ["fixed", "glft", "legacy"])
def test_build_intent_fair_value_anchors_center_and_min_edge_floor(pricing_model):
    cfg = _base_config(
        pricing_model=pricing_model,
        fixed_half_spread_bps=2.0,
        maker_fee_bps=0.0,
        min_edge_bps=2.0,
        gamma=0.02,
        kappa=0.5,
        arrival_rate_per_s=0.5,
        sigma_bps_sqrt_s=1.0,
        price_tick=None,
    )
    mid = 2000.0
    hist = [(0.0, mid), (1.0, mid + 0.1), (2.0, mid)]
    fv = compute_fair_value(mid, predicted_total_bp=1.5, base_half_spread_bps=2.0)  # +1.0 bp clip
    floor = max(0.0, cfg.maker_fee_bps + cfg.min_edge_bps) / 1e4

    base = build_intent(cfg, Decision.QUOTE, "passive", mid, 0.0, hist, cfg.caps.max_position)
    skewed = build_intent(
        cfg, Decision.QUOTE, "passive", mid, 0.0, hist, cfg.caps.max_position,
        fair_value=fv,
    )
    # Center shifted upward: both bid and ask must strictly shift up relative to unskewed mid quotes.
    assert skewed.quote.bid_price > base.quote.bid_price
    assert skewed.quote.ask_price > base.quote.ask_price
    # Floor is anchored to fair_value, NOT raw mid.
    assert skewed.quote.bid_price <= fv * (1 - floor) + 1e-12
    assert skewed.quote.ask_price >= fv * (1 + floor) - 1e-12
    if pricing_model == "fixed":
        # Clamping to raw mid would have erased skew completely (back to mid*(1-2e-4)).
        assert skewed.quote.bid_price == pytest.approx(fv * (1 - 2e-4))
        assert skewed.quote.bid_price > mid * (1 - 2e-4)

    with pytest.raises(ValueError):
        build_intent(cfg, Decision.QUOTE, "passive", mid, 0.0, hist, cfg.caps.max_position, fair_value=-1.0)
    with pytest.raises(ValueError):
        build_intent(cfg, Decision.QUOTE, "passive", mid, 0.0, hist, cfg.caps.max_position, fair_value=float("nan"))


def test_plan_quote_orders_keeps_post_only_buffer_on_raw_bbo_and_records_prices():
    cfg = _base_config(
        price_tick=0.01,
        quote_post_only_buffer_bps=1.0,  # 1 bp on raw BBO
        min_quote_notional=10.0,
        maker_fee_bps=0.0,
        min_edge_bps=2.0,
        quote_reprice_bps=5.0,
    )
    mid = 2000.0
    best_bid = 1999.90
    best_ask = 2000.10
    fv = compute_fair_value(mid, predicted_total_bp=5.0, base_half_spread_bps=4.0)  # +2 bps -> ~2000.40

    # Desired bid (2000.00) is ABOVE raw best_bid*(1-1bp) = 1999.70001 -> must clamp to raw BBO buffer!
    intent = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=2000.00, ask_price=2000.80, bid_size=0.05, ask_size=0.05),
    )
    plan = plan_quote_orders(
        intent,
        cfg,
        mid=mid,
        ts=100.0,
        last_market_ts=100.0,
        best_bid=best_bid,
        best_ask=best_ask,
        resting_orders=[],
        last_quote_ts=-float("inf"),
        quote_refresh_s=5.0,
        fair_value=fv,
    )
    assert plan.desired_bid_price == pytest.approx(2000.00)
    assert plan.desired_ask_price == pytest.approx(2000.80)
    # Bid clamped to raw best_bid*(1-1e-4) = 1999.70001, rounded down to tick 0.01 -> 1999.70
    assert plan.executable_bid_price == pytest.approx(1999.70)
    # Ask 2000.80 > raw best_ask*(1+1e-4) = 2000.30001 -> stays 2000.80
    assert plan.executable_ask_price == pytest.approx(2000.80)

    # Check fair_value is passed to quote_refresh_reason:
    # Resting bid at 1999.50 has +2.5 bps edge vs mid=2000.0 and +4.5 bps vs fv=2000.40 (always valid).
    # Resting ask at 2000.50 has +2.5 bps edge vs mid=2000.0 (valid),
    # but only +0.5 bps edge vs fv=2000.40 (< min_edge_bps=2.0 -> invalidated!).
    resting = [
        {"side": "bid", "price": 1999.50, "size": 0.05, "placed_at": 99.0},
        {"side": "ask", "price": 2000.50, "size": 0.05, "placed_at": 99.0},
    ]
    fv_plan = plan_quote_orders(
        intent,
        cfg,
        mid=mid,
        ts=100.0,
        last_market_ts=100.0,
        best_bid=best_bid,
        best_ask=best_ask,
        resting_orders=resting,
        last_quote_ts=99.0,
        quote_refresh_s=5.0,
        fair_value=fv,
        per_side_cancel=True,
    )
    assert fv_plan.cancel_sides == ("ask",)
    assert fv_plan.cancel_resting is True

    # Without fair_value (anchored to mid=2000.0), ask at 2000.50 has 2.5 bps edge and 1.5 bps move -> kept!
    mid_plan = plan_quote_orders(
        intent,
        cfg,
        mid=mid,
        ts=100.0,
        last_market_ts=100.0,
        best_bid=best_bid,
        best_ask=best_ask,
        resting_orders=resting,
        last_quote_ts=99.0,
        quote_refresh_s=5.0,
        fair_value=None,
        per_side_cancel=True,
    )
    assert mid_plan.cancel_sides == ()
    assert mid_plan.cancel_resting is False


def test_backtest_decision_record_logs_desired_and_executable_prices(tmp_path):
    log_path = tmp_path / "decisions.jsonl"
    cfg = _base_config(price_tick=0.01, quote_post_only_buffer_bps=1.0, min_edge_bps=2.0)
    bt = Backtest(cfg, start_equity=1000.0, decision_interval_s=1.0, decision_log_path=str(log_path))
    t0 = 1000.0
    _feed_books(bt, t0, 6, mid=2000.0, spread=0.2, dt=1.0)

    class FVStrategy:
        def __init__(self):
            self.last_fair_value = compute_fair_value(2000.0, 2.0, 4.0)  # +2 bps
            self.last_decision = Decision.QUOTE
            self.last_urgency = "passive"

        def __call__(self, config, inventory, equity, mid_history, ts, mid):
            return ExecIntent(
                venue=config.exchange,
                coin=config.coin,
                target_inventory=0.0,
                current_inventory=inventory.position,
                quote=QuoteSpec(bid_price=2000.00, ask_price=2000.80, bid_size=0.05, ask_size=0.05),
            )

    bt.set_strategy(FVStrategy())
    asyncio.run(bt.run(duration_s=6.0, tick_s=1.0))

    records = [json.loads(line) for line in log_path.read_text().splitlines()]
    assert records
    rec = records[-1]
    assert rec["desired_bid_price"] == pytest.approx(2000.00)
    assert rec["desired_ask_price"] == pytest.approx(2000.80)
    assert rec["executable_bid_price"] == pytest.approx(1999.70)
    assert rec["executable_ask_price"] == pytest.approx(2000.80)


# ---------------------------------------------------------------------------
# Part C: Per-side cancel in plan_quote_orders and Backtest.run
# ---------------------------------------------------------------------------


def test_plan_quote_orders_per_side_withdrawal_and_per_order_age():
    cfg = _base_config(price_tick=0.01, quote_reprice_bps=2.0, maker_fee_bps=0.0, min_edge_bps=1.0)
    resting = [
        {"side": "bid", "price": 1999.20, "size": 0.05, "placed_at": 100.0},
        {"side": "ask", "price": 2000.80, "size": 0.05, "placed_at": 103.0},
    ]

    # Ask omitted -> cancel ONLY ask; bid stays valid.
    withdraw_ask = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1999.20, ask_price=None, bid_size=0.05, ask_size=0.0),
    )
    plan_withdraw = plan_quote_orders(
        withdraw_ask, cfg, mid=2000.0, ts=104.0, last_market_ts=104.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0, per_side_cancel=True,
    )
    assert plan_withdraw.cancel_sides == ("ask",)
    assert plan_withdraw.cancel_resting is True
    assert plan_withdraw.needs_refresh is True
    assert plan_withdraw.cancels_needed == 1
    assert plan_withdraw.creates_needed == 0
    assert plan_withdraw.place_orders == ()

    # At ts=105.0, bid age=5.0 >= 5.0 (expired) while ask age=2.0 < 5.0 (fresh) -> cancel ONLY bid!
    both_intent = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1999.20, ask_price=2000.80, bid_size=0.05, ask_size=0.05),
    )
    plan_age = plan_quote_orders(
        both_intent, cfg, mid=2000.0, ts=105.0, last_market_ts=105.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=103.0, quote_refresh_s=5.0, per_side_cancel=True,
    )
    assert plan_age.cancel_sides == ("bid",)
    assert plan_age.cancel_resting is True
    assert plan_age.cancels_needed == 1
    assert plan_age.creates_needed == 1

    # Missing ask with healthy bid -> no cancels, place ONLY ask!
    plan_place_ask = plan_quote_orders(
        both_intent, cfg, mid=2000.0, ts=104.0, last_market_ts=104.0,
        best_bid=1999.90, best_ask=2000.10,
        resting_orders=[resting[0]],
        last_quote_ts=100.0, quote_refresh_s=5.0, per_side_cancel=True,
    )
    assert plan_place_ask.cancel_sides == ()
    assert plan_place_ask.cancel_resting is False
    assert plan_place_ask.needs_refresh is True
    assert [o.side for o in plan_place_ask.place_orders] == ["ask"]
    assert plan_place_ask.cancels_needed == 0
    assert plan_place_ask.creates_needed == 1

    # Pending-cancel ask is not double-cancelled or duplicated in place_orders.
    pending_resting = [
        {"side": "bid", "price": 1999.20, "size": 0.05, "placed_at": 100.0},
        {"side": "ask", "price": 2000.80, "size": 0.05, "placed_at": 100.0, "cancel_at": 105.0},
    ]
    plan_pending = plan_quote_orders(
        both_intent, cfg, mid=2000.0, ts=104.0, last_market_ts=104.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=pending_resting,
        last_quote_ts=100.0, quote_refresh_s=5.0, per_side_cancel=True,
    )
    assert plan_pending.cancel_sides == ()
    assert plan_pending.cancel_resting is False
    assert plan_pending.place_orders == ()
    assert plan_pending.cancels_needed == 0


def test_plan_quote_orders_and_backtest_default_whole_pair_behavior():
    cfg = _base_config(
        price_tick=0.01, quote_reprice_bps=2.0, maker_fee_bps=0.0, min_edge_bps=1.0,
        cancel_latency_s=1.5, place_latency_s=0.0, quote_post_only_buffer_bps=0.0,
    )
    resting = [
        {"side": "bid", "price": 1999.20, "size": 0.05, "placed_at": 100.0},
        {"side": "ask", "price": 2000.80, "size": 0.05, "placed_at": 100.0},
    ]
    withdraw_ask = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1999.20, ask_price=None, bid_size=0.05, ask_size=0.0),
    )
    # Default per_side_cancel=False cancels BOTH sides and reports cancel_sides=("bid", "ask").
    whole_plan = plan_quote_orders(
        withdraw_ask, cfg, mid=2000.0, ts=104.0, last_market_ts=104.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0,
    )
    assert whole_plan.cancel_resting is True
    assert whole_plan.cancel_sides == ("bid", "ask")
    assert whole_plan.cancels_needed == 2

    # Backtest default per_side_cancel=False cancels both sides when only ask moves.
    bt = Backtest(cfg, start_equity=1000.0, decision_interval_s=1.0, quote_refresh_s=100.0)
    t0 = 1000.0
    for i in range(6):
        bt.add_book(
            BacktestBook(
                ts=t0 + i,
                bids=((1999.0, 3.0), (1998.0, 5.0)),
                asks=((2001.0, 2.0), (2002.0, 4.0)),
            )
        )

    def move_ask_only(config, inventory, equity, mid_history, ts, mid):
        ask_p = 2002.0 if ts >= t0 + 4.0 else 2001.0
        return ExecIntent(
            venue=config.exchange,
            coin=config.coin,
            target_inventory=0.0,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=1999.0, ask_price=ask_p, bid_size=0.05, ask_size=0.05),
        )

    bt.set_strategy(move_ask_only)
    asyncio.run(bt.run(duration_s=5.0, tick_s=1.0))
    assert len(bt._cancel_timestamps) == 2
    assert all(o.get("cancel_at") == pytest.approx(t0 + 5.5) for o in bt._resting_orders)


def test_backtest_per_side_replace_preserves_queue_priority_zero_latency():
    cfg = _base_config(
        cancel_latency_s=0.0, place_latency_s=0.0, quote_reprice_bps=2.0,
        quote_post_only_buffer_bps=0.0,
    )
    bt = Backtest(
        cfg, start_equity=1000.0, decision_interval_s=1.0, quote_refresh_s=100.0,
        per_side_cancel=True,
    )
    t0 = 1000.0
    for i in range(6):
        bt.add_book(
            BacktestBook(
                ts=t0 + i,
                bids=((1999.0, 3.0), (1998.0, 5.0)),
                asks=((2001.0, 2.0), (2002.0, 4.0)),
            )
        )

    def move_ask_only(config, inventory, equity, mid_history, ts, mid):
        ask_p = 2002.0 if ts >= t0 + 4.0 else 2001.0
        return ExecIntent(
            venue=config.exchange,
            coin=config.coin,
            target_inventory=0.0,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=1999.0, ask_price=ask_p, bid_size=0.05, ask_size=0.05),
        )

    # Consume 2.0 of the 3.0 bid queue at t0+3.5 (before ask moves at t0+4.0)
    bt.load_trades([Backtrade(ts=t0 + 3.5, side="sell", price=1999.0, size=2.0)])
    bt.set_strategy(move_ask_only)
    asyncio.run(bt.run(duration_s=6.0, tick_s=1.0))

    bid = next(o for o in bt._resting_orders if o["side"] == "bid")
    ask = next(o for o in bt._resting_orders if o["side"] == "ask")
    # Bid survived untouched: placed on 3rd snapshot (t0+2.0), kept original placed_at AND reduced queue_ahead (3.0 - 2.0 = 1.0)!
    assert bid["placed_at"] == pytest.approx(t0 + 2.0)
    assert bid["queue_ahead"] == pytest.approx(1.0)
    # Ask was cancelled and immediately replaced at t0+4.0 with fresh queue ahead (4.0 at 2002.0).
    assert ask["price"] == pytest.approx(2002.0)
    assert ask["placed_at"] == pytest.approx(t0 + 4.0)
    assert ask["queue_ahead"] == pytest.approx(4.0)
    assert len(bt._cancel_timestamps) == 1
    assert len(bt._create_timestamps) == 3  # initial bid + initial ask + replaced ask


def test_backtest_per_side_replace_with_cancel_latency_waits_for_cancel():
    cfg = _base_config(
        cancel_latency_s=1.5, place_latency_s=0.0, quote_reprice_bps=2.0,
        quote_post_only_buffer_bps=0.0,
    )
    bt = Backtest(
        cfg, start_equity=1000.0, decision_interval_s=1.0, quote_refresh_s=100.0,
        per_side_cancel=True,
    )
    t0 = 1000.0
    for i in range(8):
        bt.add_book(
            BacktestBook(
                ts=t0 + i,
                bids=((1999.0, 3.0), (1998.0, 5.0)),
                asks=((2001.0, 2.0), (2002.0, 4.0)),
            )
        )

    def move_ask_only(config, inventory, equity, mid_history, ts, mid):
        ask_p = 2002.0 if ts >= t0 + 4.0 else 2001.0
        return ExecIntent(
            venue=config.exchange,
            coin=config.coin,
            target_inventory=0.0,
            current_inventory=inventory.position,
            quote=QuoteSpec(bid_price=1999.0, ask_price=ask_p, bid_size=0.05, ask_size=0.05),
        )

    bt.load_trades([Backtrade(ts=t0 + 3.5, side="sell", price=1999.0, size=2.0)])
    bt.set_strategy(move_ask_only)
    asyncio.run(bt.run(duration_s=5.0, tick_s=1.0))

    # At t0+4.0: ask cancel scheduled at t0+5.5 (still pending), bid completely untouched.
    bid = next(o for o in bt._resting_orders if o["side"] == "bid")
    ask = next(o for o in bt._resting_orders if o["side"] == "ask")
    assert bid["placed_at"] == pytest.approx(t0 + 2.0)
    assert bid["queue_ahead"] == pytest.approx(1.0)
    assert bid.get("cancel_at") is None
    assert ask["price"] == pytest.approx(2001.0)
    assert ask["cancel_at"] == pytest.approx(t0 + 5.5)

    # Run through t0+8.0: ask finished cancelling at t0+5.5, replaced at t0+6.0; bid STILL untouched.
    bt2 = Backtest(
        cfg, start_equity=1000.0, decision_interval_s=1.0, quote_refresh_s=100.0,
        per_side_cancel=True,
    )
    for i in range(8):
        bt2.add_book(
            BacktestBook(
                ts=t0 + i,
                bids=((1999.0, 3.0), (1998.0, 5.0)),
                asks=((2001.0, 2.0), (2002.0, 4.0)),
            )
        )
    bt2.load_trades([Backtrade(ts=t0 + 3.5, side="sell", price=1999.0, size=2.0)])
    bt2.set_strategy(move_ask_only)
    asyncio.run(bt2.run(duration_s=8.0, tick_s=1.0))

    bid2 = next(o for o in bt2._resting_orders if o["side"] == "bid")
    ask2 = next(o for o in bt2._resting_orders if o["side"] == "ask")
    assert bid2["placed_at"] == pytest.approx(t0 + 2.0)
    assert bid2["queue_ahead"] == pytest.approx(1.0)
    assert ask2["price"] == pytest.approx(2002.0)
    assert ask2["placed_at"] == pytest.approx(t0 + 6.0)
    assert ask2["queue_ahead"] == pytest.approx(4.0)
    assert len(bt2._cancel_timestamps) == 1
    assert len(bt2._create_timestamps) == 3


def test_plan_quote_orders_per_side_rate_limits():
    cfg = _base_config(price_tick=0.01, quote_reprice_bps=2.0, maker_fee_bps=0.0, min_edge_bps=1.0)
    resting = [
        {"side": "bid", "price": 1999.20, "size": 0.05, "placed_at": 100.0},
        {"side": "ask", "price": 2000.80, "size": 0.05, "placed_at": 100.0},
    ]
    reprice_ask = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1999.20, ask_price=2002.00, bid_size=0.05, ask_size=0.05),
    )

    # Exactly 1 cancel + 1 create left in budget -> per-side replace is ALLOWED.
    ok = plan_quote_orders(
        reprice_ask, cfg, mid=2000.0, ts=101.0, last_market_ts=101.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0,
        max_cancels_per_min=2, max_creates_per_min=2,
        cancel_timestamps=[90.0], create_timestamps=[90.0],
        per_side_cancel=True,
    )
    assert ok.deferred_by_rate_budget is False
    assert ok.cancel_sides == ("ask",)
    assert ok.cancels_needed == 1
    assert ok.creates_needed == 1

    # 0 cancels left -> deferred.
    no_cancel = plan_quote_orders(
        reprice_ask, cfg, mid=2000.0, ts=101.0, last_market_ts=101.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0,
        max_cancels_per_min=2, max_creates_per_min=10,
        cancel_timestamps=[90.0, 95.0], create_timestamps=[],
        per_side_cancel=True,
    )
    assert no_cancel.deferred_by_rate_budget is True
    assert no_cancel.cancel_sides == ()
    assert no_cancel.cancel_resting is False

    # 0 creates left -> deferred (does not orphan ask by cancelling without replace budget).
    no_create = plan_quote_orders(
        reprice_ask, cfg, mid=2000.0, ts=101.0, last_market_ts=101.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0,
        max_cancels_per_min=10, max_creates_per_min=2,
        cancel_timestamps=[], create_timestamps=[90.0, 95.0],
        per_side_cancel=True,
    )
    assert no_create.deferred_by_rate_budget is True
    assert no_create.cancel_sides == ()
    assert no_create.cancel_resting is False
    assert no_create.place_orders == ()

    # Pure withdrawal (0 creates needed) succeeds even when create budget is exhausted!
    withdraw_ask = ExecIntent(
        venue="hyperliquid",
        coin="ETH",
        target_inventory=0.0,
        current_inventory=0.0,
        quote=QuoteSpec(bid_price=1999.20, ask_price=None, bid_size=0.05, ask_size=0.0),
    )
    withdraw_ok = plan_quote_orders(
        withdraw_ask, cfg, mid=2000.0, ts=101.0, last_market_ts=101.0,
        best_bid=1999.90, best_ask=2000.10, resting_orders=resting,
        last_quote_ts=100.0, quote_refresh_s=5.0,
        max_cancels_per_min=2, max_creates_per_min=2,
        cancel_timestamps=[90.0], create_timestamps=[90.0, 95.0],
        per_side_cancel=True,
    )
    assert withdraw_ok.deferred_by_rate_budget is False
    assert withdraw_ok.cancel_sides == ("ask",)
    assert withdraw_ok.creates_needed == 0
