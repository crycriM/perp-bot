#!/usr/bin/env python
"""WP-A5: Compare a live Lighter soak run against an exact sanitized replay (one UTC day at a time)."""

from __future__ import annotations

import argparse
import asyncio
import bisect
import csv
import gc
import gzip
import json
import math
import random
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from mm_core.contracts import MarketSnapshot
from mm_core.inventory import Caps
from mm_core.pnl import Fill, PnLLedger

from perp_bot.backtest import Backtest, BacktestBook, Backtrade, Strategy
from perp_bot.config import PerpPairConfig
from perp_bot.hl_lob import LobReplayData
from perp_bot.lob_calibration import soak_risk_config

EQUIVALENCE_BAND_BPS = 1.0
FILL_RATIO_BOUNDS = (0.8, 1.25)
DEFAULT_BOOTSTRAP_BLOCK_HOURS = 6
DEFAULT_BOOTSTRAP_SAMPLES = 2000
# Keep book levels within this distance of mid (quotes sit 4-8 bps out; ETH depth-200 tapes hold ~0.3% each side).
DEFAULT_BOOK_TRIM_BPS = 15.0
MATCH_WINDOW_S = 2.0
# A live session that starts later than this after midnight is replayed from its start, not from 00:00.
LATE_START_S = 60.0


@dataclass(frozen=True)
class SanitizedTape:
    replay: LobReplayData
    liquidation_trade_ids: set[Any]
    removed_own_trades: int
    adjusted_book_snapshots: int


@dataclass(frozen=True)
class RestingInterval:
    start_ts: float
    end_ts: float
    side: str
    price: float
    size: float
    client_order_index: str | None = None


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def _normalize_book_side(side: str) -> str:
    s = side.lower()
    if s in {"bid", "buy", "b"}:
        return "bid"
    if s in {"ask", "sell", "a"}:
        return "ask"
    raise ValueError(f"unknown side {side!r}")


def _normalize_fill_side(side: str) -> str:
    s = side.lower()
    if s in {"bid", "buy", "b"}:
        return "buy"
    if s in {"ask", "sell", "a"}:
        return "sell"
    raise ValueError(f"unknown side {side!r}")


def _utc_day_str(ts_s: float) -> str:
    return datetime.fromtimestamp(ts_s, tz=timezone.utc).strftime("%Y-%m-%d")


