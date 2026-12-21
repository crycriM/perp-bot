"""§4 Arms A–F replay harness, uptime tracking, calibration, stresses, and counterfactuals.

Pure Python standard library + mm_core/perp_bot (no numpy/scipy/sklearn).
"""

from __future__ import annotations

import asyncio
from bisect import bisect_right
import dataclasses
from dataclasses import dataclass, field
import math
import random
from typing import Any, Callable, Sequence

from mm_core.markout import MarkoutTracker
from mm_core.regime import evaluate_regime
from mm_core.risk_policy import Decision, RiskPolicy

from perp_bot.backtest import Backtest, BacktestBook, Backtrade
from perp_bot.keeper import (
    MID_HISTORY_LEN,
    build_intent,
    build_pause_hold_intent,
    compute_fair_value,
)
from perp_bot.margin_health import initial_margin_available

LIGHTER_HALF_SPREAD_GRID_BPS: tuple[float, ...] = (1.5, 2.5, 4.0)
HL_HALF_SPREAD_GRID_BPS: tuple[float, ...] = (2.5, 4.0)

VALID_ARMS: frozenset[str] = frozenset({"A", "B", "C_D", "C_E", "C_F", "D", "E", "F"})
_LOCAL_TWIN_ARMS: frozenset[str] = frozenset({"C_D", "C_E", "C_F"})
_SKEW_ARMS: frozenset[str] = frozenset({"E", "F", "C_E", "C_F"})
_PER_SIDE_ARMS: frozenset[str] = frozenset({"F", "C_F"})
DEFAULT_LATENCY_SWEEP_MS: tuple[int, ...] = (0, 50, 100, 300, 500, 1000, 1500)


def _validate_arm(arm: str) -> str:
    if arm not in VALID_ARMS:
        raise ValueError(f"Unknown arm {arm!r}; expected one of {sorted(VALID_ARMS)}")
    return arm


@dataclass(frozen=True)
class P1ReplayParams:
    """Default §4 replay parameters (P0 settings)."""

    quote_notional_usd: float = 100.0
    max_quotes_inventory: int = 5
    start_equity_usd: float = 300.0
    leverage: float = 4.0
    daily_stop_dd: float = 0.01
    post_only_buffer_bps: float = 1.0
    reprice_bps: float = 2.0
    quote_refresh_s: float = 5.0
    decision_interval_s: float = 1.0
    base_half_spread_bps: float = 2.5


@dataclass(frozen=True)
class ExternalSignalPoint:
    """Timestamped local-availability (rx_ts) feature/score bundle for one tick."""

    rx_ts: float
    predicted_total_bp: float
    bid_score_bp: float
    ask_score_bp: float
    bid_remaining_edge_bp: float
    ask_remaining_edge_bp: float
    external_healthy: bool = True
    local_vol_60s_bps: float = 0.0
    local_bid_score_bp: float = 0.0
    local_ask_score_bp: float = 0.0
    local_predicted_total_bp: float = 0.0
    local_bid_remaining_edge_bp: float = 0.0
    local_ask_remaining_edge_bp: float = 0.0


@dataclass(frozen=True)
class UptimeStats:
    """Pooled resting-interval uptime fractions over [t0, t_end]."""

    uptime_union: float
    uptime_bid: float
    uptime_ask: float
    uptime_two_sided: float
    wall_s: float


@dataclass(frozen=True)
class ArmReplayResult:
    """Summary of one single-arm replay run."""

    arm: str
    metrics: dict[str, Any]
    uptime_union: float
    uptime_bid: float
    uptime_ask: float
    uptime_two_sided: float
    n_fills: int
    net_pnl: float
    spread_capture: float
    markout_pnl: float
    fee_pnl: float
    funding_pnl: float
    gross_notional: float
    max_drawdown: float
    peak_initial_margin_fraction: float
    inventory_hours: float
    ambiguous_cancel_races: int
    depth_coverage_ratio: float | None


# ---------------------------------------------------------------------------
# Arm B random time-block mask
# ---------------------------------------------------------------------------


