"""Capture read-only Hyperliquid L2 book snapshots and public trades."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import shutil
import signal
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp


MAINNET_WS = "wss://api.hyperliquid.xyz/ws"
DEFAULT_MAX_DISK_PCT = 80.0
DISK_CHECK_INTERVAL_S = 5.0
DEFAULT_COINS = (
    "ETH", "BTC", "SOL", "NEAR", "AAVE", "ENA", "AVAX", "VVV",
    "HYPE", "ONDO", "CRV", "ETHFI", "ZRO", "SUI", "AERO",
    # HIP-3 (xyz dex) RWA selection matching Lighter capture & equivalence universe:
    # XAU->xyz:GOLD, XAG->xyz:SILVER, CRCL->xyz:CRCL, COIN->xyz:COIN,
    # QQQ->xyz:XYZ100, NVDA->xyz:NVDA, TSLA->xyz:TSLA
    "xyz:GOLD", "xyz:SILVER", "xyz:CRCL", "xyz:COIN", "xyz:XYZ100",
    "xyz:NVDA", "xyz:TSLA",
)


def _normalize_coin(raw: str) -> str:
    """Normalize HL perp symbols while preserving lowercase HIP-3 dex prefixes."""
    if ":" in raw:
        dex, sym = raw.split(":", 1)
        return f"{dex.lower()}:{sym.upper()}"
    return raw.upper()


def _disk_usage_pct(path: Path) -> float:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(target)
    return (usage.used / usage.total) * 100.0 if usage.total > 0 else 0.0


def _capture_duration(duration: float, planned_end_ts: Optional[float], now_ts: float) -> float:
    if planned_end_ts is None:
        return duration
    remaining = planned_end_ts - now_ts
    if remaining <= 0:
        raise ValueError("planned_end_ts must be in the future")
    return min(duration, remaining)


def subscription_messages(coins: list[str], *, include_full_book: bool = True) -> list[dict]:
    msgs: list[dict] = []
    for coin in coins:
        msgs.append({"method": "subscribe", "subscription": {"type": "l2Book", "coin": coin, "fast": True}})
        if include_full_book:
            msgs.append({"method": "subscribe", "subscription": {"type": "l2Book", "coin": coin}})
        msgs.append({"method": "subscribe", "subscription": {"type": "bbo", "coin": coin}})
        msgs.append({"method": "subscribe", "subscription": {"type": "trades", "coin": coin}})
    return msgs


def _count_message(counts: dict, message: dict) -> None:
    channel = message.get("channel")
    data = message.get("data")
    if channel == "l2Book" and isinstance(data, dict):
        coin = data.get("coin")
        if coin in counts:
            counts[coin]["books"] += 1
    elif channel == "bbo" and isinstance(data, dict):
        coin = data.get("coin")
        if coin in counts:
            counts[coin]["bbos"] += 1
    elif channel == "trades" and isinstance(data, list):
        for trade in data:
            coin = trade.get("coin")
            if coin in counts:
                counts[coin]["trades"] += 1


async def capture(
    coins: list[str],
    duration: float,
    output_dir: Path,
    *,
    planned_end_ts: Optional[float] = None,
    max_disk_pct: float = DEFAULT_MAX_DISK_PCT,
    include_full_book: bool = True,
) -> dict:
    if not 0 < max_disk_pct <= 100:
        raise ValueError("max_disk_pct must be in (0, 100]")
    duration = _capture_duration(duration, planned_end_ts, time.time())
    output_dir.mkdir(parents=True, exist_ok=False)
    stream_path = output_dir / "events.jsonl.gz"
    connections_path = output_dir / "connections.jsonl"
    started_ms = int(time.time() * 1000)
    duration = _capture_duration(duration, planned_end_ts, started_ms / 1000.0)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    counts = {coin: {"books": 0, "bbos": 0, "trades": 0} for coin in coins}
    connections = 0
    local_seq = 0
    errors = []
    gaps: list[dict[str, Any]] = []
    backoff = 1.0
    stop_requested = False
    stopped_by_disk_breaker = False
    last_disk_pct = 0.0
    last_disk_check = loop.time()
    disconnected_at_ms: Optional[int] = None
    disconnected_at_mono_ns: Optional[int] = None

    def _request_stop() -> None:
        nonlocal deadline, stop_requested
        stop_requested = True
        deadline = loop.time()

    registered_signals: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
            registered_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
    try:
        with gzip.open(stream_path, "at", compresslevel=6) as stream, \
                connections_path.open("a") as connection_log:
            last_flush = loop.time()

            def log_connection(event: str, *, connection_id: Optional[int] = None, **details: Any) -> None:
                record = {
                    "event": event,
                    "ts_ms": int(time.time() * 1000),
                    "mono_ns": time.monotonic_ns(),
                    "connection_id": connections if connection_id is None else connection_id,
                    **details,
                }
                connection_log.write(json.dumps(record, separators=(",", ":")) + "\n")
                connection_log.flush()

            def check_disk() -> bool:
                nonlocal deadline, stopped_by_disk_breaker, last_disk_pct, last_disk_check
                last_disk_check = loop.time()
                pct = _disk_usage_pct(output_dir)
                last_disk_pct = pct
                if pct >= max_disk_pct and not stopped_by_disk_breaker:
                    stopped_by_disk_breaker = True
                    deadline = loop.time()
                    log_connection(
                        "disk_breaker",
                        disk_usage_pct=round(pct, 2),
                        max_disk_pct=max_disk_pct,
                    )
                    stream.flush()
                    return True
                return stopped_by_disk_breaker

            if not check_disk():
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    while loop.time() < deadline and not stopped_by_disk_breaker:
                        connected_this_attempt = False
                        close_reason = "context_exit"
                        try:
                            async with session.ws_connect(MAINNET_WS, autoclose=True) as ws:
                                connections += 1
                                connected_this_attempt = True
                                backoff = 1.0
                                now_ms = int(time.time() * 1000)
                                now_mono_ns = time.monotonic_ns()
                                log_connection("connect", connection_id=connections)
                                if disconnected_at_ms is not None:
                                    gap_ms = max(
                                        0,
                                        (now_mono_ns - disconnected_at_mono_ns) // 1_000_000
                                        if disconnected_at_mono_ns is not None
                                        else now_ms - disconnected_at_ms,
                                    )
                                    gap_entry = {
                                        "connection_id": connections,
                                        "started_at_ms": disconnected_at_ms,
                                        "ended_at_ms": now_ms,
                                        "gap_ms": gap_ms,
                                        "recovered": True,
                                    }
                                    gaps.append(gap_entry)
                                    log_connection("gap", **gap_entry)
                                    disconnected_at_ms = None
                                    disconnected_at_mono_ns = None
                                for subscription in subscription_messages(coins, include_full_book=include_full_book):
                                    await ws.send_json(subscription)
                                last_rx = loop.time()
                                while loop.time() < deadline and not stopped_by_disk_breaker:
                                    remaining = deadline - loop.time()
                                    if remaining <= 0:
                                        close_reason = "deadline"
                                        break
                                    try:
                                        message = await ws.receive(timeout=min(1.0, remaining))
                                    except asyncio.TimeoutError:
                                        now = loop.time()
                                        if now - last_rx >= 45.0:
                                            await ws.send_json({"method": "ping"})
                                            last_rx = now
                                        if now - last_flush >= 5.0:
                                            stream.flush()
                                            last_flush = now
                                        if now - last_disk_check >= DISK_CHECK_INTERVAL_S:
                                            if check_disk():
                                                close_reason = "disk_breaker"
                                                break
                                        continue
                                    received_at_ms = int(time.time() * 1000)
                                    received_mono_ns = time.monotonic_ns()
                                    last_rx = loop.time()
                                    if message.type == aiohttp.WSMsgType.TEXT:
                                        payload = json.loads(message.data)
                                        decode_ready_mono_ns = time.monotonic_ns()
                                        local_seq += 1
                                        record = {
                                            "received_at_ms": received_at_ms,
                                            "received_mono_ns": received_mono_ns,
                                            "decode_ready_mono_ns": decode_ready_mono_ns,
                                            "connection_id": connections,
                                            "local_seq": local_seq,
                                            **payload,
                                        }
                                        stream.write(json.dumps(record, separators=(",", ":")) + "\n")
                                        _count_message(counts, payload)
                                        if last_rx - last_flush >= 5.0:
                                            stream.flush()
                                            last_flush = last_rx
                                        if last_rx - last_disk_check >= DISK_CHECK_INTERVAL_S:
                                            if check_disk():
                                                close_reason = "disk_breaker"
                                                break
                                    elif message.type in {
                                        aiohttp.WSMsgType.CLOSE,
                                        aiohttp.WSMsgType.CLOSED,
                                        aiohttp.WSMsgType.ERROR,
                                    }:
                                        close_reason = message.type.name
                                        break
                                else:
                                    close_reason = "disk_breaker" if stopped_by_disk_breaker else "deadline"
                        except Exception as exc:
                            close_reason = "exception"
                            error_msg = f"{type(exc).__name__}: {exc}"
                            errors.append(error_msg)
                            log_connection("error", connection_id=connections, error=error_msg)
                        finally:
                            if connected_this_attempt:
                                log_connection("disconnect", connection_id=connections, reason=close_reason)
                            if (
                                connections > 0
                                and disconnected_at_ms is None
                                and not stop_requested
                                and not stopped_by_disk_breaker
                                and loop.time() < deadline
                            ):
                                disconnected_at_ms = int(time.time() * 1000)
                                disconnected_at_mono_ns = time.monotonic_ns()
                        stream.flush()
                        last_flush = loop.time()
                        if stopped_by_disk_breaker:
                            break
                        if loop.time() - last_disk_check >= DISK_CHECK_INTERVAL_S:
                            if check_disk():
                                break
                        if loop.time() < deadline:
                            await asyncio.sleep(min(backoff, deadline - loop.time()))
                            backoff = min(backoff * 2, 20.0)

            if disconnected_at_ms is not None and not stop_requested and not stopped_by_disk_breaker:
                now_ms = int(time.time() * 1000)
                now_mono_ns = time.monotonic_ns()
                gap_ms = max(
                    0,
                    (now_mono_ns - disconnected_at_mono_ns) // 1_000_000
                    if disconnected_at_mono_ns is not None
                    else now_ms - disconnected_at_ms,
                )
                gap_entry = {
                    "connection_id": connections,
                    "started_at_ms": disconnected_at_ms,
                    "ended_at_ms": now_ms,
                    "gap_ms": gap_ms,
                    "recovered": False,
                }
                gaps.append(gap_entry)
                log_connection("gap", **gap_entry)
    finally:
        for sig in registered_signals:
            loop.remove_signal_handler(sig)

    summary = {
        "coins": coins,
        "symbols": coins,
        "duration_s": duration,
        "planned_end_ts": planned_end_ts,
        "started_at_ms": started_ms,
        "finished_at_ms": int(time.time() * 1000),
        "stopped_by_signal": stop_requested,
        "stopped_by_disk_breaker": stopped_by_disk_breaker,
        "disk_usage_pct": round(last_disk_pct, 2),
        "max_disk_pct": max_disk_pct,
        "include_full_book": include_full_book,
        "connections": connections,
        "reconnects": max(0, connections - 1),
        "gaps": gaps,
        "max_gap_ms": max((g["gap_ms"] for g in gaps), default=0),
        "unrecovered_gaps": sum(1 for g in gaps if not g["recovered"]),
        "counts": counts,
        "errors": errors,
        "passed": (
            not stopped_by_disk_breaker
            and all(v["books"] > 0 and v["trades"] > 0 for v in counts.values())
        ),
        "events_path": str(stream_path.resolve()),
        "connections_path": str(connections_path.resolve()),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("coins", nargs="+", help="Hyperliquid symbols")
    parser.add_argument("--duration", type=float, default=3600.0)
    parser.add_argument("--planned-end-ts", type=float, default=None)
    parser.add_argument("--max-disk-pct", type=float, default=DEFAULT_MAX_DISK_PCT,
                        help="halt capture when filesystem usage reaches this %% (default: 80.0)")
    parser.add_argument("--fast-book-only", action="store_true",
                        help="subscribe only to fast 5x5 l2Book (omit full 20x20 l2Book) to save disk")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 0 < args.duration <= 86400:
        parser.error("--duration must be in (0, 86400]")
    if not 0 < args.max_disk_pct <= 100:
        parser.error("--max-disk-pct must be in (0, 100]")
    coins = list(dict.fromkeys(_normalize_coin(coin) for coin in args.coins))
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    output = args.output or Path("data") / f"hl_lob_{stamp}"
    summary = asyncio.run(
        capture(
            coins,
            args.duration,
            output,
            planned_end_ts=args.planned_end_ts,
            max_disk_pct=args.max_disk_pct,
            include_full_book=not args.fast_book_only,
        )
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
