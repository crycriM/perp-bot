"""Native OPMS single-account flat ETH+SOL soak runner for Hyperliquid."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import aiohttp

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = Path(__file__).resolve().parent
SRC_DIR = REPO_ROOT / "src"
for _path in (SCRIPTS_DIR, SRC_DIR):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from basket_config import get_single_account_configs
from mm_core.contracts import ExecIntent
from perp_bot.config import PerpPairConfig
from perp_bot.keeper import Keeper
from perp_bot.opms_client import OpmsClient
from perp_bot.topology import validate_account_topology

logger = logging.getLogger("run_native_hl_soak")

EXCHANGE = "hyperliquid"
FLAT_EPS = 1e-12


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--account-id", default="e2_mm1")
    ap.add_argument("--coins", nargs="+", default=["ETH", "SOL"])
    ap.add_argument("--duration-s", type=float, default=1800.0)
    ap.add_argument("--port", type=int, default=8100)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--env-file", default=os.environ.get("OPMS_ENV_FILE"))
    ap.add_argument(
        "--dex-executor-dir",
        type=Path,
        default=REPO_ROOT.parent / "dex_executor",
    )
    ap.add_argument("--artifact-dir", type=Path, default=None)
    ap.add_argument("--min-collateral", type=float, default=300.0)
    ap.add_argument("--max-drawdown-pct", type=float, default=1.0)
    ap.add_argument("--tick-s", type=float, default=5.0)
    ap.add_argument("--monitor-s", type=float, default=10.0)
    ap.add_argument("--flatten-wait-s", type=float, default=0.5)
    ap.add_argument("--fixed-half-spread-bps", type=float, default=None)
    ap.add_argument("--testnet", action="store_true", default=False)
    ap.add_argument("--base-url", default=None)
    ap.add_argument("--ws-base-url", default=None)
    ap.add_argument("--no-spawn", action="store_true", default=False)

    mode_group = ap.add_mutually_exclusive_group()
    mode_group.add_argument("--dry-run", dest="mode", action="store_const", const="dry-run")
    mode_group.add_argument("--shadow", dest="mode", action="store_const", const="shadow")
    mode_group.add_argument("--live", dest="mode", action="store_const", const="live")
    ap.set_defaults(mode="dry-run")
    return ap.parse_args(argv)


def _derive_urls(args: argparse.Namespace) -> tuple[str, str]:
    base_url = (args.base_url or f"http://{args.host}:{args.port}").rstrip("/")
    if args.ws_base_url:
        ws_base_url = args.ws_base_url.rstrip("/")
    elif base_url.startswith("https://"):
        ws_base_url = "wss://" + base_url[len("https://"):]
    elif base_url.startswith("http://"):
        ws_base_url = "ws://" + base_url[len("http://"):]
    else:
        ws_base_url = base_url
    return base_url, ws_base_url


def check_live_safety_gate(mode: str, testnet: bool) -> str | None:
    """Return an error reason if --live confirmations are missing, else None."""
    if mode != "live":
        return None
    if os.environ.get("OPMS_NATIVE_PLACE_ORDERS") != "confirm":
        return "Refusing --live: OPMS_NATIVE_PLACE_ORDERS=confirm is required"
    if not testnet and os.environ.get("OPMS_NATIVE_MAINNET") != "confirm":
        return "Refusing --live on mainnet: OPMS_NATIVE_MAINNET=confirm is required (or pass --testnet)"
    return None


def build_soak_configs(
    account_id: str,
    coins: list[str],
    *,
    fixed_half_spread_bps: float | None = None,
) -> list[PerpPairConfig]:
    """Build and validate single-account flat ETH/SOL configs matching the soak profile."""
    requested = [c.upper() for c in coins]
    available = {cfg.coin.upper(): cfg for cfg in get_single_account_configs(account_id=account_id)}
    missing = [c for c in requested if c not in available]
    if missing:
        raise ValueError(f"Unsupported coin(s) for single-account HL soak: {missing}")

    configs: list[PerpPairConfig] = []
    for coin in requested:
        cfg = available[coin]
        gate = dataclasses.replace(cfg.gate, regime_stop=False)
        risk = dataclasses.replace(cfg.risk, toxic_markout_bps=None, gate=gate)
        overrides: dict[str, Any] = {"target_inventory": 0.0, "gate": gate, "risk": risk}
        if fixed_half_spread_bps is not None:
            overrides["pricing_model"] = "fixed"
            overrides["fixed_half_spread_bps"] = fixed_half_spread_bps
        configs.append(dataclasses.replace(cfg, **overrides))
    return validate_account_topology(configs)


def _read_rss_mb(pid: int | None = None) -> float | None:
    status_path = Path(f"/proc/{pid if pid is not None else 'self'}/status")
    try:
        for line in status_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                kb = float(line.split()[1])
                return round(kb / 1024.0, 2)
    except OSError:
        return None
    return None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _spawn_opms(
    args: argparse.Namespace,
    artifact_dir: Path,
) -> tuple[subprocess.Popen, Any]:
    dex_dir = Path(args.dex_executor_dir)
    python_bin = dex_dir / ".venv" / "bin" / "python"
    if not python_bin.exists():
        raise FileNotFoundError(f"dex_executor python not found: {python_bin}")

    log_fh = open(artifact_dir / "opms.log", "a", encoding="utf-8")
    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite:///{(artifact_dir / 'opms.db').resolve()}"
    if args.env_file:
        env["OPMS_ENV_FILE"] = str(args.env_file)

    cmd = [
        str(python_bin), "-m", "uvicorn", "opms.service.app:app",
        "--host", args.host, "--port", str(args.port),
    ]
    proc = subprocess.Popen(
        cmd,
        cwd=str(dex_dir),
        env=env,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
    )
    return proc, log_fh


def _terminate_opms(proc: subprocess.Popen | None, log_fh: Any | None) -> None:
    try:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    finally:
        if log_fh is not None:
            log_fh.close()


async def _wait_for_health(
    http: aiohttp.ClientSession,
    base_url: str,
    proc: subprocess.Popen | None = None,
    timeout_s: float = 20.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            raise RuntimeError(f"OPMS exited prematurely with code {proc.returncode}")
        try:
            async with http.get(f"{base_url}/health") as resp:
                if resp.status == 200:
                    return
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(0.25)
    raise RuntimeError(f"OPMS did not become healthy within {timeout_s}s")


async def _fetch_equity(http: aiohttp.ClientSession, base_url: str, account_id: str) -> float:
    url = f"{base_url}/api/v1/accounts/{EXCHANGE}/{account_id}/equity"
    async with http.get(url) as resp:
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"equity check failed ({resp.status}): {data}")
        return float(data["equity"])


async def _fetch_position(
    http: aiohttp.ClientSession,
    base_url: str,
    coin: str,
    account_id: str,
) -> tuple[float, float | None]:
    url = f"{base_url}/api/v1/positions/{EXCHANGE}/{coin}-USD?account_id={account_id}"
    async with http.get(url) as resp:
        if resp.status == 404:
            try:
                data = await resp.json()
            except Exception:
                data = {}
            detail = str(data.get("detail", "") if isinstance(data, dict) else data)
            if "account not found" in detail.lower():
                raise RuntimeError(f"position check failed (404): {data}")
            return 0.0, None
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"position check failed ({resp.status}): {data}")

    qty = float(data["quantity"])
    side = data.get("side")
    if side not in ("long", "short") or qty < 0:
        raise ValueError(f"malformed OPMS position: {data}")
    signed = qty if side == "long" else -qty
    raw_margin = data.get("margin_available")
    try:
        margin_avail = float(raw_margin) if raw_margin is not None else None
    except (TypeError, ValueError):
        margin_avail = None
    return signed, margin_avail


async def _fetch_open_orders(
    http: aiohttp.ClientSession,
    base_url: str,
    coin: str,
    account_id: str,
) -> list[Any]:
    """Fetch resting order IDs for a scoped coin and account from OPMS."""
    url = f"{base_url}/api/v1/orders/{EXCHANGE}/{coin}-USD?account_id={account_id}"
    async with http.get(url) as resp:
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"open orders check failed ({resp.status}): {data}")
    if not isinstance(data, dict) or not isinstance(data.get("orders"), list):
        raise ValueError(f"malformed OPMS open orders: {data}")
    order_ids: list[Any] = []
    for item in data["orders"]:
        if isinstance(item, dict) and "order_id" in item:
            order_ids.append(item["order_id"])
        else:
            raise ValueError(f"malformed OPMS order entry: {item}")
    return order_ids


async def _cancel_all_orders(
    http: aiohttp.ClientSession,
    base_url: str,
    coin: str,
    account_id: str,
) -> dict[str, Any]:
    """Cancel all resting orders for a scoped coin and account via OPMS."""
    url = f"{base_url}/api/v1/orders/{EXCHANGE}/{coin}-USD/cancel-all?account_id={account_id}"
    async with http.post(url) as resp:
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"cancel-all failed ({resp.status}): {data}")
    if not isinstance(data, dict):
        raise ValueError(f"malformed OPMS cancel-all response: {data}")
    return data


async def _fetch_running_strategies(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
) -> list[str]:
    async with http.get(f"{base_url}/api/v1/strategies") as resp:
        data = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"strategy list failed ({resp.status}): {data}")
        return [
            s["strategy_id"]
            for s in data.get("strategies", [])
            if s.get("status") == "running" and s.get("account_id") == account_id
        ]


async def _stop_running_strategies(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
) -> list[str]:
    errors: list[str] = []
    try:
        running_ids = await _fetch_running_strategies(http, base_url, account_id)
    except Exception as exc:
        return [f"list strategies failed: {exc}"]

    for sid in running_ids:
        try:
            async with http.post(f"{base_url}/api/v1/strategies/{sid}/stop") as resp:
                body = await resp.json()
                if resp.status >= 400:
                    errors.append(f"stop {sid} failed ({resp.status}): {body}")
        except Exception as exc:
            errors.append(f"stop {sid} error: {exc}")
    return errors


async def _run_preflight(
    http: aiohttp.ClientSession,
    base_url: str,
    args: argparse.Namespace,
    coins: list[str],
    artifact_dir: Path,
) -> dict[str, Any]:
    errors: list[str] = []
    is_testnet: bool | None = None
    equity: float | None = None
    running_ids: list[str] = []
    positions: dict[str, float] = {}
    open_orders: dict[str, list[Any]] = {}

    try:
        async with http.get(f"{base_url}/api/v1/accounts/{EXCHANGE}/{args.account_id}") as resp:
            acct = await resp.json()
            if resp.status >= 400:
                errors.append(f"account lookup failed ({resp.status}): {acct}")
            else:
                is_testnet = bool(acct.get("is_testnet"))
                if is_testnet != bool(args.testnet):
                    errors.append(
                        f"account network mismatch: is_testnet={is_testnet}, expected {bool(args.testnet)}"
                    )
    except Exception as exc:
        errors.append(f"account lookup error: {exc}")

    try:
        running_ids = await _fetch_running_strategies(http, base_url, args.account_id)
        if running_ids:
            errors.append(f"running strategies present for {args.account_id}: {running_ids}")
    except Exception as exc:
        errors.append(f"strategy check error: {exc}")

    try:
        equity = await _fetch_equity(http, base_url, args.account_id)
        if equity < args.min_collateral:
            errors.append(f"equity {equity:.2f} < min_collateral {args.min_collateral:.2f}")
    except Exception as exc:
        errors.append(f"equity check error: {exc}")

    for coin in coins:
        try:
            pos, _ = await _fetch_position(http, base_url, coin, args.account_id)
            positions[coin] = pos
            if abs(pos) > FLAT_EPS:
                errors.append(f"non-flat preflight position for {coin}: {pos}")
        except Exception as exc:
            errors.append(f"position check error for {coin}: {exc}")

        try:
            order_ids = await _fetch_open_orders(http, base_url, coin, args.account_id)
            open_orders[coin] = order_ids
            if order_ids:
                errors.append(f"open orders present for {coin}: {order_ids}")
        except Exception as exc:
            errors.append(f"open orders check error for {coin}: {exc}")

    report = {
        "ts": time.time(),
        "mode": args.mode,
        "account_id": args.account_id,
        "is_testnet": is_testnet,
        "expected_testnet": bool(args.testnet),
        "equity": equity,
        "min_collateral": args.min_collateral,
        "running_strategies": running_ids,
        "positions": positions,
        "open_orders": open_orders,
        "errors": errors,
        "passed": len(errors) == 0,
    }
    _write_json(artifact_dir / "preflight.json", report)
    return report


async def _submit_emergency_flatten(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
    coin: str,
    current_pos: float,
) -> None:
    intent = ExecIntent(
        venue=EXCHANGE,
        coin=coin,
        account_id=account_id,
        target_inventory=0.0,
        current_inventory=current_pos,
        quote=None,
        urgency="emergency",
        strategy_hint="twap",
        client_id=f"soak-flatten:{coin}:{uuid.uuid4().hex[:12]}",
    )
    async with http.post(f"{base_url}/api/v1/intents", json=dataclasses.asdict(intent)) as resp:
        body = await resp.json()
        if resp.status >= 400:
            raise RuntimeError(f"emergency flatten rejected ({resp.status}): {body}")


def _cancel_retry_wait_s(flatten_wait_s: float) -> float:
    """Use >= 1.0s cooldown in production while honoring sub-0.5s test overrides."""
    if flatten_wait_s < 0.5:
        return max(0.0, flatten_wait_s)
    return max(flatten_wait_s, 1.0)


async def _cancel_all_open_orders(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
    coins: list[str],
    flatten_wait_s: float,
) -> tuple[dict[str, list[Any]], list[str]]:
    """Cancel all resting orders per coin with one bounded retry and verify empty."""
    errors: list[str] = []
    open_orders: dict[str, list[Any]] = {}
    retry_wait_s = _cancel_retry_wait_s(flatten_wait_s)

    for coin in coins:
        first_cancel_exc: Exception | None = None
        try:
            await _cancel_all_orders(http, base_url, coin, account_id)
        except Exception as exc:
            first_cancel_exc = exc
            logger.warning(f"cancel-all attempt 1 failed for {coin}: {exc}")

        get_exc: Exception | None = None
        remaining: list[Any] = []
        try:
            remaining = await _fetch_open_orders(http, base_url, coin, account_id)
        except Exception as exc:
            get_exc = exc
            logger.warning(f"open orders check attempt 1 failed for {coin}: {exc}")

        if first_cancel_exc is None and get_exc is None and not remaining:
            open_orders[coin] = []
            continue

        await asyncio.sleep(retry_wait_s)

        try:
            await _cancel_all_orders(http, base_url, coin, account_id)
        except Exception as exc:
            errors.append(f"cancel-all retry failed for {coin}: {exc}")

        try:
            remaining = await _fetch_open_orders(http, base_url, coin, account_id)
            open_orders[coin] = remaining
            if remaining:
                errors.append(f"residual open orders for {coin}: {remaining}")
        except Exception as exc:
            errors.append(f"postflight open orders check failed for {coin}: {exc}")

    return open_orders, errors


async def _flatten_non_flat_positions(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
    coins: list[str],
    flatten_wait_s: float,
) -> tuple[dict[str, float], list[str]]:
    errors: list[str] = []
    positions: dict[str, float] = {}

    for coin in coins:
        for attempt in range(2):
            try:
                pos, _ = await _fetch_position(http, base_url, coin, account_id)
            except Exception as exc:
                errors.append(f"postflight position fetch failed for {coin}: {exc}")
                break
            positions[coin] = pos
            if abs(pos) <= FLAT_EPS:
                break
            try:
                await _submit_emergency_flatten(http, base_url, account_id, coin, pos)
            except Exception as exc:
                errors.append(f"emergency flatten attempt {attempt + 1} failed for {coin}: {exc}")
            await asyncio.sleep(flatten_wait_s)
        else:
            try:
                pos, _ = await _fetch_position(http, base_url, coin, account_id)
                positions[coin] = pos
            except Exception as exc:
                errors.append(f"final position fetch failed for {coin}: {exc}")

        if coin in positions and abs(positions[coin]) > FLAT_EPS:
            errors.append(f"residual non-flat position for {coin}: {positions[coin]}")

    return positions, errors


async def _monitor_sample(
    http: aiohttp.ClientSession,
    base_url: str,
    account_id: str,
    coins: list[str],
    peak_equity: float,
    proc_pid: int | None,
    monitor_fh: Any,
) -> tuple[float, float, float]:
    equity = await _fetch_equity(http, base_url, account_id)
    peak_equity = max(peak_equity, equity)
    drawdown_pct = ((peak_equity - equity) / peak_equity * 100.0) if peak_equity > 0 else 0.0

    positions: dict[str, float] = {}
    margins: dict[str, float | None] = {}
    for coin in coins:
        pos, margin = await _fetch_position(http, base_url, coin, account_id)
        positions[coin] = pos
        margins[coin] = margin

    row = {
        "ts": time.time(),
        "equity": equity,
        "peak_equity": peak_equity,
        "drawdown_pct": round(drawdown_pct, 6),
        "positions": positions,
        "margin_available": margins,
        "rss_mb": _read_rss_mb(proc_pid),
    }
    monitor_fh.write(json.dumps(row) + "\n")
    monitor_fh.flush()
    return equity, peak_equity, drawdown_pct


async def run_soak(args: argparse.Namespace) -> int:
    if reason := check_live_safety_gate(args.mode, args.testnet):
        logger.error(reason)
        return 2

    configs = build_soak_configs(
        args.account_id,
        args.coins,
        fixed_half_spread_bps=args.fixed_half_spread_bps,
    )
    coins = [cfg.coin for cfg in configs]
    base_url, ws_base_url = _derive_urls(args)

    artifact_dir = args.artifact_dir or (
        REPO_ROOT / "logs" / f"native_hl_soak_{args.account_id}_{int(time.time())}"
    )
    artifact_dir.mkdir(parents=True, exist_ok=True)

    proc: subprocess.Popen | None = None
    log_fh: Any | None = None
    keepers: list[Keeper] = []
    keeper_tasks: list[asyncio.Task] = []
    abort_reason: str | None = None
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    installed_signals: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
            installed_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    timeout = aiohttp.ClientTimeout(total=10)
    try:
        if not args.no_spawn:
            proc, log_fh = _spawn_opms(args, artifact_dir)

        async with aiohttp.ClientSession(timeout=timeout) as http:
            await _wait_for_health(http, base_url, proc=proc)
            preflight = await _run_preflight(http, base_url, args, coins, artifact_dir)
            if not preflight["passed"]:
                logger.error(f"Preflight failed: {preflight['errors']}")
                return 1

            if args.mode == "dry-run":
                logger.info("Dry-run preflight passed; exiting cleanly with zero intents")
                return 0

            shadow_mode = args.mode == "shadow"
            for cfg in configs:
                client = OpmsClient(
                    base_url=base_url,
                    ws_base_url=ws_base_url,
                    exchange=EXCHANGE,
                    coin=cfg.coin,
                    pair_config=cfg,
                    account_id=args.account_id,
                )
                keeper = Keeper(
                    client,
                    cfg,
                    tick_s=args.tick_s,
                    decision_log_path=str(artifact_dir / f"{cfg.coin.lower()}.decisions.jsonl"),
                    shadow_mode=shadow_mode,
                )
                keepers.append(keeper)
                keeper_tasks.append(asyncio.create_task(keeper.start(), name=f"keeper-{cfg.coin}"))

            peak_equity = float(preflight["equity"] or 0.0)
            deadline = time.monotonic() + args.duration_s
            next_monitor_at = time.monotonic()

            with open(artifact_dir / "monitor.jsonl", "a", encoding="utf-8") as monitor_fh:
                while not stop_event.is_set():
                    now = time.monotonic()
                    if now >= deadline:
                        break
                    if proc is not None and proc.poll() is not None:
                        abort_reason = f"OPMS exited unexpectedly with code {proc.returncode}"
                        logger.critical(abort_reason)
                        break

                    halted_keepers = [k for k in keepers if k.halted]
                    if halted_keepers:
                        reasons = "; ".join(f"{k.config.coin}: {k.halt_reason}" for k in halted_keepers)
                        abort_reason = f"Keeper halted: {reasons}"
                        logger.critical(abort_reason)
                        break

                    done_tasks = [t for t in keeper_tasks if t.done()]
                    if done_tasks:
                        exc = done_tasks[0].exception() if not done_tasks[0].cancelled() else None
                        abort_reason = f"Keeper task exited prematurely: {exc or 'stopped'}"
                        logger.critical(abort_reason)
                        break

                    if now >= next_monitor_at:
                        try:
                            _, peak_equity, drawdown_pct = await _monitor_sample(
                                http, base_url, args.account_id, coins, peak_equity,
                                proc.pid if proc is not None else None, monitor_fh,
                            )
                            if drawdown_pct > args.max_drawdown_pct:
                                abort_reason = (
                                    f"Drawdown {drawdown_pct:.3f}% exceeded max "
                                    f"{args.max_drawdown_pct:.3f}%"
                                )
                                logger.critical(abort_reason)
                                break
                        except Exception as exc:
                            logger.warning(f"Monitor sample error: {exc}")
                        next_monitor_at = now + args.monitor_s

                    wait_s = min(deadline - now, max(0.01, next_monitor_at - now), 0.1)
                    await asyncio.sleep(wait_s)
    finally:
        for sig in installed_signals:
            try:
                loop.remove_signal_handler(sig)
            except (NotImplementedError, RuntimeError):
                pass

        for keeper in keepers:
            try:
                await keeper.stop()
            except Exception as exc:
                logger.warning(f"Keeper stop error ({keeper.config.coin}): {exc}")
        for task in keeper_tasks:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning(f"Keeper task cleanup error: {exc}")

        if args.mode != "dry-run":
            postflight_errors: list[str] = []
            postflight_positions: dict[str, float] = {}
            postflight_open_orders: dict[str, list[Any]] = {}
            try:
                async with aiohttp.ClientSession(timeout=timeout) as http:
                    postflight_errors.extend(
                        await _stop_running_strategies(http, base_url, args.account_id)
                    )
                    postflight_open_orders, cancel_errors = await _cancel_all_open_orders(
                        http, base_url, args.account_id, coins, args.flatten_wait_s,
                    )
                    postflight_errors.extend(cancel_errors)
                    postflight_positions, flatten_errors = await _flatten_non_flat_positions(
                        http, base_url, args.account_id, coins, args.flatten_wait_s,
                    )
                    postflight_errors.extend(flatten_errors)
            except Exception as exc:
                postflight_errors.append(f"teardown HTTP error: {exc}")

            halt_reasons = {
                k.config.coin: k.halt_reason
                for k in keepers
                if k.halted and k.halt_reason is not None
            }
            all_flat = (
                all(c in postflight_positions and abs(postflight_positions[c]) <= FLAT_EPS for c in coins)
                and all(c in postflight_open_orders and len(postflight_open_orders[c]) == 0 for c in coins)
                and not postflight_errors
            )
            _write_json(artifact_dir / "postflight.json", {
                "ts": time.time(),
                "account_id": args.account_id,
                "positions": postflight_positions,
                "open_orders": postflight_open_orders,
                "halt_reasons": halt_reasons,
                "abort_reason": abort_reason,
                "errors": postflight_errors,
                "passed": all_flat,
            })

        _terminate_opms(proc, log_fh)

    if args.mode != "dry-run":
        postflight_path = artifact_dir / "postflight.json"
        if postflight_path.exists():
            postflight = json.loads(postflight_path.read_text(encoding="utf-8"))
            if not postflight.get("passed"):
                return 1
    return 0 if abort_reason is None else 1


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    args = parse_args()
    return asyncio.run(run_soak(args))


if __name__ == "__main__":
    raise SystemExit(main())
