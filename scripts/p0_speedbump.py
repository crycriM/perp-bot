"""Configuration helpers for the Lighter P0 speed-bump replay screen."""

from __future__ import annotations

import math
from pathlib import Path

from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig

HOLDOUT_ROOTS = (
    Path("/media/christian/Data2/lighter_lob_holdout"),
    Path("/media/christian/Data2/lighter_holdout_funding"),
)


def assert_safe_path(path: str | Path) -> Path:
    """Resolve a candidate path and reject paths inside sealed holdout stores."""
    resolved = Path(path).expanduser().resolve()
    for root in HOLDOUT_ROOTS:
        root_resolved = root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            raise ValueError(f"sealed holdout path is forbidden: {resolved}")
    return resolved


def fast_floor_bps(
    sigma_bps_sqrt_s: float,
    tau_s: float,
    venue_cancel_delay_s: float,
    receipt_lag_p95_s: float,
    maker_fee_bps: float,
) -> float:
    """P0 fast-stack min quote edge, inclusive of maker fees."""
    latency = tau_s + venue_cancel_delay_s + receipt_lag_p95_s
    if latency < 0 or sigma_bps_sqrt_s < 0:
        raise ValueError("sigma and total latency must be non-negative")
    return max(1.0, 1.64 * sigma_bps_sqrt_s * math.sqrt(latency) + 0.5) + maker_fee_bps


def risk_config(*, parity: bool = False) -> RiskConfig:
    """Risk stop for P0; parity=True reproduces v1's 10% stop."""
    return RiskConfig(
        gate=GateConfig(regime_stop=False),
        toxic_markout_bps=-1,
        max_drawdown_pct=10.0 if parity else 1.0,
    )


def build_configs() -> list[dict]:
    """Return the 36 factor configs and C1/C2 controls from the protocol."""
    configs: list[dict] = []
    tiers = (
        ("premium", (0.02, 0.1, 1.0), 0.4, 2.8, 0.0),
        ("standard", (0.02,), 0.0, 0.0, 0.3),
    )
    for tier, taus, maker_fee, taker_fee, venue_delay in tiers:
        for tau in taus:
            for trigger in ("mid_k1", "mid_k2", "touch"):
                for half in (1, 2, 4):
                    configs.append({
                        "name": f"{tier}_t{tau:g}_{trigger}_h{half}",
                        "tier": tier,
                        "tau_s": tau,
                        "trigger": trigger,
                        "half_spread_bps": half,
                        "maker_fee_bps": maker_fee,
                        "taker_fee_bps": taker_fee,
                        "venue_cancel_delay_s": venue_delay,
                        "place_latency_s": tau,
                        "cancel_latency_s": tau + venue_delay,
                        "floor": "fast",
                    })
    configs.extend([
        {
            "name": "C1", "tier": "standard", "tau_s": None, "trigger": None,
            "half_spread_bps": 4, "maker_fee_bps": 0.0, "taker_fee_bps": 0.0,
            "venue_cancel_delay_s": 0.3, "place_latency_s": 0.716,
            "cancel_latency_s": 1.026, "floor": "v1",
        },
        {
            "name": "C2", "tier": "premium", "tau_s": 0.02, "trigger": None,
            "half_spread_bps": None, "maker_fee_bps": 0.4, "taker_fee_bps": 2.8,
            "venue_cancel_delay_s": 0.0, "place_latency_s": 0.02,
            "cancel_latency_s": 0.02, "floor": "fast",
        },
    ])
    return configs
