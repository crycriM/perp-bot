#!/usr/bin/env python
"""WP4 Lighter market selection runner: split -> estimate -> candidates -> validate -> pool/pick."""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import math
import multiprocessing as mp
import multiprocessing.connection as mp_conn
import os
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable

import mm_core
from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig

import perp_bot
import split_lighter_day
from perp_bot.calibration import capture_quality, estimate_parameters, source_fingerprint
from perp_bot.hl_lob import load_lob_capture
from perp_bot.lob_calibration import build_candidates, compute_min_edge_bps, replay_candidate

PROTOCOL_HASH = "de519d1d1c779523cfe8a116f45a880d372040a70cdadccb792d3f56a1631c4e"
HOLDOUT_START_DAY = split_lighter_day.HOLDOUT_START_DAY

PLACE_LATENCY_S = 0.716
CANCEL_LATENCY_S = 1.026
DECISION_INTERVAL_S = 1.0
QUOTE_REFRESH_S = 5.0
TICK_S = 0.25
START_EQUITY = 300.0
QUOTE_NOTIONAL_USD = 100.0
MAX_POSITION_MULTIPLE = 5
CLOSE_SLIPPAGE_BPS = 2.0
MAX_MARKET_DATA_AGE_S = 2
QUOTE_REPRICE_BPS = 2
QUOTE_POST_ONLY_BUFFER_BPS = 1
TARGET_INVENTORY = 0
BASE_MIN_EDGE_BPS = 3.0
EXCHANGE = "lighter"

GATE_MIN_NET_EDGE_BPS = 2.0
GATE_MAX_MARKOUT_RATIO = 0.5
GATE_MIN_FILLS = 100
GATE_MAX_DRAWDOWN = 0.01
GATE_MAX_INITIAL_MARGIN_FRACTION = 0.5

MEM_FLOOR_GB = 0.5
MEM_GB_PER_1M_BOOKS = 7.0


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_finite(v) for v in value]
    return value


