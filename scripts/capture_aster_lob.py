"""Capture read-only Aster (Binance USD-M compatible) public market data for RWA perps."""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import signal
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp

from capture_external_leaders import _capture_duration, _disk_usage_pct, _sample_clock_bounds

WS_BASE = "wss://fstream.asterdex.com/stream?streams="
EXCHANGE_INFO_URL = "https://fapi.asterdex.com/fapi/v1/exchangeInfo"
DEFAULT_MAX_DISK_PCT = 80.0
DISK_CHECK_INTERVAL_S = 10.0
CLOCK_SAMPLE_INTERVAL_S = 60.0
FLUSH_INTERVAL_S = 5.0
ROTATE_AFTER_S = 23 * 3600.0
MAX_BACKOFF_S = 20.0
STALL_S = 30.0  # markPrice@1s per symbol: 30 s of silence means a dead stream
HEARTBEAT_S = 30.0
DEFAULT_SYMBOLS = (
    "XAUUSDT", "XAGUSDT", "CRCLUSDT", "COINUSDT", "QQQUSDT", "NVDAUSDT", "TSLAUSDT",
    "XAUUSD1", "XAGUSD1", "CRCLUSD1", "QQQUSD1", "NVDAUSD1",
)
_STREAMS = ("bookTicker", "depth20@100ms", "aggTrade", "markPrice@1s")


def stream_url(symbols: list[str]) -> str:
    return WS_BASE + "/".join(f"{s.lower()}@{c}" for s in symbols for c in _STREAMS)


def validate_exchange_info(payload: dict, symbols: list[str]) -> dict[str, dict]:
    by_sym = {e.get("symbol"): e for e in payload.get("symbols", [])}
    bad = [s for s in symbols if by_sym.get(s, {}).get("status") != "TRADING"]
    if bad:
        raise ValueError(f"symbols missing or not TRADING: {', '.join(bad)}")
    return {s: by_sym[s] for s in symbols}


async def _fetch_exchange_info(session: aiohttp.ClientSession) -> dict:
    async with session.get(EXCHANGE_INFO_URL, timeout=aiohttp.ClientTimeout(total=20)) as resp:
        resp.raise_for_status()
        return await resp.json()


def parse_aster_message(
    message: Any, received_at_ms: int, received_mono_ns: int, connection_id: int
) -> Optional[dict[str, Any]]:
    """Combined-stream message -> record, or None if unknown/garbled."""
    try:
        data = message["data"]
        stream = message["stream"]
        symbol = data["s"]  # raw: USDT and USD1 are distinct books
        if stream.endswith("@bookTicker"):
            channel, ts, seq = "bookTicker", data.get("T", data.get("E")), data["u"]
            body = {"b": float(data["b"]), "B": float(data["B"]),
                    "a": float(data["a"]), "A": float(data["A"])}
        elif "@depth20" in stream:
            channel, ts, seq = "depth20", data.get("T", data.get("E")), data["u"]
            body = {
                "bids": [[float(p), float(q)] for p, q in data["b"][:20]],
                "asks": [[float(p), float(q)] for p, q in data["a"][:20]],
                "U": data["U"], "u": data["u"], "pu": data["pu"],
            }
        elif stream.endswith("@aggTrade"):
            channel, ts, seq = "aggTrade", data.get("T", data.get("E")), data["a"]
            body = {"price": float(data["p"]), "qty": float(data["q"]),
                    "side": "A" if data["m"] else "B",
                    "agg_id": data["a"], "first_id": data["f"], "last_id": data["l"]}
        elif "@markPrice" in stream:
            channel, ts, seq = "markPrice", data["E"], None  # T is next funding time
            body = {"mark": float(data["p"]), "index": float(data["i"]),
                    "est_settle": float(data["P"]), "funding_rate": float(data["r"]),
                    "next_funding_ms": int(data["T"])}
        else:
            return None
        return {
            "venue": "aster", "channel": channel, "symbol": symbol,
            "venue_ts_ms": int(ts), "received_at_ms": received_at_ms,
            "received_mono_ns": received_mono_ns, "connection_id": connection_id,
            "exchange_seq": seq, "data": body,
        }
    except (KeyError, TypeError, ValueError, IndexError, AttributeError):
        return None