def generate_random_block_mask(
    t0: float,
    t_end: float,
    target_uptime: float,
    mean_block_s: float,
    seed: int,
) -> tuple[tuple[float, float], ...]:
    """Generate sorted, non-overlapping [start, end) active blocks for Arm B."""
    if not (math.isfinite(t0) and math.isfinite(t_end)):
        raise ValueError("t0 and t_end must be finite")
    if not math.isfinite(target_uptime):
        raise ValueError("target_uptime must be finite")
    if not (math.isfinite(mean_block_s) and mean_block_s > 0.0):
        raise ValueError(f"mean_block_s must be finite and > 0, got {mean_block_s!r}")
    if t_end <= t0 or target_uptime <= 0.0:
        return ()
    if target_uptime >= 1.0:
        return ((float(t0), float(t_end)),)

    rng = random.Random(seed)
    mean_on = float(mean_block_s)
    mean_off = mean_on * (1.0 - target_uptime) / target_uptime

    blocks: list[tuple[float, float]] = []
    t = float(t0)
    active = rng.random() < target_uptime
    while t < t_end:
        duration = rng.expovariate(1.0 / (mean_on if active else mean_off))
        nxt = min(t_end, t + duration)
        if active and nxt > t:
            blocks.append((t, nxt))
        t = nxt
        active = not active
    return tuple(blocks)


def _in_time_blocks(
    t: float,
    blocks: Sequence[tuple[float, float]],
    block_starts: Sequence[float],
) -> bool:
    if not blocks:
        return False
    idx = bisect_right(block_starts, t) - 1
    if idx < 0:
        return False
    start, end = blocks[idx]
    return start <= t < end


# ---------------------------------------------------------------------------
# Strategy for Arms A–F
# ---------------------------------------------------------------------------


