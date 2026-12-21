"""Tests for §4 Arms A-F replay harness, calibration, stresses, and counterfactuals."""

from __future__ import annotations

import copy
import math
import pytest

from mm_core.inventory import Caps, PerpInventory
from mm_core.risk_policy import Decision, RiskConfig

from perp_bot.backtest import Backtest, BacktestBook, Backtrade, Strategy
from perp_bot.config import PerpPairConfig
from perp_bot.p1_arms import (
    HL_HALF_SPREAD_GRID_BPS,
    LIGHTER_HALF_SPREAD_GRID_BPS,
    ArmPolicyStrategy,
    ArmReplayResult,
    ExternalSignalPoint,
    P1ReplayParams,
    UptimeStats,
    calibrate_uptime_threshold,
    compute_uptime_stats,
    delay_external_signals,
    generate_random_block_mask,
    run_arm_replay,
    run_economic_stresses,
    run_latency_sweep,
    shift_signals_by_seconds,
)


def _cfg(
    *,
    exchange: str = "lighter",
    coin: str = "ETH",
    fixed_half_spread_bps: float = 2.5,
    maker_fee_bps: float = 0.0,
    taker_fee_bps: float = 0.0,
    min_edge_bps: float = 0.0,
    post_only_buffer_bps: float = 1.0,
    reprice_bps: float = 2.0,
    quote_size: float = 0.05,
    max_position: float = 0.25,
    critical_position: float = 0.50,
    place_latency_s: float = 0.0,
    cancel_latency_s: float = 0.0,
    close_slippage_bps: float = 2.0,
    leverage: int = 4,
    price_tick: float | None = 0.01,
    daily_stop_dd: float = 0.01,
) -> PerpPairConfig:
    return PerpPairConfig(
        coin=coin,
        exchange=exchange,
        pricing_model="fixed",
        fixed_half_spread_bps=fixed_half_spread_bps,
        maker_fee_bps=maker_fee_bps,
        taker_fee_bps=taker_fee_bps,
        min_edge_bps=min_edge_bps,
        quote_post_only_buffer_bps=post_only_buffer_bps,
        quote_reprice_bps=reprice_bps,
        quote_size=quote_size,
        leverage=leverage,
        place_latency_s=place_latency_s,
        cancel_latency_s=cancel_latency_s,
        close_slippage_bps=close_slippage_bps,
        price_tick=price_tick,
        caps=Caps(max_position=max_position, critical_position=critical_position),
        risk=RiskConfig(max_drawdown_pct=daily_stop_dd * 100.0),
    )


def _book(
    ts: float,
    mid: float = 2000.0,
    half_spread_bps: float = 0.5,
    level_size: float = 1.0,
    n_levels: int = 10,
    step_bps: float = 1.0,
    rx_ts: float | None = None,
) -> BacktestBook:
    bids = tuple(
        (round(mid * (1.0 - (half_spread_bps + i * step_bps) / 1e4), 2), level_size)
        for i in range(n_levels)
    )
    asks = tuple(
        (round(mid * (1.0 + (half_spread_bps + i * step_bps) / 1e4), 2), level_size)
        for i in range(n_levels)
    )
    return BacktestBook(ts=ts, bids=bids, asks=asks, venue_ts=ts, rx_ts=ts if rx_ts is None else rx_ts)


def _flat_books(t0: float, n: int, dt: float = 1.0, mid: float = 2000.0) -> list[BacktestBook]:
    return [_book(t0 + i * dt, mid=mid) for i in range(n)]


def _history(t0: float, n: int = 10, mid: float = 2000.0) -> list[tuple[float, float]]:
    return [(t0 + i, mid) for i in range(n)]