def _utc_day_bounds(utc_day: str) -> tuple[float, float]:
    dt = datetime.strptime(utc_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start = dt.timestamp()
    return start, start + 86400.0


def _tape_files(tape_dir: Path) -> list[Path]:
    files = sorted(
        p for p in tape_dir.rglob("events.jsonl*")
        if p.is_file() and (p.name == "events.jsonl" or p.name == "events.jsonl.gz")
    )
    if not files:
        raise FileNotFoundError(f"no events.jsonl* files found in {tape_dir}")
    return files


def discover_tape_days(tape_dir: Path, coin: str) -> dict[str, list[Path]]:
    """Stream tape files in O(1) memory to map each UTC day to files containing books for it."""
    coin = coin.upper()
    day_files: dict[str, list[Path]] = {}
    for path in _tape_files(tape_dir):
        seen_in_file: set[str] = set()
        opener = gzip.open if path.suffix == ".gz" else Path.open
        with opener(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                if record.get("channel") != "l2Book":
                    continue
                data = record.get("data")
                if not isinstance(data, dict) or data.get("coin") != coin:
                    continue
                levels = data.get("levels", [])
                if len(levels) != 2 or not levels[0] or not levels[1]:
                    continue
                exchange_ts = float(data["time"]) / 1000.0
                received = record.get("received_at_ms")
                book_ts = max(exchange_ts, float(received) / 1000.0) if received else exchange_ts
                day = _utc_day_str(book_ts)
                if day not in seen_in_file:
                    seen_in_file.add(day)
                    day_files.setdefault(day, []).append(path)
    return dict(sorted(day_files.items()))


def _build_resting_intervals(
    lifecycle: Sequence[dict[str, Any]],
    fills: Sequence[dict[str, Any]],
) -> list[RestingInterval]:
    """Build [resting_confirmed, cancel_confirmed] intervals for each order."""
    active: dict[str, dict[str, Any]] = {}
    intervals: list[RestingInterval] = []
    filled_by_cid: dict[str, list[tuple[float, float]]] = {}
    for f in fills:
        cid = f.get("client_order_index")
        if cid is not None:
            filled_by_cid.setdefault(str(cid), []).append(
                (float(f["ts_ms"]) / 1000.0, float(f["size"]))
            )

    for ev in sorted(lifecycle, key=lambda r: float(r.get("ts_ms", 0))):
        kind = ev.get("event")
        ts_s = float(ev["ts_ms"]) / 1000.0
        cid = ev.get("client_order_index")
        cid_key = str(cid) if cid is not None else None
        if kind == "resting_confirmed" and cid_key is not None:
            active[cid_key] = {
                "start_ts": ts_s,
                "side": _normalize_book_side(str(ev["side"])),
                "price": float(ev["price"]),
                "size": float(ev["size"]),
            }
        elif kind == "cancel_confirmed" and cid_key is not None and cid_key in active:
            rec = active.pop(cid_key)
            intervals.append(
                RestingInterval(
                    start_ts=rec["start_ts"],
                    end_ts=ts_s,
                    side=rec["side"],
                    price=rec["price"],
                    size=rec["size"],
                    client_order_index=cid_key,
                )
            )
    for cid_key, rec in active.items():
        end_ts = float("inf")
        cum = 0.0
        for fill_ts, fill_sz in sorted(filled_by_cid.get(cid_key, [])):
            if fill_ts >= rec["start_ts"]:
                cum += fill_sz
                if cum + 1e-12 >= rec["size"]:
                    end_ts = fill_ts
                    break
        intervals.append(
            RestingInterval(
                start_ts=rec["start_ts"],
                end_ts=end_ts,
                side=rec["side"],
                price=rec["price"],
                size=rec["size"],
                client_order_index=cid_key,
            )
        )
    return intervals


def _subtract_resting_from_levels(
    levels: tuple[tuple[float, float], ...],
    subtractions: dict[float, float],
    *,
    tol_scale: float = 1e-9,
) -> tuple[tuple[float, float], ...]:
    if not subtractions:
        return levels
    out: list[tuple[float, float]] = []
    for px, sz in levels:
        rem = sz
        for sub_px, sub_sz in subtractions.items():
            tol = max(abs(sub_px) * tol_scale, tol_scale)
            if abs(px - sub_px) <= tol:
                rem -= sub_sz
        if rem > 1e-12:
            out.append((px, rem))
    return tuple(out)


_RE_RECEIVED = re.compile(r'"received_at_ms":\s*(\d+)')
_RE_TIME = re.compile(r'"time":\s*(\d+)')


def _scan_tape_index(
    paths: Sequence[Path], coin: str, day_bounds: tuple[float, float] | None,
) -> tuple[list[float], float | None]:
    """Cheap first pass: sorted trade times and the first book ts (the replay grid origin t0)."""
    in_day = (lambda ts: True) if day_bounds is None else (lambda ts: day_bounds[0] <= ts < day_bounds[1])
    trade_times: list[float] = []
    first_book: float | None = None
    coin_tag = f'"coin":"{coin}"'
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else Path.open
        with opener(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                if '"l2Book"' in line[:200]:
                    head = line[:300]
                    if coin_tag not in head.replace(" ", ""):
                        continue
                    tm, rx = _RE_TIME.search(head), _RE_RECEIVED.search(head)
                    if tm is None:
                        continue
                    ts = max(float(tm.group(1)), float(rx.group(1)) if rx else 0.0) / 1000.0
                    if in_day(ts) and (first_book is None or ts < first_book):
                        first_book = ts
                elif '"trades"' in line:
                    record = json.loads(line)
                    if record.get("channel") != "trades" or not isinstance(record.get("data"), list):
                        continue
                    for row in record["data"]:
                        if row.get("coin") == coin and "time" in row:
                            ts = float(row["time"]) / 1000.0
                            if in_day(ts):
                                trade_times.append(ts)
    trade_times.sort()
    return trade_times, first_book


def load_and_sanitize_tape(
    tape_dir: Path,
    coin: str,
    *,
    fills: Sequence[dict[str, Any]],
    lifecycle: Sequence[dict[str, Any]],
    utc_day: str | None = None,
    files: Sequence[Path] | None = None,
    thin_tick_s: float | None = None,
    trim_bps: float | None = None,
    start_ts: float | None = None,
) -> SanitizedTape:
    """Load capture tape (optionally filtered to one UTC day), drop own trades, subtract resting sizes.

    Compaction (memory; a depth-200 ETH day is ~2.9 M books): ``trim_bps`` drops levels further than
    that from the book's mid; ``thin_tick_s`` keeps only the latest book per (tick, gap between trades),
    i.e. the last book of every tick and the last book before every trade.
    """
    coin = coin.upper()
    tape_paths = list(files) if files is not None else _tape_files(tape_dir)
    day_bounds = _utc_day_bounds(utc_day) if utc_day is not None else None
    if day_bounds is not None and start_ts is not None:
        day_bounds = (max(day_bounds[0], start_ts), day_bounds[1])

    own_trade_ids = {
        str(f["trade_id"]) for f in fills if f.get("trade_id") is not None
    }
    intervals = _build_resting_intervals(lifecycle, fills)
    if day_bounds is not None:
        d_start, d_end = day_bounds
        intervals = [iv for iv in intervals if iv.end_ts >= d_start and iv.start_ts < d_end]

    books: list[BacktestBook] = []
    trades_by_id: dict[Any, Backtrade] = {}
    liquidation_trade_ids: set[Any] = set()
    removed_own_trades = 0
    adjusted_snapshots = 0
    thin_books: dict[tuple[int, int], BacktestBook] = {}
    trade_times: list[float] = []
    grid_t0 = 0.0
    if thin_tick_s is not None:
        trade_times, first_book = _scan_tape_index(tape_paths, coin, day_bounds)
        grid_t0 = first_book or 0.0

    for path in tape_paths:
        opener = gzip.open if path.suffix == ".gz" else Path.open
        with opener(path, "rt", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                channel = record.get("channel")
                data = record.get("data")
                if channel == "l2Book" and isinstance(data, dict) and data.get("coin") == coin:
                    levels = data.get("levels", [])
                    if len(levels) != 2 or not levels[0] or not levels[1]:
                        continue
                    exchange_ts = float(data["time"]) / 1000.0
                    received = record.get("received_at_ms")
                    book_ts = max(exchange_ts, float(received) / 1000.0) if received else exchange_ts
                    if day_bounds is not None and not (day_bounds[0] <= book_ts < day_bounds[1]):
                        continue
                    bids = tuple((float(lv["px"]), float(lv["sz"])) for lv in levels[0])
                    asks = tuple((float(lv["px"]), float(lv["sz"])) for lv in levels[1])
                    if (
                        any(not math.isfinite(p) or not math.isfinite(s) or p <= 0 or s <= 0 for p, s in bids + asks)
                        or bids[0][0] >= asks[0][0]
                        or list(bids) != sorted(bids, reverse=True)
                        or list(asks) != sorted(asks)
                    ):
                        raise ValueError(f"invalid/crossed/unsorted book for {coin}")
                    if trim_bps is not None:
                        mid = 0.5 * (bids[0][0] + asks[0][0])
                        lo, hi = mid * (1 - trim_bps / 1e4), mid * (1 + trim_bps / 1e4)
                        bids = tuple(lv for lv in bids if lv[0] >= lo)
                        asks = tuple(lv for lv in asks if lv[0] <= hi)

                    bid_subs: dict[float, float] = {}
                    ask_subs: dict[float, float] = {}
                    for iv in intervals:
                        if iv.start_ts <= book_ts <= iv.end_ts:
                            target = bid_subs if iv.side == "bid" else ask_subs
                            target[iv.price] = target.get(iv.price, 0.0) + iv.size
                    if bid_subs or ask_subs:
                        new_bids = _subtract_resting_from_levels(bids, bid_subs)
                        new_asks = _subtract_resting_from_levels(asks, ask_subs)
                        if new_bids != bids or new_asks != asks:
                            adjusted_snapshots += 1
                        bids, asks = new_bids, new_asks
                    if not bids or not asks:
                        continue
                    book = BacktestBook(
                        ts=book_ts,
                        bids=bids,
                        asks=asks,
                        exchange_ts=exchange_ts if received else None,
                    )
                    if thin_tick_s is None:
                        books.append(book)
                    else:
                        # Backtest decides at t0 + k*tick on the last book <= t; a trade sees the last book <= its ts.
                        key = (
                            math.ceil((book_ts - grid_t0) / thin_tick_s - 1e-9),
                            bisect.bisect_left(trade_times, book_ts),
                        )
                        kept = thin_books.get(key)
                        if kept is None or book_ts >= kept.ts:
                            thin_books[key] = book
                elif channel == "trades" and isinstance(data, list):
                    for row in data:
                        if row.get("coin") != coin or row.get("side") not in {"A", "B"}:
                            continue
                        trade_ts = float(row["time"]) / 1000.0
                        if day_bounds is not None and not (day_bounds[0] <= trade_ts < day_bounds[1]):
                            continue
                        price = float(row["px"])
                        size = float(row["sz"])
                        if not (math.isfinite(price) and math.isfinite(size)) or price <= 0 or size <= 0:
                            continue
                        key = row.get("tid", row.get("trade_id"))
                        if key is not None and str(key) in own_trade_ids:
                            removed_own_trades += 1
                            continue
                        if row.get("liquidation") is True and key is not None:
                            liquidation_trade_ids.add(key)
                        trade = Backtrade(
                            ts=trade_ts,
                            side="buy" if row["side"] == "B" else "sell",
                            price=price,
                            size=size,
                        )
                        trades_by_id[
                            key if key is not None else (trade.ts, trade.side, trade.price, trade.size)
                        ] = trade

    if thin_tick_s is not None:
        books = list(thin_books.values())
        del thin_books
    books.sort(key=lambda b: b.ts)
    if not books:
        return SanitizedTape(
            replay=LobReplayData((), (), ()),
            liquidation_trade_ids=liquidation_trade_ids,
            removed_own_trades=removed_own_trades,
            adjusted_book_snapshots=adjusted_snapshots,
        )
    start, end = books[0].ts, books[-1].ts
    trades = tuple(
        sorted(
            (t for t in trades_by_id.values() if start <= t.ts <= end),
            key=lambda t: t.ts,
        )
    )
    snapshots = tuple(
        MarketSnapshot(venue="hyperliquid", coin=coin, ts=b.ts, mid=b.mid)
        for b in books
    )
    return SanitizedTape(
        replay=LobReplayData(snapshots, tuple(books), trades),
        liquidation_trade_ids=liquidation_trade_ids,
        removed_own_trades=removed_own_trades,
        adjusted_book_snapshots=adjusted_snapshots,
    )


def _run_harness_replay(
    replay_data: LobReplayData,
    cfg_dict: dict[str, Any],
    funding: Sequence[dict[str, float]] = (),
) -> tuple[dict[str, Any], list[Fill]]:
    coin = str(cfg_dict["coin"]).upper()
    quote_size = float(cfg_dict["quote_size"])
    max_mult = float(cfg_dict.get("max_position_multiple", 5.0))
    max_pos = quote_size * max_mult
    policy = dict(cfg_dict.get("policy") or {})
    config = PerpPairConfig(
        coin=coin,
        exchange=str(cfg_dict.get("exchange", "lighter")),
        leverage=int(cfg_dict.get("leverage", 4)),
        quote_size=quote_size,
        price_tick=float(cfg_dict["price_tick"]) if cfg_dict.get("price_tick") is not None else None,
        size_step=float(cfg_dict["size_step"]) if cfg_dict.get("size_step") is not None else None,
        min_quote_notional=float(cfg_dict.get("min_quote_notional", 0.0)),
        place_latency_s=float(cfg_dict.get("place_latency_s", 0.0)),
        cancel_latency_s=float(cfg_dict.get("cancel_latency_s", 0.0)),
        caps=Caps(max_position=max_pos, critical_position=max_pos * 2.0),
        risk=soak_risk_config(),
        **policy,
    )
    tick_s = float(cfg_dict.get("tick_s", 0.25))
    bt = Backtest(
        config,
        start_equity=float(cfg_dict.get("start_equity", 300.0)),
        decision_interval_s=float(cfg_dict.get("decision_interval_s", 1.0)),
        quote_refresh_s=float(cfg_dict.get("quote_refresh_s", 5.0)),
        flatten_at_end=True,
        max_creates_per_min=cfg_dict.get("max_creates_per_min"),
        max_cancels_per_min=cfg_dict.get("max_cancels_per_min"),
    )
    bt.set_strategy(Strategy(config))
    for book in replay_data.books:
        bt.add_book(book)
    bt.load_trades([Backtrade(t.ts, t.side, t.price, t.size) for t in replay_data.trades])
    t0, t1 = replay_data.books[0].ts, replay_data.books[-1].ts
    bt.load_funding([f for f in funding if t0 <= f["ts"] <= t1])
    # ponytail: hooks the private decision logger to learn when the replay stopped quoting
    stops: list[float] = []

    def _catch_stop(record: Any) -> None:
        if not stops and record.decision == "emergency_exit":
            stops.append(record.ts)

    bt._log_decision = _catch_stop
    asyncio.run(bt.run(duration_s=t1 - t0 + tick_s, tick_s=tick_s))
    maker_fills = [f for f in bt._pnl.fills if f.label == "maker"]
    return {**bt.metrics(), "first_emergency_ts": stops[0] if stops else None}, maker_fills


def _resolve_30s_markout_bps(
    fills: Sequence[Fill],
    book_times: Sequence[float],
    book_mids: Sequence[float],
) -> list[tuple[int, float]]:
    out: list[tuple[int, float]] = []
    for f in fills:
        idx = bisect.bisect_left(book_times, f.ts + 30.0)
        if idx >= len(book_times):
            continue
        mid_later = book_mids[idx]
        sign = 1.0 if f.side == "buy" else -1.0
        bps = sign * (mid_later - f.price) / f.price * 1e4
        out.append((int(f.ts // 3600), bps))
    return out


def _hourly_series(
    fills: Sequence[Fill],
    books: Sequence[BacktestBook],
    funding: Sequence[dict[str, float]],
    *,
    venue: str,
    coin: str,
    hours: Sequence[int],
) -> dict[int, dict[str, Any]]:
    book_times = [b.ts for b in books]
    book_mids = [b.mid for b in books]
    markouts = _resolve_30s_markout_bps(fills, book_times, book_mids)
    markouts_by_hr: dict[int, list[float]] = {}
    for hr, bps in markouts:
        markouts_by_hr.setdefault(hr, []).append(bps)

    fills_by_hr: dict[int, list[Fill]] = {}
    for f in fills:
        fills_by_hr.setdefault(int(f.ts // 3600), []).append(f)

    events: list[tuple[float, int, Any]] = (
        [(b.ts, 0, b.mid) for b in books]
        + [(f.ts, 1, f) for f in fills]
        + [(r["ts"], 2, r.get("rate", 0.0)) for r in funding]
    )
    events.sort(key=lambda item: (item[0], item[1]))

    ledger = PnLLedger(venue=venue, symbol=coin)
    ev_idx = 0
    last_mid = books[0].mid
    prev_pnl = 0.0
    out: dict[int, dict[str, Any]] = {}

    for hr in hours:
        hr_end = float((hr + 1) * 3600)
        while ev_idx < len(events) and events[ev_idx][0] < hr_end:
            ts, kind, payload = events[ev_idx]
            ev_idx += 1
            if kind == 0:
                last_mid = payload
                ledger.mark(ts, last_mid)
            elif kind == 1:
                f = payload
                if f.mid_at_fill is None:
                    f = Fill(
                        ts=f.ts, side=f.side, price=f.price, size=f.size,
                        fee=f.fee, mid_at_fill=last_mid, label=f.label,
                    )
                ledger.on_fill(f)
            else:
                ledger.on_funding(ts, payload, last_mid)
        ledger.mark(hr_end, last_mid)
        total_pnl = ledger.explain(hr_end, last_mid, include_events=False).total_pnl
        hr_pnl = total_pnl - prev_pnl
        prev_pnl = total_pnl

        hr_fills = fills_by_hr.get(hr, [])
        gross = sum(f.price * f.size for f in hr_fills)
        net_edge_bps = (hr_pnl / gross) * 1e4 if gross > 0 else 0.0
        hr_mo = markouts_by_hr.get(hr, [])
        out[hr] = {
            "utc_hour": datetime.fromtimestamp(hr * 3600, tz=timezone.utc).strftime("%Y-%m-%dT%H:00Z"),
            "fills": len(hr_fills),
            "gross_notional": gross,
            "net_pnl": hr_pnl,
            "net_edge_bps": net_edge_bps,
            "markout_30s_bps": (sum(hr_mo) / len(hr_mo)) if hr_mo else None,
        }
    return out


def moving_block_bootstrap_ci(
    diffs: Sequence[float],
    *,
    block_len: int = DEFAULT_BOOTSTRAP_BLOCK_HOURS,
    n_boot: int = DEFAULT_BOOTSTRAP_SAMPLES,
    seed: int = 42,
) -> tuple[float, float] | None:
    """95% moving-block bootstrap CI of the mean of hourly differences."""
    n = len(diffs)
    if n < 2:
        return None
    L = min(max(1, block_len), n)
    blocks = [diffs[i : i + L] for i in range(n - L + 1)]
    k = math.ceil(n / L)
    rng = random.Random(seed)
    means: list[float] = []
    for _ in range(n_boot):
        sample: list[float] = []
        for _ in range(k):
            sample.extend(rng.choice(blocks))
        sample = sample[:n]
        means.append(sum(sample) / n)
    means.sort()
    lo_idx = int(0.025 * (n_boot - 1))
    hi_idx = int(0.975 * (n_boot - 1))
    return (means[lo_idx], means[hi_idx])


def _ci_verdict(ci: tuple[float, float] | None, band: float = EQUIVALENCE_BAND_BPS) -> str:
    if ci is None:
        return "inconclusive"
    lo, hi = ci
    if lo >= -band and hi <= band:
        return "pass"
    if lo > band or hi < -band or (hi - lo) <= 2.0 * band:
        return "fail"
    return "inconclusive"


def evaluate_equivalence(
    *,
    hourly_net_edge_diffs: Sequence[float],
    hourly_markout_diffs: Sequence[float],
    live_fills_total: int,
    replay_fills_total: int,
    block_len: int = DEFAULT_BOOTSTRAP_BLOCK_HOURS,
) -> dict[str, Any]:
    edge_ci = moving_block_bootstrap_ci(hourly_net_edge_diffs, block_len=block_len)
    mo_ci = moving_block_bootstrap_ci(hourly_markout_diffs, block_len=block_len)
    edge_status = _ci_verdict(edge_ci)
    mo_status = _ci_verdict(mo_ci)

    if replay_fills_total > 0:
        fill_ratio = live_fills_total / replay_fills_total
        fill_ok = FILL_RATIO_BOUNDS[0] <= fill_ratio <= FILL_RATIO_BOUNDS[1]
    elif live_fills_total == 0:
        fill_ratio = 1.0
        fill_ok = False
    else:
        fill_ratio = float("inf")
        fill_ok = False

    if not fill_ok or edge_status == "fail" or mo_status == "fail":
        verdict = "fail"
    elif edge_status == "inconclusive" or mo_status == "inconclusive":
        verdict = "inconclusive"
    else:
        verdict = "pass"

    return {
        "verdict": verdict,
        "block_hours": block_len,
        "net_edge_diff_bps": {
            "mean": (sum(hourly_net_edge_diffs) / len(hourly_net_edge_diffs)) if hourly_net_edge_diffs else None,
            "ci": list(edge_ci) if edge_ci is not None else None,
            "status": edge_status,
            "n_hours": len(hourly_net_edge_diffs),
        },
        "markout_30s_diff_bps": {
            "mean": (sum(hourly_markout_diffs) / len(hourly_markout_diffs)) if hourly_markout_diffs else None,
            "ci": list(mo_ci) if mo_ci is not None else None,
            "status": mo_status,
            "n_hours": len(hourly_markout_diffs),
        },
        "fill_ratio": {
            "value": fill_ratio if math.isfinite(fill_ratio) else None,
            "live_fills": live_fills_total,
            "replay_fills": replay_fills_total,
            "passed": fill_ok,
            "bounds": list(FILL_RATIO_BOUNDS),
        },
    }


def _percentiles(values: Sequence[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "p99": None}
    ordered = sorted(values)
    n = len(ordered)

    def _pct(p: float) -> float:
        pos = p * (n - 1)
        lo = math.floor(pos)
        hi = math.ceil(pos)
        if lo == hi:
            return ordered[lo]
        return ordered[lo] + (pos - lo) * (ordered[hi] - ordered[lo])

    return {"count": n, "p50": _pct(0.50), "p95": _pct(0.95), "p99": _pct(0.99)}


def compute_lifecycle_diagnostics(
    lifecycle: Sequence[dict[str, Any]],
    fills: Sequence[dict[str, Any]],
    *,
    liquidation_trade_ids: set[Any] | None = None,
) -> dict[str, Any]:
    submits: dict[str, float] = {}
    cancel_sents: dict[str, float] = {}
    place_latencies_s: list[float] = []
    cancel_latencies_s: list[float] = []
    post_only_rejects = 0
    rate_limit_429s = 0

    for ev in sorted(lifecycle, key=lambda r: float(r.get("ts_ms", 0))):
        kind = ev.get("event")
        ts_s = float(ev["ts_ms"]) / 1000.0
        cid = ev.get("client_order_index")
        cid_key = str(cid) if cid is not None else None
        if kind == "submit" and cid_key is not None:
            submits[cid_key] = ts_s
        elif kind == "resting_confirmed" and cid_key is not None and cid_key in submits:
            place_latencies_s.append(max(0.0, ts_s - submits.pop(cid_key)))
        elif kind == "cancel_sent" and cid_key is not None:
            cancel_sents[cid_key] = ts_s
        elif kind == "cancel_confirmed" and cid_key is not None and cid_key in cancel_sents:
            cancel_latencies_s.append(max(0.0, ts_s - cancel_sents.pop(cid_key)))
        elif kind == "reject":
            reason = str(ev.get("reason") or "").lower()
            if ev.get("post_only") or "post" in reason:
                post_only_rejects += 1
        elif kind == "rate_limit_429":
            rate_limit_429s += 1

    liq_ids = {str(x) for x in (liquidation_trade_ids or ())}
    liq_fills = 0
    for f in fills:
        tid = f.get("trade_id")
        if f.get("is_liquidation") is True or (tid is not None and str(tid) in liq_ids):
            liq_fills += 1

    return {
        "place_latency_s": _percentiles(place_latencies_s),
        "cancel_latency_s": _percentiles(cancel_latencies_s),
        "post_only_rejects": post_only_rejects,
        "rate_limit_429s": rate_limit_429s,
        "liquidation_fills": liq_fills,
        "liquidation_fill_share": (liq_fills / len(fills)) if fills else 0.0,
    }


def _matched_fill_count(
    live_fills: Sequence[Fill],
    replay_fills: Sequence[Fill],
    *,
    price_tick: float | None,
    window_s: float = MATCH_WINDOW_S,
) -> int:
    used_replay: set[int] = set()
    matched = 0
    for lf in live_fills:
        tol = max((price_tick or 0.0) * 0.5, lf.price * 1e-9, 1e-9)
        for idx, rf in enumerate(replay_fills):
            if idx in used_replay:
                continue
            if rf.side == lf.side and abs(rf.price - lf.price) <= tol and abs(rf.ts - lf.ts) <= window_s:
                used_replay.add(idx)
                matched += 1
                break
    return matched


def _format_markdown_report(report: dict[str, Any]) -> str:
    eq = report["equivalence"]
    bq = report["both_quoting"]
    diag = report["diagnostics"]
    lines = [
        "# Lighter Soak Equivalence Report",
        "",
        f"- **Verdict**: `{eq['verdict']}`",
        f"- **Net edge diff (bps, 95% CI)**: `{eq['net_edge_diff_bps']['ci']}` ({eq['net_edge_diff_bps']['status']})",
        f"- **30 s markout diff (bps, 95% CI)**: `{eq['markout_30s_diff_bps']['ci']}` ({eq['markout_30s_diff_bps']['status']})",
        f"- **Pooled fill ratio (live/replay)**: `{eq['fill_ratio']['value']}` "
        f"({eq['fill_ratio']['live_fills']}/{eq['fill_ratio']['replay_fills']}, passed={eq['fill_ratio']['passed']})",
        f"- **Matched fill share (<=2s same side/price)**: `{diag['matched_fill_share']:.4f}`",
        f"- **Place latency (s)**: p50={diag['place_latency_s']['p50']}, p95={diag['place_latency_s']['p95']}, p99={diag['place_latency_s']['p99']}",
        f"- **Cancel latency (s)**: p50={diag['cancel_latency_s']['p50']}, p95={diag['cancel_latency_s']['p95']}, p99={diag['cancel_latency_s']['p99']}",
        f"- **Post-only rejects**: `{diag['post_only_rejects']}`",
        f"- **429 rate limits**: `{diag['rate_limit_429s']}`",
        f"- **Liquidation fill share**: `{diag['liquidation_fill_share']:.4f}`",
        "",
        "## Both sides quoting (supplementary, not a pass criterion)",
        "",
        f"- **Net edge diff (bps, 95% CI)**: `{bq['net_edge_diff_bps']['ci']}` ({bq['net_edge_diff_bps']['status']})",
        f"- **30 s markout diff (bps, 95% CI)**: `{bq['markout_30s_diff_bps']['ci']}` ({bq['markout_30s_diff_bps']['status']})",
        f"- **Pooled fill ratio (live/replay)**: `{bq['fill_ratio']['value']}` "
        f"({bq['fill_ratio']['live_fills']}/{bq['fill_ratio']['replay_fills']})",
        *[
            f"- **{w['utc_day']}**: {datetime.fromtimestamp(w['start_ts'], tz=timezone.utc):%H:%M:%S} to "
            f"{datetime.fromtimestamp(w['end_ts'], tz=timezone.utc):%H:%M:%S} UTC"
            for w in bq["windows"]
        ],
        "",
        "## Per UTC Hour",
        "",
        "| UTC Hour | Live Fills | Replay Fills | Live Edge (bps) | Replay Edge (bps) | Live 30s MO (bps) | Replay 30s MO (bps) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report["hourly"]:
        l_mo = f"{row['live']['markout_30s_bps']:.2f}" if row["live"]["markout_30s_bps"] is not None else "n/a"
        r_mo = f"{row['replay']['markout_30s_bps']:.2f}" if row["replay"]["markout_30s_bps"] is not None else "n/a"
        lines.append(
            f"| {row['utc_hour']} | {row['live']['fills']} | {row['replay']['fills']} "
            f"| {row['live']['net_edge_bps']:.2f} | {row['replay']['net_edge_bps']:.2f} "
            f"| {l_mo} | {r_mo} |"
        )
    lines.append("")
    return "\n".join(lines)


def _load_funding_csv(path: Path | None) -> list[dict[str, float]]:
    if path is None or not path.is_file():
        return []
    with path.open("r", newline="", encoding="utf-8") as fh:
        return [{"ts": float(r["ts"]), "rate": float(r["rate"])} for r in csv.DictReader(fh)]


def _live_stop_times(run_dir: Path, lifecycle: Sequence[dict[str, Any]]) -> dict[str, float]:
    """First time per UTC day the live harness stopped quoting (planner exit or harness stop)."""
    stops = [float(ev["ts_ms"]) / 1000.0 for ev in lifecycle if ev.get("event") == "stop"]
    decisions = run_dir / "decisions.jsonl"
    if decisions.is_file():
        with decisions.open("r", encoding="utf-8") as fh:
            for line in fh:
                if '"emergency_exit"' in line:
                    stops.append(float(json.loads(line)["ts_ms"]) / 1000.0)
    first: dict[str, float] = {}
    for ts in sorted(stops):
        first.setdefault(_utc_day_str(ts), ts)
    return first


def _add_diffs(
    live: dict[int, dict[str, Any]],
    replay: dict[int, dict[str, Any]],
    edge_diffs: list[float],
    mo_diffs: list[float],
) -> None:
    for hr, lh in live.items():
        rh = replay[hr]
        if lh["fills"] > 0 or rh["fills"] > 0:
            edge_diffs.append(lh["net_edge_bps"] - rh["net_edge_bps"])
        if lh["markout_30s_bps"] is not None and rh["markout_30s_bps"] is not None:
            mo_diffs.append(lh["markout_30s_bps"] - rh["markout_30s_bps"])


def compare_soak(
    *,
    tape_dir: Path,
    run_dir: Path,
    out_dir: Path | None = None,
    funding_csv: Path | None = None,
    block_hours: int = DEFAULT_BOOTSTRAP_BLOCK_HOURS,
    days: Sequence[str] | None = None,
) -> dict[str, Any]:
    cfg_dict = json.loads((run_dir / "config.json").read_text(encoding="utf-8"))
    lifecycle = _read_jsonl(run_dir / "lifecycle.jsonl")
    fills_path = run_dir / "fills.jsonl"
    if not fills_path.is_file() and (run_dir / "fills").is_file():
        fills_path = run_dir / "fills"
    # A restart can log the same trade twice; count each trade_id once, keeping the first (real) time.
    first_fill: dict[Any, dict[str, Any]] = {}
    for f in _read_jsonl(fills_path):
        first_fill.setdefault(f["trade_id"] if f.get("trade_id") is not None else id(f), f)
    raw_fills = list(first_fill.values())

    coin = str(cfg_dict["coin"]).upper()
    day_files = discover_tape_days(tape_dir, coin)
    if not day_files:
        raise ValueError(f"no L2 books in tape {tape_dir} for {coin}")
    if days:
        missing = sorted(set(days) - set(day_files))
        if missing:
            raise ValueError(f"days not in tape {tape_dir}: {', '.join(missing)}")
        day_files = {d: day_files[d] for d in sorted(set(days))}
        lifecycle = [r for r in lifecycle if _utc_day_str(float(r["ts_ms"]) / 1000.0) in day_files]
        raw_fills = [r for r in raw_fills if _utc_day_str(float(r["ts_ms"]) / 1000.0) in day_files]

    # The harness labels its market exit "maker"; replay exits are excluded, so exclude it here too.
    exit_ids = {str(ev.get("client_order_index")) for ev in lifecycle if ev.get("event") == "flatten_sent"}
    raw_fills = [
        {**f, "label": "taker"} if str(f.get("client_order_index")) in exit_ids else f
        for f in raw_fills
    ]
    live_starts: dict[str, float] = {}
    for ev in lifecycle:
        if ev.get("event") == "account_seeded":
            ts = float(ev["ts_ms"]) / 1000.0
            day = _utc_day_str(ts)
            live_starts[day] = min(ts, live_starts.get(day, ts))
    live_stops = _live_stop_times(run_dir, lifecycle)

    funding = _load_funding_csv(funding_csv)
    venue = str(cfg_dict.get("exchange", "lighter"))
    price_tick = float(cfg_dict["price_tick"]) if cfg_dict.get("price_tick") is not None else None

    live_maker_fills = sorted(
        [
            Fill(
                ts=float(f["ts_ms"]) / 1000.0,
                side=_normalize_fill_side(str(f["side"])),
                price=float(f["price"]),
                size=float(f["size"]),
                fee=float(f.get("fee", 0.0)),
                mid_at_fill=float(f["mid"]) if f.get("mid") is not None else None,
                label=str(f.get("label", "maker")),
            )
            for f in raw_fills
            if f.get("label", "maker") == "maker"
        ],
        key=lambda f: f.ts,
    )

    day_summaries: list[dict[str, Any]] = []
    hourly_rows: list[dict[str, Any]] = []
    edge_diffs: list[float] = []
    mo_diffs: list[float] = []
    bq_edge_diffs: list[float] = []
    bq_mo_diffs: list[float] = []
    bq_windows: list[dict[str, Any]] = []
    bq_live_fills = 0
    bq_replay_fills = 0
    liquidation_trade_ids: set[Any] = set()
    removed_own_trades = 0
    adjusted_book_snapshots = 0
    total_live_fills = 0
    total_replay_fills = 0
    matched_fills_total = 0

    for utc_day, files in day_files.items():
        day_start, day_end = _utc_day_bounds(utc_day)
        live_start = live_starts.get(utc_day)
        late = live_start is not None and live_start - day_start > LATE_START_S
        sanitized = load_and_sanitize_tape(
            tape_dir, coin, fills=raw_fills, lifecycle=lifecycle, utc_day=utc_day, files=files,
            thin_tick_s=float(cfg_dict.get("tick_s", 0.25)), trim_bps=DEFAULT_BOOK_TRIM_BPS,
            start_ts=live_start if late else None,
        )
        if not sanitized.replay.books:
            continue
        liquidation_trade_ids.update(sanitized.liquidation_trade_ids)
        removed_own_trades += sanitized.removed_own_trades
        adjusted_book_snapshots += sanitized.adjusted_book_snapshots

        day_funding = [f for f in funding if day_start <= f["ts"] < day_end]
        day_metrics, replay_maker_fills = _run_harness_replay(
            sanitized.replay, cfg_dict, funding=day_funding,
        )
        day_live_fills = [f for f in live_maker_fills if day_start <= f.ts < day_end]

        h_start = int(sanitized.replay.books[0].ts // 3600)
        h_end = int(sanitized.replay.books[-1].ts // 3600)
        hours = list(range(h_start, h_end + 1))

        live_hourly = _hourly_series(
            day_live_fills, sanitized.replay.books, day_funding, venue=venue, coin=coin, hours=hours,
        )
        replay_hourly = _hourly_series(
            replay_maker_fills, sanitized.replay.books, day_funding, venue=venue, coin=coin, hours=hours,
        )

        for hr in hours:
            lh = live_hourly[hr]
            hourly_rows.append({"utc_hour": lh["utc_hour"], "live": lh, "replay": replay_hourly[hr]})
        _add_diffs(live_hourly, replay_hourly, edge_diffs, mo_diffs)

        # Supplementary: only while both sides were still quoting.
        books = sanitized.replay.books
        ends = [books[-1].ts, live_stops.get(utc_day), day_metrics["first_emergency_ts"]]
        end_ts = min(t for t in ends if t is not None)
        bq_books = [b for b in books if b.ts < end_ts] if end_ts < books[-1].ts else list(books)
        if bq_books:
            bq_live = [f for f in day_live_fills if f.ts < end_ts]
            bq_replay = [f for f in replay_maker_fills if f.ts < end_ts]
            bq_hours = list(range(h_start, int(bq_books[-1].ts // 3600) + 1))
            bq_series = [
                _hourly_series(fills, bq_books, day_funding, venue=venue, coin=coin, hours=bq_hours)
                for fills in (bq_live, bq_replay)
            ]
            _add_diffs(*bq_series, bq_edge_diffs, bq_mo_diffs)
            bq_live_fills += len(bq_live)
            bq_replay_fills += len(bq_replay)
            bq_windows.append({"utc_day": utc_day, "start_ts": books[0].ts, "end_ts": end_ts})

        matched_fills_total += _matched_fill_count(
            day_live_fills, replay_maker_fills, price_tick=price_tick,
        )
        total_live_fills += len(day_live_fills)
        total_replay_fills += len(replay_maker_fills)
        day_summaries.append({
            "utc_day": utc_day,
            "live_fills": len(day_live_fills),
            "replay_fills": len(replay_maker_fills),
            "replay_metrics": day_metrics,
        })
        del sanitized, replay_maker_fills
        gc.collect()

    eq = evaluate_equivalence(
        hourly_net_edge_diffs=edge_diffs,
        hourly_markout_diffs=mo_diffs,
        live_fills_total=total_live_fills,
        replay_fills_total=total_replay_fills,
        block_len=block_hours,
    )
    both_quoting = evaluate_equivalence(
        hourly_net_edge_diffs=bq_edge_diffs,
        hourly_markout_diffs=bq_mo_diffs,
        live_fills_total=bq_live_fills,
        replay_fills_total=bq_replay_fills,
        block_len=block_hours,
    )
    both_quoting["windows"] = bq_windows
    diag = compute_lifecycle_diagnostics(
        lifecycle, raw_fills, liquidation_trade_ids=liquidation_trade_ids,
    )
    if total_live_fills > 0:
        diag["matched_fill_share"] = matched_fills_total / total_live_fills
    else:
        diag["matched_fill_share"] = 1.0 if total_replay_fills == 0 else 0.0

    report = {
        "coin": coin,
        "tape_sanitization": {
            "removed_own_trades": removed_own_trades,
            "adjusted_book_snapshots": adjusted_book_snapshots,
        },
        "equivalence": eq,
        "both_quoting": both_quoting,
        "diagnostics": diag,
        "days": day_summaries,
        "replay_metrics": day_summaries[-1]["replay_metrics"] if len(day_summaries) == 1 else None,
        "hourly": hourly_rows,
    }

    dest = out_dir or run_dir
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    (dest / "report.md").write_text(_format_markdown_report(report), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tape-dir", required=True, type=Path)
    parser.add_argument("--run-dir", required=True, type=Path)
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--funding-csv", type=Path, default=None)
    parser.add_argument("--block-hours", type=int, default=DEFAULT_BOOTSTRAP_BLOCK_HOURS)
    parser.add_argument("--day", action="append", dest="days", help="UTC day YYYY-MM-DD; repeatable (default: all)")
    args = parser.parse_args()

    report = compare_soak(
        tape_dir=args.tape_dir,
        run_dir=args.run_dir,
        out_dir=args.out,
        funding_csv=args.funding_csv,
        block_hours=args.block_hours,
        days=args.days,
    )
    print(json.dumps(report["equivalence"], indent=2))
    return 0 if report["equivalence"]["verdict"] == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