@dataclass
class ArmPolicyStrategy:
    """Callable strategy compatible with Backtest.set_strategy for Arms A–F."""

    config: Any
    arm: str
    signals: Sequence[ExternalSignalPoint] = ()
    entry_threshold_bp: float = 0.0
    base_half_spread_bps: float | None = None
    reentry_consecutive: int = 2
    local_max_vol_60s_bps: float | None = None
    health_mask_only: bool = False
    active_blocks: Sequence[tuple[float, float]] = ()
    risk: RiskPolicy | None = None
    markout: MarkoutTracker = field(
        default_factory=lambda: MarkoutTracker(horizons=(10.0, 30.0, 60.0))
    )
    last_regime: object | None = field(default=None, init=False)
    last_decision: Decision | None = field(default=None, init=False)
    last_urgency: str | None = field(default=None, init=False)
    last_fair_value: float | None = field(default=None, init=False)
    _sorted_signals: tuple[ExternalSignalPoint, ...] = field(default=(), init=False, repr=False)
    _rx_times: tuple[float, ...] = field(default=(), init=False, repr=False)
    _sorted_blocks: tuple[tuple[float, float], ...] = field(default=(), init=False, repr=False)
    _block_starts: tuple[float, ...] = field(default=(), init=False, repr=False)
    _consecutive_healthy: int = field(default=0, init=False, repr=False)
    _is_active: bool = field(default=False, init=False, repr=False)

    def __post_init__(self) -> None:
        _validate_arm(self.arm)
        if self.reentry_consecutive < 1:
            raise ValueError(f"reentry_consecutive must be >= 1, got {self.reentry_consecutive!r}")
        if self.risk is None and self.config is not None:
            self.risk = RiskPolicy(cfg=self.config.risk)
        ordered = tuple(sorted(self.signals, key=lambda s: s.rx_ts))
        self._sorted_signals = ordered
        self._rx_times = tuple(s.rx_ts for s in ordered)
        blocks = tuple(sorted(self.active_blocks, key=lambda b: (b[0], b[1])))
        self._sorted_blocks = blocks
        self._block_starts = tuple(b[0] for b in blocks)

    def _causal_signal_at(self, t: float) -> ExternalSignalPoint | None:
        if not self._rx_times:
            return None
        idx = bisect_right(self._rx_times, t) - 1
        if idx < 0:
            return None
        return self._sorted_signals[idx]

    def _pause(self, config: Any, pos: float):
        self.last_urgency = "normal"
        self.last_fair_value = None
        return build_pause_hold_intent(config, pos, urgency="normal")

    def __call__(self, config, inventory, equity, mid_history, ts, mid):
        if not mid_history or len(mid_history) < 2:
            return None
        history = list(mid_history[-MID_HISTORY_LEN:])
        regime = evaluate_regime(history)
        decision, urgency = self.risk.evaluate(
            ts=ts,
            mid=mid,
            equity=equity,
            inventory=inventory,
            regime=regime,
            avg_markout_bps=self.markout.avg_markout_bps(30.0),
            target_inventory=config.target_inventory,
            margin_available=initial_margin_available(
                equity=equity,
                position=inventory.position,
                mid=mid,
                leverage=config.leverage,
            ),
        )
        self.last_regime = regime
        self.last_decision = decision
        self.last_urgency = urgency
        self.last_fair_value = None

        # Risk exits (DE_RISK, EMERGENCY_EXIT, STOP_QUOTING) always override arm filters.
        if decision not in {Decision.QUOTE, Decision.WIDEN}:
            self._consecutive_healthy = 0
            self._is_active = False
            return build_intent(
                config,
                decision,
                urgency,
                mid,
                inventory.position,
                history,
                inventory.caps().max_position,
            )

        if self.arm == "A":
            return build_intent(
                config,
                decision,
                urgency,
                mid,
                inventory.position,
                history,
                inventory.caps().max_position,
            )

        if self.arm == "B":
            if not _in_time_blocks(ts, self._sorted_blocks, self._block_starts):
                return self._pause(config, inventory.position)
            return build_intent(
                config,
                decision,
                urgency,
                mid,
                inventory.position,
                history,
                inventory.caps().max_position,
            )

        # Arms C_D/C_E/C_F and D/E/F: causal backward join on rx_ts <= ts.
        sig = self._causal_signal_at(ts)
        if sig is None:
            self._consecutive_healthy = 0
            self._is_active = False
            return self._pause(config, inventory.position)

        is_local = self.arm in _LOCAL_TWIN_ARMS
        if is_local:
            healthy = (
                self.local_max_vol_60s_bps is None
                or sig.local_vol_60s_bps <= self.local_max_vol_60s_bps
            )
            if self.health_mask_only:
                healthy = healthy and bool(sig.external_healthy)
            min_score = min(sig.local_bid_score_bp, sig.local_ask_score_bp)
            pred_bp = sig.local_predicted_total_bp
            bid_rem = sig.local_bid_remaining_edge_bp
            ask_rem = sig.local_ask_remaining_edge_bp
        else:
            healthy = bool(sig.external_healthy)
            min_score = min(sig.bid_score_bp, sig.ask_score_bp)
            pred_bp = sig.predicted_total_bp
            bid_rem = sig.bid_remaining_edge_bp
            ask_rem = sig.ask_remaining_edge_bp

        qualifies = healthy and (min_score > self.entry_threshold_bp)
        if not qualifies:
            self._consecutive_healthy = 0
            self._is_active = False
            return self._pause(config, inventory.position)

        self._consecutive_healthy += 1
        if not self._is_active:
            if self._consecutive_healthy < self.reentry_consecutive:
                return self._pause(config, inventory.position)
            self._is_active = True

        fv: float | None = None
        if self.arm in _SKEW_ARMS:
            base_hs = (
                self.base_half_spread_bps
                if self.base_half_spread_bps is not None
                else config.fixed_half_spread_bps
            )
            fv = compute_fair_value(mid, pred_bp, base_hs)
            self.last_fair_value = fv

        intent = build_intent(
            config,
            decision,
            urgency,
            mid,
            inventory.position,
            history,
            inventory.caps().max_position,
            fair_value=fv,
        )

        if self.arm in _PER_SIDE_ARMS and intent is not None and intent.quote is not None:
            withdraw_bid = bid_rem < 0.0
            withdraw_ask = ask_rem < 0.0
            if withdraw_bid and withdraw_ask:
                return self._pause(config, inventory.position)
            if withdraw_bid:
                intent = dataclasses.replace(
                    intent,
                    quote=dataclasses.replace(intent.quote, bid_price=None, bid_size=0.0),
                )
            elif withdraw_ask:
                intent = dataclasses.replace(
                    intent,
                    quote=dataclasses.replace(intent.quote, ask_price=None, ask_size=0.0),
                )
        return intent


# ---------------------------------------------------------------------------
# Resting-interval uptime accounting
# ---------------------------------------------------------------------------


