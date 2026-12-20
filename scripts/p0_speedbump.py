"""Configuration helpers for the Lighter P0 speed-bump replay screen."""

from __future__ import annotations

import math
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig
from perp_bot.lob_calibration import compute_min_edge_bps, replay_candidate
import select_lighter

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
            "half_spread_bps": 2, "maker_fee_bps": 0.4, "taker_fee_bps": 2.8,
            "venue_cancel_delay_s": 0.0, "place_latency_s": 0.02,
            "cancel_latency_s": 0.02, "floor": "fast",
        },
    ])
    return configs


def _selection(v1_dir: str | Path, market: str) -> dict[str, Any]:
    path = assert_safe_path(Path(v1_dir) / "selection.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    try:
        return data["markets"][market.upper()]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"missing v1 selection row for {market}") from exc


def plan_market(market: str, v1_dir: str | Path) -> dict[str, Any]:
    """Load the frozen v1 aggregate estimates and sizing for a market."""
    row = _selection(v1_dir, market)
    estimates = row["estimates"]
    return {
        "market": market.upper(),
        "train_days": list(row["train_days"]),
        "estimates": estimates,
        "quote_size": row["quote_size"],
        "leverage": row["leverage"],
        "sigma_bps_sqrt_s": estimates["sigma_bps_sqrt_s"],
        "kappa_per_bps": estimates["kappa_per_bps"],
        "arrival_rate_per_s": estimates["arrival_rate_per_s"],
        "receipt_lag_p95_s": estimates["receipt_lag_p95_s"],
        "median_mid": estimates["median_mid"],
        "v1_min_edge_bps": row["min_edge_bps"],
        "floor_bps": row["floor_bps"],
        "policy": row["policy"],
        "candidates": row["candidates"],
    }


def candidate_policy(config: dict, plan: dict, rule: dict) -> dict[str, Any]:
    """Build replay policy, preserving v1 common policy for C1."""
    policy = dict(plan["policy"])
    maker_fee = float(config["maker_fee_bps"])
    policy.update({
        "maker_fee_bps": maker_fee,
        "taker_fee_bps": float(config["taker_fee_bps"]),
        "place_latency_s": config["place_latency_s"],
        "cancel_latency_s": config["cancel_latency_s"],
        "reflex_trigger": config["trigger"],
        "reflex_tau_s": config["tau_s"] or 0.0,
        "reflex_venue_cancel_delay_s": config["venue_cancel_delay_s"],
    })
    if config["floor"] == "v1":
        policy["min_edge_bps"] = plan["v1_min_edge_bps"]
        policy["fixed_half_spread_bps"] = config["half_spread_bps"]
    else:
        floor = fast_floor_bps(
            plan["sigma_bps_sqrt_s"], config["tau_s"],
            config["venue_cancel_delay_s"], plan["receipt_lag_p95_s"], maker_fee,
        )
        policy["min_edge_bps"] = floor - maker_fee
        policy["fixed_half_spread_bps"] = config["half_spread_bps"]
    return policy


def c1_parity_spec(market: str, v1_dir: str | Path) -> dict[str, Any]:
    """Return the v1 fixed candidate nearest to the C1 4 bp grid point."""
    row = _selection(v1_dir, market)
    fixed = [c for c in row["candidates"]
             if c.get("parameters", {}).get("pricing_model") == "fixed"]
    if not fixed:
        raise ValueError(f"no fixed v1 candidate for {market}")
    return min(fixed, key=lambda c: (
        abs(float(c["parameters"]["fixed_half_spread_bps"]) - 4.0),
        float(c["parameters"]["fixed_half_spread_bps"]),
    ))


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_name, path)
    except BaseException:
        Path(temp_name).unlink(missing_ok=True)
        raise


async def run_market_day(job: dict[str, Any]) -> dict[str, int]:
    """Replay missing config artifacts for one already-loaded market-day."""
    market, day = job["market"].upper(), job["day"]
    output = Path(job["out"])
    configs = job.get("configs", build_configs())
    plan, rule, data = job["plan"], job["rule"], job["data"]
    safe_inputs = [assert_safe_path(path) for path in job.get("input_paths", [])]
    artifact_dir = output / market / day
    written = skipped = 0
    for config in configs:
        target = artifact_dir / f"{config['name']}.json"
        if target.is_file():
            skipped += 1
            continue
        spec = c1_parity_spec(market, job["v1_dir"]) if config["name"] == "C1" else None
        parameters = spec["parameters"] if spec else {
            "pricing_model": "fixed", "gamma": 0.02,
            "kappa": plan["kappa_per_bps"],
            "fixed_half_spread_bps": config["half_spread_bps"],
        }
        policy = candidate_policy(config, plan, rule)
        reflex_kwargs = {key: policy.pop(key) for key in (
            "reflex_trigger", "reflex_tau_s", "reflex_venue_cancel_delay_s"
        )}
        metrics = await replay_candidate(
            data,
            coin=market,
            gamma=parameters["gamma"],
            kappa=parameters["kappa"],
            quote_size=plan["quote_size"],
            price_tick=float(rule["price_tick"]),
            start_equity=select_lighter.START_EQUITY,
            tick_s=select_lighter.TICK_S,
            decision_interval_s=select_lighter.DECISION_INTERVAL_S,
            quote_refresh_s=select_lighter.QUOTE_REFRESH_S,
            max_position_multiple=select_lighter.MAX_POSITION_MULTIPLE,
            policy=policy,
            funding=job.get("funding", []),
            flatten_at_end=True,
            **reflex_kwargs,
        )
        _atomic_json(target, {
            "market": market, "day": day, "config": config,
            "candidate_id": spec["id"] if spec else config["name"],
            "effective_half_spread_bps": max(
                config["half_spread_bps"],
                plan["floor_bps"] if config["floor"] == "v1" else
                policy["min_edge_bps"] + config["maker_fee_bps"],
            ),
            "status": "ok", "metrics": metrics,
            "input_paths": [str(path) for path in safe_inputs],
        })
        written += 1
    return {"written": written, "skipped": skipped}