def _sig(
    rx_ts: float,
    *,
    pred: float = 0.0,
    bid_score: float = 1.0,
    ask_score: float = 1.0,
    bid_rem: float = 1.0,
    ask_rem: float = 1.0,
    healthy: bool = True,
    local_vol: float = 1.0,
    local_bid_score: float = 0.5,
    local_ask_score: float = 0.5,
    local_pred: float = 0.0,
    local_bid_rem: float = 0.5,
    local_ask_rem: float = 0.5,
) -> ExternalSignalPoint:
    return ExternalSignalPoint(
        rx_ts=rx_ts,
        predicted_total_bp=pred,
        bid_score_bp=bid_score,
        ask_score_bp=ask_score,
        bid_remaining_edge_bp=bid_rem,
        ask_remaining_edge_bp=ask_rem,
        external_healthy=healthy,
        local_vol_60s_bps=local_vol,
        local_bid_score_bp=local_bid_score,
        local_ask_score_bp=local_ask_score,
        local_predicted_total_bp=local_pred,
        local_bid_remaining_edge_bp=local_bid_rem,
        local_ask_remaining_edge_bp=local_ask_rem,
    )


# ---------------------------------------------------------------------------
# 1. Constants & config defaults
# ---------------------------------------------------------------------------


def test_predeclared_grids_and_p0_defaults():
    assert LIGHTER_HALF_SPREAD_GRID_BPS == (1.5, 2.5, 4.0)
    assert HL_HALF_SPREAD_GRID_BPS == (2.5, 4.0)

    p = P1ReplayParams()
    assert p.quote_notional_usd == 100.0
    assert p.max_quotes_inventory == 5
    assert p.start_equity_usd == 300.0
    assert p.leverage == 4.0
    assert p.daily_stop_dd == 0.01
    assert p.post_only_buffer_bps == 1.0
    assert p.reprice_bps == 2.0
    assert p.quote_refresh_s == 5.0
    assert p.decision_interval_s == 1.0
    assert p.base_half_spread_bps == 2.5


def test_external_signal_point_defaults():
    s = ExternalSignalPoint(
        rx_ts=10.0,
        predicted_total_bp=0.5,
        bid_score_bp=1.0,
        ask_score_bp=1.2,
        bid_remaining_edge_bp=0.8,
        ask_remaining_edge_bp=0.9,
    )
    assert s.external_healthy is True
    assert s.local_vol_60s_bps == 0.0
    assert s.local_bid_score_bp == 0.0
    assert s.local_ask_score_bp == 0.0
    assert s.local_predicted_total_bp == 0.0
    assert s.local_bid_remaining_edge_bp == 0.0
    assert s.local_ask_remaining_edge_bp == 0.0


def test_invalid_arm_raises():
    cfg = _cfg()
    with pytest.raises(ValueError, match="arm"):
        ArmPolicyStrategy(config=cfg, arm="Z")
    with pytest.raises(ValueError, match="arm"):
        run_arm_replay(cfg, _flat_books(0.0, 5), [], [], "UNKNOWN", [])


# ---------------------------------------------------------------------------
# 2. Causal backward join (rx_ts <= t)
# ---------------------------------------------------------------------------


def test_causal_backward_join_never_looks_ahead():
    cfg = _cfg()
    inv = PerpInventory(position=0.0, _caps=cfg.caps)
    hist = _history(100.0, 10)
    # Intentionally unsorted; future signal at t=115.0 must NOT be visible at t=110.0
    sigs = [
        _sig(115.0, pred=5.0, bid_score=10.0, ask_score=10.0, healthy=True),
        _sig(109.0, pred=0.0, bid_score=-5.0, ask_score=-5.0, healthy=True),
        _sig(110.0, pred=0.0, bid_score=5.0, ask_score=5.0, healthy=True),
    ]
    strat = ArmPolicyStrategy(
        config=cfg,
        arm="E",
        signals=sigs,
        entry_threshold_bp=0.0,
        reentry_consecutive=1,
    )
    # Before first rx_ts -> pause hold (no quote)
    intent_early = strat(cfg, inv, 300.0, hist, 108.0, 2000.0)
    assert intent_early is not None and intent_early.quote is None
    assert intent_early.target_inventory == 0.0

    # At t=109.0 -> sees negative score -> pauses
    intent_neg = strat(cfg, inv, 300.0, hist, 109.0, 2000.0)
    assert intent_neg is not None and intent_neg.quote is None

    # At t=110.0 -> sees rx_ts=110.0 (exact match OK), NOT rx_ts=115.0 (pred=5.0)
    intent_ok = strat(cfg, inv, 300.0, hist, 110.0, 2000.0)
    assert intent_ok is not None and intent_ok.quote is not None
    assert strat.last_fair_value == pytest.approx(2000.0)

    # At t=115.0 -> now sees pred=5.0 (clipped to +1.25 bp = 0.5 * 2.5 bp)
    intent_later = strat(cfg, inv, 300.0, hist, 115.0, 2000.0)
    assert intent_later is not None and intent_later.quote is not None
    assert strat.last_fair_value == pytest.approx(2000.0 * math.exp(1.25 / 1e4))


