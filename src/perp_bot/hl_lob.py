"""Load L2/trade JSONL captures and historical Hyperliquid L2 Parquet books."""

from __future__ import annotations

import gzip
import json
import math
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from mm_core.contracts import MarketSnapshot

from perp_bot.backtest import BacktestBook, Backtrade


@dataclass(frozen=True)
class LobReplayData:
    snapshots: tuple[MarketSnapshot, ...]
    books: tuple[BacktestBook, ...]
    trades: tuple[Backtrade, ...]


def _slice_lob_replay(
    data: LobReplayData, start: float, end: float, *, include_end: bool,
) -> LobReplayData:
    contains = (lambda ts: start <= ts <= end) if include_end else (lambda ts: start <= ts < end)
    books = tuple(book for book in data.books if contains(book.ts))
    snapshots = tuple(snapshot for snapshot in data.snapshots if contains(snapshot.ts))
    trades = tuple(trade for trade in data.trades if contains(trade.ts))
    return LobReplayData(snapshots, books, trades)


def split_lob_replay(
    data: LobReplayData, train_fraction: float = 2.0 / 3.0,
) -> tuple[LobReplayData, LobReplayData]:
    """Chronologically split a capture without leaking boundary events."""
    if not 0 < train_fraction < 1:
        raise ValueError("train_fraction must be in (0, 1)")
    if len(data.books) < 2:
        raise ValueError("at least two books are required")
    start, end = data.books[0].ts, data.books[-1].ts
    cutoff = start + (end - start) * train_fraction
    return (
        _slice_lob_replay(data, start, cutoff, include_end=False),
        _slice_lob_replay(data, cutoff, end, include_end=True),
    )


MISMATCH_LIMIT = 3  # consecutive l2Book snapshots whose touch disagrees with the bbo stream


class BookOverlay:
    """Layer HL's three public book feeds into a single consistent order book:

    - default `l2Book` (20 levels, ~18.3 s cadence) provides deeper liquidity;
    - fast `l2Book` (`"fast": true`, 5 levels, ~540 ms cadence) refreshes the top of book;
    - `bbo` (~200 ms L1) overlays the latest touch when strictly newer than depth.

    Shared by the replay loader and the live Hummingbot connector patch so both
    see the same book. Depth behind the fast layer is still up to ~18.3 s old.
    """

    def __init__(self):
        self._bids = self._asks = None
        self._full_ts = None
        self._fast_bids = self._fast_asks = None
        self._fast_ts = None
        self._bbo = None
        self._history = deque(maxlen=128)  # (time_ms, bid_px, ask_px)
        self._mismatch = 0

    @property
    def healthy(self) -> bool:
        """False once the bbo stream has silently stopped tracking the venue."""
        return self._mismatch < MISMATCH_LIMIT

    def on_l2(self, time_ms, bids, asks, *, fast: bool = False):
        # The last bbo at/before the snapshot must show the snapshot's own touch.
        seen = next((h for h in reversed(self._history) if h[0] <= time_ms), None)
        self._mismatch = 0 if seen and seen[1:] == (bids[0][0], asks[0][0]) else self._mismatch + 1
        bids_t, asks_t = tuple(bids), tuple(asks)
        if fast:
            if self._fast_ts is None or time_ms >= self._fast_ts:
                self._fast_bids, self._fast_asks = bids_t, asks_t
                self._fast_ts = time_ms
        else:
            if self._full_ts is None or time_ms >= self._full_ts:
                self._bids, self._asks = bids_t, asks_t
                self._full_ts = time_ms
        return self._apply()

    def on_l2_fast(self, time_ms, bids, asks):
        return self.on_l2(time_ms, bids, asks, fast=True)

    def _promote_full_to_fast(self):
        if self._full_ts is not None and (self._fast_ts is None or self._full_ts >= self._fast_ts):
            self._fast_bids, self._fast_asks = self._bids, self._asks
            self._fast_ts = self._full_ts
        self._bids = self._asks = None
        self._full_ts = None

    def on_bbo(self, time_ms, bid, ask):
        if bid is None or ask is None:
            return None
        if bid[0] >= ask[0]:
            raise ValueError("crossed bbo")
        if self._bbo is None or time_ms >= self._bbo[0]:
            self._bbo = (time_ms, bid, ask)
        self._history.append((time_ms, bid[0], ask[0]))
        if self._full_ts is None and self._fast_ts is None:
            return None
        return self._apply()

    def _depth(self):
        if self._fast_ts is not None and (self._full_ts is None or self._fast_ts > self._full_ts):
            if self._full_ts is None:
                return self._fast_bids, self._fast_asks
            bid_floor = self._fast_bids[-1][0]
            ask_ceil = self._fast_asks[-1][0]
            bids = self._fast_bids + tuple(x for x in self._bids if x[0] < bid_floor)
            asks = self._fast_asks + tuple(x for x in self._asks if x[0] > ask_ceil)
            return bids, asks
        return self._bids, self._asks

    def _depth_ts(self):
        if self._full_ts is None:
            return self._fast_ts
        if self._fast_ts is None:
            return self._full_ts
        return max(self._full_ts, self._fast_ts)

    def _apply(self):
        bids, asks = self._depth()
        if bids is None or asks is None:
            return None
        depth_ts = self._depth_ts()
        if self._bbo and depth_ts is not None and self._bbo[0] > depth_ts:
            _, bid, ask = self._bbo
            return ((bid,) + tuple(x for x in bids if x[0] < bid[0]),
                    (ask,) + tuple(x for x in asks if x[0] > ask[0]))
        return bids, asks


