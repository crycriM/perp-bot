"""Capture read-only Lighter L2 book snapshots and public trades.

Clones the Hyperliquid capture schema (`events.jsonl.gz` with `l2Book` +
`trades` records) so `perp_bot.hl_lob.load_lob_capture` and the calibration
chain run on Lighter data untouched. Market data needs no credentials.

Sources:
- WS `order_book/{market_id}`: a full snapshot on subscribe, then deltas
  (changed levels only, often one side; size 0 removes a level). `BookState`
  folds them into the book and every update emits the top-N levels.
- WS `trade/{market_id}`: public trades, deduped by `trade_id` (the subscribe
  snapshot backfills recent trades, which also covers reconnect gaps).

Each market uses two active sockets. Each independently rebuilds the book from
a fresh snapshot; the market mux deduplicates book nonces and trade ids across both.
`order_book.nonce` is the global book sequence; the top-level `offset` is a
per-gateway counter and must not be compared across sockets.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import random
import shutil
import signal
import time
from collections import deque
from pathlib import Path
from typing import Any, Optional

import aiohttp

MAINNET_WS = "wss://mainnet.zklighter.elliot.ai/stream"
MAINNET_REST = "https://mainnet.zklighter.elliot.ai"
DEFAULT_SYMBOLS = {
    "ETH": 0, "BTC": 1, "SOL": 2, "CRCL": 121, "NATGAS": 158,
    # 2026-11-12 research universe (public orderBookDetails, all active perps).
    "NEAR": 10, "AAVE": 27, "ENA": 29, "AVAX": 9, "VVV": 69, "HYPE": 24,
    "COIN": 109, "XAU": 92, "QQQ": 129,
    # 2026-11-12 mid-band extension (25th-75th volume percentile crypto).
    "ONDO": 38, "CRV": 36, "ETHFI": 64, "ZRO": 60, "SUI": 16, "AERO": 65,
    # Cross-venue equity perps, verified via orderBookDetails 2026-12-22 UTC.
    "NVDA": 110, "TSLA": 112,
}
PING_INTERVAL_S = 30
SOCKETS_PER_MARKET = 2
MAX_CONNECTS_PER_MINUTE = 90  # Two subscriptions each, leaving 20 of 200 public messages.
STABLE_SNAPSHOT_S = 30
PROCESSING_QUEUE_SIZE = 10_000
MAX_BOOK_GAP_S = 5.0
BOOK_COVERAGE_SCHEMA = {"version": 1, "max_gap_s": MAX_BOOK_GAP_S}
BACKFILL_PAGE_LIMIT = 100
MAX_BACKFILL_PAGES = 20
DEFAULT_MAX_DISK_PCT = 80.0
DISK_CHECK_INTERVAL_S = 5.0


def _disk_usage_pct(path: Path) -> float:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    usage = shutil.disk_usage(target)
    return (usage.used / usage.total) * 100.0 if usage.total > 0 else 0.0


def resolve_markets(symbols: tuple[str, ...]) -> dict[str, int]:
    """Map requested symbols to Lighter market ids (REST when needed)."""
    if symbols:
        return {sym.upper(): DEFAULT_SYMBOLS[sym.upper()] for sym in symbols if sym.upper() in DEFAULT_SYMBOLS}
    return DEFAULT_SYMBOLS


class _RollingLimit:
    """One event loop shares this budget across all markets and replicas."""

    def __init__(self, limit: int):
        self.limit = limit
        self.times: deque[float] = deque()

    def acquire(self, now: float) -> float:
        """Take a slot immediately or return seconds until the next opening."""
        while self.times and self.times[0] + 60 <= now:
            self.times.popleft()
        if len(self.times) >= self.limit:
            return self.times[0] + 60 - now
        self.times.append(now)
        return 0


def _retry_schedule(failed: bool, backoff: float, ready_s: float) -> tuple[float, float]:
    """Only a sustained snapshot-ready session clears the failure streak."""
    if ready_s >= STABLE_SNAPSHOT_S:
        if not failed:
            return 0, 1
        backoff = 1
    return random.uniform(backoff / 2, backoff), min(backoff * 2, 20)


def _ping_kind(message_type: aiohttp.WSMsgType, payload: Optional[dict]) -> Optional[str]:
    if message_type == aiohttp.WSMsgType.PING:
        return "websocket"
    if message_type == aiohttp.WSMsgType.TEXT and payload and payload.get("type") == "ping":
        return "application"
    return None


def _backfill_covers_gap(trades: list[dict], gap_started_ms: int) -> bool:
    return (len(trades) < BACKFILL_PAGE_LIMIT
            or min(int(t["timestamp"]) for t in trades) <= gap_started_ms)


async def _fetch_gap_trades(session: Any, market_id: int,
                            gap_ms: int) -> tuple[list[dict], int, bool]:
    timeout = aiohttp.ClientTimeout(total=10)
    async with session.get(
        f"{MAINNET_REST}/api/v1/recentTrades",
        params={"market_id": market_id, "limit": BACKFILL_PAGE_LIMIT},
        timeout=timeout,
    ) as response:
        response.raise_for_status()
        payload = await response.json()
    trades = list(payload.get("trades") or [])
    if _backfill_covers_gap(trades, gap_ms):
        return trades, 1, True

    cursor = None
    seen_cursors = set()
    for page in range(1, MAX_BACKFILL_PAGES + 1):
        params = {
            "market_id": market_id, "market_type": "all",
            "sort_by": "trade_id", "sort_dir": "desc", "limit": BACKFILL_PAGE_LIMIT,
        }
        if cursor:
            params["cursor"] = cursor
        async with session.get(
            f"{MAINNET_REST}/api/v1/trades", params=params, timeout=timeout,
        ) as response:
            response.raise_for_status()
            payload = await response.json()
        batch = list(payload.get("trades") or [])
        trades.extend(batch)
        if batch and min(int(t["timestamp"]) for t in batch) <= gap_ms:
            return trades, page + 1, True
        cursor = payload.get("next_cursor")
        if not cursor or cursor in seen_cursors:
            break
        seen_cursors.add(cursor)
    # ponytail: cap recovery reads; fail integrity instead of hammering the venue.
    return trades, page + 1, False


def _validate_fault_window(duration: float, after: Optional[float], gap: float) -> None:
    if after is not None and (after <= 0 or gap <= 0 or after + gap >= duration):
        raise ValueError("fault window must be positive and end before the capture deadline")


def _capture_duration(duration: float, planned_end_ts: Optional[float], now_ts: float) -> float:
    if planned_end_ts is None:
        return duration
    remaining = planned_end_ts - now_ts
    if remaining <= 0:
        raise ValueError("planned_end_ts must be in the future")
    return min(duration, remaining)


def _book_silence_failure(coin: str, last_book_ms: Optional[int], now_ms: int) -> Optional[str]:
    if last_book_ms is not None and (now_ms - last_book_ms) / 1000.0 > MAX_BOOK_GAP_S:
        return f"{coin}: book feed silent for {(now_ms - last_book_ms) / 1000.0:.1f}s"
    return None


def _fault_verified(stats: dict[str, dict], sockets_per_market: int) -> bool:
    expected_connections = sockets_per_market * 2
    return bool(stats) and all(
        row["connections"] >= expected_connections
        and row["snapshots_ready"] >= expected_connections
        and row["genuine_gaps"] == 1
        and row["backfills"] == 1
        and row["unrecovered_gaps"] == 0
        for row in stats.values()
    )


def parse_order_book_message(message: dict) -> Optional[dict[str, Any]]:
    channel = message.get("channel", "")
    if not channel.startswith("order_book:"):
        return None
    book = message.get("order_book") or {}
    market_id = int(channel.split(":", 1)[1])
    # Lighter stamps books in microseconds; the HL loader expects milliseconds.
    return {
        "coin": SYMBOL_FOR_MARKET_ID.get(market_id, f"M{market_id}"),
        "ts_ms": int(int(message.get("last_updated_at") or 0) // 1000),
        "nonce": book.get("nonce"),
        "begin_nonce": book.get("begin_nonce"),
        "snapshot": str(message.get("type", "")).startswith("subscribed/"),
        "bids": [[entry["price"], entry["size"]] for entry in book.get("bids", [])],
        "asks": [[entry["price"], entry["size"]] for entry in book.get("asks", [])],
    }


SYMBOL_FOR_MARKET_ID = {idx: sym for sym, idx in DEFAULT_SYMBOLS.items()}


BOOK_DEPTH = 20  # levels per emitted snapshot (HL l2Book depth)


class BookState:
    """One market's book rebuilt from the subscribe snapshot plus deltas."""

    def __init__(self) -> None:
        self.bids: dict[str, str] = {}
        self.asks: dict[str, str] = {}
        self.has_snapshot = False
        self.ready = False
        self.nonce: Optional[int] = None

    def apply(self, parsed: dict[str, Any]) -> bool:
        if parsed.get("snapshot"):
            self.bids.clear()
            self.asks.clear()
            self.has_snapshot = True
        elif not self.has_snapshot:
            return False
        elif (parsed.get("begin_nonce") is not None and self.nonce is not None
              and int(parsed["begin_nonce"]) != self.nonce):
            # A skipped delta corrupts this socket's book; the caller reconnects for a fresh snapshot.
            raise ValueError(f"order book nonce gap: expected begin {self.nonce}, "
                             f"got {parsed['begin_nonce']}")
        if parsed.get("nonce") is not None:
            self.nonce = int(parsed["nonce"])
        for side, levels in ((self.bids, parsed["bids"]), (self.asks, parsed["asks"])):
            for px, sz in levels:
                if float(sz) == 0:
                    side.pop(px, None)
                else:
                    side[px] = sz
        self.ready = bool(self.bids and self.asks)
        return True

    def top(self, n: int) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        bids = sorted(self.bids.items(), key=lambda kv: float(kv[0]), reverse=True)[:n]
        asks = sorted(self.asks.items(), key=lambda kv: float(kv[0]))[:n]
        return bids, asks

    def to_hl_event(self, coin: str, ts_ms: int, depth: int = BOOK_DEPTH) -> Optional[dict[str, Any]]:
        bids, asks = self.top(depth)
        if not bids or not asks:
            return None
        return {
            "channel": "l2Book",
            "data": {
                "coin": coin,
                "time": ts_ms,
                "levels": [
                    [{"px": px, "sz": sz} for px, sz in bids],
                    [{"px": px, "sz": sz} for px, sz in asks],
                ],
            },
        }