# ---------------------------------------------------------------------------
# 3. Arms A, B, C twins, D, E, F behavior & risk overrides
# ---------------------------------------------------------------------------


def test_arm_a_always_quotes_symmetric():
    cfg = _cfg(fixed_half_spread_bps=4.0)
    inv = PerpInventory(position=0.0, _caps=cfg.caps)
    hist = _history(0.0, 10)
    strat = ArmPolicyStrategy(config=cfg, arm="A", signals=[])
    intent = strat(cfg, inv, 300.0, hist, 10.0, 2000.0)
    assert intent is not None and intent.quote is not None
    assert strat.last_fair_value is None
    # Symmetric around mid=2000.0
    assert (2000.0 - intent.quote.bid_price) == pytest.approx(
        intent.quote.ask_price - 2000.0, abs=0.02
    )


def test_arm_b_random_block_mask_deterministic_and_pauses_without_flatten():
    m1 = generate_random_block_mask(0.0, 10_000.0, target_uptime=0.10, mean_block_s=30.0, seed=42)
    m2 = generate_random_block_mask(0.0, 10_000.0, target_uptime=0.10, mean_block_s=30.0, seed=42)
    m3 = generate_random_block_mask(0.0, 10_000.0, target_uptime=0.10, mean_block_s=30.0, seed=99)
    assert m1 == m2
    assert m1 != m3
    assert len(m1) > 0
    for (s1, e1), (s2, e2) in zip(m1, m1[1:]):
        assert 0.0 <= s1 < e1 <= s2 < e2 <= 10_000.0
    uptime = sum(e - s for s, e in m1) / 10_000.0
    assert 0.03 <= uptime <= 0.20

    assert generate_random_block_mask(0.0, 100.0, target_uptime=0.0, mean_block_s=10.0, seed=1) == ()
    assert generate_random_block_mask(0.0, 100.0, target_uptime=1.0, mean_block_s=10.0, seed=1) == ((0.0, 100.0),)

    cfg = _cfg()
    inv = PerpInventory(position=0.10, _caps=cfg.caps)
    hist = _history(0.0, 10)
    strat = ArmPolicyStrategy(config=cfg, arm="B", active_blocks=((10.0, 20.0),))
    # Inside block -> quote
    q = strat(cfg, inv, 300.0, hist, 15.0, 2000.0)
    assert q is not None and q.quote is not None
    # Outside block -> pause_hold (holds inventory 0.10, never flattens!)
    p = strat(cfg, inv, 300.0, hist, 25.0, 2000.0)
    assert p is not None and p.quote is None
    assert p.target_inventory == pytest.approx(0.10)
    assert p.current_inventory == pytest.approx(0.10)


