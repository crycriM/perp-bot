"""Capture read-only external leader market data (OKX, Binance USD-M, Spot USDCUSDT).

Designed to co-exist on info-gw2 alongside lighter-capture.service and
hl-capture.service, sharing the host clock without duplicating Lighter/HL
WebSocket connections.

Streams:
- OKX USDT swaps (wss://ws.okx.com:8443/ws/v5/public): bbo-tbt, books5, trades
  (bbo-tbt and books5 kept as distinct channels because cadences differ).
- Binance USD-M USDT perps (split across /public/stream and /market/stream;
  legacy /stream returns 0 aggTrade frames on info-gw2):
  - wss://fstream.binance.com/public/stream: bookTicker, depth5@100ms
  - wss://fstream.binance.com/market/stream: aggTrade (m=True -> sell aggressor "A", m=False -> buy "B")
- Binance Spot FX (wss://stream.binance.com:9443/ws/usdcusdt@bookTicker):
  contemporaneous USDCUSDT BBO for USDT->USDC conversion.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import resource
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Optional

import aiohttp

OKX_WS = "wss://ws.okx.com:8443/ws/v5/public"
OKX_REST = "https://www.okx.com"
BINANCE_USDM_PUBLIC_WS = "wss://fstream.binance.com/public/stream"
BINANCE_USDM_MARKET_WS = "wss://fstream.binance.com/market/stream"
BINANCE_USDM_REST = "https://fapi.binance.com"
BINANCE_SPOT_WS = "wss://stream.binance.com:9443/ws/usdcusdt@bookTicker"

DEFAULT_COINS = ("ETH",)
PROCESSING_QUEUE_SIZE = 10_000
DEFAULT_MAX_DISK_PCT = 80.0
DISK_CHECK_INTERVAL_S = 10.0
CLOCK_SAMPLE_INTERVAL_S = 60.0
FLUSH_INTERVAL_S = 5.0
OKX_PING_INTERVAL_S = 20.0


def _capture_duration(duration: float, planned_end_ts: Optional[float], now_ts: float) -> float:
    if planned_end_ts is None:
        return duration
    remaining = planned_end_ts - now_ts
    if remaining <= 0:
        raise ValueError("planned_end_ts must be in the future")
    return min(duration, remaining)


def _disk_usage_pct(path: Path) -> float:
    usage = shutil.disk_usage(path)
    if usage.total <= 0:
        return 0.0
    return 100.0 * (usage.used / usage.total)


def _sample_clock_bounds() -> dict[str, Any]:
    """Best-effort local clock sync bounds via chronyc tracking."""
    now_ms = int(time.time() * 1000)
    mono_ns = time.monotonic_ns()
    base: dict[str, Any] = {
        "received_at_ms": now_ms,
        "monotonic_ns": mono_ns,
        "source": "chronyc",
    }
    chronyc = shutil.which("chronyc")
    if not chronyc:
        return {**base, "available": False, "error": "chronyc not installed"}
    try:
        proc = subprocess.run(
            [chronyc, "tracking"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
    except Exception as exc:
        return {**base, "available": False, "error": f"{type(exc).__name__}: {exc}"}
    if proc.returncode != 0:
        return {**base, "available": False, "error": (proc.stderr or proc.stdout).strip()[:200]}
    parsed: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if ":" in line:
            key, val = line.split(":", 1)
            parsed[key.strip()] = val.strip()
    return {
        **base,
        "available": True,
        "reference_id": parsed.get("Reference ID"),
        "stratum": parsed.get("Stratum"),
        "system_time": parsed.get("System time"),
        "rms_offset": parsed.get("RMS offset"),
        "root_delay": parsed.get("Root delay"),
        "root_dispersion": parsed.get("Root dispersion"),
        "leap_status": parsed.get("Leap status"),
    }


def _symbol_from_okx_inst(inst_id: str) -> str:
    return inst_id.split("-", 1)[0].upper()


def _symbol_from_binance_symbol(raw: str) -> str:
    up = raw.upper()
    if up == "USDCUSDT":
        return "USDCUSDT"
    if up.endswith("USDT"):
        return up[:-4]
    return up


def okx_subscription_message(coins: list[str]) -> dict[str, Any]:
    return {
        "op": "subscribe",
        "args": [
            {"channel": channel, "instId": f"{coin.upper()}-USDT-SWAP"}
            for coin in coins
            for channel in ("bbo-tbt", "books5", "trades")
        ],
    }


def binance_usdm_public_stream_url(coins: list[str]) -> str:
    streams = [
        f"{coin.lower()}usdt@{suffix}"
        for coin in coins
        for suffix in ("bookTicker", "depth5@100ms")
    ]
    return f"{BINANCE_USDM_PUBLIC_WS}?streams={'/'.join(streams)}"


def binance_usdm_market_stream_url(coins: list[str]) -> str:
    streams = [f"{coin.lower()}usdt@aggTrade" for coin in coins]
    return f"{BINANCE_USDM_MARKET_WS}?streams={'/'.join(streams)}"


def parse_okx_instruments(payload: dict[str, Any], coins: list[str]) -> dict[str, dict[str, Any]]:
    wanted = {f"{coin.upper()}-USDT-SWAP" for coin in coins}
    result: dict[str, dict[str, Any]] = {}
    for row in payload.get("data") or []:
        inst_id = row.get("instId")
        if inst_id not in wanted:
            continue
        result[inst_id] = {
            "instId": inst_id,
            "symbol": _symbol_from_okx_inst(inst_id),
            "ctVal": row.get("ctVal"),
            "ctMult": row.get("ctMult"),
            "ctValCcy": row.get("ctValCcy"),
            "settleCcy": row.get("settleCcy"),
            "tickSz": row.get("tickSz"),
            "lotSz": row.get("lotSz"),
            "minSz": row.get("minSz"),
            "state": row.get("state"),
        }
    return result


def parse_binance_exchange_info(payload: dict[str, Any], coins: list[str]) -> dict[str, dict[str, Any]]:
    wanted = {f"{coin.upper()}USDT" for coin in coins}
    result: dict[str, dict[str, Any]] = {}
    for row in payload.get("symbols") or []:
        sym = row.get("symbol")
        if sym not in wanted:
            continue
        filters = {f.get("filterType"): f for f in (row.get("filters") or []) if isinstance(f, dict)}
        price_filter = filters.get("PRICE_FILTER") or {}
        lot_filter = filters.get("LOT_SIZE") or {}
        result[sym] = {
            "symbol": sym,
            "baseAsset": row.get("baseAsset"),
            "quoteAsset": row.get("quoteAsset"),
            "marginAsset": row.get("marginAsset"),
            "contractType": row.get("contractType"),
            "pricePrecision": row.get("pricePrecision"),
            "quantityPrecision": row.get("quantityPrecision"),
            "tickSize": price_filter.get("tickSize"),
            "stepSize": lot_filter.get("stepSize"),
            "minQty": lot_filter.get("minQty"),
            "status": row.get("status"),
        }
    return result


def parse_okx_message(
    message: dict[str, Any],
    received_at_ms: int,
    received_mono_ns: int,
    connection_id: int,
) -> list[dict[str, Any]]:
    if not isinstance(message, dict) or message.get("event"):
        return []
    arg = message.get("arg") or {}
    channel = arg.get("channel")
    inst_id = arg.get("instId") or ""
    rows = message.get("data")
    if channel not in ("bbo-tbt", "books5", "trades") or not isinstance(rows, list):
        return []
    symbol = _symbol_from_okx_inst(inst_id)
    records: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, dict):
            continue
        venue_ts_raw = item.get("ts")
        venue_ts_ms = int(venue_ts_raw) if venue_ts_raw is not None else received_at_ms
        if channel in ("bbo-tbt", "books5"):
            bids = [[float(lvl[0]), float(lvl[1])] for lvl in (item.get("bids") or [])]
            asks = [[float(lvl[0]), float(lvl[1])] for lvl in (item.get("asks") or [])]
            exchange_seq = item.get("seqId")
            data: dict[str, Any] = {
                "instId": inst_id,
                "bids": bids,
                "asks": asks,
                "checksum": item.get("checksum"),
                "prevSeqId": item.get("prevSeqId"),
            }
        else:
            raw_side = str(item.get("side") or "").lower()
            is_buy = raw_side == "buy"
            exchange_seq = item.get("tradeId")
            data = {
                "instId": inst_id,
                "tradeId": item.get("tradeId"),
                "px": float(item["px"]),
                "sz": float(item["sz"]),
                "aggressor_side": "buy" if is_buy else "sell",
                "side": "B" if is_buy else "A",
                "count": item.get("count"),
            }
        records.append({
            "venue": "okx",
            "channel": channel,
            "symbol": symbol,
            "venue_ts_ms": venue_ts_ms,
            "received_at_ms": received_at_ms,
            "received_mono_ns": received_mono_ns,
            "decode_ready_mono_ns": time.monotonic_ns(),
            "connection_id": connection_id,
            "exchange_seq": exchange_seq,
            "data": data,
        })
    return records


def parse_binance_usdm_message(
    message: dict[str, Any],
    received_at_ms: int,
    received_mono_ns: int,
    connection_id: int,
) -> list[dict[str, Any]]:
    if not isinstance(message, dict):
        return []
    stream = str(message.get("stream") or "")
    payload = message.get("data") if "stream" in message else message
    if not isinstance(payload, dict):
        return []
    event_type = payload.get("e")
    raw_symbol = payload.get("s") or (stream.split("@", 1)[0] if stream else "")
    symbol = _symbol_from_binance_symbol(raw_symbol)
    raw_ts = payload.get("T") if payload.get("T") is not None else payload.get("E")
    venue_ts_ms = int(raw_ts) if raw_ts is not None else received_at_ms

    if event_type == "bookTicker" or stream.endswith("@bookTicker"):
        bid_px, bid_sz = float(payload["b"]), float(payload["B"])
        ask_px, ask_sz = float(payload["a"]), float(payload["A"])
        rec = {
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": symbol,
            "venue_ts_ms": venue_ts_ms,
            "received_at_ms": received_at_ms,
            "received_mono_ns": received_mono_ns,
            "decode_ready_mono_ns": time.monotonic_ns(),
            "connection_id": connection_id,
            "exchange_seq": payload.get("u"),
            "data": {
                "b": bid_px,
                "B": bid_sz,
                "a": ask_px,
                "A": ask_sz,
                "bids": [[bid_px, bid_sz]],
                "asks": [[ask_px, ask_sz]],
            },
        }
        return [rec]

    if event_type == "depthUpdate" or "@depth5" in stream:
        bids = [[float(px), float(sz)] for px, sz in (payload.get("b") or [])]
        asks = [[float(px), float(sz)] for px, sz in (payload.get("a") or [])]
        rec = {
            "venue": "binance_usdm",
            "channel": "depth5",
            "symbol": symbol,
            "venue_ts_ms": venue_ts_ms,
            "received_at_ms": received_at_ms,
            "received_mono_ns": received_mono_ns,
            "decode_ready_mono_ns": time.monotonic_ns(),
            "connection_id": connection_id,
            "exchange_seq": payload.get("u"),
            "data": {
                "bids": bids,
                "asks": asks,
                "first_update_id": payload.get("U"),
                "prev_final_update_id": payload.get("pu"),
            },
        }
        return [rec]

    if event_type == "aggTrade" or stream.endswith("@aggTrade"):
        is_buyer_maker = bool(payload["m"])
        # m=True means buyer is the maker -> taker/aggressor is seller ("A").
        aggressor_side = "sell" if is_buyer_maker else "buy"
        side = "A" if is_buyer_maker else "B"
        rec = {
            "venue": "binance_usdm",
            "channel": "aggTrade",
            "symbol": symbol,
            "venue_ts_ms": venue_ts_ms,
            "received_at_ms": received_at_ms,
            "received_mono_ns": received_mono_ns,
            "decode_ready_mono_ns": time.monotonic_ns(),
            "connection_id": connection_id,
            "exchange_seq": payload.get("a"),
            "data": {
                "agg_trade_id": payload.get("a"),
                "px": float(payload["p"]),
                "sz": float(payload["q"]),
                "m": is_buyer_maker,
                "aggressor_side": aggressor_side,
                "side": side,
                "first_trade_id": payload.get("f"),
                "last_trade_id": payload.get("l"),
            },
        }
        return [rec]

    return []


def parse_binance_spot_message(
    message: dict[str, Any],
    received_at_ms: int,
    received_mono_ns: int,
    connection_id: int,
) -> list[dict[str, Any]]:
    if not isinstance(message, dict):
        return []
    payload = message.get("data") if "stream" in message else message
    if not isinstance(payload, dict) or "b" not in payload or "a" not in payload:
        return []
    raw_ts = payload.get("T") if payload.get("T") is not None else payload.get("E")
    venue_ts_estimated = raw_ts is None
    venue_ts_ms = int(raw_ts) if raw_ts is not None else received_at_ms
    bid_px, bid_sz = float(payload["b"]), float(payload["B"])
    ask_px, ask_sz = float(payload["a"]), float(payload["A"])
    rec = {
        "venue": "binance_spot",
        "channel": "bookTicker",
        "symbol": "USDCUSDT",
        "venue_ts_ms": venue_ts_ms,
        "received_at_ms": received_at_ms,
        "received_mono_ns": received_mono_ns,
        "decode_ready_mono_ns": time.monotonic_ns(),
        "connection_id": connection_id,
        "exchange_seq": payload.get("u"),
        "data": {
            "b": bid_px,
            "B": bid_sz,
            "a": ask_px,
            "A": ask_sz,
            "bids": [[bid_px, bid_sz]],
            "asks": [[ask_px, ask_sz]],
            "venue_ts_estimated": venue_ts_estimated,
        },
    }
    return [rec]


async def _fetch_instruments(
    session: Any,
    coins: list[str],
    *,
    skip_okx: bool,
    skip_binance: bool,
) -> tuple[dict[str, Any], list[str]]:
    fetched_at_ms = int(time.time() * 1000)
    instruments: dict[str, Any] = {
        "fetched_at_ms": fetched_at_ms,
        "coins": coins,
        "okx": {},
        "binance_usdm": {},
    }
    errors: list[str] = []
    timeout = aiohttp.ClientTimeout(total=10)

    if not skip_okx:
        url = f"{OKX_REST}/api/v5/public/instruments?instType=SWAP"
        try:
            async with session.get(url, timeout=timeout) as resp:
                resp.raise_for_status()
                payload = await resp.json()
            instruments["okx"] = parse_okx_instruments(payload, coins)
        except Exception as exc:
            errors.append(f"okx instruments: {type(exc).__name__}: {exc}")

    if not skip_binance:
        url = f"{BINANCE_USDM_REST}/fapi/v1/exchangeInfo"
        try:
            async with session.get(url, timeout=timeout) as resp:
                resp.raise_for_status()
                payload = await resp.json()
            instruments["binance_usdm"] = parse_binance_exchange_info(payload, coins)
        except Exception as exc:
            errors.append(f"binance_usdm exchangeInfo: {type(exc).__name__}: {exc}")

    return instruments, errors


def _expected_count_keys(coins: list[str], *, skip_okx: bool, skip_binance: bool) -> list[str]:
    keys: list[str] = []
    if not skip_okx:
        for coin in coins:
            for ch in ("bbo-tbt", "books5", "trades"):
                keys.append(f"okx:{ch}:{coin}")
    if not skip_binance:
        for coin in coins:
            for ch in ("bookTicker", "depth5", "aggTrade"):
                keys.append(f"binance_usdm:{ch}:{coin}")
        keys.append("binance_spot:bookTicker:USDCUSDT")
    return keys


async def capture(
    coins: list[str],
    duration: float,
    output_dir: Path,
    *,
    planned_end_ts: Optional[float] = None,
    max_disk_pct: float = DEFAULT_MAX_DISK_PCT,
    skip_binance: bool = False,
    skip_okx: bool = False,
) -> dict[str, Any]:
    coins = list(dict.fromkeys(c.upper() for c in (coins or list(DEFAULT_COINS))))
    if skip_binance and skip_okx:
        raise ValueError("Cannot skip both Binance and OKX streams")

    duration = _capture_duration(duration, planned_end_ts, time.time())
    output_dir.mkdir(parents=True, exist_ok=False)
    stream_path = output_dir / "events.jsonl.gz"
    connections_path = output_dir / "connections.jsonl"
    clock_bounds_path = output_dir / "clock_bounds.jsonl"
    instruments_path = output_dir / "instruments.json"

    started_ms = int(time.time() * 1000)
    started_mono_ns = time.monotonic_ns()
    duration = _capture_duration(duration, planned_end_ts, started_ms / 1000.0)
    rusage_start = resource.getrusage(resource.RUSAGE_SELF)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + duration
    stop_event = asyncio.Event()
    stop_requested = False
    stopped_by_disk_breaker = False

    next_conn_id = 0
    connections = 0
    disconnects = 0
    gaps = 0
    local_seq = 0
    max_queue_depth = 0
    dropped_records = 0
    counts: dict[str, int] = {
        k: 0 for k in _expected_count_keys(coins, skip_okx=skip_okx, skip_binance=skip_binance)
    }
    errors: list[str] = []
    instrument_errors: list[str] = []
    last_seq: dict[tuple[str, str, str], Any] = {}

    queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=PROCESSING_QUEUE_SIZE)

    def _request_stop() -> None:
        nonlocal deadline, stop_requested
        stop_requested = True
        deadline = loop.time()
        stop_event.set()

    registered_signals: list[signal.Signals] = []
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
            registered_signals.append(sig)
        except (NotImplementedError, RuntimeError):
            pass

    conn_log = connections_path.open("a", encoding="utf-8")
    clock_log = clock_bounds_path.open("a", encoding="utf-8")

    def log_conn(
        event: str,
        *,
        venue: str = "collector",
        connection_id: Optional[int] = None,
        **details: Any,
    ) -> None:
        rec: dict[str, Any] = {
            "received_at_ms": int(time.time() * 1000),
            "monotonic_ns": time.monotonic_ns(),
            "venue": venue,
            "event": event,
            **details,
        }
        if connection_id is not None:
            rec["connection_id"] = connection_id
        conn_log.write(json.dumps(rec, separators=(",", ":")) + "\n")
        conn_log.flush()

    def record_clock() -> None:
        sample = _sample_clock_bounds()
        clock_log.write(json.dumps(sample, separators=(",", ":")) + "\n")
        clock_log.flush()

    def check_disk() -> float:
        nonlocal deadline, stopped_by_disk_breaker
        pct = _disk_usage_pct(output_dir)
        if pct >= max_disk_pct and not stopped_by_disk_breaker:
            stopped_by_disk_breaker = True
            deadline = loop.time()
            stop_event.set()
            log_conn("disk_breaker", disk_usage_pct=round(pct, 3), max_disk_pct=max_disk_pct)
        return pct

    def _check_sequence_gap(rec: dict[str, Any]) -> None:
        nonlocal gaps
        key = (rec["venue"], rec["channel"], rec["symbol"])
        data = rec.get("data") or {}
        if rec["venue"] == "okx" and rec["channel"] in ("bbo-tbt", "books5"):
            prev_seq_id = data.get("prevSeqId")
            prev = last_seq.get(key)
            if (
                prev is not None
                and prev_seq_id is not None
                and prev_seq_id != -1
                and int(prev_seq_id) != int(prev)
            ):
                gaps += 1
                log_conn(
                    "gap",
                    venue=rec["venue"],
                    connection_id=rec["connection_id"],
                    channel=rec["channel"],
                    symbol=rec["symbol"],
                    expected_prev_seq=prev,
                    actual_prev_seq=prev_seq_id,
                )
            if rec.get("exchange_seq") is not None:
                last_seq[key] = rec["exchange_seq"]
        elif rec["venue"] == "binance_usdm" and rec["channel"] == "aggTrade":
            # Binance USD-M raw trade IDs (f/l) can skip 1 on internal/ADL/RPI fills
            # while agg_trade_id (a) remains strictly consecutive for the public stream.
            agg_id = data.get("agg_trade_id")
            if agg_id is None:
                agg_id = rec.get("exchange_seq")
            prev_agg = last_seq.get(key)
            if prev_agg is not None and agg_id is not None and int(agg_id) > int(prev_agg) + 1:
                gaps += 1
                log_conn(
                    "gap",
                    venue=rec["venue"],
                    connection_id=rec["connection_id"],
                    channel=rec["channel"],
                    symbol=rec["symbol"],
                    expected_agg_trade_id=int(prev_agg) + 1,
                    actual_agg_trade_id=int(agg_id),
                )
            if agg_id is not None:
                last_seq[key] = int(agg_id)

    def enqueue(rec: dict[str, Any]) -> None:
        nonlocal max_queue_depth, dropped_records
        _check_sequence_gap(rec)
        if queue.full():
            dropped_records += 1
            return
        queue.put_nowait(rec)
        depth = queue.qsize()
        if depth > max_queue_depth:
            max_queue_depth = depth

    try:
        # Initial clock bound sample and startup disk circuit breaker check.
        record_clock()
        disk_usage_pct = check_disk()

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
        if not stopped_by_disk_breaker:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                instruments, instrument_errors = await _fetch_instruments(
                    session, coins, skip_okx=skip_okx, skip_binance=skip_binance
                )
                instruments_path.write_text(json.dumps(instruments, indent=2) + "\n", encoding="utf-8")

                with gzip.open(stream_path, "at", compresslevel=6, encoding="utf-8") as stream:
                    writer_done = False

                    async def writer_loop() -> None:
                        nonlocal local_seq
                        last_flush = loop.time()
                        while not writer_done or not queue.empty():
                            try:
                                rec = await asyncio.wait_for(queue.get(), timeout=0.1)
                            except asyncio.TimeoutError:
                                if loop.time() - last_flush >= FLUSH_INTERVAL_S:
                                    stream.flush()
                                    last_flush = loop.time()
                                continue
                            local_seq += 1
                            out_rec = {
                                "venue": rec["venue"],
                                "channel": rec["channel"],
                                "symbol": rec["symbol"],
                                "venue_ts_ms": rec["venue_ts_ms"],
                                "received_at_ms": rec["received_at_ms"],
                                "received_mono_ns": rec["received_mono_ns"],
                                "decode_ready_mono_ns": rec["decode_ready_mono_ns"],
                                "connection_id": rec["connection_id"],
                                "exchange_seq": rec["exchange_seq"],
                                "local_seq": local_seq,
                                "data": rec["data"],
                            }
                            stream.write(json.dumps(out_rec, separators=(",", ":")) + "\n")
                            ck = f"{rec['venue']}:{rec['channel']}:{rec['symbol']}"
                            counts[ck] = counts.get(ck, 0) + 1
                            if loop.time() - last_flush >= FLUSH_INTERVAL_S:
                                stream.flush()
                                last_flush = loop.time()
                        stream.flush()

                    async def monitor_loop() -> None:
                        nonlocal disk_usage_pct
                        next_disk = loop.time() + DISK_CHECK_INTERVAL_S
                        next_clock = loop.time() + CLOCK_SAMPLE_INTERVAL_S
                        while loop.time() < deadline and not stop_event.is_set():
                            remaining = min(deadline - loop.time(), 1.0)
                            if remaining <= 0:
                                break
                            try:
                                await asyncio.wait_for(stop_event.wait(), timeout=remaining)
                                break
                            except asyncio.TimeoutError:
                                pass
                            now = loop.time()
                            if now >= next_disk:
                                disk_usage_pct = check_disk()
                                next_disk = now + DISK_CHECK_INTERVAL_S
                            if now >= next_clock:
                                record_clock()
                                next_clock = now + CLOCK_SAMPLE_INTERVAL_S

                    async def ws_worker(
                        venue: str,
                        url: str,
                        parser: Any,
                        subscribe_payload: Optional[dict[str, Any]] = None,
                        ping_payload: Optional[str] = None,
                    ) -> None:
                        nonlocal next_conn_id, connections, disconnects
                        backoff = 1.0
                        while loop.time() < deadline and not stop_event.is_set():
                            conn_id: Optional[int] = None
                            try:
                                async with session.ws_connect(url, autoclose=True, heartbeat=30.0) as ws:
                                    next_conn_id += 1
                                    conn_id = next_conn_id
                                    connections += 1
                                    backoff = 1.0
                                    log_conn("connect", venue=venue, connection_id=conn_id, url=url)
                                    if subscribe_payload is not None:
                                        await ws.send_json(subscribe_payload)
                                    last_rx = loop.time()
                                    while loop.time() < deadline and not stop_event.is_set():
                                        remaining = deadline - loop.time()
                                        if remaining <= 0:
                                            break
                                        try:
                                            msg = await ws.receive(timeout=min(0.25, remaining))
                                        except asyncio.TimeoutError:
                                            if ping_payload is not None and (loop.time() - last_rx) >= OKX_PING_INTERVAL_S:
                                                await ws.send_str(ping_payload)
                                                last_rx = loop.time()
                                            continue
                                        rx_ms = int(time.time() * 1000)
                                        rx_mono = time.monotonic_ns()
                                        last_rx = loop.time()
                                        if msg.type == aiohttp.WSMsgType.TEXT:
                                            if msg.data == "pong":
                                                continue
                                            payload = json.loads(msg.data)
                                            for rec in parser(payload, rx_ms, rx_mono, conn_id):
                                                enqueue(rec)
                                        elif msg.type in (
                                            aiohttp.WSMsgType.CLOSE,
                                            aiohttp.WSMsgType.CLOSED,
                                            aiohttp.WSMsgType.ERROR,
                                        ):
                                            disconnects += 1
                                            log_conn(
                                                "disconnect",
                                                venue=venue,
                                                connection_id=conn_id,
                                                msg_type=str(msg.type),
                                            )
                                            break
                            except asyncio.CancelledError:
                                raise
                            except Exception as exc:
                                err_str = f"{venue}: {type(exc).__name__}: {exc}"
                                errors.append(err_str)
                                log_conn(
                                    "error",
                                    venue=venue,
                                    connection_id=conn_id,
                                    error=err_str,
                                )
                            if loop.time() < deadline and not stop_event.is_set():
                                wait_s = min(backoff, max(0.0, deadline - loop.time()))
                                try:
                                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                                except asyncio.TimeoutError:
                                    pass
                                backoff = min(backoff * 2.0, 20.0)

                    workers = []
                    if not skip_okx:
                        workers.append(
                            asyncio.create_task(
                                ws_worker(
                                    "okx",
                                    OKX_WS,
                                    parse_okx_message,
                                    subscribe_payload=okx_subscription_message(coins),
                                    ping_payload="ping",
                                )
                            )
                        )
                    if not skip_binance:
                        workers.append(
                            asyncio.create_task(
                                ws_worker(
                                    "binance_usdm",
                                    binance_usdm_public_stream_url(coins),
                                    parse_binance_usdm_message,
                                )
                            )
                        )
                        workers.append(
                            asyncio.create_task(
                                ws_worker(
                                    "binance_usdm",
                                    binance_usdm_market_stream_url(coins),
                                    parse_binance_usdm_message,
                                )
                            )
                        )
                        workers.append(
                            asyncio.create_task(
                                ws_worker(
                                    "binance_spot",
                                    BINANCE_SPOT_WS,
                                    parse_binance_spot_message,
                                )
                            )
                        )

                    writer_task = asyncio.create_task(writer_loop())
                    monitor_task = asyncio.create_task(monitor_loop())

                    await asyncio.gather(*workers, return_exceptions=True)
                    stop_event.set()
                    await asyncio.gather(monitor_task, return_exceptions=True)
                    writer_done = True
                    await writer_task
        else:
            instruments_path.write_text(
                json.dumps({"fetched_at_ms": started_ms, "coins": coins, "okx": {}, "binance_usdm": {}}, indent=2) + "\n",
                encoding="utf-8",
            )
    finally:
        for sig in registered_signals:
            loop.remove_signal_handler(sig)
        conn_log.close()
        clock_log.close()

    finished_ms = int(time.time() * 1000)
    elapsed_s = max((time.monotonic_ns() - started_mono_ns) / 1e9, 1e-6)
    rusage_end = resource.getrusage(resource.RUSAGE_SELF)
    cpu_user_s = max(0.0, rusage_end.ru_utime - rusage_start.ru_utime)
    cpu_sys_s = max(0.0, rusage_end.ru_stime - rusage_start.ru_stime)
    compressed_bytes = stream_path.stat().st_size if stream_path.exists() else 0
    compressed_bytes_per_day = compressed_bytes * (86400.0 / elapsed_s)

    expected_keys = _expected_count_keys(coins, skip_okx=skip_okx, skip_binance=skip_binance)
    passed = (
        not stopped_by_disk_breaker
        and local_seq > 0
        and all(counts.get(k, 0) > 0 for k in expected_keys)
    )

    summary = {
        "coins": coins,
        "duration_s": duration,
        "planned_end_ts": planned_end_ts,
        "started_at_ms": started_ms,
        "finished_at_ms": finished_ms,
        "elapsed_s": elapsed_s,
        "stopped_by_signal": stop_requested,
        "stopped_by_disk_breaker": stopped_by_disk_breaker,
        "max_disk_pct": max_disk_pct,
        "disk_usage_pct": disk_usage_pct,
        "skip_binance": skip_binance,
        "skip_okx": skip_okx,
        "connections": connections,
        "disconnects": disconnects,
        "gaps": gaps,
        "counts": counts,
        "total_records": local_seq,
        "max_queue_depth": max_queue_depth,
        "dropped_records": dropped_records,
        "cpu_user_s": cpu_user_s,
        "cpu_sys_s": cpu_sys_s,
        "compressed_bytes": compressed_bytes,
        "compressed_bytes_per_day": compressed_bytes_per_day,
        "errors": errors,
        "instrument_errors": instrument_errors,
        "passed": passed,
        "events_path": str(stream_path.resolve()),
        "connections_path": str(connections_path.resolve()),
        "clock_bounds_path": str(clock_bounds_path.resolve()),
        "instruments_path": str(instruments_path.resolve()),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("coins", nargs="*", help="Coins to capture (default: ETH)")
    parser.add_argument("--duration", type=float, default=3600.0)
    parser.add_argument("--planned-end-ts", type=float, default=None)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--max-disk-pct", type=float, default=DEFAULT_MAX_DISK_PCT)
    parser.add_argument("--skip-binance", action="store_true")
    parser.add_argument("--skip-okx", action="store_true")
    args = parser.parse_args(argv)
    if not 0 < args.duration <= 86400:
        parser.error("--duration must be in (0, 86400]")
    if not 0 < args.max_disk_pct <= 100:
        parser.error("--max-disk-pct must be in (0, 100]")
    if args.skip_binance and args.skip_okx:
        parser.error("Cannot pass both --skip-binance and --skip-okx")
    coins = list(dict.fromkeys(c.upper() for c in (args.coins or list(DEFAULT_COINS))))
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    output = args.output or Path("data") / f"ext_leaders_{stamp}"
    summary = asyncio.run(
        capture(
            coins,
            args.duration,
            output,
            planned_end_ts=args.planned_end_ts,
            max_disk_pct=args.max_disk_pct,
            skip_binance=args.skip_binance,
            skip_okx=args.skip_okx,
        )
    )
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