class MarketMux:
    """Deduplicate two socket streams while each socket keeps its own book."""

    def __init__(self, coin: str, book_depth: int = BOOK_DEPTH) -> None:
        if book_depth < 1:
            raise ValueError("book_depth must be >= 1")
        self.coin = coin
        self.book_depth = book_depth
        self.last_book_nonce: Optional[int] = None
        self.seen_trades: set = set()

    def book_event(self, book: BookState, parsed: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not book.apply(parsed):
            return None
        nonce = parsed.get("nonce")
        if nonce is not None:
            nonce = int(nonce)
            if self.last_book_nonce is not None and nonce <= self.last_book_nonce:
                return None
            self.last_book_nonce = nonce
        return book.to_hl_event(
            self.coin, parsed["ts_ms"] or int(time.time() * 1000), depth=self.book_depth,
        )

    def trade_event(
        self, trades: list[dict], liquidation_trades: Optional[list[dict]] = None,
    ) -> Optional[dict[str, Any]]:
        fresh = _trades_and_liquidations_to_events(trades, liquidation_trades or [], self.seen_trades)
        return {"channel": "trades", "data": fresh} if fresh else None


def rest_trades_to_events(rest_trades: list[dict]) -> list[dict]:
    """Convert Lighter trade rows (REST or WS, same fields) to HL trades-channel records.

    Aggressor side: is_maker_ask=True means liquidity came off the ask, so the
    taker was the buyer -> 'B'; otherwise the taker was the seller -> 'A'.
    """
    events = []
    for row in rest_trades:
        market_id = int(row.get("market_id") or 0)
        is_maker_ask = bool(row.get("is_maker_ask"))
        events.append(
            {
                "coin": SYMBOL_FOR_MARKET_ID.get(market_id, f"M{market_id}"),
                "side": "B" if is_maker_ask else "A",
                "px": float(row["price"]) if row.get("price") else 0.0,
                "sz": float(row["size"]) if row.get("size") else 0.0,
                "time": int(row.get("timestamp") or 0),
                "tid": row.get("trade_id"),
                "usd_amount": float(row.get("usd_amount") or 0.0),
            }
        )
    return events


def trades_to_events(trades: list[dict], seen: set) -> list[dict]:
    fresh = []
    for trade in trades:
        trade_id = trade.get("trade_id")
        if trade_id in seen:
            continue
        seen.add(trade_id)
        fresh.append(trade)
    return rest_trades_to_events(fresh)


def _trades_and_liquidations_to_events(
    trades: list[dict], liquidation_trades: list[dict], seen: set,
) -> list[dict]:
    events = trades_to_events(trades, seen)
    if liquidation_trades:
        liq_events = trades_to_events(liquidation_trades, seen)
        for row in liq_events:
            row["liquidation"] = True
        events.extend(liq_events)
    return events


def ws_trades_to_events(message: dict, seen: set) -> list[dict]:
    """Unseen trades from a `trade:{id}` WS message, HL-shaped (dedupes via `seen`)."""
    if not str(message.get("channel", "")).startswith("trade:"):
        return []
    return _trades_and_liquidations_to_events(
        message.get("trades") or [],
        message.get("liquidation_trades") or [],
        seen,
    )


def _count_message(counts: dict, event: dict) -> None:
    data = event.get("data")
    if event["channel"] == "l2Book" and isinstance(data, dict):
        coin = data.get("coin")
        if coin in counts:
            counts[coin]["books"] += 1
    elif event["channel"] == "trades" and isinstance(data, list):
        for trade in data:
            if trade["coin"] in counts:
                counts[trade["coin"]]["trades"] += 1


async def capture(
    markets: dict[str, int], duration: float, output_dir: Path,
    sockets_per_market: int = SOCKETS_PER_MARKET,
    fault_after_s: Optional[float] = None, fault_duration_s: float = 3,
    planned_end_ts: Optional[float] = None,
    book_depth: int = BOOK_DEPTH,
    symbol_book_depths: Optional[dict[str, int]] = None,
    max_disk_pct: float = DEFAULT_MAX_DISK_PCT,
) -> dict:
    if book_depth < 1:
        raise ValueError("book_depth must be >= 1")
    if not 0 < max_disk_pct <= 100:
        raise ValueError("max_disk_pct must be in (0, 100]")
    normalized_depths: dict[str, int] = {}
    if symbol_book_depths:
        for sym, depth in symbol_book_depths.items():
            if depth < 1:
                raise ValueError(f"symbol_book_depths[{sym!r}] must be >= 1")
            normalized_depths[sym.upper()] = depth
    duration = _capture_duration(duration, planned_end_ts, time.time())
    _validate_fault_window(duration, fault_after_s, fault_duration_s)
    global SYMBOL_FOR_MARKET_ID
    prev_symbol_map = SYMBOL_FOR_MARKET_ID
    SYMBOL_FOR_MARKET_ID = {idx: sym for sym, idx in markets.items()}
    try:
        output_dir.mkdir(parents=True, exist_ok=False)
        stream_path = output_dir / "events.jsonl.gz"
        connections_path = output_dir / "connections.jsonl"
        started_ms = int(time.time() * 1000)
        duration = _capture_duration(duration, planned_end_ts, started_ms / 1000.0)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + duration
        stopped_early = False
        stopped_by_disk_breaker = False
        last_disk_pct = 0.0
        last_disk_check = loop.time()
        local_seq = 0

        def request_stop() -> None:
            # SIGTERM/SIGINT (service restart, reboot, upgrade): end the segment now so the
            # gzip stream is closed and summary.json is written. Loops poll `deadline` every <=1 s.
            nonlocal deadline, stopped_early
            deadline, stopped_early = loop.time(), True

        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, request_stop)
        counts = {coin: {"books": 0, "trades": 0} for coin in markets}
        connections = 0
        errors = []
        integrity_failures = []
        connection_stats = {
            coin: {
                "connections": 0, "closes": 0, "errors": 0,
                "pings_received": 0, "pings_sent": 0, "pongs_received": 0,
                "pongs_matched": 0,
                "snapshots_ready": 0,
                "genuine_gaps": 0, "backfills": 0, "backfilled_trades": 0,
                "backfill_pages": 0,
                "unrecovered_gaps": 0, "max_queue_depth": 0,
                "max_processing_lag_ms": 0,
            }
            for coin in markets
        }
        depths_by_coin = {
            coin: normalized_depths.get(coin.upper(), book_depth)
            for coin in markets
        }
        muxes = {coin: MarketMux(coin, book_depth=depths_by_coin[coin]) for coin in markets}
        ready_sockets = {coin: {} for coin in markets}
        ever_ready = {coin: False for coin in markets}
        gap_started_ms = {coin: None for coin in markets}
        last_book_ms: dict[str, Optional[int]] = {coin: None for coin in markets}
        observed_book_s: dict[str, float] = {coin: 0.0 for coin in markets}
        book_silence_failed: set[str] = set()
        fault_active = asyncio.Event()
        fault_triggered = False
        backfill_tasks: set[asyncio.Task] = set()
        max_event_loop_lag_s = 0.0

        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=None)
        # ponytail: gzip-6 is ~17x smaller; a killed run leaves a truncated (excluded) segment.
        with gzip.open(stream_path, "at", compresslevel=6) as stream, \
                connections_path.open("a") as connection_log:
            last_flush = loop.time()

            def log_connection(coin: str, event: str, socket_id: Optional[int] = None,
                               **details: Any) -> None:
                record = {
                    "received_at_ms": int(time.time() * 1000),
                    "mono_ns": time.monotonic_ns(),
                    "coin": coin,
                    "event": event,
                    **details,
                }
                if socket_id is not None:
                    record["socket_id"] = socket_id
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
                        "ALL",
                        "disk_breaker",
                        disk_usage_pct=round(pct, 2),
                        max_disk_pct=max_disk_pct,
                    )
                    stream.flush()
                    return True
                return stopped_by_disk_breaker

            def write(
                event: dict,
                received_at_ms: Optional[int] = None,
                *,
                received_mono_ns: Optional[int] = None,
                decode_ready_mono_ns: Optional[int] = None,
                connection_id: Optional[int] = None,
            ) -> None:
                nonlocal last_flush, local_seq
                now_ms = int(time.time() * 1000) if received_at_ms is None else received_at_ms
                mono_ns = time.monotonic_ns() if received_mono_ns is None else received_mono_ns
                decode_ns = mono_ns if decode_ready_mono_ns is None else decode_ready_mono_ns
                local_seq += 1
                record = {
                    "received_at_ms": now_ms,
                    "received_mono_ns": mono_ns,
                    "decode_ready_mono_ns": decode_ns,
                    "connection_id": connection_id,
                    "local_seq": local_seq,
                    **event,
                }
                stream.write(json.dumps(record, separators=(",", ":")) + "\n")
                now_loop = loop.time()
                if now_loop - last_flush >= 1:
                    stream.flush()
                    last_flush = now_loop
                if now_loop - last_disk_check >= DISK_CHECK_INTERVAL_S:
                    check_disk()
                _count_message(counts, event)
                if event.get("channel") == "l2Book" and isinstance(event.get("data"), dict):
                    book_coin = event["data"].get("coin")
                    if book_coin in observed_book_s:
                        prev = last_book_ms[book_coin]
                        if prev is not None and now_ms > prev:
                            gap_s = (now_ms - prev) / 1000.0
                            observed_book_s[book_coin] += min(gap_s, MAX_BOOK_GAP_S)
                            failure = _book_silence_failure(book_coin, prev, now_ms)
                            if failure and book_coin not in book_silence_failed:
                                book_silence_failed.add(book_coin)
                                integrity_failures.append(failure)
                                log_connection(book_coin, "integrity_failure", error=failure)
                        last_book_ms[book_coin] = now_ms

            if not check_disk():
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async def backfill_trades(coin: str, market_id: int, gap_ms: int) -> None:
                        stats = connection_stats[coin]
                        received_at_ms = int(time.time() * 1000)
                        received_mono_ns = time.monotonic_ns()
                        try:
                            trades, pages, covered = await _fetch_gap_trades(
                                session, market_id, gap_ms,
                            )
                            decode_ready_mono_ns = time.monotonic_ns()
                            event = muxes[coin].trade_event(trades)
                            if event:
                                write(
                                    event,
                                    received_at_ms,
                                    received_mono_ns=received_mono_ns,
                                    decode_ready_mono_ns=decode_ready_mono_ns,
                                    connection_id=0,
                                )
                            emitted = len(event["data"]) if event else 0
                            stats["backfills"] += 1
                            stats["backfilled_trades"] += emitted
                            stats["backfill_pages"] += pages
                            log_connection(
                                coin, "trade_backfill", rows=len(trades), pages=pages, emitted=emitted,
                                gap_ms=received_at_ms - gap_ms, covered=covered,
                            )
                            if not covered:
                                raise RuntimeError("paginated trade history did not reach the gap start")
                        except Exception as exc:
                            stats["unrecovered_gaps"] += 1
                            failure = f"{coin}: trade backfill failed: {type(exc).__name__}: {exc}"
                            integrity_failures.append(failure)
                            log_connection(coin, "integrity_failure", error=failure)

                    def mark_ready(coin: str, market_id: int, socket_id: int) -> None:
                        if socket_id in ready_sockets[coin]:
                            return
                        recovering = ever_ready[coin] and not ready_sockets[coin]
                        ready_sockets[coin][socket_id] = loop.time()
                        ever_ready[coin] = True
                        connection_stats[coin]["snapshots_ready"] += 1
                        log_connection(coin, "snapshot_ready", socket_id)
                        if recovering and gap_started_ms[coin] is not None:
                            started = gap_started_ms[coin]
                            gap_started_ms[coin] = None
                            task = asyncio.create_task(backfill_trades(coin, market_id, started))
                            backfill_tasks.add(task)
                            task.add_done_callback(backfill_tasks.discard)

                    def mark_unready(coin: str, socket_id: int) -> None:
                        ready_sockets[coin].pop(socket_id, None)
                        if (ever_ready[coin] and not ready_sockets[coin]
                                and gap_started_ms[coin] is None and loop.time() < deadline
                                and not stopped_by_disk_breaker):
                            gap_started_ms[coin] = int(time.time() * 1000)
                            connection_stats[coin]["genuine_gaps"] += 1
                            log_connection(coin, "genuine_gap_started", socket_id)

                    async def process_messages(coin: str, market_id: int, socket_id: int,
                                               connection_id: int, ws: Any,
                                               queue: asyncio.Queue) -> None:
                        book = BookState()
                        stats = connection_stats[coin]
                        while True:
                            item = await queue.get()
                            if item is None:
                                return
                            received_at_ms, received_mono_ns, raw_payload = item
                            lag_ms = max(0, int(time.time() * 1000) - received_at_ms)
                            stats["max_processing_lag_ms"] = max(stats["max_processing_lag_ms"], lag_ms)
                            payload = json.loads(raw_payload)
                            decode_ready_mono_ns = time.monotonic_ns()
                            if _ping_kind(aiohttp.WSMsgType.TEXT, payload):
                                stats["pings_received"] += 1
                                log_connection(coin, "ping_received", socket_id, kind="application")
                                await ws.send_str(json.dumps({"type": "pong"}))
                                continue
                            parsed = parse_order_book_message(payload)
                            if parsed is not None:
                                event = muxes[coin].book_event(book, parsed)
                                if event:
                                    write(
                                        event,
                                        received_at_ms,
                                        received_mono_ns=received_mono_ns,
                                        decode_ready_mono_ns=decode_ready_mono_ns,
                                        connection_id=connection_id,
                                    )
                                if parsed["snapshot"] and book.ready:
                                    mark_ready(coin, market_id, socket_id)
                                continue
                            if str(payload.get("channel", "")).startswith("trade:"):
                                event = muxes[coin].trade_event(
                                    payload.get("trades") or [],
                                    payload.get("liquidation_trades") or [],
                                )
                                if event:
                                    write(
                                        event,
                                        received_at_ms,
                                        received_mono_ns=received_mono_ns,
                                        decode_ready_mono_ns=decode_ready_mono_ns,
                                        connection_id=connection_id,
                                    )

                    async def receive_messages(coin: str, socket_id: int, connection_id: int, ws: Any,
                                               queue: asyncio.Queue,
                                               pending_pings: dict[bytes, int]) -> dict[str, Any]:
                        stats = connection_stats[coin]
                        try:
                            while loop.time() < deadline and not stopped_by_disk_breaker:
                                if fault_active.is_set():
                                    return {"reason": "fault_injection", "close_code": None,
                                            "close_reason": "controlled public-feed gap",
                                            "failed": False}
                                remaining = deadline - loop.time()
                                try:
                                    message = await ws.receive(timeout=min(1.0, max(remaining, 0.01)))
                                except asyncio.TimeoutError:
                                    continue
                                received_at_ms = int(time.time() * 1000)
                                received_mono_ns = time.monotonic_ns()
                                if message.type in {
                                    aiohttp.WSMsgType.CLOSE,
                                    aiohttp.WSMsgType.CLOSED,
                                    aiohttp.WSMsgType.ERROR,
                                }:
                                    code = message.data if isinstance(message.data, int) else ws.close_code
                                    reason = str(message.extra or "")
                                    if message.type == aiohttp.WSMsgType.ERROR and ws.exception():
                                        reason = f"{reason} {ws.exception()}".strip()
                                    return {"reason": message.type.name, "close_code": code,
                                            "close_reason": reason,
                                            "failed": (message.type == aiohttp.WSMsgType.ERROR
                                                       or "connection rejected" in reason.casefold())}
                                kind = _ping_kind(message.type, None)
                                if kind:
                                    stats["pings_received"] += 1
                                    log_connection(coin, "ping_received", socket_id, kind=kind)
                                    await ws.pong(message.data)
                                    continue
                                if message.type == aiohttp.WSMsgType.PONG:
                                    stats["pongs_received"] += 1
                                    rtt_ms = None
                                    sent_ns = pending_pings.pop(bytes(message.data), None)
                                    if sent_ns is not None:
                                        stats["pongs_matched"] += 1
                                        rtt_ms = round((time.monotonic_ns() - sent_ns) / 1_000_000, 3)
                                    log_connection(
                                        coin, "pong_received", socket_id,
                                        matched=sent_ns is not None, rtt_ms=rtt_ms,
                                    )
                                    continue
                                if message.type != aiohttp.WSMsgType.TEXT:
                                    continue
                                queue.put_nowait((received_at_ms, received_mono_ns, message.data))
                                depth = queue.qsize()
                                stats["max_queue_depth"] = max(stats["max_queue_depth"], depth)
                                if depth > PROCESSING_QUEUE_SIZE:
                                    raise RuntimeError(f"processing queue exceeded {PROCESSING_QUEUE_SIZE}")
                            return {"reason": "disk_breaker" if stopped_by_disk_breaker else "deadline",
                                    "close_code": None, "close_reason": "", "failed": False}
                        finally:
                            queue.put_nowait(None)

                    async def send_pings(coin: str, socket_id: int, ws: Any,
                                         pending_pings: dict[bytes, int]) -> None:
                        stats = connection_stats[coin]
                        while loop.time() < deadline and not stopped_by_disk_breaker:
                            await asyncio.sleep(min(PING_INTERVAL_S, max(0, deadline - loop.time())))
                            if loop.time() >= deadline or stopped_by_disk_breaker:
                                return
                            token = time.monotonic_ns()
                            payload = str(token).encode()
                            pending_pings[payload] = token
                            try:
                                await ws.ping(payload)
                            except Exception:
                                pending_pings.pop(payload, None)
                                raise
                            stats["pings_sent"] += 1
                            log_connection(
                                coin, "ping_sent", socket_id, kind="websocket_control",
                                token_ns=token,
                            )

                    async def run_connection(coin: str, market_id: int, socket_id: int,
                                             connection_id: int, ws: Any) -> dict[str, Any]:
                        queue: asyncio.Queue = asyncio.Queue()
                        pending_pings: dict[bytes, int] = {}
                        receiver = asyncio.create_task(
                            receive_messages(coin, socket_id, connection_id, ws, queue, pending_pings)
                        )
                        processor = asyncio.create_task(
                            process_messages(coin, market_id, socket_id, connection_id, ws, queue)
                        )
                        pinger = asyncio.create_task(send_pings(coin, socket_id, ws, pending_pings))
                        tasks = {receiver, processor, pinger}
                        try:
                            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                            for task in done:
                                if not task.cancelled() and task.exception():
                                    raise task.exception()
                            close = (receiver.result() if receiver.done()
                                     else {"reason": "deadline", "close_code": None,
                                           "close_reason": "", "failed": False})
                            for task in (receiver, pinger):
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(receiver, pinger, return_exceptions=True)
                            if not processor.done():
                                await processor
                            else:
                                processor.result()
                            return close
                        finally:
                            for task in tasks:
                                if not task.done():
                                    task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)

                    attempts = _RollingLimit(MAX_CONNECTS_PER_MINUTE)
                    subscriptions = _RollingLimit(2 * MAX_CONNECTS_PER_MINUTE)

                    async def await_slot(budget: _RollingLimit) -> bool:
                        while loop.time() < deadline and not stopped_by_disk_breaker:
                            delay = 0.05 if fault_active.is_set() else budget.acquire(loop.time())
                            if not delay:
                                return True
                            await asyncio.sleep(min(delay, 1, deadline - loop.time()))
                        return False

                    async def capture_socket(coin: str, market_id: int, socket_id: int) -> None:
                        nonlocal connections
                        backoff = 1.0
                        while await await_slot(attempts):
                            connected_at = None
                            close = {"reason": "context_exit", "close_code": None,
                                     "close_reason": "", "failed": False}
                            failed = False
                            try:
                                async with session.ws_connect(
                                    MAINNET_WS, autoclose=True, autoping=False
                                ) as ws:
                                    connections += 1
                                    conn_id = connections
                                    connection_stats[coin]["connections"] += 1
                                    connected_at = loop.time()
                                    log_connection(coin, "connected", socket_id, connection_id=conn_id)
                                    for kind in ("order_book", "trade"):
                                        # Slow handshakes can bunch sends across the attempt window.
                                        if not await await_slot(subscriptions):
                                            return
                                        await ws.send_str(
                                            json.dumps({"type": "subscribe", "channel": f"{kind}/{market_id}"})
                                        )
                                    close = await run_connection(coin, market_id, socket_id, conn_id, ws)
                                    failed = close["failed"]
                            except Exception as exc:
                                close = {"reason": "exception", "close_code": None,
                                         "close_reason": f"{type(exc).__name__}: {exc}", "failed": True}
                                failed = True
                                error = f"{coin}: {type(exc).__name__}: {exc}"
                                errors.append(error)
                                connection_stats[coin]["errors"] += 1
                                log_connection(coin, "error", socket_id, error=error)
                            finally:
                                ready_at = ready_sockets[coin].get(socket_id)
                                ready_s = loop.time() - ready_at if ready_at is not None else 0
                                mark_unready(coin, socket_id)
                                if connected_at is not None:
                                    connection_stats[coin]["closes"] += 1
                                    log_connection(
                                        coin, "disconnected", socket_id,
                                        reason=close["reason"], close_code=close["close_code"],
                                        close_reason=close["close_reason"],
                                        connected_s=round(loop.time() - connected_at, 3),
                                    )
                            if stopped_by_disk_breaker:
                                return
                            delay, backoff = _retry_schedule(failed, backoff, ready_s)
                            retry_at = loop.time() + delay
                            while loop.time() < min(retry_at, deadline) and not stopped_by_disk_breaker:
                                await asyncio.sleep(min(1, retry_at - loop.time(), deadline - loop.time()))

                    async def inject_fault() -> None:
                        nonlocal fault_triggered
                        if fault_after_s is None:
                            return
                        await asyncio.sleep(fault_after_s)
                        if stopped_by_disk_breaker:
                            return
                        fault_triggered = True
                        fault_active.set()
                        log_connection("ALL", "fault_injection_started", duration_s=fault_duration_s)
                        await asyncio.sleep(min(fault_duration_s, max(0, deadline - loop.time())))
                        fault_active.clear()
                        log_connection("ALL", "fault_injection_ended")

                    async def monitor_event_loop() -> None:
                        nonlocal max_event_loop_lag_s
                        while loop.time() < deadline and not stopped_by_disk_breaker:
                            expected = loop.time() + .25
                            await asyncio.sleep(min(.25, max(0, deadline - loop.time())))
                            lag = max(0, loop.time() - expected)
                            max_event_loop_lag_s = max(max_event_loop_lag_s, lag)
                            if lag > 1:
                                log_connection("ALL", "event_loop_lag", lag_s=round(lag, 3))
                            if loop.time() - last_disk_check >= DISK_CHECK_INTERVAL_S:
                                check_disk()

                    await asyncio.gather(
                        *(capture_socket(coin, market_id, socket_id)
                          for coin, market_id in markets.items()
                          for socket_id in range(sockets_per_market)),
                        monitor_event_loop(),
                        inject_fault(),
                    )
                    if backfill_tasks:
                        await asyncio.gather(*backfill_tasks)

                    if not stopped_by_disk_breaker:
                        # Account for any terminal all-socket outage still open at capture end
                        for coin, started in gap_started_ms.items():
                            if started is not None:
                                connection_stats[coin]["unrecovered_gaps"] += 1
                                failure = f"{coin}: terminal all-socket outage (started_ms={started})"
                                integrity_failures.append(failure)
                                log_connection(coin, "integrity_failure", error=failure)
                        finished_ms = int(time.time() * 1000)
                        for coin, last_book in last_book_ms.items():
                            failure = _book_silence_failure(coin, last_book, finished_ms)
                            if failure and coin not in book_silence_failed:
                                book_silence_failed.add(coin)
                                integrity_failures.append(failure)
                                log_connection(coin, "integrity_failure", error=failure)
    finally:
        SYMBOL_FOR_MARKET_ID = prev_symbol_map

    fault_verified = (
        fault_after_s is None
        or (fault_triggered and _fault_verified(connection_stats, sockets_per_market))
    )
    summary = {
        "symbols": list(markets),
        "duration_s": duration,
        "stopped_early": stopped_early,
        "stopped_by_disk_breaker": stopped_by_disk_breaker,
        "disk_usage_pct": round(last_disk_pct, 2),
        "max_disk_pct": max_disk_pct,
        "book_depth": book_depth,
        "symbol_book_depths": depths_by_coin,
        "sockets_per_market": sockets_per_market,
        "started_at_ms": started_ms,
        "finished_at_ms": int(time.time() * 1000),
        "planned_end_ts": planned_end_ts,
        "observed_book_hours": {
            coin: round(sec / 3600.0, 4) for coin, sec in observed_book_s.items()
        },
        "book_coverage_schema": BOOK_COVERAGE_SCHEMA,
        "connections": connections,
        "connection_stats": connection_stats,
        "connection_events_path": str(connections_path.resolve()),
        "max_event_loop_lag_s": round(max_event_loop_lag_s, 3),
        "counts": counts,
        "errors": errors,
        "integrity_failures": integrity_failures,
        "fault_injection": {
            "configured": fault_after_s is not None,
            "after_s": fault_after_s,
            "duration_s": fault_duration_s if fault_after_s is not None else None,
            "triggered": fault_triggered,
            "verified": fault_verified,
        },
        "passed": (not stopped_by_disk_breaker
                   and not integrity_failures
                   and not any(c["unrecovered_gaps"] > 0 for c in connection_stats.values())
                   and fault_verified
                   and all(v["books"] > 0 and v["trades"] > 0 for v in counts.values())),
        "events_path": str(stream_path.resolve()),
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "symbols", nargs="+", help="Lighter symbols (ETH, BTC, SOL, CRCL, NATGAS)"
    )
    parser.add_argument("--duration", type=float, default=3600.0)
    parser.add_argument("--minutes", type=float, default=None)
    parser.add_argument("--planned-end-ts", type=float, default=None,
                        help="absolute UTC epoch cutoff for this capture segment")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fault-after", type=float,
                        help="seconds before one controlled all-socket public-feed gap")
    parser.add_argument("--fault-duration", type=float, default=3.0,
                        help="controlled gap duration in seconds (default: 3)")
    parser.add_argument("--book-depth", type=int, default=BOOK_DEPTH,
                        help="L2 levels per side to record (default: 20)")
    parser.add_argument("--deep-symbols", nargs="*", default=[],
                        help="symbols to capture with --deep-book-depth")
    parser.add_argument("--deep-book-depth", type=int, default=100,
                        help="L2 levels per side for --deep-symbols (default: 100)")
    parser.add_argument("--max-disk-pct", type=float, default=DEFAULT_MAX_DISK_PCT,
                        help="halt capture when filesystem usage reaches this %% (default: 80.0)")
    args = parser.parse_args()
    if args.book_depth < 1:
        parser.error("--book-depth must be >= 1")
    if args.deep_book_depth < 1:
        parser.error("--deep-book-depth must be >= 1")
    if not 0 < args.max_disk_pct <= 100:
        parser.error("--max-disk-pct must be in (0, 100]")
    duration = args.minutes * 60.0 if args.minutes else args.duration
    if not 0 < duration <= 86400:
        parser.error("duration must be in (0, 86400]")
    try:
        _validate_fault_window(duration, args.fault_after, args.fault_duration)
    except ValueError as exc:
        parser.error(str(exc))
    unknown = [s for s in args.symbols if s.upper() not in DEFAULT_SYMBOLS]
    if unknown:
        parser.error(f"unknown symbols (add to DEFAULT_SYMBOLS): {unknown}")
    markets = resolve_markets(tuple(args.symbols))
    symbol_book_depths = (
        {s.upper(): args.deep_book_depth for s in args.deep_symbols}
        if args.deep_symbols
        else None
    )
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    output = args.output or Path("data") / f"lighter_lob_{stamp}"
    summary = asyncio.run(capture(
        markets, duration, output,
        fault_after_s=args.fault_after, fault_duration_s=args.fault_duration,
        planned_end_ts=args.planned_end_ts,
        book_depth=args.book_depth,
        symbol_book_depths=symbol_book_depths,
        max_disk_pct=args.max_disk_pct,
    ))
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