def test_arm_d_requires_two_consecutive_healthy_decisions_and_holds_inventory():
    cfg = _cfg()
    inv = PerpInventory(position=0.10, _caps=cfg.caps)
    hist = _history(0.0, 10)
    sigs = [
        _sig(10.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(11.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(12.0, bid_score=1.0, ask_score=1.0, healthy=False),
        _sig(13.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(14.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(15.0, bid_score=0.05, ask_score=1.0, healthy=True),  # below threshold 0.1
        _sig(16.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(17.0, bid_score=1.0, ask_score=1.0, healthy=True),
    ]
    strat = ArmPolicyStrategy(
        config=cfg,
        arm="D",
        signals=sigs,
        entry_threshold_bp=0.1,
        reentry_consecutive=2,
    )
    # Tick 10: 1st qualifying -> still paused, holds inventory
    i10 = strat(cfg, inv, 300.0, hist, 10.0, 2000.0)
    assert i10 is not None and i10.quote is None and i10.target_inventory == pytest.approx(0.10)
    # Tick 11: 2nd consecutive qualifying -> admitted!
    i11 = strat(cfg, inv, 300.0, hist, 11.0, 2000.0)
    assert i11 is not None and i11.quote is not None
    # Tick 12: unhealthy -> paused, holds inventory (no flatten!)
    i12 = strat(cfg, inv, 300.0, hist, 12.0, 2000.0)
    assert i12 is not None and i12.quote is None and i12.target_inventory == pytest.approx(0.10)
    # Tick 13: 1st healthy after pause -> STILL paused
    i13 = strat(cfg, inv, 300.0, hist, 13.0, 2000.0)
    assert i13 is not None and i13.quote is None
    # Tick 14: 2nd healthy after pause -> re-enters!
    i14 = strat(cfg, inv, 300.0, hist, 14.0, 2000.0)
    assert i14 is not None and i14.quote is not None
    # Tick 15: min(bid, ask) score <= threshold -> pauses
    i15 = strat(cfg, inv, 300.0, hist, 15.0, 2000.0)
    assert i15 is not None and i15.quote is None and i15.target_inventory == pytest.approx(0.10)
    # Tick 16: 1st qualifying -> still paused; Tick 17: re-enters
    assert strat(cfg, inv, 300.0, hist, 16.0, 2000.0).quote is None
    assert strat(cfg, inv, 300.0, hist, 17.0, 2000.0).quote is not None


def test_arm_d_pause_hold_zero_taker_liquidation_in_backtest():
    cfg = _cfg(maker_fee_bps=0.0, taker_fee_bps=5.0, close_slippage_bps=2.0)
    books = _flat_books(100.0, 15, dt=1.0, mid=2000.0)
    # Hit our resting bid at t=105 to build inventory, then pause at t=106..114
    trades = [Backtrade(ts=105.0, side="sell", price=1990.0, size=0.05)]
    sigs = [
        _sig(100.0, bid_score=1.0, ask_score=1.0, healthy=True),
        _sig(106.0, bid_score=-1.0, ask_score=-1.0, healthy=True),
    ]
    res = run_arm_replay(
        cfg,
        books,
        trades,
        [],
        "D",
        sigs,
        start_equity=300.0,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
        flatten_at_end=False,
        reentry_consecutive=1,
    )
    assert res.n_fills == 1
    # Maker fee is 0 bps, and pause MUST NOT flatten via taker -> fee_pnl must be 0.0!
    assert res.fee_pnl == pytest.approx(0.0)


def test_risk_exits_override_arm_d_pause():
    cfg = _cfg(max_position=0.25, critical_position=0.50)
    hist = _history(0.0, 10)
    # Unhealthy signal would pause Arm D, but risk exits must override.
    sigs = [_sig(0.0, bid_score=-10.0, ask_score=-10.0, healthy=False)]
    strat = ArmPolicyStrategy(config=cfg, arm="D", signals=sigs, entry_threshold_bp=5.0)

    # DE_RISK: position above critical_position (0.60 > 0.50) with plenty of margin
    inv_derisk = PerpInventory(position=0.60, _caps=cfg.caps)
    intent_dr = strat(cfg, inv_derisk, 2000.0, hist, 10.0, 2000.0)
    assert strat.last_decision == Decision.DE_RISK
    assert intent_dr is not None and intent_dr.quote is None
    assert intent_dr.target_inventory == pytest.approx(0.0)  # overrides pause hold!

    # EMERGENCY_EXIT: drawdown > 1% (1900 vs peak 2000 = 5.0%)
    inv_emg = PerpInventory(position=0.10, _caps=cfg.caps)
    intent_em = strat(cfg, inv_emg, 1900.0, hist, 11.0, 2000.0)
    assert strat.last_decision == Decision.EMERGENCY_EXIT
    assert intent_em is not None and intent_em.quote is None
    assert intent_em.target_inventory == pytest.approx(0.0)
    assert intent_em.urgency == "emergency"


def test_arm_e_fair_value_skew_clipped_and_directional():
    cfg = _cfg(fixed_half_spread_bps=4.0, price_tick=0.01)
    inv = PerpInventory(position=0.0, _caps=cfg.caps)
    hist = _history(0.0, 10)
    sigs = [
        _sig(10.0, pred=10.0, bid_score=1.0, ask_score=1.0),   # clipped to +2.0 bps
        _sig(11.0, pred=-10.0, bid_score=1.0, ask_score=1.0),  # clipped to -2.0 bps
    ]
    strat = ArmPolicyStrategy(
        config=cfg,
        arm="E",
        signals=sigs,
        base_half_spread_bps=4.0,
        reentry_consecutive=1,
    )
    up = strat(cfg, inv, 300.0, hist, 10.0, 2000.0)
    assert strat.last_fair_value == pytest.approx(2000.0 * math.exp(2.0 / 1e4))
    dn = strat(cfg, inv, 300.0, hist, 11.0, 2000.0)
    assert strat.last_fair_value == pytest.approx(2000.0 * math.exp(-2.0 / 1e4))
    assert up.quote.bid_price > dn.quote.bid_price
    assert up.quote.ask_price > dn.quote.ask_price


def test_local_twins_ignore_external_and_support_health_mask_only():
    cfg = _cfg(fixed_half_spread_bps=4.0)
    inv = PerpInventory(position=0.0, _caps=cfg.caps)
    hist = _history(0.0, 10)
    # External says unhealthy + huge negative score + huge pred, local says healthy + positive
    sigs = [
        _sig(
            10.0,
            pred=10.0,
            bid_score=-10.0,
            ask_score=-10.0,
            healthy=False,
            local_vol=1.5,
            local_bid_score=2.0,
            local_ask_score=2.0,
            local_pred=0.0,
        )
    ]
    twin = ArmPolicyStrategy(
        config=cfg,
        arm="C_E",
        signals=sigs,
        entry_threshold_bp=0.5,
        reentry_consecutive=1,
        local_max_vol_60s_bps=3.0,
    )
    intent = twin(cfg, inv, 300.0, hist, 10.0, 2000.0)
    assert intent is not None and intent.quote is not None
    # Uses local_pred (0.0), NOT external pred (10.0)
    assert twin.last_fair_value == pytest.approx(2000.0)

    # Local vol filter blocks when local_vol > local_max_vol_60s_bps
    twin_vol = ArmPolicyStrategy(
        config=cfg,
        arm="C_D",
        signals=sigs,
        entry_threshold_bp=0.5,
        reentry_consecutive=1,
        local_max_vol_60s_bps=1.0,
    )
    assert twin_vol(cfg, inv, 300.0, hist, 10.0, 2000.0).quote is None

    # health_mask_only applies external_healthy mask while keeping local prices
    twin_mask = ArmPolicyStrategy(
        config=cfg,
        arm="C_E",
        signals=sigs,
        entry_threshold_bp=0.5,
        reentry_consecutive=1,
        health_mask_only=True,
    )
    assert twin_mask(cfg, inv, 300.0, hist, 10.0, 2000.0).quote is None


def test_arm_f_withdraws_only_threatened_side_and_keeps_healthy_queue_priority():
    cfg = _cfg(fixed_half_spread_bps=4.0, post_only_buffer_bps=1.0, reprice_bps=2.0)
    inv = PerpInventory(position=0.0, _caps=cfg.caps)
    hist = _history(0.0, 10)
    sigs = [
        _sig(10.0, bid_rem=-0.5, ask_rem=0.5),
        _sig(11.0, bid_rem=0.5, ask_rem=-0.5),
        _sig(12.0, bid_rem=-0.5, ask_rem=-0.5),
    ]
    strat = ArmPolicyStrategy(config=cfg, arm="F", signals=sigs, reentry_consecutive=1)
    # Only bid threatened -> bid withdrawn, ask kept
    i_bid_out = strat(cfg, inv, 300.0, hist, 10.0, 2000.0)
    assert i_bid_out.quote is not None
    assert i_bid_out.quote.bid_price is None and i_bid_out.quote.bid_size == 0.0
    assert i_bid_out.quote.ask_price is not None and i_bid_out.quote.ask_size > 0.0
    # Only ask threatened -> ask withdrawn, bid kept
    i_ask_out = strat(cfg, inv, 300.0, hist, 11.0, 2000.0)
    assert i_ask_out.quote is not None
    assert i_ask_out.quote.ask_price is None and i_ask_out.quote.ask_size == 0.0
    assert i_ask_out.quote.bid_price is not None and i_ask_out.quote.bid_size > 0.0
    # Both threatened -> pause_hold
    i_both = strat(cfg, inv, 300.0, hist, 12.0, 2000.0)
    assert i_both.quote is None and i_both.target_inventory == pytest.approx(0.0)

    # Full replay test: ask stays resting with original queue_ahead when bid is pulled
    books = _flat_books(100.0, 12, dt=1.0, mid=2000.0)
    strat_f = ArmPolicyStrategy(
        config=cfg,
        arm="F",
        signals=[
            _sig(100.0, bid_rem=1.0, ask_rem=1.0),
            _sig(104.0, bid_rem=-1.0, ask_rem=1.0),  # pull ONLY bid before refresh
        ],
        reentry_consecutive=1,
    )
    bt = Backtest(cfg, start_equity=300.0, decision_interval_s=1.0, quote_refresh_s=5.0, per_side_cancel=True)
    for b in books:
        bt.add_book(b)
    bt.set_strategy(strat_f)
    import asyncio
    # Run through t=105 (ask placed at t=102 when len(mid_history) > 2 should remain with placed_at=102!)
    asyncio.run(bt.run(duration_s=5.0, tick_s=1.0))
    ask_orders = [o for o in bt._resting_orders if o["side"] == "ask"]
    bid_orders = [o for o in bt._resting_orders if o["side"] == "bid"]
    assert len(ask_orders) == 1
    assert len(bid_orders) == 0
    assert ask_orders[0]["placed_at"] == pytest.approx(102.0)


# ---------------------------------------------------------------------------
# 4. Resting-interval uptime & training-only threshold calibration
# ---------------------------------------------------------------------------


def test_compute_uptime_stats_union_bid_ask_two_sided():
    stats = compute_uptime_stats(
        intervals_bid=[(0.0, 5.0), (4.0, 10.0), (20.0, 30.0)],   # merged: [0,10], [20,30] -> 20s
        intervals_ask=[(5.0, 15.0), (25.0, 40.0)],               # merged: [5,15], [25,40] -> 25s
        t0=0.0,
        t_end=50.0,
    )
    assert isinstance(stats, UptimeStats)
    assert stats.wall_s == pytest.approx(50.0)
    assert stats.uptime_bid == pytest.approx(20.0 / 50.0)
    assert stats.uptime_ask == pytest.approx(25.0 / 50.0)
    # Union: [0,15], [20,40] -> 35s
    assert stats.uptime_union == pytest.approx(35.0 / 50.0)
    # Intersection (two-sided): [5,10], [25,30] -> 10s
    assert stats.uptime_two_sided == pytest.approx(10.0 / 50.0)

    # Clipping outside [t0, t_end]
    clipped = compute_uptime_stats([(-10.0, 5.0)], [(5.0, 120.0)], 0.0, 10.0)
    assert clipped.uptime_bid == pytest.approx(0.5)
    assert clipped.uptime_ask == pytest.approx(0.5)
    assert clipped.uptime_union == pytest.approx(1.0)
    assert clipped.uptime_two_sided == pytest.approx(0.0)


def test_run_arm_replay_uptime_includes_pending_cancels_until_cancel_at():
    books = _flat_books(100.0, 20, dt=1.0, mid=2000.0)
    # Active from t=100..105, paused at t=106 onward
    sigs = [
        _sig(100.0, bid_score=1.0, ask_score=1.0),
        _sig(106.0, bid_score=-1.0, ask_score=-1.0),
    ]
    res_fast = run_arm_replay(
        _cfg(cancel_latency_s=0.0),
        books, [], [], "D", sigs,
        decision_interval_s=1.0, quote_refresh_s=5.0, reentry_consecutive=1,
    )
    res_slow = run_arm_replay(
        _cfg(cancel_latency_s=2.0),
        books, [], [], "D", sigs,
        decision_interval_s=1.0, quote_refresh_s=5.0, reentry_consecutive=1,
    )
    # Pending cancel rests for 2 extra seconds -> strictly higher uptime!
    assert res_slow.uptime_union > res_fast.uptime_union
    assert (res_slow.uptime_union - res_fast.uptime_union) * 19.0 == pytest.approx(2.0, abs=0.1)


def test_calibrate_uptime_threshold_converges_monotonically():
    # 100 s tape; score linearly drops from 10 to 0 across the tape
    books = _flat_books(0.0, 105, dt=1.0, mid=2000.0)
    sigs = [
        _sig(float(t), bid_score=10.0 * (1.0 - t / 100.0), ask_score=10.0 * (1.0 - t / 100.0))
        for t in range(105)
    ]
    cfg = _cfg()

    def run_fn(threshold: float) -> float:
        return run_arm_replay(
            cfg, books, [], [], "D", sigs,
            entry_threshold_bp=threshold,
            decision_interval_s=1.0,
            quote_refresh_s=5.0,
            reentry_consecutive=2,
        ).uptime_union

    th_10 = calibrate_uptime_threshold(run_fn, target_uptime=0.10, tol=0.02, low=0.0, high=12.0, max_iter=16)
    u_10 = run_fn(th_10)
    assert abs(u_10 - 0.10) <= 0.025

    th_20 = calibrate_uptime_threshold(run_fn, target_uptime=0.20, tol=0.02, low=0.0, high=12.0, max_iter=16)
    assert th_20 < th_10


# ---------------------------------------------------------------------------
# 5. Replay result, 5 economic stresses + combined, and latency sweep
# ---------------------------------------------------------------------------


def test_run_arm_replay_does_not_mutate_config_and_returns_full_result():
    cfg = _cfg(place_latency_s=0.1, cancel_latency_s=0.2)
    cfg_before = copy.deepcopy(cfg)
    books = _flat_books(0.0, 15, dt=1.0, mid=2000.0)
    trades = [Backtrade(ts=5.0, side="sell", price=1990.0, size=0.05)]
    res = run_arm_replay(
        cfg, books, trades, [], "A", [],
        extra_action_delay_s=0.5,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
    )
    assert isinstance(res, ArmReplayResult)
    assert cfg.place_latency_s == cfg_before.place_latency_s
    assert cfg.cancel_latency_s == cfg_before.cancel_latency_s
    assert res.arm == "A"
    assert res.n_fills == 1
    assert res.uptime_union > 0.0
    assert res.inventory_hours >= 0.0
    assert isinstance(res.ambiguous_cancel_races, int)
    assert res.depth_coverage_ratio is not None


def test_run_economic_stresses_all_six_keys_and_exact_adjustments():
    cfg = _cfg(close_slippage_bps=1.0, place_latency_s=0.05, cancel_latency_s=0.10)
    cfg_before = copy.deepcopy(cfg)
    books = [
        _book(0.0, mid=2000.0),
        _book(1.0, mid=2000.0),
        _book(2.0, mid=2000.0),
        _book(3.0, mid=2000.0),
        _book(4.0, mid=2000.0),
        _book(5.0, mid=2000.0),
        _book(6.0, mid=1990.0),  # adverse move after bid fill at t=5
        _book(7.0, mid=1990.0),
        _book(8.0, mid=1990.0),
        _book(9.0, mid=1990.0),
    ]
    trades = [
        Backtrade(ts=4.0, side="sell", price=1990.0, size=0.05),
        Backtrade(ts=5.0, side="sell", price=1990.0, size=0.05),
    ]
    base = run_arm_replay(cfg, books, trades, [], "A", [], decision_interval_s=1.0, quote_refresh_s=5.0)
    stresses = run_economic_stresses(
        cfg,
        books,
        trades,
        [],
        "A",
        [],
        discovery_full_spread_5k_bps=6.0,  # floor = 2.0 + 3.0 = 5.0 bps
        p95_place_latency_s=0.2,
        p95_cancel_latency_s=0.3,
        stress_clock_uncertainty_s=0.05,
        decision_interval_s=1.0,
        quote_refresh_s=5.0,
    )
    assert set(stresses.keys()) == {
        "halved_fills",
        "doubled_adverse_markout",
        "stressed_close_slippage",
        "pessimistic_queue",
        "p95_latency_clock",
        "combined",
    }
    assert cfg.close_slippage_bps == cfg_before.close_slippage_bps
    assert stresses["halved_fills"].n_fills <= base.n_fills

    # Exact doubling of adverse markout residual
    adverse = max(-base.markout_pnl, 0.0)
    assert adverse > 0.0
    assert stresses["doubled_adverse_markout"].markout_pnl == pytest.approx(base.markout_pnl - adverse)
    assert stresses["doubled_adverse_markout"].net_pnl == pytest.approx(base.net_pnl - adverse)
    assert stresses["doubled_adverse_markout"].metrics["net_pnl"] == pytest.approx(base.net_pnl - adverse)

    # Stressed close slippage strictly worse when flattening non-zero inventory
    assert stresses["stressed_close_slippage"].net_pnl < base.net_pnl


def test_run_latency_sweep_returns_all_seven_delays():
    cfg = _cfg()
    books = _flat_books(0.0, 10, dt=1.0, mid=2000.0)
    sweep = run_latency_sweep(cfg, books, [], [], "A", [], decision_interval_s=1.0, quote_refresh_s=5.0)
    assert tuple(sweep.keys()) == (0, 50, 100, 300, 500, 1000, 1500)
    assert all(isinstance(v, ArmReplayResult) for v in sweep.values())


# ---------------------------------------------------------------------------
# 6. Attribution falsification counterfactuals (§3)
# ---------------------------------------------------------------------------


def test_delay_external_signals_shifts_rx_ts_without_mutating_features():
    sigs = [
        _sig(10.0, pred=2.0, bid_score=1.5, ask_score=-0.5, local_pred=0.3, local_vol=4.2),
        _sig(11.0, pred=-1.0, bid_score=0.5, ask_score=0.8, local_pred=-0.1, local_vol=3.9),
    ]
    delayed = delay_external_signals(sigs, 0.5)
    assert [s.rx_ts for s in delayed] == [10.5, 11.5]
    for orig, new in zip(sigs, delayed):
        assert new.predicted_total_bp == orig.predicted_total_bp
        assert new.bid_score_bp == orig.bid_score_bp
        assert new.ask_score_bp == orig.ask_score_bp
        assert new.local_predicted_total_bp == orig.local_predicted_total_bp
        assert new.local_vol_60s_bps == orig.local_vol_60s_bps

    with pytest.raises(ValueError, match="delay_s"):
        delay_external_signals(sigs, -0.1)


def test_shift_signals_by_seconds_decouples_external_and_preserves_local():
    # Uniform 4-point tape over 40s shifted by 20s
    sigs = [
        _sig(float(i * 10), pred=float(i + 1), bid_score=float(i), ask_score=float(-i),
             bid_rem=float(i + 0.1), ask_rem=float(i + 0.2), healthy=(i % 2 == 0),
             local_vol=float(10 + i), local_bid_score=float(20 + i), local_pred=float(30 + i))
        for i in range(4)
    ]
    shifted = shift_signals_by_seconds(sigs, shift_s=20.0)
    assert len(shifted) == len(sigs)
    # rx_ts and local fields preserved exactly
    for orig, sh in zip(sigs, shifted):
        assert sh.rx_ts == orig.rx_ts
        assert sh.local_vol_60s_bps == orig.local_vol_60s_bps
        assert sh.local_bid_score_bp == orig.local_bid_score_bp
        assert sh.local_predicted_total_bp == orig.local_predicted_total_bp
    # External fields shifted circularly by 2
    assert [s.predicted_total_bp for s in shifted] == [3.0, 4.0, 1.0, 2.0]
    assert [s.external_healthy for s in shifted] == [True, False, True, False]

    # One-day shift on a short tape still genuinely decouples external fields!
    short = [_sig(float(t), pred=float(t), bid_score=float(t), ask_score=float(t), local_pred=99.0) for t in range(100)]
    day_shifted = shift_signals_by_seconds(short, shift_s=86400.0)
    assert [s.rx_ts for s in day_shifted] == [s.rx_ts for s in short]
    assert all(s.local_predicted_total_bp == 99.0 for s in day_shifted)
    assert [s.predicted_total_bp for s in day_shifted] != [s.predicted_total_bp for s in short]
    # Marginal distribution preserved exactly
    assert sorted(s.predicted_total_bp for s in day_shifted) == sorted(s.predicted_total_bp for s in short)