def _merge_intervals(
    intervals: Sequence[tuple[float, float]],
    t0: float,
    t_end: float,
) -> list[tuple[float, float]]:
    clipped: list[tuple[float, float]] = []
    for s, e in intervals:
        cs = max(float(t0), float(s))
        ce = min(float(t_end), float(e))
        if ce > cs:
            clipped.append((cs, ce))
    if not clipped:
        return []
    clipped.sort()
    merged = [clipped[0]]
    for s, e in clipped[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _intersect_intervals(
    a: Sequence[tuple[float, float]],
    b: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    i = 0
    j = 0
    while i < len(a) and j < len(b):
        s = max(a[i][0], b[j][0])
        e = min(a[i][1], b[j][1])
        if e > s:
            out.append((s, e))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def compute_uptime_stats(
    intervals_bid: Sequence[tuple[float, float]],
    intervals_ask: Sequence[tuple[float, float]],
    t0: float,
    t_end: float,
) -> UptimeStats:
    """Compute union, bid, ask, and two-sided resting uptime fractions over [t0, t_end]."""
    wall_s = float(t_end) - float(t0)
    if wall_s <= 0.0:
        return UptimeStats(
            uptime_union=0.0,
            uptime_bid=0.0,
            uptime_ask=0.0,
            uptime_two_sided=0.0,
            wall_s=0.0,
        )
    bid_m = _merge_intervals(intervals_bid, t0, t_end)
    ask_m = _merge_intervals(intervals_ask, t0, t_end)
    union_m = _merge_intervals(bid_m + ask_m, t0, t_end)
    both_m = _intersect_intervals(bid_m, ask_m)
    return UptimeStats(
        uptime_union=sum(e - s for s, e in union_m) / wall_s,
        uptime_bid=sum(e - s for s, e in bid_m) / wall_s,
        uptime_ask=sum(e - s for s, e in ask_m) / wall_s,
        uptime_two_sided=sum(e - s for s, e in both_m) / wall_s,
        wall_s=wall_s,
    )


class _OrderIntervalTracker:
    """Tracks exact resting intervals for orders in Backtest (including pending cancels)."""

    def __init__(self, bt: Backtest) -> None:
        self._bt = bt
        self._live: dict[int, dict[str, Any]] = {}
        self.intervals_bid: list[tuple[float, float]] = []
        self.intervals_ask: list[tuple[float, float]] = []

    def _record_interval(self, side: str, start: float, end: float) -> None:
        if end > start:
            if side == "bid":
                self.intervals_bid.append((start, end))
            elif side == "ask":
                self.intervals_ask.append((start, end))

    def _sync(self, ts: float, *, filled_ids: set[int] | None = None) -> None:
        current: dict[int, dict[str, Any]] = {}
        for order in self._bt._resting_orders:
            current[id(order)] = order
        for order in self._bt._venue_pending_cancels:
            current[id(order)] = order

        for oid, order in current.items():
            rec = self._live.get(oid)
            if rec is None:
                start = order.get("active_at")
                if start is None:
                    start = order.get("placed_at", ts)
                self._live[oid] = {
                    "side": order["side"],
                    "start": float(start),
                    "cancel_at": order.get("cancel_at"),
                }
            else:
                cancel_at = order.get("cancel_at")
                if cancel_at is not None:
                    rec["cancel_at"] = float(cancel_at)

        closed_ids = [oid for oid in self._live if oid not in current]
        for oid in closed_ids:
            rec = self._live.pop(oid)
            cancel_at = rec["cancel_at"]
            if filled_ids is not None and oid in filled_ids:
                end = min(float(ts), cancel_at) if cancel_at is not None else float(ts)
            elif cancel_at is not None:
                end = cancel_at
            else:
                end = float(ts)
            self._record_interval(rec["side"], rec["start"], end)

    def attach(self) -> None:
        orig_fill_rule = self._bt._fill_rule
        orig_mark = self._bt._pnl.mark

        def wrapped_fill_rule(ts: float, trade: Backtrade):
            before_ids = {id(o) for o in self._bt._resting_orders} | {
                id(o) for o in self._bt._venue_pending_cancels
            }
            for order in self._bt._resting_orders:
                oid = id(order)
                if oid not in self._live:
                    start = order.get("active_at")
                    if start is None:
                        start = order.get("placed_at", ts)
                    self._live[oid] = {
                        "side": order["side"],
                        "start": float(start),
                        "cancel_at": order.get("cancel_at"),
                    }
                elif order.get("cancel_at") is not None:
                    self._live[oid]["cancel_at"] = float(order["cancel_at"])
            for order in self._bt._venue_pending_cancels:
                oid = id(order)
                if oid in self._live and order.get("cancel_at") is not None:
                    self._live[oid]["cancel_at"] = float(order["cancel_at"])
            fills = orig_fill_rule(ts, trade)
            after_ids = {id(o) for o in self._bt._resting_orders} | {
                id(o) for o in self._bt._venue_pending_cancels
            }
            self._sync(ts, filled_ids=before_ids - after_ids)
            return fills

        def wrapped_mark(ts: float, mid: float) -> None:
            self._sync(ts)
            return orig_mark(ts, mid)

        self._bt._fill_rule = wrapped_fill_rule
        self._bt._pnl.mark = wrapped_mark

    def finalize(self, t_end: float) -> None:
        self._sync(t_end)
        for rec in self._live.values():
            cancel_at = rec["cancel_at"]
            end = min(float(t_end), cancel_at) if cancel_at is not None else float(t_end)
            self._record_interval(rec["side"], rec["start"], end)
        self._live.clear()


# ---------------------------------------------------------------------------
# Training-only threshold calibration
# ---------------------------------------------------------------------------


def calibrate_uptime_threshold(
    run_fn: Callable[[float], float],
    target_uptime: float = 0.10,
    *,
    tol: float = 0.01,
    low: float = -20.0,
    high: float = 20.0,
    max_iter: int = 16,
) -> float:
    """Monotone binary search over entry_threshold_bp to match target_uptime on training data.

    Assumes uptime(threshold) is non-increasing in threshold.
    """
    if not (0.0 <= target_uptime <= 1.0):
        raise ValueError(f"target_uptime must be in [0, 1], got {target_uptime!r}")
    if tol < 0.0:
        raise ValueError(f"tol must be >= 0, got {tol!r}")
    if high < low:
        raise ValueError(f"high ({high}) must be >= low ({low})")
    if max_iter < 1:
        raise ValueError(f"max_iter must be >= 1, got {max_iter!r}")

    lo = float(low)
    hi = float(high)
    best_th = 0.5 * (lo + hi)
    best_err = float("inf")

    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        u = float(run_fn(mid))
        err = abs(u - target_uptime)
        if err < best_err:
            best_err = err
            best_th = mid
        if err <= tol:
            return mid
        if u > target_uptime:
            lo = mid
        else:
            hi = mid
    return best_th


# ---------------------------------------------------------------------------
# Single-arm replay, economic stresses, and latency sweep
# ---------------------------------------------------------------------------


def _inventory_hours(history: Sequence[dict[str, Any]], t0: float, t_end: float) -> float:
    total = 0.0
    for h1, h2 in zip(history, history[1:]):
        s = max(float(t0), float(h1["ts"]))
        e = min(float(t_end), float(h2["ts"]))
        if e > s:
            total += abs(float(h1["position"])) * (e - s)
    return total / 3600.0


def run_arm_replay(
    config: Any,
    books: Sequence[BacktestBook],
    trades: Sequence[Backtrade],
    funding: Sequence[dict[str, Any]],
    arm: str,
    signals: Sequence[ExternalSignalPoint],
    *,
    start_equity: float = 300.0,
    decision_interval_s: float = 1.0,
    quote_refresh_s: float = 5.0,
    flatten_at_end: bool = True,
    strict_trade_through: bool = False,
    drop_every_second_fill: bool = False,
    clock_uncertainty_s: float = 0.0,
    extra_action_delay_s: float = 0.0,
    entry_threshold_bp: float = 0.0,
    base_half_spread_bps: float | None = None,
    reentry_consecutive: int = 2,
    local_max_vol_60s_bps: float | None = None,
    health_mask_only: bool = False,
    active_blocks: Sequence[tuple[float, float]] = (),
    random_target_uptime: float = 0.10,
    random_mean_block_s: float = 30.0,
    random_seed: int = 0,
    duration_s: float | None = None,
    tick_s: float | None = None,
    max_creates_per_min: int | None = None,
    max_cancels_per_min: int | None = None,
    risk: RiskPolicy | None = None,
) -> ArmReplayResult:
    """Run one single-arm replay using Backtest with exact resting-interval uptime."""
    _validate_arm(arm)
    if not (math.isfinite(extra_action_delay_s) and extra_action_delay_s >= 0.0):
        raise ValueError(f"extra_action_delay_s must be finite and >= 0, got {extra_action_delay_s!r}")

    cfg = dataclasses.replace(
        config,
        place_latency_s=config.place_latency_s + extra_action_delay_s,
        cancel_latency_s=config.cancel_latency_s + extra_action_delay_s,
    )

    ordered_books = sorted(books, key=lambda b: b.rx_ts if b.rx_ts is not None else b.ts)
    if not ordered_books:
        return ArmReplayResult(
            arm=arm,
            metrics={
                "final_equity": start_equity,
                "net_pnl": 0.0,
                "net_edge_bps": 0.0,
                "max_drawdown": 0.0,
                "n_fills": 0,
                "gross_notional": 0.0,
                "spread_capture": 0.0,
                "markout_pnl": 0.0,
                "markout_ratio": 0.0,
                "funding_pnl": 0.0,
                "fee_pnl": 0.0,
                "depth_coverage_ratio": None,
                "ambiguous_cancel_races": 0,
                "max_initial_margin_fraction": 0.0,
            },
            uptime_union=0.0,
            uptime_bid=0.0,
            uptime_ask=0.0,
            uptime_two_sided=0.0,
            n_fills=0,
            net_pnl=0.0,
            spread_capture=0.0,
            markout_pnl=0.0,
            fee_pnl=0.0,
            funding_pnl=0.0,
            gross_notional=0.0,
            max_drawdown=0.0,
            peak_initial_margin_fraction=0.0,
            inventory_hours=0.0,
            ambiguous_cancel_races=0,
            depth_coverage_ratio=None,
        )

    t0 = ordered_books[0].rx_ts if ordered_books[0].rx_ts is not None else ordered_books[0].ts
    last_rx = ordered_books[-1].rx_ts if ordered_books[-1].rx_ts is not None else ordered_books[-1].ts
    run_duration_s = (
        float(duration_s)
        if duration_s is not None
        else max(last_rx - t0, decision_interval_s)
    )
    t_end = t0 + run_duration_s
    run_tick_s = float(tick_s) if tick_s is not None else float(decision_interval_s)

    blocks = active_blocks
    if arm == "B" and not blocks:
        blocks = generate_random_block_mask(
            t0, t_end, random_target_uptime, random_mean_block_s, random_seed
        )

    bt = Backtest(
        cfg,
        start_equity=start_equity,
        decision_interval_s=decision_interval_s,
        quote_refresh_s=quote_refresh_s,
        flatten_at_end=flatten_at_end,
        drop_every_second_fill=drop_every_second_fill,
        max_creates_per_min=max_creates_per_min,
        max_cancels_per_min=max_cancels_per_min,
        clock_uncertainty_s=clock_uncertainty_s,
        strict_trade_through=strict_trade_through,
        per_side_cancel=(arm in _PER_SIDE_ARMS),
    )
    for book in ordered_books:
        bt.add_book(book)
    bt.load_trades(list(trades))
    bt.load_funding(list(funding))

    strat = ArmPolicyStrategy(
        config=cfg,
        arm=arm,
        signals=signals,
        entry_threshold_bp=entry_threshold_bp,
        base_half_spread_bps=base_half_spread_bps,
        reentry_consecutive=reentry_consecutive,
        local_max_vol_60s_bps=local_max_vol_60s_bps,
        health_mask_only=health_mask_only,
        active_blocks=blocks,
        risk=risk,
    )
    bt.set_strategy(strat)

    tracker = _OrderIntervalTracker(bt)
    tracker.attach()
    history = asyncio.run(bt.run(duration_s=run_duration_s, tick_s=run_tick_s))
    tracker.finalize(t_end)

    m = bt.metrics()
    uptime = compute_uptime_stats(tracker.intervals_bid, tracker.intervals_ask, t0, t_end)
    inv_hours = _inventory_hours(history, t0, t_end)

    return ArmReplayResult(
        arm=arm,
        metrics=m,
        uptime_union=uptime.uptime_union,
        uptime_bid=uptime.uptime_bid,
        uptime_ask=uptime.uptime_ask,
        uptime_two_sided=uptime.uptime_two_sided,
        n_fills=int(m["n_fills"]),
        net_pnl=float(m["net_pnl"]),
        spread_capture=float(m["spread_capture"]),
        markout_pnl=float(m["markout_pnl"]),
        fee_pnl=float(m["fee_pnl"]),
        funding_pnl=float(m["funding_pnl"]),
        gross_notional=float(m["gross_notional"]),
        max_drawdown=float(m["max_drawdown"]),
        peak_initial_margin_fraction=float(m["max_initial_margin_fraction"]),
        inventory_hours=inv_hours,
        ambiguous_cancel_races=int(m.get("ambiguous_cancel_races", 0)),
        depth_coverage_ratio=m.get("depth_coverage_ratio"),
    )


def _apply_doubled_adverse_markout(res: ArmReplayResult) -> ArmReplayResult:
    adverse = max(-res.markout_pnl, 0.0)
    if adverse == 0.0:
        return res
    adj_markout = res.markout_pnl - adverse
    adj_net = res.net_pnl - adverse
    adj_metrics = dict(res.metrics)
    adj_metrics["markout_pnl"] = adj_markout
    adj_metrics["net_pnl"] = adj_net
    adj_metrics["final_equity"] = float(adj_metrics.get("final_equity", 0.0)) - adverse
    gross = float(res.gross_notional)
    adj_metrics["net_edge_bps"] = (adj_net / gross) * 1e4 if gross else 0.0
    captured = max(res.spread_capture, 0.0)
    adj_adverse = max(-adj_markout, 0.0)
    adj_metrics["markout_ratio"] = (
        adj_adverse / captured if captured else (float("inf") if adj_adverse else 0.0)
    )
    return dataclasses.replace(
        res,
        metrics=adj_metrics,
        net_pnl=adj_net,
        markout_pnl=adj_markout,
    )


def run_economic_stresses(
    config: Any,
    books: Sequence[BacktestBook],
    trades: Sequence[Backtrade],
    funding: Sequence[dict[str, Any]],
    arm: str,
    signals: Sequence[ExternalSignalPoint],
    *,
    discovery_full_spread_5k_bps: float = 0.0,
    p95_place_latency_s: float | None = None,
    p95_cancel_latency_s: float | None = None,
    stress_clock_uncertainty_s: float = 0.0,
    **replay_kwargs: Any,
) -> dict[str, ArmReplayResult]:
    """Run all 5 §5 economic stresses separately plus combined stress."""
    _validate_arm(arm)
    if not (math.isfinite(discovery_full_spread_5k_bps) and discovery_full_spread_5k_bps >= 0.0):
        raise ValueError("discovery_full_spread_5k_bps must be finite and >= 0")
    if not (math.isfinite(stress_clock_uncertainty_s) and stress_clock_uncertainty_s >= 0.0):
        raise ValueError("stress_clock_uncertainty_s must be finite and >= 0")
    if p95_place_latency_s is not None and (not math.isfinite(p95_place_latency_s) or p95_place_latency_s < 0.0):
        raise ValueError("p95_place_latency_s must be finite and >= 0")
    if p95_cancel_latency_s is not None and (not math.isfinite(p95_cancel_latency_s) or p95_cancel_latency_s < 0.0):
        raise ValueError("p95_cancel_latency_s must be finite and >= 0")

    base_clock_u = float(replay_kwargs.pop("clock_uncertainty_s", 0.0))
    base_strict = bool(replay_kwargs.pop("strict_trade_through", False))
    base_drop = bool(replay_kwargs.pop("drop_every_second_fill", False))

    stressed_slippage_bps = max(
        config.close_slippage_bps,
        2.0 + 0.5 * discovery_full_spread_5k_bps,
    )
    cfg_slippage = dataclasses.replace(config, close_slippage_bps=stressed_slippage_bps)
    cfg_p95 = dataclasses.replace(
        config,
        place_latency_s=max(config.place_latency_s, p95_place_latency_s or config.place_latency_s),
        cancel_latency_s=max(config.cancel_latency_s, p95_cancel_latency_s or config.cancel_latency_s),
    )
    cfg_combined = dataclasses.replace(
        cfg_p95,
        close_slippage_bps=stressed_slippage_bps,
    )
    stress_u = max(base_clock_u, stress_clock_uncertainty_s)

    def _run(cfg_i: Any, *, strict: bool, drop: bool, clock_u: float) -> ArmReplayResult:
        return run_arm_replay(
            cfg_i,
            books,
            trades,
            funding,
            arm,
            signals,
            strict_trade_through=strict,
            drop_every_second_fill=drop,
            clock_uncertainty_s=clock_u,
            **replay_kwargs,
        )

    base_res = _run(config, strict=base_strict, drop=base_drop, clock_u=base_clock_u)
    halved_res = _run(config, strict=base_strict, drop=True, clock_u=base_clock_u)
    doubled_res = _apply_doubled_adverse_markout(base_res)
    slippage_res = _run(cfg_slippage, strict=base_strict, drop=base_drop, clock_u=base_clock_u)
    queue_res = _run(config, strict=True, drop=base_drop, clock_u=base_clock_u)
    latency_res = _run(cfg_p95, strict=base_strict, drop=base_drop, clock_u=stress_u)
    combined_res = _apply_doubled_adverse_markout(
        _run(cfg_combined, strict=True, drop=True, clock_u=stress_u)
    )

    return {
        "halved_fills": halved_res,
        "doubled_adverse_markout": doubled_res,
        "stressed_close_slippage": slippage_res,
        "pessimistic_queue": queue_res,
        "p95_latency_clock": latency_res,
        "combined": combined_res,
    }


def run_latency_sweep(
    config: Any,
    books: Sequence[BacktestBook],
    trades: Sequence[Backtrade],
    funding: Sequence[dict[str, Any]],
    arm: str,
    signals: Sequence[ExternalSignalPoint],
    *,
    delays_ms: Sequence[int] = DEFAULT_LATENCY_SWEEP_MS,
    **replay_kwargs: Any,
) -> dict[int, ArmReplayResult]:
    """Replay the exact arm across the §2 break-even latency delay grid (ms)."""
    _validate_arm(arm)
    base_extra_delay_s = float(replay_kwargs.pop("extra_action_delay_s", 0.0))
    results: dict[int, ArmReplayResult] = {}
    for d_ms in delays_ms:
        d = int(d_ms)
        if d < 0:
            raise ValueError(f"delay_ms must be >= 0, got {d_ms!r}")
        results[d] = run_arm_replay(
            config,
            books,
            trades,
            funding,
            arm,
            signals,
            extra_action_delay_s=base_extra_delay_s + d / 1000.0,
            **replay_kwargs,
        )
    return results


# ---------------------------------------------------------------------------
# §3 Attribution falsification counterfactuals
# ---------------------------------------------------------------------------


def shift_signals_by_seconds(
    signals: Sequence[ExternalSignalPoint],
    shift_s: float = 86400.0,
) -> list[ExternalSignalPoint]:
    """Circularly shift ONLY external fields by shift_s while preserving rx_ts and local fields."""
    if not math.isfinite(shift_s):
        raise ValueError(f"shift_s must be finite, got {shift_s!r}")
    if not signals:
        return []
    ordered = sorted(signals, key=lambda s: s.rx_ts)
    n = len(ordered)
    if n == 1 or shift_s == 0.0:
        return list(ordered)

    rx_times = [s.rx_ts for s in ordered]
    t_min = rx_times[0]
    t_max = rx_times[-1]
    avg_step = (t_max - t_min) / (n - 1) if n > 1 else 0.0
    span = (t_max - t_min) + avg_step
    if span <= 0.0:
        return list(ordered)

    src_indices: list[int] = []
    for s in ordered:
        target_t = t_min + ((s.rx_ts - shift_s - t_min) % span)
        idx = bisect_right(rx_times, target_t + 1e-12) - 1
        src_indices.append(max(0, min(n - 1, idx)))

    # Avoid exact period resonance (e.g. 86400 s shift on a 100 s synthetic tape).
    if all(src_indices[i] == i for i in range(n)):
        offset = max(1, n // 2)
        src_indices = [(i - offset) % n for i in range(n)]

    return [
        dataclasses.replace(
            ordered[i],
            predicted_total_bp=ordered[src_indices[i]].predicted_total_bp,
            bid_score_bp=ordered[src_indices[i]].bid_score_bp,
            ask_score_bp=ordered[src_indices[i]].ask_score_bp,
            bid_remaining_edge_bp=ordered[src_indices[i]].bid_remaining_edge_bp,
            ask_remaining_edge_bp=ordered[src_indices[i]].ask_remaining_edge_bp,
            external_healthy=ordered[src_indices[i]].external_healthy,
        )
        for i in range(n)
    ]


def delay_external_signals(
    signals: Sequence[ExternalSignalPoint],
    delay_s: float,
) -> list[ExternalSignalPoint]:
    """Shift rx_ts forward by +delay_s so external warnings arrive later without modifying features."""
    if not (math.isfinite(delay_s) and delay_s >= 0.0):
        raise ValueError(f"delay_s must be finite and >= 0, got {delay_s!r}")
    return sorted(
        (dataclasses.replace(s, rx_ts=s.rx_ts + delay_s) for s in signals),
        key=lambda s: s.rx_ts,
    )


__all__ = [
    "LIGHTER_HALF_SPREAD_GRID_BPS",
    "HL_HALF_SPREAD_GRID_BPS",
    "VALID_ARMS",
    "DEFAULT_LATENCY_SWEEP_MS",
    "P1ReplayParams",
    "ExternalSignalPoint",
    "UptimeStats",
    "ArmReplayResult",
    "generate_random_block_mask",
    "ArmPolicyStrategy",
    "compute_uptime_stats",
    "calibrate_uptime_threshold",
    "run_arm_replay",
    "run_economic_stresses",
    "run_latency_sweep",
    "shift_signals_by_seconds",
    "delay_external_signals",
]
