"""Capture read-only Hyperliquid L2 book snapshots and public trades."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import signal
import time
from pathlib import Path
from typing import Optional

import aiohttp


MAINNET_WS = "wss://api.hyperliquid.xyz/ws"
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


def _capture_duration(duration: float, planned_end_ts: Optional[float], now_ts: float) -> float:
    if planned_end_ts is None:
        return duration
    remaining = planned_end_ts - now_ts
    if remaining <= 0:
        raise ValueError("planned_end_ts must be in the future")
    return min(duration, remaining)


def subscription_messages(coins: list[str]) -> list[dict]:
    return [
        {"method": "subscribe", "subscription": {"type": channel, "coin": coin}}
        for coin in coins
        for channel in ("l2Book", "bbo", "trades")
    ]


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
) -> dict:
    duration = _capture_duration(duration, planned_end_ts, time.time())
    output_dir.mkdir(parents=True, exist_ok=False)
    stream_path = output_dir / "events.jsonl.gz"
    started_ms = int(time.time() * 1000)
    duration = _capture_duration(duration, planned_end_ts, started_ms / 1000.0)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    counts = {coin: {"books": 0, "bbos": 0, "trades": 0} for coin in coins}
    connections = 0
    errors = []
    backoff = 1.0
    stop_requested = False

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
        async with aiohttp.ClientSession(timeout=timeout) as session:
            with gzip.open(stream_path, "at", compresslevel=6) as stream:
                last_flush = loop.time()
                while loop.time() < deadline:
                    try:
                        async with session.ws_connect(MAINNET_WS, autoclose=True) as ws:
                            connections += 1
                            backoff = 1.0
                            for subscription in subscription_messages(coins):
                                await ws.send_json(subscription)
                            last_rx = loop.time()
                            while loop.time() < deadline:
                                remaining = deadline - loop.time()
                                if remaining <= 0:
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
                                    continue
                                last_rx = loop.time()
                                if message.type == aiohttp.WSMsgType.TEXT:
                                    payload = json.loads(message.data)
                                    record = {"received_at_ms": int(time.time() * 1000), **payload}
                                    stream.write(json.dumps(record, separators=(",", ":")) + "\n")
                                    _count_message(counts, payload)
                                    if last_rx - last_flush >= 5.0:
                                        stream.flush()
                                        last_flush = last_rx
                                elif message.type in {
                                    aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.CLOSED,
                                    aiohttp.WSMsgType.ERROR,
                                }:
                                    break
                    except Exception as exc:
                        errors.append(f"{type(exc).__name__}: {exc}")
                    stream.flush()
                    last_flush = loop.time()
                    if loop.time() < deadline:
                        await asyncio.sleep(min(backoff, deadline - loop.time()))
                        backoff = min(backoff * 2, 20.0)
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
        "connections": connections,
        "counts": counts,
        "errors": errors,
        "passed": all(v["books"] > 0 and v["bbos"] > 0 and v["trades"] > 0 for v in counts.values()),
        "events_path": str(stream_path.resolve()),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("coins", nargs="+", help="Hyperliquid symbols")
    parser.add_argument("--duration", type=float, default=3600.0)
    parser.add_argument("--planned-end-ts", type=float, default=None)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if not 0 < args.duration <= 86400:
        parser.error("--duration must be in (0, 86400]")
    coins = list(dict.fromkeys(_normalize_coin(coin) for coin in args.coins))
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    output = args.output or Path("data") / f"hl_lob_{stamp}"
    summary = asyncio.run(
        capture(coins, args.duration, output, planned_end_ts=args.planned_end_ts)
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