def _validate_book(bids, asks, source):
    if (not bids or not asks
            or any(not math.isfinite(p) or not math.isfinite(s) or p <= 0 or s <= 0 for p, s in bids + asks)
            or bids[0][0] >= asks[0][0]
            or list(bids) != sorted(bids, reverse=True) or list(asks) != sorted(asks)):
        raise ValueError(f"invalid/crossed/unsorted book for {source}")


def _replay_data(coin, books, trades=()) -> LobReplayData:
    snapshots = tuple(MarketSnapshot(
        venue="hyperliquid", coin=coin, ts=book.ts, mid=book.mid,
    ) for book in books)
    return LobReplayData(snapshots, tuple(books), trades)


def _parquet_side(values):
    # hlda.hist pads shallow books with trailing (null, null) pairs.
    levels = []
    for i, (price, size) in enumerate(zip(values[::2], values[1::2])):
        if price is None and size is None:
            continue
        if i != len(levels) or price is None or size is None:
            raise ValueError("incomplete or non-contiguous depth")
        levels.append((float(price), float(size)))
    return tuple(levels)


def _load_hl_parquet(path: Path, coin: str) -> LobReplayData:
    try:
        import polars as pl
    except ImportError as exc:
        raise ImportError("Install perp_bot[parquet] to read historical L2 books") from exc

    # The archive has no coin column. Its parent directory identifies the market.
    if path.parent.name.upper() != coin:
        raise ValueError(f"expected a {coin} partition, got {path}")
    frame = pl.read_parquet(path)
    columns = ["time"] + [
        f"{side}{field}{i}" for side in "ba" for i in range(5) for field in ("px", "sz")
    ]
    missing = set(columns) - set(frame.columns)
    if missing:
        raise ValueError(f"{path}: missing L2 columns {sorted(missing)}")

    # Older hourly shards overlap. Remove exact repeats, preserving ties in source order.
    rows = frame.select(columns).unique(keep="first", maintain_order=True).sort("time", maintain_order=True)
    books = []
    for row in rows.iter_rows():
        time_ms = row[0]
        if not isinstance(time_ms, int) or time_ms <= 0:
            raise ValueError(f"{path}: invalid L2 time {time_ms!r}")
        try:
            bids = _parquet_side(row[1:11])
            asks = _parquet_side(row[11:])
            _validate_book(bids, asks, coin)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path} at {time_ms}: {exc}") from exc
        books.append(BacktestBook(ts=time_ms / 1000, bids=bids, asks=asks))
    return _replay_data(coin, books)