def _atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(_finite(data), indent=2, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def compute_quote_size(
    median_mid: float,
    *,
    size_step: float,
    min_base_amount: float,
    min_notional: float,
    target_notional_usd: float = QUOTE_NOTIONAL_USD,
) -> float:
    """Compute $100 / median_mid rounded to size_step and raised for venue minimums."""
    if not (math.isfinite(median_mid) and median_mid > 0):
        raise ValueError(f"median_mid must be finite and positive, got {median_mid!r}")
    if not (math.isfinite(size_step) and size_step > 0):
        raise ValueError(f"size_step must be finite and positive, got {size_step!r}")
    mid_d = Decimal(str(median_mid))
    step_d = Decimal(str(size_step))
    raw_d = Decimal(str(target_notional_usd)) / mid_d
    rounded_d = (raw_d / step_d).to_integral_value(rounding=ROUND_HALF_UP) * step_d
    min_req_d = max(Decimal(str(min_base_amount)), Decimal(str(min_notional)) / mid_d)
    min_valid_d = (min_req_d / step_d).to_integral_value(rounding=ROUND_CEILING) * step_d
    chosen_d = max(rounded_d, min_valid_d)
    if float(chosen_d) * median_mid < min_notional or float(chosen_d) < min_base_amount:
        chosen_d += step_d
    return float(chosen_d)


def market_leverage(rule: dict[str, Any]) -> int:
    """Return 4x when supported, otherwise floor(max_leverage) (Erratum 5, 7.8)."""
    if rule.get("supports_4x"):
        return 4
    lev = math.floor(float(rule["max_leverage"]))
    if lev < 1:
        raise ValueError(f"invalid max_leverage={rule.get('max_leverage')!r}")
    return lev


def estimate_job_memory_gb(
    manifest: dict[str, Any],
    market: str,
    *,
    floor_gb: float = MEM_FLOOR_GB,
    gb_per_million: float = MEM_GB_PER_1M_BOOKS,
) -> float:
    """Estimate RSS GB for a coin-day (~7 GB per 1M manifest lines + small floor)."""
    line_count = int(manifest.get("line_counts", {}).get(market, 0))
    return floor_gb + gb_per_million * (max(0, line_count) / 1_000_000.0)


def summarize_estimates(
    train_days: list[str],
    day_results: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Aggregate per-train-day estimates by median; drop market if < half succeed."""
    ok_rows = [
        day_results[d]
        for d in train_days
        if d in day_results and day_results[d].get("status") == "ok"
    ]
    failures = [
        {"day": d, "error": day_results[d].get("error", "missing")}
        for d in train_days
        if d not in day_results or day_results[d].get("status") != "ok"
    ]
    total = len(train_days)
    if total == 0 or len(ok_rows) == 0 or len(ok_rows) * 2 < total:
        return {
            "dropped": True,
            "reason": f"fewer than half of train days succeeded ({len(ok_rows)}/{total})",
            "estimates": None,
            "failures": failures,
            "days": day_results,
        }

    lags = [r["receipt_lag_p95_s"] for r in ok_rows if r.get("receipt_lag_p95_s") is not None]
    median_mid = float(statistics.median(r["median_mid"] for r in ok_rows))
    if not (math.isfinite(median_mid) and median_mid > 0):
        return {
            "dropped": True,
            "reason": f"non-positive median_mid={median_mid!r}",
            "estimates": None,
            "failures": failures,
            "days": day_results,
        }

    estimates = {
        "sigma_bps_sqrt_s": float(statistics.median(r["sigma_bps_sqrt_s"] for r in ok_rows)),
        "kappa_per_bps": float(statistics.median(r["kappa_per_bps"] for r in ok_rows)),
        "arrival_rate_per_s": float(statistics.median(r["arrival_rate_per_s"] for r in ok_rows)),
        "receipt_lag_p95_s": float(statistics.median(lags)) if lags else None,
        "median_mid": median_mid,
        "succeeded_days": len(ok_rows),
        "total_days": total,
    }
    return {
        "dropped": False,
        "reason": None,
        "estimates": estimates,
        "failures": failures,
        "days": day_results,
    }


def _finite_number(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def pool_and_pick(
    candidates: list[dict[str, Any]],
    validation_days: list[str],
    results_by_day_candidate: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, Any]:
    """Pool validation metrics across days and pick the highest-edge passer."""
    candidate_rows: list[dict[str, Any]] = []
    for spec in candidates:
        cid = spec["id"]
        per_day: dict[str, Any] = {}
        ok_metrics: list[dict[str, Any]] = []
        missing_day = False
        replay_error = False

        for day in validation_days:
            artifact = results_by_day_candidate.get((day, cid))
            if artifact is None:
                missing_day = True
                per_day[day] = {"status": "missing"}
            elif artifact.get("status") != "ok" or not isinstance(artifact.get("metrics"), dict):
                replay_error = True
                per_day[day] = {"status": "error", "error": artifact.get("error", "unknown error")}
            else:
                m = artifact["metrics"]
                per_day[day] = {"status": "ok", "metrics": m}
                ok_metrics.append(m)

        failed_gates: list[str] = []
        if not validation_days:
            failed_gates.append("no_validation_days")
        if missing_day:
            failed_gates.append("missing_day")
        if replay_error:
            failed_gates.append("replay_error")

        total_net_pnl = 0.0
        total_gross_notional = 0.0
        total_adverse_markout = 0.0
        total_spread_capture = 0.0
        total_n_fills = 0
        total_funding_pnl = 0.0
        total_fee_pnl = 0.0
        dd_values: list[float] = []
        imf_values: list[float] = []
        dd_failed = False
        imf_failed = False
        nonfinite_metric = False

        for m in ok_metrics:
            net_pnl = _finite_number(m.get("net_pnl"))
            gross = _finite_number(m.get("gross_notional"))
            markout = _finite_number(m.get("markout_pnl"))
            spread = _finite_number(m.get("spread_capture"))
            fills = m.get("n_fills")
            dd = _finite_number(m.get("max_drawdown"))
            imf = _finite_number(m.get("max_initial_margin_fraction"))
            if (
                net_pnl is None or gross is None or markout is None or spread is None
                or isinstance(fills, bool) or not isinstance(fills, int)
            ):
                nonfinite_metric = True
            else:
                total_net_pnl += net_pnl
                total_gross_notional += gross
                total_adverse_markout += max(-markout, 0.0)
                total_spread_capture += max(spread, 0.0)
                total_n_fills += fills
                total_funding_pnl += _finite_number(m.get("funding_pnl")) or 0.0
                total_fee_pnl += _finite_number(m.get("fee_pnl")) or 0.0

            if dd is None or dd >= GATE_MAX_DRAWDOWN:
                dd_failed = True
            if dd is not None:
                dd_values.append(dd)

            if imf is None or imf >= GATE_MAX_INITIAL_MARGIN_FRACTION:
                imf_failed = True
            if imf is not None:
                imf_values.append(imf)

        net_edge_bps = (
            (total_net_pnl / total_gross_notional) * 1e4
            if total_gross_notional > 0
            else 0.0
        )
        if total_spread_capture > 0:
            markout_ratio = total_adverse_markout / total_spread_capture
        elif total_adverse_markout > 0:
            markout_ratio = float("inf")
        else:
            markout_ratio = 0.0

        if nonfinite_metric:
            failed_gates.append("nonfinite_metrics")
        if not (math.isfinite(net_edge_bps) and net_edge_bps > GATE_MIN_NET_EDGE_BPS):
            failed_gates.append("net_edge_bps")
        if not (math.isfinite(markout_ratio) and markout_ratio < GATE_MAX_MARKOUT_RATIO):
            failed_gates.append("markout_ratio")
        if total_n_fills < GATE_MIN_FILLS:
            failed_gates.append("n_fills")
        if dd_failed:
            failed_gates.append("max_drawdown")
        if imf_failed:
            failed_gates.append("max_initial_margin_fraction")

        candidate_rows.append({
            "id": cid,
            "parameters": spec["parameters"],
            "effective_half_spread_bps": spec["effective_half_spread_bps"],
            "passed": len(failed_gates) == 0,
            "failed_gates": failed_gates,
            "pooled": {
                "net_pnl": total_net_pnl,
                "gross_notional": total_gross_notional,
                "net_edge_bps": net_edge_bps,
                "adverse_markout": total_adverse_markout,
                "spread_capture": total_spread_capture,
                "markout_ratio": markout_ratio,
                "n_fills": total_n_fills,
                "funding_pnl": total_funding_pnl,
                "fee_pnl": total_fee_pnl,
                "max_drawdown": max(dd_values) if dd_values else None,
                "max_initial_margin_fraction": max(imf_values) if imf_values else None,
            },
            "days": per_day,
        })

    passers = [row for row in candidate_rows if row["passed"]]
    if not passers:
        return {
            "status": "not_viable",
            "selected": None,
            "reason": "no candidate passed all validation gates",
            "candidates": candidate_rows,
        }

    selected = passers[0]
    for row in passers[1:]:
        if row["pooled"]["net_edge_bps"] > selected["pooled"]["net_edge_bps"]:
            selected = row
    return {
        "status": "selected",
        "selected": selected,
        "reason": None,
        "candidates": candidate_rows,
    }


def _child_entry(worker_fn: Callable[[dict[str, Any]], dict[str, Any]], job: dict[str, Any], send_conn: Any) -> None:
    try:
        result = worker_fn(job)
        send_conn.send({"status": "ok", "result": result})
    except BaseException as exc:
        try:
            send_conn.send({"status": "exception", "error": f"{type(exc).__name__}: {exc}"})
        except Exception:
            pass
        os._exit(1)
    finally:
        send_conn.close()


def run_jobs_with_memory_budget(
    jobs: list[dict[str, Any]],
    worker_fn: Callable[[dict[str, Any]], dict[str, Any]],
    *,
    max_workers: int,
    mem_budget_gb: float,
    on_finish: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run each job in its own fresh process within max_workers and mem_budget_gb.

    A single job larger than mem_budget_gb runs alone when no other worker is active.
    Sibling processes stay isolated if a worker is OOM-killed; dead workers are returned.
    """
    if max_workers < 1:
        raise ValueError(f"max_workers must be >= 1, got {max_workers}")
    if not (math.isfinite(mem_budget_gb) and mem_budget_gb > 0):
        raise ValueError(f"mem_budget_gb must be finite and positive, got {mem_budget_gb}")
    if not jobs:
        return [], []

    methods = mp.get_all_start_methods()
    ctx = mp.get_context("fork" if "fork" in methods else "spawn")

    # Schedule largest jobs first so oversized/heavy jobs do not get starved at the tail.
    pending = sorted(jobs, key=lambda j: (-float(j["mem_gb"]), str(j.get("id", ""))))
    running: dict[Any, tuple[mp.Process, Any, dict[str, Any], float]] = {}
    running_mem = 0.0
    completed: list[dict[str, Any]] = []
    dead_workers: list[dict[str, Any]] = []
    halt_new = False

    def _can_launch(job: dict[str, Any]) -> bool:
        if len(running) >= max_workers:
            return False
        if not running:
            return True
        return running_mem + float(job["mem_gb"]) <= mem_budget_gb + 1e-9

    while pending or running:
        if not halt_new:
            launched = True
            while launched and pending and len(running) < max_workers:
                launched = False
                for idx, job in enumerate(pending):
                    if _can_launch(job):
                        pending.pop(idx)
                        recv_conn, send_conn = ctx.Pipe(duplex=False)
                        proc = ctx.Process(target=_child_entry, args=(worker_fn, job, send_conn))
                        proc.start()
                        send_conn.close()
                        running[proc.sentinel] = (proc, recv_conn, job, time.monotonic())
                        running_mem += float(job["mem_gb"])
                        launched = True
                        break

        if not running:
            break

        ready = mp_conn.wait(list(running.keys()))
        for sentinel in ready:
            proc, recv_conn, job, started_at = running.pop(sentinel)
            running_mem = max(0.0, running_mem - float(job["mem_gb"]))
            proc.join()
            elapsed_s = time.monotonic() - started_at
            msg = None
            try:
                if recv_conn.poll():
                    msg = recv_conn.recv()
            except EOFError:
                msg = None
            finally:
                recv_conn.close()

            if proc.exitcode == 0 and isinstance(msg, dict) and msg.get("status") == "ok":
                result = msg["result"]
                completed.append(result)
                event = {"job": job, "ok": True, "exitcode": 0, "elapsed_s": elapsed_s, "result": result}
            else:
                halt_new = True
                err = msg.get("error") if isinstance(msg, dict) else f"worker exited with code {proc.exitcode}"
                event = {"job": job, "ok": False, "exitcode": proc.exitcode, "elapsed_s": elapsed_s, "error": err}
                dead_workers.append(event)

            if on_finish is not None:
                on_finish(event)

        if halt_new and not running:
            break

    return completed, dead_workers


def _estimate_worker(job: dict[str, Any]) -> dict[str, Any]:
    market = job["market"]
    day = job["day"]
    cache_path = Path(job["capture_path"])
    artifact_path = Path(job["artifact_path"])

    if not cache_path.is_file():
        raise FileNotFoundError(f"split capture missing: {cache_path}")
    data = load_lob_capture(cache_path, market)

    try:
        quality = capture_quality(data)
        estimate = estimate_parameters(data)
        median_mid = float(statistics.median(book.mid for book in data.books))
        payload = {
            "market": market,
            "day": day,
            "status": "ok",
            "sigma_bps_sqrt_s": estimate["sigma_bps_sqrt_s"],
            "kappa_per_bps": estimate["kappa_per_bps"],
            "arrival_rate_per_s": estimate["arrival_rate_per_s"],
            "receipt_lag_p95_s": quality["receipt_lag_p95_s"],
            "median_mid": median_mid,
            "quality": quality,
        }
    except (MemoryError, OSError):
        raise
    except Exception as exc:
        payload = {
            "market": market,
            "day": day,
            "status": "error",
            "error": f"{type(exc).__name__}: {exc}",
        }

    _atomic_write_json(artifact_path, payload)
    return {"market": market, "day": day, "status": payload["status"], "error": payload.get("error")}


def _load_funding(funding_path: Path) -> list[dict[str, float]]:
    if not funding_path.is_file():
        raise FileNotFoundError(f"funding file missing: {funding_path}")
    with funding_path.open("r", newline="", encoding="utf-8") as stream:
        rows = [dict(ts=float(r["ts"]), rate=float(r["rate"])) for r in csv.DictReader(stream)]
    if not rows:
        raise ValueError(f"funding file has no rows: {funding_path}")
    return rows


def _validate_worker(job: dict[str, Any]) -> dict[str, Any]:
    market = job["market"]
    day = job["day"]
    cache_path = Path(job["capture_path"])
    funding_path = Path(job["funding_path"])
    common_policy = job["common_policy"]
    common = job["common"]
    candidates = job["candidates"]

    if not cache_path.is_file():
        raise FileNotFoundError(f"split capture missing: {cache_path}")
    data = load_lob_capture(cache_path, market)
    funding = _load_funding(funding_path)

    n_ok = 0
    n_err = 0
    risk = RiskConfig(gate=GateConfig(regime_stop=False), toxic_markout_bps=-1)

    async def _run_all() -> None:
        nonlocal n_ok, n_err
        for item in candidates:
            art_path = Path(item["artifact_path"])
            if art_path.is_file():
                continue
            params = item["parameters"]
            policy = common_policy | {k: v for k, v in params.items() if k not in {"gamma", "kappa"}} | {"risk": risk}
            try:
                metrics = await replay_candidate(
                    data,
                    gamma=params["gamma"],
                    kappa=params["kappa"],
                    policy=policy,
                    funding=funding,
                    **common,
                )
                payload = {
                    "market": market,
                    "day": day,
                    "candidate_id": item["id"],
                    "status": "ok",
                    "metrics": metrics,
                }
                n_ok += 1
            except (MemoryError, OSError):
                raise
            except Exception as exc:
                payload = {
                    "market": market,
                    "day": day,
                    "candidate_id": item["id"],
                    "status": "error",
                    "error": f"{type(exc).__name__}: {exc}",
                }
                n_err += 1
            _atomic_write_json(art_path, payload)

    asyncio.run(_run_all())
    return {"market": market, "day": day, "n_ok": n_ok, "n_err": n_err}


def _git_head(repo_root: Path) -> str | None:
    res = subprocess.run(
        ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
        capture_output=True, text=True, check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else None


def _source_fingerprint_safe(perp_bot_root: Path, mm_core_root: Path) -> dict[str, str | None]:
    try:
        return source_fingerprint()
    except FileNotFoundError:
        paths = (
            "mm-core/src/mm_core/as_core.py",
            "mm-core/src/mm_core/quote_refresh.py",
            "mm-core/src/mm_core/risk_policy.py",
            "mm-core/src/mm_core/markout.py",
            "perp-bot/src/perp_bot/config.py",
            "perp-bot/src/perp_bot/keeper.py",
            "perp-bot/src/perp_bot/backtest.py",
            "perp-bot/src/perp_bot/calibration.py",
            "perp-bot/src/perp_bot/lob_calibration.py",
            "perp-bot/scripts/calibrate_hl_lob.py",
            "hb-enhanced-opms/src/opms/controllers/generic/perp_mm_controller.py",
            "hb-enhanced-opms/src/opms/executors/buffered_maker_executor.py",
        )
        roots = {
            "perp-bot": perp_bot_root,
            "mm-core": mm_core_root,
            "hb-enhanced-opms": mm_core_root.parent / "hb-enhanced-opms",
        }
        out: dict[str, str | None] = {}
        for rel_str in paths:
            prefix, rel = rel_str.split("/", 1)
            target = roots[prefix] / rel
            out[rel_str] = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
        return out


def _validate_inputs(
    scores: dict[str, Any],
    rules: dict[str, Any],
    markets_subset: list[str] | None,
) -> list[str]:
    scores_markets = scores.get("markets")
    rules_markets = rules.get("markets")
    if not isinstance(scores_markets, dict):
        raise ValueError("scores JSON missing 'markets' object")
    if not isinstance(rules_markets, dict):
        raise ValueError("rules JSON missing 'markets' object")

    if markets_subset:
        requested = []
        seen = set()
        for m in markets_subset:
            sym = m.strip().upper()
            if not sym or sym in seen:
                continue
            seen.add(sym)
            if sym not in scores_markets:
                raise ValueError(f"requested market not in scores: {sym}")
            if not scores_markets[sym].get("candidate"):
                raise ValueError(f"requested market is not a candidate: {sym}")
            requested.append(sym)
    else:
        requested = sorted(m for m, row in scores_markets.items() if row.get("candidate"))

    for market in requested:
        if market not in rules_markets:
            raise ValueError(f"candidate market missing from rules snapshot: {market}")
        row = scores_markets[market]
        for day in list(row.get("train_days", [])) + list(row.get("validation_days", [])):
            day = split_lighter_day._validate_day(day)
            if day >= HOLDOUT_START_DAY:
                raise ValueError(f"refusing holdout day {day} (>= {HOLDOUT_START_DAY}) for {market}")
    return requested


def build_run_config(
    *,
    scores_bytes: bytes,
    rules_bytes: bytes,
    perp_bot_root: Path,
    mm_core_root: Path,
) -> dict[str, Any]:
    """Hash all code and scores/rules inputs for resume-guard verification."""
    perp_bot_pkg = Path(perp_bot.__file__).resolve().parent
    mm_core_pkg = Path(mm_core.__file__).resolve().parent
    code_hashes: dict[str, str] = {}
    for p in sorted(perp_bot_pkg.glob("*.py")):
        code_hashes[f"perp_bot/{p.name}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    for p in sorted(mm_core_pkg.glob("*.py")):
        code_hashes[f"mm_core/{p.name}"] = hashlib.sha256(p.read_bytes()).hexdigest()
    for script_rel in ("scripts/select_lighter.py", "scripts/split_lighter_day.py"):
        code_hashes[script_rel] = hashlib.sha256((perp_bot_root / script_rel).read_bytes()).hexdigest()
    return {
        "code_sha256": code_hashes,
        "scores_sha256": hashlib.sha256(scores_bytes).hexdigest(),
        "rules_sha256": hashlib.sha256(rules_bytes).hexdigest(),
    }


def _has_existing_artifacts(out: Path) -> bool:
    for sub in ("estimates", "validation"):
        sub_dir = out / sub
        if sub_dir.is_dir() and any(sub_dir.rglob("*")):
            return True
    return False


def _check_or_init_run_config(out: Path, expected: dict[str, Any]) -> None:
    cfg_path = out / "run_config.json"
    if cfg_path.is_file():
        try:
            existing = _read_json(cfg_path)
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"unreadable run_config.json in {out}: {exc}") from exc
        if existing != expected:
            raise ValueError(f"run_config.json mismatch in {out}; refusing to resume")
        return
    if _has_existing_artifacts(out):
        raise ValueError(f"existing estimates/validation artifacts in {out} without run_config.json")
    out.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(cfg_path, expected)


def _verify_run_config_before_selection(
    out: Path,
    expected: dict[str, Any],
    *,
    scores_path: Path,
    rules_path: Path,
    perp_bot_root: Path,
    mm_core_root: Path,
) -> dict[str, Any]:
    cfg_path = out / "run_config.json"
    if not cfg_path.is_file():
        raise ValueError(f"run_config.json missing in {out}")
    existing = _read_json(cfg_path)
    if existing != expected:
        raise ValueError(f"run_config.json changed during run in {out}")
    current = build_run_config(
        scores_bytes=scores_path.read_bytes(),
        rules_bytes=rules_path.read_bytes(),
        perp_bot_root=perp_bot_root,
        mm_core_root=mm_core_root,
    )
    if current != expected:
        raise ValueError("code or inputs changed during run (run_config mismatch)")
    return current


def run_selection(
    *,
    scores_path: Path,
    rules_path: Path,
    archive: Path,
    cache: Path,
    out: Path,
    workers: int = 1,
    mem_budget_gb: float = 58.0,
    markets: list[str] | None = None,
) -> dict[str, Any]:
    perp_bot_root = Path(__file__).resolve().parents[1]
    mm_core_root = Path(mm_core.__file__).resolve().parents[2]
    scores_bytes = scores_path.read_bytes()
    rules_bytes = rules_path.read_bytes()
    scores = json.loads(scores_bytes.decode("utf-8"))
    rules = json.loads(rules_bytes.decode("utf-8"))

    selected_markets = _validate_inputs(scores, rules, markets)
    expected_run_config = build_run_config(
        scores_bytes=scores_bytes,
        rules_bytes=rules_bytes,
        perp_bot_root=perp_bot_root,
        mm_core_root=mm_core_root,
    )
    _check_or_init_run_config(out, expected_run_config)

    scores_markets = scores["markets"]
    rules_markets = rules["markets"]

    cache.mkdir(parents=True, exist_ok=True)

    # Stage 1: split each needed day once (skip if day dir has manifest.json).
    needed_days = sorted({
        day
        for m in selected_markets
        for day in list(scores_markets[m].get("train_days", [])) + list(scores_markets[m].get("validation_days", []))
    })
    manifests: dict[str, dict[str, Any]] = {}
    for day in needed_days:
        manifest_path = cache / day / "manifest.json"
        if manifest_path.is_file():
            manifests[day] = _read_json(manifest_path)
        else:
            manifests[day] = split_lighter_day.split_day(day, archive=archive, cache=cache)

    # Stage 2: estimate per (market, train_day), skipping existing artifacts.
    estimate_jobs: list[dict[str, Any]] = []
    for market in selected_markets:
        for day in scores_markets[market].get("train_days", []):
            art_path = out / "estimates" / market / f"{day}.json"
            if art_path.is_file():
                continue
            estimate_jobs.append({
                "id": f"est:{market}:{day}",
                "market": market,
                "day": day,
                "capture_path": str(cache / day / f"{market}.jsonl.gz"),
                "artifact_path": str(art_path),
                "mem_gb": estimate_job_memory_gb(manifests[day], market),
            })

    est_total = len(estimate_jobs)
    est_done = 0

    def _on_est_finish(ev: dict[str, Any]) -> None:
        nonlocal est_done
        est_done += 1
        job = ev["job"]
        status = ev["result"]["status"] if ev["ok"] else f"dead(exit={ev['exitcode']})"
        print(
            f"[estimate {est_done}/{est_total}] {job['market']} {job['day']} "
            f"{status} (mem={job['mem_gb']:.2f}GB, {ev['elapsed_s']:.2f}s)",
            flush=True,
        )

    _, dead_est = run_jobs_with_memory_budget(
        estimate_jobs,
        _estimate_worker,
        max_workers=workers,
        mem_budget_gb=mem_budget_gb,
        on_finish=_on_est_finish,
    )
    if dead_est:
        raise RuntimeError(f"{len(dead_est)} estimate worker(s) died abnormally")

    # Summarize estimates and Stage 3: candidates + sizing per surviving market.
    market_summaries: dict[str, dict[str, Any]] = {}
    market_plans: dict[str, dict[str, Any]] = {}
    for market in selected_markets:
        train_days = list(scores_markets[market].get("train_days", []))
        day_results: dict[str, dict[str, Any]] = {}
        for day in train_days:
            art_path = out / "estimates" / market / f"{day}.json"
            if not art_path.is_file():
                raise RuntimeError(f"missing estimate artifact: {art_path}")
            day_results[day] = _read_json(art_path)
        summary = summarize_estimates(train_days, day_results)
        market_summaries[market] = summary
        if summary["dropped"]:
            continue

        est = summary["estimates"]
        rule = rules_markets[market]
        quote_size = compute_quote_size(
            est["median_mid"],
            size_step=float(rule["size_step"]),
            min_base_amount=float(rule["min_base_amount"]),
            min_notional=float(rule["min_notional"]),
        )
        leverage = market_leverage(rule)
        min_edge_bps = compute_min_edge_bps(
            sigma_bps_sqrt_s=est["sigma_bps_sqrt_s"],
            decision_interval_s=DECISION_INTERVAL_S,
            cancel_latency_s=CANCEL_LATENCY_S,
            receipt_lag_p95_s=est["receipt_lag_p95_s"],
            base_min_edge_bps=BASE_MIN_EDGE_BPS,
        )
        specs, skipped_grid_points, floor = build_candidates(
            kappa_per_bps=est["kappa_per_bps"],
            arrival_rate_per_s=est["arrival_rate_per_s"],
            sigma_bps_sqrt_s=est["sigma_bps_sqrt_s"],
            maker_fee_bps=float(rule["maker_fee_bps"]),
            min_edge_bps=min_edge_bps,
        )
        common_policy = {
            "exchange": EXCHANGE,
            "target_inventory": TARGET_INVENTORY,
            "leverage": leverage,
            "size_step": float(rule["size_step"]),
            "max_market_data_age_s": MAX_MARKET_DATA_AGE_S,
            "min_quote_notional": float(rule["min_notional"]),
            "maker_fee_bps": float(rule["maker_fee_bps"]),
            "taker_fee_bps": float(rule["taker_fee_bps"]),
            "min_edge_bps": min_edge_bps,
            "quote_reprice_bps": QUOTE_REPRICE_BPS,
            "quote_post_only_buffer_bps": QUOTE_POST_ONLY_BUFFER_BPS,
            "cancel_latency_s": CANCEL_LATENCY_S,
            "place_latency_s": PLACE_LATENCY_S,
            "close_slippage_bps": CLOSE_SLIPPAGE_BPS,
        }
        common = {
            "coin": market,
            "quote_size": quote_size,
            "price_tick": float(rule["price_tick"]),
            "start_equity": START_EQUITY,
            "tick_s": TICK_S,
            "decision_interval_s": DECISION_INTERVAL_S,
            "quote_refresh_s": QUOTE_REFRESH_S,
            "max_position_multiple": MAX_POSITION_MULTIPLE,
            "flatten_at_end": True,
        }
        market_plans[market] = {
            "quote_size": quote_size,
            "leverage": leverage,
            "min_edge_bps": min_edge_bps,
            "floor_bps": floor,
            "skipped_grid_points": skipped_grid_points,
            "candidates": specs,
            "common_policy": common_policy,
            "common": common,
        }

    # Stage 4: validate per (market, validation_day), skipping day if all candidates already have artifacts.
    validate_jobs: list[dict[str, Any]] = []
    for market, plan in market_plans.items():
        for day in scores_markets[market].get("validation_days", []):
            missing_specs = []
            for spec in plan["candidates"]:
                art_path = out / "validation" / market / day / f"{spec['id']}.json"
                if not art_path.is_file():
                    missing_specs.append({**spec, "artifact_path": str(art_path)})
            if not missing_specs:
                continue
            validate_jobs.append({
                "id": f"val:{market}:{day}",
                "market": market,
                "day": day,
                "capture_path": str(cache / day / f"{market}.jsonl.gz"),
                "funding_path": str(cache / day / f"{market}_funding.csv"),
                "common_policy": plan["common_policy"],
                "common": plan["common"],
                "candidates": missing_specs,
                "mem_gb": estimate_job_memory_gb(manifests[day], market),
            })

    val_total = len(validate_jobs)
    val_done = 0

    def _on_val_finish(ev: dict[str, Any]) -> None:
        nonlocal val_done
        val_done += 1
        job = ev["job"]
        if ev["ok"]:
            r = ev["result"]
            detail = f"ok (done={r['n_ok']}, err={r['n_err']})"
        else:
            detail = f"dead(exit={ev['exitcode']})"
        print(
            f"[validate {val_done}/{val_total}] {job['market']} {job['day']} "
            f"{detail} (mem={job['mem_gb']:.2f}GB, {ev['elapsed_s']:.2f}s)",
            flush=True,
        )

    _, dead_val = run_jobs_with_memory_budget(
        validate_jobs,
        _validate_worker,
        max_workers=workers,
        mem_budget_gb=mem_budget_gb,
        on_finish=_on_val_finish,
    )
    if dead_val:
        raise RuntimeError(f"{len(dead_val)} validation worker(s) died abnormally")

    # Stage 5: verify all artifacts present, pool and pick, write selection.json atomically.
    markets_report: dict[str, Any] = {}
    for market in selected_markets:
        score_row = scores_markets[market]
        train_days = list(score_row.get("train_days", []))
        val_days = list(score_row.get("validation_days", []))
        summary = market_summaries[market]

        if summary["dropped"]:
            markets_report[market] = {
                "status": "dropped",
                "reason": summary["reason"],
                "train_days": train_days,
                "validation_days": val_days,
                "s5_bps": score_row.get("s5_bps"),
                "estimates": None,
                "estimate_days": summary["days"],
                "estimate_failures": summary["failures"],
                "quote_size": None,
                "leverage": None,
                "min_edge_bps": None,
                "floor_bps": None,
                "skipped_grid_points": [],
                "policy": None,
                "candidates": [],
                "selected": None,
            }
            continue

        plan = market_plans[market]
        results_by_day_cand: dict[tuple[str, str], dict[str, Any]] = {}
        for day in val_days:
            for spec in plan["candidates"]:
                art_path = out / "validation" / market / day / f"{spec['id']}.json"
                if not art_path.is_file():
                    raise RuntimeError(f"missing validation artifact: {art_path}")
                results_by_day_cand[(day, spec["id"])] = _read_json(art_path)

        picked = pool_and_pick(plan["candidates"], val_days, results_by_day_cand)
        markets_report[market] = {
            "status": picked["status"],
            "reason": picked["reason"],
            "train_days": train_days,
            "validation_days": val_days,
            "s5_bps": score_row.get("s5_bps"),
            "estimates": summary["estimates"],
            "estimate_days": summary["days"],
            "estimate_failures": summary["failures"],
            "quote_size": plan["quote_size"],
            "leverage": plan["leverage"],
            "min_edge_bps": plan["min_edge_bps"],
            "floor_bps": plan["floor_bps"],
            "skipped_grid_points": plan["skipped_grid_points"],
            "policy": plan["common_policy"],
            "candidates": picked["candidates"],
            "selected": picked["selected"],
        }

    verified_run_config = _verify_run_config_before_selection(
        out,
        expected_run_config,
        scores_path=scores_path,
        rules_path=rules_path,
        perp_bot_root=perp_bot_root,
        mm_core_root=mm_core_root,
    )
    split_manifest_segments = {
        day: [
            {
                "name": seg["name"],
                "events_file": seg.get("events_file"),
                "sha256": seg["sha256"],
            }
            for seg in manifests[day].get("segments", [])
        ]
        for day in needed_days
    }
    report = {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "protocol_hash": PROTOCOL_HASH,
        "git_head": {
            "perp_bot": _git_head(perp_bot_root),
            "mm_core": _git_head(mm_core_root),
        },
        "source_fingerprint": _source_fingerprint_safe(perp_bot_root, mm_core_root),
        "run_config": verified_run_config,
        "split_manifest_segments": split_manifest_segments,
        "inputs": {
            "scores_path": str(scores_path.resolve()),
            "scores_sha256": hashlib.sha256(scores_bytes).hexdigest(),
            "rules_path": str(rules_path.resolve()),
            "rules_sha256": hashlib.sha256(rules_bytes).hexdigest(),
        },
        "markets": markets_report,
    }
    _atomic_write_json(out / "selection.json", report)
    return _read_json(out / "selection.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scores", type=Path, required=True)
    parser.add_argument("--rules", type=Path, required=True)
    parser.add_argument("--archive", type=Path, default=split_lighter_day.DEFAULT_ARCHIVE)
    parser.add_argument("--cache", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--mem-budget-gb", type=float, default=58.0)
    parser.add_argument("--markets", nargs="+", default=None, help="Optional subset of candidate markets")
    args = parser.parse_args(argv)

    if args.workers < 1:
        parser.error("--workers must be >= 1")
    if not (math.isfinite(args.mem_budget_gb) and args.mem_budget_gb > 0):
        parser.error("--mem-budget-gb must be finite and positive")

    markets = (
        [tok for item in args.markets for tok in item.split(",") if tok.strip()]
        if args.markets
        else None
    )
    try:
        run_selection(
            scores_path=args.scores,
            rules_path=args.rules,
            archive=args.archive,
            cache=args.cache,
            out=args.out,
            workers=args.workers,
            mem_budget_gb=args.mem_budget_gb,
            markets=markets,
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
