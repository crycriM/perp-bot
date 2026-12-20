"""Configuration helpers for the Lighter P0 speed-bump replay screen."""

from __future__ import annotations

import math
import argparse
import asyncio
import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig
from perp_bot.lob_calibration import compute_min_edge_bps, replay_candidate
import select_lighter
from perp_bot.hl_lob import load_lob_capture
import split_lighter_day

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
    if config["floor"] == "v1":
        policy.update({
            "reflex_trigger": None,
            "reflex_tau_s": 0.0,
            "reflex_venue_cancel_delay_s": 0.0,
        })
        return policy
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
    floor = fast_floor_bps(
        plan["sigma_bps_sqrt_s"], config["tau_s"],
        config["venue_cancel_delay_s"], plan["receipt_lag_p95_s"], maker_fee,
    )
    policy["min_edge_bps"] = floor - maker_fee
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
            json.dump(select_lighter._finite(payload), stream, indent=2, allow_nan=False)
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
        policy["risk"] = risk_config(parity=job.get("parity", False))
        policy.update({k: v for k, v in parameters.items() if k not in {"gamma", "kappa"}})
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
        effective = (
            spec["effective_half_spread_bps"] if spec is not None else
            max(config["half_spread_bps"], policy["min_edge_bps"] + config["maker_fee_bps"])
        )
        _atomic_json(target, {
            "market": market, "day": day, "config": config,
            "candidate_id": spec["id"] if spec else config["name"],
            "effective_half_spread_bps": effective,
            "status": "ok", "metrics": metrics,
            "input_paths": [str(path) for path in safe_inputs],
        })
        written += 1
    return {"written": written, "skipped": skipped}


def _market_day_worker(job: dict[str, Any]) -> dict[str, int]:
    capture = assert_safe_path(job["capture_path"])
    funding_path = assert_safe_path(job["funding_path"])
    data = load_lob_capture(capture, job["market"])
    funding = select_lighter._load_funding(funding_path)
    job = dict(job, data=data, funding=funding, input_paths=[capture, funding_path])
    return asyncio.run(run_market_day(job))


def _code_hashes() -> dict[str, str]:
    root = Path(__file__).resolve().parents[1]
    paths = [Path(__file__).resolve(), root / "src/perp_bot/lob_calibration.py",
             root / "src/perp_bot/backtest.py"]
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in paths}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v1-dir", type=Path, required=True)
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--funding-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--markets", nargs="+")
    parser.add_argument("--days", nargs="+")
    parser.add_argument("--configs", nargs="+")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--mem-budget-gb", type=float, default=44.0)
    parser.add_argument("--parity", action="store_true")
    args = parser.parse_args(argv)
    if args.workers < 1 or args.mem_budget_gb <= 0:
        parser.error("workers and memory budget must be positive")

    v1_dir = assert_safe_path(args.v1_dir)
    cache = assert_safe_path(args.cache)
    funding_dir = assert_safe_path(args.funding_dir)
    rules_path = assert_safe_path(args.rules)
    selection_path = assert_safe_path(v1_dir / "selection.json")
    rules = json.loads(rules_path.read_text(encoding="utf-8"))["markets"]
    selection = json.loads(selection_path.read_text(encoding="utf-8"))["markets"]
    configs = build_configs()
    if args.configs:
        wanted = set(args.configs)
        configs = [c for c in configs if c["name"] in wanted]
        missing = wanted - {c["name"] for c in configs}
        if missing:
            parser.error(f"unknown config names: {sorted(missing)}")
    markets = [m.upper() for m in args.markets] if args.markets else sorted(selection)
    jobs = []
    for market in markets:
        if market not in selection or market not in rules:
            parser.error(f"unknown market: {market}")
        row = selection[market]
        days = args.days or row["validation_days"]
        plan = plan_market(market, v1_dir)
        for day in days:
            split_lighter_day._validate_day(day)
            if day >= split_lighter_day.HOLDOUT_START_DAY:
                parser.error(f"refusing sealed holdout day {day}")
            capture = assert_safe_path(cache / day / f"{market}.jsonl.gz")
            funding = assert_safe_path(funding_dir / day / f"{market}_funding.csv")
            if not capture.is_file() or not funding.is_file():
                raise FileNotFoundError(f"missing market-day input for {market} {day}")
            manifest_path = assert_safe_path(cache / day / "manifest.json")
            manifest = json.loads(manifest_path.read_text()) if manifest_path.is_file() else {}
            jobs.append({
                "market": market, "day": day, "out": str(args.out),
                "v1_dir": str(v1_dir), "plan": plan, "rule": rules[market],
                "configs": configs, "parity": args.parity,
                "capture_path": str(capture), "funding_path": str(funding),
                "mem_gb": select_lighter.estimate_job_memory_gb(manifest, market),
            })

    args.out.mkdir(parents=True, exist_ok=True)
    run_config = {
        "code_sha256": _code_hashes(),
        "v1_selection_sha256": hashlib.sha256(selection_path.read_bytes()).hexdigest(),
        "rules_sha256": hashlib.sha256(rules_path.read_bytes()).hexdigest(),
        "workers": args.workers, "mem_budget_gb": args.mem_budget_gb,
        "parity": args.parity,
    }
    _atomic_json(args.out / "run_config.json", run_config)
    def _log(event: dict[str, Any]) -> None:
        job = event["job"]
        status = "done" if event["ok"] else "FAILED"
        detail = event.get("result") if event["ok"] else event.get("error")
        print(f"{status} {job['market']} {job['day']} {event['elapsed_s']:.0f}s {detail}", flush=True)

    completed, dead = select_lighter.run_jobs_with_memory_budget(
        jobs, _market_day_worker, max_workers=args.workers,
        mem_budget_gb=args.mem_budget_gb, on_finish=_log,
    )
    if dead:
        raise RuntimeError(f"{len(dead)} market-day worker(s) failed")
    print(f"completed={len(completed)} jobs={len(jobs)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