async def capture(
    symbols: list[str],
    duration: float,
    output_dir: Path,
    *,
    planned_end_ts: Optional[float] = None,
    max_disk_pct: float = DEFAULT_MAX_DISK_PCT,
) -> dict:
    if not 0 < max_disk_pct <= 100:
        raise ValueError("max_disk_pct must be in (0, 100]")
    symbols = list(dict.fromkeys(s.upper() for s in symbols))
    duration = _capture_duration(duration, planned_end_ts, time.time())
    timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        instruments = validate_exchange_info(await _fetch_exchange_info(session), symbols)
        output_dir.mkdir(parents=True, exist_ok=False)
        (output_dir / "instruments.json").write_text(json.dumps(instruments, indent=2) + "\n")
        return await _run(session, symbols, duration, output_dir, planned_end_ts, max_disk_pct)


async def _run(session, symbols, duration, output_dir, planned_end_ts, max_disk_pct) -> dict:
    stream_path = output_dir / "events.jsonl.gz"
    connections_path = output_dir / "connections.jsonl"
    clock_path = output_dir / "clock_bounds.jsonl"
    started_ms = int(time.time() * 1000)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    url = stream_url(symbols)
    counts: dict[str, dict[str, int]] = {}
    max_gap_ms: dict[str, dict[str, int]] = {}
    last_seen: dict[tuple[str, str], int] = {}
    connections = skipped = 0
    errors: list[str] = []
    backoff = 1.0
    stop_requested = stopped_by_disk = False
    last_disk_pct = 0.0
    clocks: list[dict] = []

    def request_stop() -> None:
        nonlocal deadline, stop_requested
        stop_requested = True
        deadline = loop.time()

    registered = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, request_stop)
            registered.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        with gzip.open(stream_path, "at", compresslevel=6) as stream, \
                connections_path.open("a") as conn_log, clock_path.open("a") as clock_log:

            def log_conn(event: str, **kw: Any) -> None:
                conn_log.write(json.dumps({"event": event, "ts_ms": int(time.time() * 1000),
                                           "connection_id": connections, **kw}) + "\n")
                conn_log.flush()

            def sample_clock() -> None:
                s = _sample_clock_bounds()
                clocks.append(s)
                clock_log.write(json.dumps(s, separators=(",", ":")) + "\n")
                clock_log.flush()

            def disk_breaker() -> bool:
                nonlocal deadline, stopped_by_disk, last_disk_pct
                last_disk_pct = _disk_usage_pct(output_dir)
                if last_disk_pct >= max_disk_pct and not stopped_by_disk:
                    stopped_by_disk = True
                    deadline = loop.time()
                    log_conn("disk_breaker", disk_usage_pct=round(last_disk_pct, 2))
                return stopped_by_disk

            sample_clock()
            disk_breaker()
            next_clock = loop.time() + CLOCK_SAMPLE_INTERVAL_S
            next_disk = loop.time() + DISK_CHECK_INTERVAL_S
            last_flush = loop.time()
            while loop.time() < deadline and not stopped_by_disk:
                reason = "context_exit"
                opened = False
                try:
                    async with session.ws_connect(url, autoclose=True, heartbeat=HEARTBEAT_S) as ws:
                        connections += 1
                        opened = True
                        backoff = 1.0
                        rotate_at = loop.time() + ROTATE_AFTER_S
                        last_msg = loop.time()
                        log_conn("connect")
                        while True:
                            now = loop.time()
                            if now >= deadline:
                                reason = "disk_breaker" if stopped_by_disk else "deadline"
                                break
                            if now >= rotate_at:
                                reason = "rotate"
                                break
                            if now - last_msg >= STALL_S:
                                reason = "stall"
                                break
                            try:
                                msg = await ws.receive(timeout=min(1.0, deadline - now))
                            except asyncio.TimeoutError:
                                msg = None
                            now = loop.time()
                            if now - last_flush >= FLUSH_INTERVAL_S:
                                stream.flush()
                                last_flush = now
                            if now >= next_clock:
                                sample_clock()
                                next_clock = now + CLOCK_SAMPLE_INTERVAL_S
                            if now >= next_disk:
                                next_disk = now + DISK_CHECK_INTERVAL_S
                                disk_breaker()
                            if msg is None:
                                continue
                            if msg.type == aiohttp.WSMsgType.TEXT:
                                last_msg = now
                                rx_ms, rx_ns = int(time.time() * 1000), time.monotonic_ns()
                                try:
                                    rec = parse_aster_message(json.loads(msg.data), rx_ms, rx_ns, connections)
                                except ValueError:
                                    rec = None
                                if rec is None:
                                    skipped += 1
                                    continue
                                stream.write(json.dumps(rec, separators=(",", ":")) + "\n")
                                ch, sym = rec["channel"], rec["symbol"]
                                counts.setdefault(ch, {}).setdefault(sym, 0)
                                counts[ch][sym] += 1
                                prev = last_seen.get((ch, sym))
                                if prev is not None:
                                    gap = (rx_ns - prev) // 1_000_000
                                    g = max_gap_ms.setdefault(ch, {})
                                    g[sym] = max(g.get(sym, 0), gap)
                                else:
                                    max_gap_ms.setdefault(ch, {}).setdefault(sym, 0)
                                last_seen[(ch, sym)] = rx_ns
                            elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                                              aiohttp.WSMsgType.ERROR):
                                reason = msg.type.name
                                break
                except Exception as exc:  # noqa: BLE001 - keep capturing
                    reason = "exception"
                    errors.append(f"{type(exc).__name__}: {exc}")
                    log_conn("error", error=errors[-1])
                finally:
                    if opened:
                        log_conn("disconnect", reason=reason)
                stream.flush()
                if loop.time() < deadline and reason != "rotate":
                    await asyncio.sleep(min(backoff, max(0.0, deadline - loop.time())))
                    backoff = min(backoff * 2, MAX_BACKOFF_S)
            sample_clock()
    finally:
        for sig in registered:
            loop.remove_signal_handler(sig)

    required = ("bookTicker", "depth20", "markPrice")
    summary = {
        "symbols": symbols,
        "duration_s": duration,
        "planned_end_ts": planned_end_ts,
        "started_at_ms": started_ms,
        "finished_at_ms": int(time.time() * 1000),
        "stopped_by_signal": stop_requested,
        "stopped_by_disk_breaker": stopped_by_disk,
        "disk_usage_pct": round(last_disk_pct, 2),
        "max_disk_pct": max_disk_pct,
        "connections": connections,
        "reconnects": max(0, connections - 1),
        "counts": counts,
        "max_gap_ms": max_gap_ms,
        "skipped": skipped,
        "errors": errors,
        "clock_bounds": {"first": clocks[0], "last": clocks[-1], "samples": len(clocks)},
        "passed": not stopped_by_disk and all(
            counts.get(ch, {}).get(s, 0) > 0 for ch in required for s in symbols),
        "events_path": str(stream_path.resolve()),
        "connections_path": str(connections_path.resolve()),
        "clock_bounds_path": str(clock_path.resolve()),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("symbols", nargs="*", default=list(DEFAULT_SYMBOLS), help="Aster symbols")
    p.add_argument("--duration", type=float, default=3600.0)
    p.add_argument("--planned-end-ts", type=float, default=None)
    p.add_argument("--max-disk-pct", type=float, default=DEFAULT_MAX_DISK_PCT,
                   help="halt capture when filesystem usage reaches this %% (default: 80.0)")
    p.add_argument("--output", type=Path)
    a = p.parse_args()
    if not 0 < a.duration <= 86400:
        p.error("--duration must be in (0, 86400]")
    if not 0 < a.max_disk_pct <= 100:
        p.error("--max-disk-pct must be in (0, 100]")
    out = a.output or Path("data") / f"aster_lob_{time.strftime('%Y%m%dT%H%M%S', time.gmtime())}"
    summary = asyncio.run(capture(a.symbols, a.duration, out,
                                  planned_end_ts=a.planned_end_ts, max_disk_pct=a.max_disk_pct))
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
