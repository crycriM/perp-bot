"""Strict train/OOS calibration helpers for captured L2 order books."""

from __future__ import annotations

import math

from mm_core.inventory import Caps
from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig

from perp_bot.backtest import (
    GATE_MAX_DRAWDOWN,
    GATE_MAX_MARKOUT_RATIO,
    GATE_MIN_NET_EDGE_BPS,
    Backtest,
    Backtrade,
    Strategy,
)
from perp_bot.config import PerpPairConfig
from perp_bot.hl_lob import LobReplayData

# Fixed quote distance from mid, bps per side (Lighter research protocol v1, 2026-11-19).
# Quotes sit no closer than maker fee + min edge, so points under that floor collapse.
FIXED_GRID_BPS = (3, 4, 6, 8, 12)
GLFT_GAMMAS = (0.005, 0.02, 0.1, 0.5)
GLFT_ARRIVAL_FACTORS = (0.1, 0.25, 1)


def soak_risk_config() -> RiskConfig:
    """Return select_lighter's RiskConfig defaults with max_drawdown_pct=1.0."""
    return RiskConfig(
        gate=GateConfig(regime_stop=False),
        toxic_markout_bps=-1,
        max_drawdown_pct=1.0,
    )


def compute_min_edge_bps(
    *,
    sigma_bps_sqrt_s: float,
    decision_interval_s: float,
    cancel_latency_s: float,
    receipt_lag_p95_s: float | None,
    base_min_edge_bps: float = 3.0,
) -> float:
    """Return min_edge_bps = max(base_min_edge_bps, latency_edge + 2)."""
    # Conservative latency allowance, not an assertion of Gaussian tails.
    latency_edge = 1.64 * sigma_bps_sqrt_s * math.sqrt(
        decision_interval_s + cancel_latency_s + (receipt_lag_p95_s or 0)
    )
    return max(base_min_edge_bps, latency_edge + 2)


def build_candidates(
    *,
    kappa_per_bps: float,
    arrival_rate_per_s: float,
    sigma_bps_sqrt_s: float,
    maker_fee_bps: float,
    min_edge_bps: float,
) -> tuple[list[dict], list[int], float]:
    """Build fixed-grid (with floor collapse) + 12 GLFT candidate specs.

    Returns (specs, skipped_grid_points, floor) where each spec contains
    {"id": str, "parameters": dict, "effective_half_spread_bps": float | None}.
    """
    floor = maker_fee_bps + min_edge_bps
    specs: list[dict] = []
    skipped_grid_points: list[int] = []
    seen_effective: set[float] = set()
    for half in FIXED_GRID_BPS:
        effective = max(half, floor)
        if effective in seen_effective:  # same executable quote as a closer grid point
            skipped_grid_points.append(half)
            continue
        seen_effective.add(effective)
        specs.append({
            "id": f"fixed_{half}",
            "parameters": {
                "pricing_model": "fixed",
                "gamma": 0.02,
                "kappa": kappa_per_bps,
                "fixed_half_spread_bps": half,
            },
            "effective_half_spread_bps": effective,
        })
    for gamma in GLFT_GAMMAS:
        for factor in GLFT_ARRIVAL_FACTORS:
            specs.append({
                "id": f"glft_g{gamma}_f{factor}",
                "parameters": {
                    "pricing_model": "glft",
                    "gamma": gamma,
                    "kappa": kappa_per_bps,
                    "arrival_rate_per_s": arrival_rate_per_s * factor,
                    "sigma_bps_sqrt_s": sigma_bps_sqrt_s,
                },
                "effective_half_spread_bps": None,
            })
    return specs, skipped_grid_points, floor


def _slice_passes(metrics: dict, min_fills: int,
                  dd_limit: float = GATE_MAX_DRAWDOWN) -> bool:
    return (
        metrics["net_edge_bps"] > GATE_MIN_NET_EDGE_BPS
        and metrics["markout_ratio"] < GATE_MAX_MARKOUT_RATIO
        and metrics["max_drawdown"] < dd_limit
        and metrics.get("max_initial_margin_fraction", float("inf")) < .5
        and metrics["n_fills"] >= min_fills
    )


async def replay_candidate(
    data: LobReplayData,
    *,
    coin: str,
    gamma: float,
    kappa: float,
    quote_size: float,
    price_tick: float,
    start_equity: float,
    tick_s: float,
    decision_interval_s: float,
    quote_refresh_s: float,
    max_position_multiple: float,
    policy: dict | None = None,
    funding: list | None = None,
    flatten_at_end: bool = True,
    drop_every_second_fill: bool = False,
    max_creates_per_min: int | None = None,
    max_cancels_per_min: int | None = None,
    reflex_trigger: str | None = None,
    reflex_tau_s: float = 0.0,
    reflex_venue_cancel_delay_s: float = 0.0,
) -> dict:
    if not data.books:
        raise ValueError(f"no L2 books available for {coin}")
    max_position = quote_size * max_position_multiple
    config = PerpPairConfig(
        coin=coin,
        gamma=gamma,
        kappa=kappa,
        quote_size=quote_size,
        price_tick=price_tick,
        caps=Caps(max_position=max_position, critical_position=max_position * 2.0),
        **(policy or {}),
    )
    backtest = Backtest(
        config,
        start_equity=start_equity,
        decision_interval_s=decision_interval_s,
        quote_refresh_s=quote_refresh_s,
        flatten_at_end=flatten_at_end,
        drop_every_second_fill=drop_every_second_fill,
        max_creates_per_min=max_creates_per_min,
        max_cancels_per_min=max_cancels_per_min,
        reflex_trigger=reflex_trigger,
        reflex_tau_s=reflex_tau_s,
        reflex_venue_cancel_delay_s=reflex_venue_cancel_delay_s,
    )
    backtest.set_strategy(Strategy(config))
    for book in data.books:
        backtest.add_book(book)
    # _fill_rule consumes trade size, so every candidate receives fresh rows.
    backtest.load_trades([
        Backtrade(trade.ts, trade.side, trade.price, trade.size)
        for trade in data.trades
    ])
    backtest.load_funding([f for f in (funding or []) if data.books[0].ts <= f["ts"] <= data.books[-1].ts])
    duration_s = data.books[-1].ts - data.books[0].ts + tick_s
    await backtest.run(duration_s=duration_s, tick_s=tick_s)
    return backtest.metrics()