def load_lob_capture(path: Path, coin: str) -> LobReplayData:
    """Load a JSONL[.gz] capture or one <coin>/YYYYMMDD.parquet L2 archive file."""
    coin = coin.upper()
    if path.suffix == ".parquet":
        return _load_hl_parquet(path, coin)

    books: list[BacktestBook] = []
    trades_by_id: dict[object, Backtrade] = {}
    overlay = BookOverlay()
    saw_full = False

    def add_book(time_ms, received, bids, asks):
        venue_ts = float(time_ms) / 1000.0
        has_rx = received is not None
        rx_ts = float(received) / 1000.0 if has_rx else venue_ts
        books.append(BacktestBook(
            ts=rx_ts,
            bids=bids,
            asks=asks,
            exchange_ts=venue_ts if has_rx else None,
            venue_ts=venue_ts,
            rx_ts=rx_ts,
        ))

    with (gzip.open(path, "rt") if path.suffix == ".gz" else path.open()) as stream:
        for line in stream:
            record = json.loads(line)
            channel = record.get("channel")
            data = record.get("data")
            if channel == "l2Book" and isinstance(data, dict) and data.get("coin") == coin:
                levels = data.get("levels", [])
                if len(levels) != 2 or not levels[0] or not levels[1]:
                    continue
                bids = tuple((float(level["px"]), float(level["sz"])) for level in levels[0])
                asks = tuple((float(level["px"]), float(level["sz"])) for level in levels[1])
                _validate_book(bids, asks, coin)
                explicit_fast = record.get("fast")
                if isinstance(explicit_fast, bool):
                    is_fast = explicit_fast
                elif len(bids) > 5 or len(asks) > 5:
                    if not saw_full and overlay._full_ts is not None:
                        overlay._promote_full_to_fast()
                    saw_full = True
                    is_fast = False
                else:
                    is_fast = saw_full
                add_book(data["time"], record.get("received_at_ms"), *overlay.on_l2(data["time"], bids, asks, fast=is_fast))
            elif channel == "bbo" and isinstance(data, dict) and data.get("coin") == coin:
                bid, ask = (None if not lvl else (float(lvl["px"]), float(lvl["sz"])) for lvl in data["bbo"])
                merged = overlay.on_bbo(data["time"], bid, ask)
                if merged:
                    add_book(data["time"], record.get("received_at_ms"), *merged)
            elif channel == "trades" and isinstance(data, list):
                received = record.get("received_at_ms")
                for row in data:
                    if row.get("coin") != coin or row.get("side") not in {"A", "B"}:
                        continue
                    price = float(row["px"])
                    size = float(row["sz"])
                    if not (math.isfinite(price) and math.isfinite(size)) or price <= 0 or size <= 0:
                        continue
                    venue_ts = float(row["time"]) / 1000.0
                    rx_ts = float(received) / 1000.0 if received is not None else venue_ts
                    trade = Backtrade(
                        ts=venue_ts,
                        side="buy" if row["side"] == "B" else "sell",
                        price=price,
                        size=size,
                        venue_ts=venue_ts,
                        rx_ts=rx_ts,
                    )
                    key = row.get("tid", row.get("trade_id"))  # HL tid / Lighter trade_id
                    dedup_key = key if key is not None else (trade.venue_ts, trade.side, trade.price, trade.size)
                    prev = trades_by_id.get(dedup_key)
                    if prev is None or trade.rx_ts < prev.rx_ts:
                        trades_by_id[dedup_key] = trade

    books.sort(key=lambda book: book.rx_ts if book.rx_ts is not None else book.ts)
    if not books:
        return LobReplayData((), (), ())
    book_venue_times = [b.venue_ts if b.venue_ts is not None else b.ts for b in books]
    start, end = min(book_venue_times), max(book_venue_times)
    trades = tuple(sorted(
        (
            trade for trade in trades_by_id.values()
            if start <= (trade.venue_ts if trade.venue_ts is not None else trade.ts) <= end
        ),
        key=lambda trade: trade.venue_ts if trade.venue_ts is not None else trade.ts,
    ))
    return _replay_data(coin, books, trades)
