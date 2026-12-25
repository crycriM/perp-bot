"""Real-tape P1 discovery, streaming causal feature extraction, and replay pipeline.

Stitches multi-segment daily captures under ``/mnt/data2/{external_leaders,lighter_lob,hl_lob}``,
enforces the sealed holdout guard (2027-01-14..2027-01-27), computes strictly causal
``rx_ts`` features and target ``venue_ts`` labels using ``mm_core.informed_flow``,
and wires them into ``perp_bot.p1_arms`` and ``perp_bot.p1_evaluation``.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import deque
import csv
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import gzip
import heapq
import json
import math
from pathlib import Path
import statistics
from typing import Any, Iterator, Sequence

from mm_core.informed_flow import (
    DislocationTracker,
    FairValueForecast,
    LogisticModel,
    RidgeModel,
    ToxicityRiskModel,
    compute_fill_edge,
    depth_imbalance,
    incremental_r2,
    leaders_agree,
    microprice_displacement_bps,
    ofi_increment,
    purge_crossing_labels,
    r2_vs_zero,
)
from mm_core.inventory import Caps
from mm_core.risk_policy import RiskConfig

from perp_bot.backtest import BacktestBook, Backtrade
from perp_bot.config import PerpPairConfig
from perp_bot.hl_lob import BookOverlay
from perp_bot.p1_arms import (
    DEFAULT_LATENCY_SWEEP_MS,
    ArmReplayResult,
    ExternalSignalPoint,
    calibrate_uptime_threshold,
    run_arm_replay,
    run_economic_stresses,
    run_latency_sweep,
)
from perp_bot.p1_evaluation import (
    CANDIDATE_ARMS,
    DEFAULT_BOOTSTRAP_REPS,
    DEFAULT_BOOTSTRAP_SEED,
    FAMILY_ALPHA,
    ROUTE_FLOORS_MS,
    CandidateResult,
    DayArmResult,
    StressOutcomes,
    evaluate_confirmation,
    export_day_ledger_json,
    render_scorecard_markdown,
    select_winning_arm,
    summarize_latency_curve,
)

# Frozen Pre-Collection Amendment (2026-12-23)
P1_PANEL_COINS: tuple[str, ...] = ("ETH", "ENA", "SUI", "AAVE")
P1_N_TARGET_COIN_PAIRS: int = 8
P1_PAIR_ALPHA: float = FAMILY_ALPHA / float(P1_N_TARGET_COIN_PAIRS)

P1_TRAIN_WINDOW: tuple[str, str] = ("2026-12-24", "2027-01-06")
P1_VAL_WINDOW: tuple[str, str] = ("2027-01-07", "2027-01-13")
P1_HOLDOUT_WINDOW: tuple[str, str] = ("2027-01-14", "2027-01-27")

FROZEN_FRESHNESS_S: dict[str, float] = {
    "binance_usdm:bookTicker": 2.0,
    "okx:bbo-tbt": 5.0,
    "okx:books5": 2.0,
    "binance_spot:bookTicker": 5.0,
    "lighter:l2Book": 5.0,
    "hl:bbo": 2.0,
    "hl:l2Book_heartbeat": 5.0,
    "hl:l2Book": 25.0,
}

VALID_TARGETS: frozenset[str] = frozenset({"lighter", "hl"})


# ---------------------------------------------------------------------------
# Calendar, holdout seal guard, and segment discovery
# ---------------------------------------------------------------------------


def normalize_utc_day(day: str) -> str:
    """Normalize YYYYMMDD or YYYY-MM-DD to canonical YYYY-MM-DD."""
    raw = day.strip()
    compact = raw.replace("-", "")
    if len(compact) != 8 or not compact.isdigit():
        raise ValueError(f"Expected YYYY-MM-DD or YYYYMMDD, got {day!r}")
    dt = datetime.strptime(compact, "%Y%m%d").replace(tzinfo=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def is_sealed_holdout_day(utc_day: str) -> bool:
    """Return True if utc_day falls in the frozen sealed holdout window."""
    norm = normalize_utc_day(utc_day)
    return P1_HOLDOUT_WINDOW[0] <= norm <= P1_HOLDOUT_WINDOW[1]


def _day_bounds_epoch_s(utc_day: str) -> tuple[float, float]:
    dt = datetime.strptime(normalize_utc_day(utc_day), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    start = float(dt.timestamp())
    return start, start + 86400.0


def _is_weekend_day(utc_day: str) -> bool:
    dt = datetime.strptime(normalize_utc_day(utc_day), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return dt.weekday() >= 5


@dataclass(frozen=True)
class DaySegmentPaths:
    utc_day: str
    target: str
    coin: str
    external_dirs: tuple[Path, ...]
    target_dirs: tuple[Path, ...]


def discover_day_segments(
    archive_root: Path,
    utc_day: str,
    target: str,
    coin: str,
    *,
    allow_holdout: bool = False,
) -> DaySegmentPaths:
    """Discover sorted external and target capture segments for one UTC day."""
    norm_day = normalize_utc_day(utc_day)
    target_norm = target.strip().lower()
    if target_norm not in VALID_TARGETS:
        raise ValueError(f"target must be one of {sorted(VALID_TARGETS)}, got {target!r}")
    if is_sealed_holdout_day(norm_day) and not allow_holdout:
        raise PermissionError(
            f"Refusing to read sealed holdout day {norm_day} "
            f"({P1_HOLDOUT_WINDOW[0]}..{P1_HOLDOUT_WINDOW[1]}). "
            "Pass allow_holdout=True / --allow-holdout only for frozen one-shot confirmation."
        )

    compact = norm_day.replace("-", "")
    ext_root = archive_root / "external_leaders"
    ext_dirs = tuple(
        sorted(
            p for p in ext_root.glob(f"ext_leaders_{compact}T*")
            if p.is_dir() and (p / "events.jsonl.gz").exists()
        )
    ) if ext_root.exists() else ()

    target_sub = "lighter_lob" if target_norm == "lighter" else "hl_lob"
    target_prefix = "lighter_lob" if target_norm == "lighter" else "hl_lob"
    tgt_root = archive_root / target_sub
    target_dirs = tuple(
        sorted(
            p for p in tgt_root.glob(f"{target_prefix}_{compact}T*")
            if p.is_dir() and (p / "events.jsonl.gz").exists()
        )
    ) if tgt_root.exists() else ()

    return DaySegmentPaths(
        utc_day=norm_day,
        target=target_norm,
        coin=coin.strip().upper(),
        external_dirs=ext_dirs,
        target_dirs=target_dirs,
    )


# ---------------------------------------------------------------------------
# Metadata parsers: OKX ctVal, chronyc clock_bounds, funding CSVs
# ---------------------------------------------------------------------------


def load_okx_contract_multiplier(external_dirs: Sequence[Path], coin: str) -> float:
    """Load OKX ctVal * ctMult from instruments.json to convert contracts to base units."""
    inst_id = f"{coin.strip().upper()}-USDT-SWAP"
    for seg_dir in external_dirs:
        inst_path = seg_dir / "instruments.json"
        if not inst_path.exists():
            continue
        try:
            payload = json.loads(inst_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        okx_map = payload.get("okx") or {}
        meta = okx_map.get(inst_id)
        if isinstance(meta, dict) and meta.get("ctVal") is not None:
            ct_val = float(meta["ctVal"])
            ct_mult = float(meta["ctMult"]) if meta.get("ctMult") not in (None, "") else 1.0
            if math.isfinite(ct_val) and math.isfinite(ct_mult) and ct_val > 0.0 and ct_mult > 0.0:
                return ct_val * ct_mult
    return 1.0


def parse_chronyc_seconds(raw: str | None) -> float | None:
    """Extract leading float seconds from chronyc fields like '0.000115 seconds fast...'."""
    if not raw or not isinstance(raw, str):
        return None
    parts = raw.strip().split()
    if not parts:
        return None
    try:
        val = float(parts[0])
    except ValueError:
        return None
    return val if math.isfinite(val) else None


def load_clock_uncertainty_s(dirs: Sequence[Path]) -> float:
    """Compute worst-case clock uncertainty bound (s) across chronyc clock_bounds.jsonl files."""
    max_bound = 0.0
    for seg_dir in dirs:
        cb_path = seg_dir / "clock_bounds.jsonl"
        if not cb_path.exists():
            continue
        for line in cb_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not row.get("available"):
                continue
            sys_t = parse_chronyc_seconds(row.get("system_time")) or 0.0
            r_delay = parse_chronyc_seconds(row.get("root_delay")) or 0.0
            r_disp = parse_chronyc_seconds(row.get("root_dispersion")) or 0.0
            bound = abs(sys_t) + 0.5 * max(r_delay, 0.0) + max(r_disp, 0.0)
            if math.isfinite(bound) and bound > max_bound:
                max_bound = bound
    return max_bound


def load_funding_rows(target_dirs: Sequence[Path], coin: str) -> tuple[dict[str, float], ...]:
    """Load and deduplicate hourly funding rows from rules/<COIN>_funding.csv."""
    by_ts: dict[float, float] = {}
    coin_up = coin.strip().upper()
    for seg_dir in target_dirs:
        csv_path = seg_dir / "rules" / f"{coin_up}_funding.csv"
        if not csv_path.exists():
            continue
        with csv_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            for row in reader:
                try:
                    ts = float(row["ts"])
                    rate = float(row["rate"])
                except (KeyError, TypeError, ValueError):
                    continue
                if math.isfinite(ts) and math.isfinite(rate):
                    by_ts[ts] = rate
    return tuple({"ts": ts, "rate": by_ts[ts]} for ts in sorted(by_ts))


# ---------------------------------------------------------------------------
# Multi-segment target LOB loader
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetDayLob:
    books: tuple[BacktestBook, ...]
    trades: tuple[Backtrade, ...]
    l2_rx_times: tuple[float, ...]
    bbo_rx_times: tuple[float, ...]
    median_mid: float
    inferred_price_tick: float
    discovery_full_spread_5k_bps: float


def _vwap_for_notional(levels: Sequence[tuple[float, float]], target_usd: float) -> float | None:
    if not levels or target_usd <= 0.0:
        return None
    rem = target_usd
    notional_acc = 0.0
    qty_acc = 0.0
    for px, sz in levels:
        lvl_usd = px * sz
        if lvl_usd <= 0.0:
            continue
        take_usd = min(rem, lvl_usd)
        notional_acc += take_usd
        qty_acc += take_usd / px
        rem -= take_usd
        if rem <= 1e-9:
            break
    if qty_acc <= 0.0:
        return None
    return notional_acc / qty_acc


def _executable_full_spread_bps(book: BacktestBook, notional_usd: float = 5000.0) -> float | None:
    bid_vwap = _vwap_for_notional(book.bids, notional_usd)
    ask_vwap = _vwap_for_notional(book.asks, notional_usd)
    if bid_vwap is None or ask_vwap is None or bid_vwap <= 0.0 or ask_vwap <= bid_vwap:
        return None
    mid = 0.5 * (bid_vwap + ask_vwap)
    return 1e4 * (ask_vwap - bid_vwap) / mid


def _infer_price_tick(books: Sequence[BacktestBook], *, sample_limit: int = 2000) -> float:
    if not books:
        return 0.01
    step = max(1, len(books) // sample_limit)
    prices: set[float] = set()
    for book in books[::step]:
        for side in (book.bids, book.asks):
            for px, _ in side[:5]:
                if math.isfinite(px) and px > 0.0:
                    prices.add(px)
    ordered = sorted(prices)
    min_gap = math.inf
    for i in range(1, len(ordered)):
        gap = ordered[i] - ordered[i - 1]
        if gap > 1e-12 and gap < min_gap:
            min_gap = gap
    if not math.isfinite(min_gap) or min_gap <= 0.0:
        return 0.01
    # Snap tiny floating-point subtraction noise (e.g. 0.00999999999999 -> 0.01)
    exp = math.floor(math.log10(min_gap))
    scale = 10.0 ** (exp - 2)
    return round(min_gap / scale) * scale


def load_target_day_lob(
    target_dirs: Sequence[Path],
    target: str,
    coin: str,
    *,
    day_bounds_s: tuple[float, float] | None = None,
) -> TargetDayLob:
    """Load and stitch target LOB books and trades across one or more segments."""
    coin_up = coin.strip().upper()
    needle = f'"{coin_up}"'

    books: list[BacktestBook] = []
    trades_by_id: dict[object, Backtrade] = {}
    l2_rx_times: list[float] = []
    bbo_rx_times: list[float] = []
    overlay = BookOverlay()

    def _add_book(time_ms: int, received: Any, bids: tuple, asks: tuple) -> None:
        venue_ts = float(time_ms) / 1000.0
        has_rx = received is not None
        rx_ts = float(received) / 1000.0 if has_rx else venue_ts
        if day_bounds_s is not None and not (day_bounds_s[0] <= rx_ts < day_bounds_s[1]):
            return
        books.append(
            BacktestBook(
                ts=rx_ts,
                bids=bids,
                asks=asks,
                exchange_ts=venue_ts if has_rx else None,
                venue_ts=venue_ts,
                rx_ts=rx_ts,
            )
        )

    for seg_dir in target_dirs:
        ev_path = seg_dir / "events.jsonl.gz"
        if not ev_path.exists():
            continue
        with gzip.open(ev_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if needle not in line:
                    continue
                rec = json.loads(line)
                channel = rec.get("channel")
                data = rec.get("data")
                received = rec.get("received_at_ms")
                if channel == "l2Book" and isinstance(data, dict) and str(data.get("coin") or "").upper() == coin_up:
                    levels = data.get("levels") or []
                    if len(levels) != 2 or not levels[0] or not levels[1]:
                        continue
                    bids = tuple((float(lv["px"]), float(lv["sz"])) for lv in levels[0])
                    asks = tuple((float(lv["px"]), float(lv["sz"])) for lv in levels[1])
                    if bids[0][0] >= asks[0][0]:
                        continue
                    rx_s = float(received) / 1000.0 if received is not None else float(data["time"]) / 1000.0
                    if day_bounds_s is None or (day_bounds_s[0] <= rx_s < day_bounds_s[1]):
                        l2_rx_times.append(rx_s)
                    merged = overlay.on_l2(data["time"], bids, asks)
                    _add_book(data["time"], received, *merged)
                elif channel == "bbo" and isinstance(data, dict) and str(data.get("coin") or "").upper() == coin_up:
                    raw_bbo = data.get("bbo") or []
                    if len(raw_bbo) != 2 or not raw_bbo[0] or not raw_bbo[1]:
                        continue
                    bid = (float(raw_bbo[0]["px"]), float(raw_bbo[0]["sz"]))
                    ask = (float(raw_bbo[1]["px"]), float(raw_bbo[1]["sz"]))
                    if bid[0] >= ask[0]:
                        continue
                    rx_s = float(received) / 1000.0 if received is not None else float(data["time"]) / 1000.0
                    if day_bounds_s is None or (day_bounds_s[0] <= rx_s < day_bounds_s[1]):
                        bbo_rx_times.append(rx_s)
                    merged = overlay.on_bbo(data["time"], bid, ask)
                    if merged:
                        _add_book(data["time"], received, *merged)
                elif channel == "trades" and isinstance(data, list):
                    for row in data:
                        if not isinstance(row, dict):
                            continue
                        if str(row.get("coin") or "").upper() != coin_up:
                            continue
                        raw_side = row.get("side")
                        if raw_side not in {"A", "B"}:
                            continue
                        px = float(row["px"])
                        sz = float(row["sz"])
                        if not (math.isfinite(px) and math.isfinite(sz)) or px <= 0.0 or sz <= 0.0:
                            continue
                        venue_ts = float(row["time"]) / 1000.0
                        rx_ts = float(received) / 1000.0 if received is not None else venue_ts
                        trade = Backtrade(
                            ts=venue_ts,
                            side="buy" if raw_side == "B" else "sell",
                            price=px,
                            size=sz,
                            venue_ts=venue_ts,
                            rx_ts=rx_ts,
                        )
                        key = row.get("tid", row.get("trade_id"))
                        dedup_key = key if key is not None else (venue_ts, trade.side, px, sz)
                        prev = trades_by_id.get(dedup_key)
                        if prev is None or trade.rx_ts < prev.rx_ts:
                            trades_by_id[dedup_key] = trade

    books.sort(key=lambda b: b.rx_ts if b.rx_ts is not None else b.ts)
    l2_rx_times.sort()
    bbo_rx_times.sort()

    if not books:
        return TargetDayLob(
            books=(),
            trades=(),
            l2_rx_times=tuple(l2_rx_times),
            bbo_rx_times=tuple(bbo_rx_times),
            median_mid=0.0,
            inferred_price_tick=0.01,
            discovery_full_spread_5k_bps=0.0,
        )

    book_venue_times = [b.venue_ts if b.venue_ts is not None else b.ts for b in books]
    start_v, end_v = min(book_venue_times), max(book_venue_times)
    trades = tuple(
        sorted(
            (
                tr for tr in trades_by_id.values()
                if start_v <= (tr.venue_ts if tr.venue_ts is not None else tr.ts) <= end_v
            ),
            key=lambda tr: tr.venue_ts if tr.venue_ts is not None else tr.ts,
        )
    )

    step = max(1, len(books) // 2000)
    sampled = books[::step]
    median_mid = statistics.median(b.mid for b in sampled)
    spreads_5k = [
        sp for b in sampled if (sp := _executable_full_spread_bps(b, 5000.0)) is not None
    ]
    median_5k = statistics.median(spreads_5k) if spreads_5k else 0.0
    inferred_tick = _infer_price_tick(books)

    return TargetDayLob(
        books=tuple(books),
        trades=trades,
        l2_rx_times=tuple(l2_rx_times),
        bbo_rx_times=tuple(bbo_rx_times),
        median_mid=median_mid,
        inferred_price_tick=inferred_tick,
        discovery_full_spread_5k_bps=median_5k,
    )


# ---------------------------------------------------------------------------
# Streaming O(1) sliding windows & external stream reader
# ---------------------------------------------------------------------------


def _signed_log1p(val: float) -> float:
    if val == 0.0:
        return 0.0
    return math.copysign(math.log1p(abs(val)), val)


class _RollingSumWindow:
    __slots__ = ("window_s", "_q", "total")

    def __init__(self, window_s: float) -> None:
        self.window_s = float(window_s)
        self._q: deque[tuple[float, float]] = deque()
        self.total: float = 0.0

    def add(self, ts: float, val: float) -> None:
        self._q.append((ts, val))
        self.total += val
        self.evict(ts)

    def evict(self, now_s: float) -> None:
        cutoff = now_s - self.window_s
        q = self._q
        while q and q[0][0] <= cutoff:
            _, old = q.popleft()
            self.total -= old

    def sum_at(self, now_s: float) -> float:
        self.evict(now_s)
        return self.total

    def mean_at(self, now_s: float) -> float:
        self.evict(now_s)
        n = len(self._q)
        return self.total / n if n > 0 else 0.0


class _VenueFlowState:
    """Streaming causal L1/L5/trade/return tracker for one venue."""

    __slots__ = (
        "last_l1_rx_s",
        "last_l5_rx_s",
        "bid_px",
        "bid_sz",
        "ask_px",
        "ask_sz",
        "mid",
        "spread_bps",
        "mp_disp_bps",
        "depth_imb_5",
        "ofi_05",
        "ofi_2",
        "ofi_10",
        "dep_05",
        "dep_2",
        "dep_10",
        "trd_2",
        "trd_10",
        "mids_60",
    )

    def __init__(self) -> None:
        self.last_l1_rx_s: float | None = None
        self.last_l5_rx_s: float | None = None
        self.bid_px: float | None = None
        self.bid_sz: float = 0.0
        self.ask_px: float | None = None
        self.ask_sz: float = 0.0
        self.mid: float | None = None
        self.spread_bps: float = 0.0
        self.mp_disp_bps: float = 0.0
        self.depth_imb_5: float = 0.0
        self.ofi_05 = _RollingSumWindow(0.5)
        self.ofi_2 = _RollingSumWindow(2.0)
        self.ofi_10 = _RollingSumWindow(10.0)
        self.dep_05 = _RollingSumWindow(0.5)
        self.dep_2 = _RollingSumWindow(2.0)
        self.dep_10 = _RollingSumWindow(10.0)
        self.trd_2 = _RollingSumWindow(2.0)
        self.trd_10 = _RollingSumWindow(10.0)
        self.mids_60: deque[tuple[float, float]] = deque()

    def on_l1(self, rx_s: float, bid_px: float, bid_sz: float, ask_px: float, ask_sz: float) -> None:
        if not (bid_px > 0.0 and ask_px > bid_px and bid_sz >= 0.0 and ask_sz >= 0.0):
            return
        if self.bid_px is not None and self.ask_px is not None:
            inc = ofi_increment(
                self.bid_px, self.bid_sz, self.ask_px, self.ask_sz,
                bid_px, bid_sz, ask_px, ask_sz,
            )
            self.ofi_05.add(rx_s, inc)
            self.ofi_2.add(rx_s, inc)
            self.ofi_10.add(rx_s, inc)

        depth = bid_sz + ask_sz
        self.dep_05.add(rx_s, depth)
        self.dep_2.add(rx_s, depth)
        self.dep_10.add(rx_s, depth)

        self.last_l1_rx_s = rx_s
        self.bid_px = bid_px
        self.bid_sz = bid_sz
        self.ask_px = ask_px
        self.ask_sz = ask_sz
        mid = 0.5 * (bid_px + ask_px)
        self.mid = mid
        self.spread_bps = 1e4 * (ask_px - bid_px) / mid
        self.mp_disp_bps = (
            microprice_displacement_bps(bid_px, bid_sz, ask_px, ask_sz)
            if depth > 0.0
            else 0.0
        )

    def on_l5(
        self,
        rx_s: float,
        bids: Sequence[tuple[float, float]],
        asks: Sequence[tuple[float, float]],
    ) -> None:
        if not bids or not asks:
            return
        self.last_l5_rx_s = rx_s
        self.depth_imb_5 = depth_imbalance(bids, asks, levels=5)

    def on_trade(self, rx_s: float, sign: int, px: float, sz: float) -> None:
        if px <= 0.0 or sz <= 0.0:
            return
        signed_notional = float(sign) * px * sz
        self.trd_2.add(rx_s, signed_notional)
        self.trd_10.add(rx_s, signed_notional)

    def record_grid_mid(self, grid_ts: float) -> None:
        if self.mid is None or self.mid <= 0.0:
            return
        self.mids_60.append((grid_ts, self.mid))
        cutoff = grid_ts - 65.0
        while self.mids_60 and self.mids_60[0][0] < cutoff:
            self.mids_60.popleft()

    def norm_ofi(self, now_s: float, win_s: float) -> float:
        if win_s <= 0.5:
            mean_d = self.dep_05.mean_at(now_s)
            return self.ofi_05.sum_at(now_s) / mean_d if mean_d > 0.0 else 0.0
        if win_s <= 2.0:
            mean_d = self.dep_2.mean_at(now_s)
            return self.ofi_2.sum_at(now_s) / mean_d if mean_d > 0.0 else 0.0
        mean_d = self.dep_10.mean_at(now_s)
        return self.ofi_10.sum_at(now_s) / mean_d if mean_d > 0.0 else 0.0

    def ret_bps(self, now_s: float, win_s: float) -> float:
        if self.mid is None or self.mid <= 0.0 or not self.mids_60:
            return 0.0
        cutoff = now_s - win_s
        prev_px: float | None = None
        for ts, px in self.mids_60:
            if ts <= cutoff:
                prev_px = px
            else:
                break
        if prev_px is None or prev_px <= 0.0:
            return 0.0
        return 1e4 * math.log(self.mid / prev_px)

    def vol_60s_bps(self, now_s: float) -> float:
        cutoff = now_s - 60.0
        pts = [px for ts, px in self.mids_60 if ts > cutoff]
        if len(pts) < 3:
            return 0.0
        sq_sum = 0.0
        for i in range(1, len(pts)):
            r = 1e4 * math.log(pts[i] / pts[i - 1])
            sq_sum += r * r
        return math.sqrt(sq_sum / (len(pts) - 1))


def _iter_external_events_sorted(
    external_dirs: Sequence[Path],
    coin: str,
    okx_mult: float,
    *,
    reorder_buffer: int = 512,
) -> Iterator[tuple[float, int, str, str, str, dict[str, Any]]]:
    """Stream external events for coin + USDCUSDT sorted by rx_ts using bounded O(1) RAM."""
    coin_up = coin.strip().upper()
    coin_needle = f'"{coin_up}"'
    fx_needle = '"USDCUSDT"'
    heap: list[tuple[float, int, str, str, str, dict[str, Any]]] = []
    seq = 0

    for seg_dir in external_dirs:
        ev_path = seg_dir / "events.jsonl.gz"
        if not ev_path.exists():
            continue
        with gzip.open(ev_path, "rt", encoding="utf-8") as fh:
            for line in fh:
                if coin_needle not in line and fx_needle not in line:
                    continue
                rec = json.loads(line)
                sym = str(rec.get("symbol") or "").upper()
                if sym != coin_up and sym != "USDCUSDT":
                    continue
                rx_ms = rec.get("received_at_ms")
                if rx_ms is None:
                    continue
                venue = str(rec.get("venue") or "")
                channel = str(rec.get("channel") or "")
                data = rec.get("data") or {}
                # Convert OKX contract counts to base units in-place on lightweight copy
                if venue == "okx" and okx_mult != 1.0:
                    if channel in ("bbo-tbt", "books5"):
                        data = {
                            "bids": [(float(p), float(s) * okx_mult) for p, s in (data.get("bids") or ())],
                            "asks": [(float(p), float(s) * okx_mult) for p, s in (data.get("asks") or ())],
                        }
                    elif channel == "trades":
                        data = {
                            "px": float(data["px"]),
                            "sz": float(data["sz"]) * okx_mult,
                            "side": data.get("side"),
                            "aggressor_side": data.get("aggressor_side"),
                        }
                seq += 1
                item = (float(rx_ms) / 1000.0, seq, venue, channel, sym, data)
                if len(heap) < reorder_buffer:
                    heapq.heappush(heap, item)
                else:
                    yield heapq.heappushpop(heap, item)

    while heap:
        yield heapq.heappop(heap)


# ---------------------------------------------------------------------------
# Day dataset extraction (features + target venue-time labels)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class P1DayDataset:
    utc_day: str
    target: str
    coin: str
    grid_ts: tuple[float, ...]
    x_ext: tuple[tuple[float, ...], ...]
    x_local: tuple[tuple[float, ...], ...]
    y_catchup_bp: tuple[float, ...]
    y_fwd_5s_bp: tuple[float, ...]
    y_fwd_30s_bp: tuple[float, ...]
    y_bid_fill: tuple[int, ...]
    y_bid_toxic: tuple[int, ...]
    y_bid_edge: tuple[float, ...]
    y_ask_fill: tuple[int, ...]
    y_ask_toxic: tuple[int, ...]
    y_ask_edge: tuple[float, ...]
    label_valid: tuple[bool, ...]
    external_healthy: tuple[bool, ...]
    fx_stale: tuple[bool, ...]
    local_vol_60s_bps: tuple[float, ...]
    usable_pct: float
    clock_uncertainty_s: float
    median_mid: float
    inferred_price_tick: float
    discovery_full_spread_5k_bps: float
    is_weekend: bool
    realized_vol_day_bps: float
    books: tuple[BacktestBook, ...]
    trades: tuple[Backtrade, ...]
    funding: tuple[dict[str, float], ...]


def _latest_at_or_before(ts_list: Sequence[float], val_list: Sequence[float], target_ts: float) -> float | None:
    idx = bisect_right(ts_list, target_ts) - 1
    if idx < 0:
        return None
    return val_list[idx]


def extract_day_dataset(
    segments: DaySegmentPaths,
    *,
    base_half_spread_bps: float = 2.5,
    decision_interval_s: float = 1.0,
    action_delay_s: float = 0.0,
    quote_window_s: float = 5.0,
    horizon_fv_s: float = 5.0,
    horizon_r5_s: float = 30.0,
    max_leader_divergence_bp: float = 15.0,
    maker_fee_bp: float | None = None,
    retain_lob: bool = True,
) -> P1DayDataset:
    """Extract strictly causal rx_ts features and venue_ts labels for one UTC day."""
    if decision_interval_s <= 0.0:
        raise ValueError("decision_interval_s must be > 0")

    fee_bp = (
        float(maker_fee_bp)
        if maker_fee_bp is not None
        else (0.0 if segments.target == "lighter" else 1.5)
    )
    day_bounds = _day_bounds_epoch_s(segments.utc_day)
    lob = load_target_day_lob(
        segments.target_dirs,
        segments.target,
        segments.coin,
        day_bounds_s=day_bounds,
    )
    funding = load_funding_rows(segments.target_dirs, segments.coin)
    okx_mult = load_okx_contract_multiplier(segments.external_dirs, segments.coin)
    clock_u = load_clock_uncertainty_s(segments.external_dirs) + load_clock_uncertainty_s(
        segments.target_dirs
    )

    if not lob.books:
        return P1DayDataset(
            utc_day=segments.utc_day,
            target=segments.target,
            coin=segments.coin,
            grid_ts=(),
            x_ext=(),
            x_local=(),
            y_catchup_bp=(),
            y_fwd_5s_bp=(),
            y_fwd_30s_bp=(),
            y_bid_fill=(),
            y_bid_toxic=(),
            y_bid_edge=(),
            y_ask_fill=(),
            y_ask_toxic=(),
            y_ask_edge=(),
            label_valid=(),
            external_healthy=(),
            fx_stale=(),
            local_vol_60s_bps=(),
            usable_pct=0.0,
            clock_uncertainty_s=clock_u,
            median_mid=0.0,
            inferred_price_tick=0.01,
            discovery_full_spread_5k_bps=0.0,
            is_weekend=_is_weekend_day(segments.utc_day),
            realized_vol_day_bps=0.0,
            books=(),
            trades=(),
            funding=funding,
        )

    books = lob.books
    trades = lob.trades

    t_start = math.ceil(books[0].rx_ts if books[0].rx_ts is not None else books[0].ts)
    t_end = math.floor(books[-1].rx_ts if books[-1].rx_ts is not None else books[-1].ts)
    n_ticks = max(1, int((t_end - t_start) // decision_interval_s) + 1)
    grid_ts = [float(t_start) + i * decision_interval_s for i in range(n_ticks)]

    # Prepare target trades sorted by rx_ts for causal local trade flow features.
    target_trades_rx = sorted(trades, key=lambda tr: tr.rx_ts if tr.rx_ts is not None else tr.ts)

    # Streaming state
    tgt_state = _VenueFlowState()
    okx_state = _VenueFlowState()
    bin_state = _VenueFlowState()
    okx_disloc = DislocationTracker(tau_s=1800.0)
    bin_disloc = DislocationTracker(tau_s=1800.0)

    fx_mid: float | None = None
    fx_rx_s: float | None = None

    ext_iter = _iter_external_events_sorted(segments.external_dirs, segments.coin, okx_mult)
    ext_next = next(ext_iter, None)

    b_idx = 0
    n_books = len(books)
    tr_idx = 0
    n_trades_rx = len(target_trades_rx)

    l2_rx = lob.l2_rx_times
    bbo_rx = lob.bbo_rx_times

    x_local_rows: list[tuple[float, ...]] = []
    x_ext_rows: list[tuple[float, ...]] = []
    seen_mids: list[float] = []
    ext_healthy_flags: list[bool] = []
    fx_stale_flags: list[bool] = []
    vol_60s_list: list[float] = []
    usable_count = 0

    for t in grid_ts:
        # 1. Advance target books up to rx_ts <= t
        while b_idx < n_books:
            bk = books[b_idx]
            bk_rx = bk.rx_ts if bk.rx_ts is not None else bk.ts
            if bk_rx > t:
                break
            tgt_state.on_l1(bk_rx, bk.bids[0][0], bk.bids[0][1], bk.asks[0][0], bk.asks[0][1])
            tgt_state.on_l5(bk_rx, bk.bids, bk.asks)
            b_idx += 1

        # 2. Advance target trades up to rx_ts <= t
        while tr_idx < n_trades_rx:
            tr = target_trades_rx[tr_idx]
            tr_rx = tr.rx_ts if tr.rx_ts is not None else tr.ts
            if tr_rx > t:
                break
            tgt_state.on_trade(tr_rx, 1 if tr.side == "buy" else -1, tr.price, tr.size)
            tr_idx += 1

        # 3. Advance external events up to rx_ts <= t
        while ext_next is not None and ext_next[0] <= t:
            rx_s, _, venue, channel, sym, data = ext_next
            if sym == "USDCUSDT" and channel == "bookTicker":
                bids = data.get("bids") or ()
                asks = data.get("asks") or ()
                if bids and asks:
                    bp, ap = float(bids[0][0]), float(asks[0][0])
                    if bp > 0.0 and ap > bp:
                        fx_mid = 0.5 * (bp + ap)
                        fx_rx_s = rx_s
            elif venue == "okx":
                if channel == "bbo-tbt":
                    bids = data.get("bids") or ()
                    asks = data.get("asks") or ()
                    if bids and asks:
                        okx_state.on_l1(
                            rx_s, float(bids[0][0]), float(bids[0][1]),
                            float(asks[0][0]), float(asks[0][1]),
                        )
                elif channel == "books5":
                    bids = tuple((float(p), float(s)) for p, s in (data.get("bids") or ()))
                    asks = tuple((float(p), float(s)) for p, s in (data.get("asks") or ()))
                    okx_state.on_l5(rx_s, bids, asks)
                elif channel == "trades":
                    raw_side = str(data.get("side") or "")
                    sign = 1 if raw_side == "B" else -1
                    okx_state.on_trade(rx_s, sign, float(data["px"]), float(data["sz"]))
            elif venue == "binance_usdm":
                if channel == "bookTicker":
                    bids = data.get("bids") or ()
                    asks = data.get("asks") or ()
                    if bids and asks:
                        bin_state.on_l1(
                            rx_s, float(bids[0][0]), float(bids[0][1]),
                            float(asks[0][0]), float(asks[0][1]),
                        )
                elif channel == "depth5":
                    bids = tuple((float(p), float(s)) for p, s in (data.get("bids") or ()))
                    asks = tuple((float(p), float(s)) for p, s in (data.get("asks") or ()))
                    bin_state.on_l5(rx_s, bids, asks)
                elif channel == "aggTrade":
                    raw_side = str(data.get("side") or "")
                    sign = 1 if raw_side == "B" else -1
                    bin_state.on_trade(rx_s, sign, float(data["px"]), float(data["sz"]))
            ext_next = next(ext_iter, None)

        tgt_state.record_grid_mid(t)
        okx_state.record_grid_mid(t)
        bin_state.record_grid_mid(t)

        # 4. Frozen change-only-aware per-channel freshness evaluation at local time t
        okx_fresh = okx_state.last_l1_rx_s is not None and (
            (t - okx_state.last_l1_rx_s) <= FROZEN_FRESHNESS_S["okx:bbo-tbt"]
            or (
                okx_state.last_l5_rx_s is not None
                and (t - okx_state.last_l5_rx_s) <= FROZEN_FRESHNESS_S["okx:books5"]
            )
        )
        bin_fresh = (
            bin_state.last_l1_rx_s is not None
            and (t - bin_state.last_l1_rx_s) <= FROZEN_FRESHNESS_S["binance_usdm:bookTicker"]
        )
        if segments.target == "lighter":
            l2_idx = bisect_right(l2_rx, t) - 1
            tgt_fresh = l2_idx >= 0 and (t - l2_rx[l2_idx]) <= FROZEN_FRESHNESS_S["lighter:l2Book"]
        else:
            l2_idx = bisect_right(l2_rx, t) - 1
            bbo_idx = bisect_right(bbo_rx, t) - 1
            l2_age = (t - l2_rx[l2_idx]) if l2_idx >= 0 else math.inf
            bbo_age = (t - bbo_rx[bbo_idx]) if bbo_idx >= 0 else math.inf
            tgt_fresh = (
                l2_idx >= 0
                and l2_age <= FROZEN_FRESHNESS_S["hl:l2Book"]
                and bbo_idx >= 0
                and (
                    bbo_age <= FROZEN_FRESHNESS_S["hl:bbo"]
                    or l2_age <= FROZEN_FRESHNESS_S["hl:l2Book_heartbeat"]
                )
            )

        if okx_fresh and bin_fresh and tgt_fresh:
            usable_count += 1

        # 5. Dislocation tracker with FX freshness & returns-only fallback
        fx_age = (t - fx_rx_s) if fx_rx_s is not None else None
        max_fx_age = FROZEN_FRESHNESS_S["binance_spot:bookTicker"]
        okx_d_val = 0.0
        bin_d_val = 0.0
        is_fx_stale = fx_mid is None or fx_age is None or fx_age > max_fx_age

        if tgt_state.mid is not None and okx_state.mid is not None:
            r_okx = okx_disloc.update(
                ts_s=t,
                leader_mid_usdt=okx_state.mid,
                target_mid_usdc=tgt_state.mid,
                usdcusdt_mid=fx_mid,
                fx_age_s=fx_age,
                max_fx_age_s=max_fx_age,
            )
            is_fx_stale = is_fx_stale or r_okx.fx_stale
            okx_d_val = float(r_okx.dislocation_bp or 0.0)
        if tgt_state.mid is not None and bin_state.mid is not None:
            r_bin = bin_disloc.update(
                ts_s=t,
                leader_mid_usdt=bin_state.mid,
                target_mid_usdc=tgt_state.mid,
                usdcusdt_mid=fx_mid,
                fx_age_s=fx_age,
                max_fx_age_s=max_fx_age,
            )
            is_fx_stale = is_fx_stale or r_bin.fx_stale
            bin_d_val = float(r_bin.dislocation_bp or 0.0)

        leaders_ok = (
            True
            if is_fx_stale
            else leaders_agree((okx_d_val, bin_d_val), max_leader_divergence_bp)
        )
        ext_healthy = okx_fresh and bin_fresh and tgt_fresh and leaders_ok

        vol_60s = tgt_state.vol_60s_bps(t)
        seen_mid = tgt_state.mid if tgt_state.mid is not None else lob.median_mid

        x_loc = (
            tgt_state.spread_bps,
            tgt_state.mp_disp_bps,
            tgt_state.depth_imb_5,
            tgt_state.norm_ofi(t, 0.5),
            tgt_state.norm_ofi(t, 2.0),
            tgt_state.norm_ofi(t, 10.0),
            tgt_state.ret_bps(t, 2.0),
            tgt_state.ret_bps(t, 10.0),
            vol_60s,
            _signed_log1p(tgt_state.trd_2.sum_at(t)),
        )
        x_ext = x_loc + (
            0.0 if is_fx_stale else okx_d_val,
            0.0 if is_fx_stale else bin_d_val,
            0.0 if is_fx_stale else 1.0,
            okx_state.mp_disp_bps,
            bin_state.mp_disp_bps,
            okx_state.depth_imb_5,
            bin_state.depth_imb_5,
            okx_state.norm_ofi(t, 0.5),
            okx_state.norm_ofi(t, 2.0),
            okx_state.norm_ofi(t, 10.0),
            bin_state.norm_ofi(t, 0.5),
            bin_state.norm_ofi(t, 2.0),
            bin_state.norm_ofi(t, 10.0),
            _signed_log1p(okx_state.trd_2.sum_at(t)),
            _signed_log1p(okx_state.trd_10.sum_at(t)),
            _signed_log1p(bin_state.trd_2.sum_at(t)),
            _signed_log1p(bin_state.trd_10.sum_at(t)),
            okx_state.ret_bps(t, 0.5),
            okx_state.ret_bps(t, 2.0),
            okx_state.ret_bps(t, 10.0),
            bin_state.ret_bps(t, 0.5),
            bin_state.ret_bps(t, 2.0),
            bin_state.ret_bps(t, 10.0),
        )

        x_local_rows.append(x_loc)
        x_ext_rows.append(x_ext)
        seen_mids.append(seen_mid)
        ext_healthy_flags.append(ext_healthy)
        fx_stale_flags.append(is_fx_stale)
        vol_60s_list.append(vol_60s)

    # 6. Compute venue-time target labels (catch-up, 5s fwd, 30s fwd, bid/ask fill + 30s edge)
    books_venue_sorted = sorted(books, key=lambda b: b.venue_ts if b.venue_ts is not None else b.ts)
    v_ts = [b.venue_ts if b.venue_ts is not None else b.ts for b in books_venue_sorted]
    v_mid = [b.mid for b in books_venue_sorted]
    max_v_ts = v_ts[-1]

    trades_venue_ts = [tr.venue_ts if tr.venue_ts is not None else tr.ts for tr in trades]

    y_catchup: list[float] = []
    y_fwd_5s: list[float] = []
    y_fwd_30s: list[float] = []
    y_bid_fill: list[int] = []
    y_bid_toxic: list[int] = []
    y_bid_edge: list[float] = []
    y_ask_fill: list[int] = []
    y_ask_toxic: list[int] = []
    y_ask_edge: list[float] = []
    label_valid: list[bool] = []

    hs_frac = base_half_spread_bps / 1e4
    for i, t in enumerate(grid_ts):
        m_seen = seen_mids[i]
        t_act = t + action_delay_s
        t_fv = t_act + horizon_fv_s
        t_30 = t_act + horizon_r5_s

        m_act = _latest_at_or_before(v_ts, v_mid, t_act)
        m_fv = _latest_at_or_before(v_ts, v_mid, t_fv) if t_fv <= max_v_ts else None
        m_30 = _latest_at_or_before(v_ts, v_mid, t_30) if t_30 <= max_v_ts else None

        if m_seen <= 0.0 or m_act is None or m_fv is None or m_30 is None:
            y_catchup.append(0.0)
            y_fwd_5s.append(0.0)
            y_fwd_30s.append(0.0)
            y_bid_fill.append(0)
            y_bid_toxic.append(0)
            y_bid_edge.append(0.0)
            y_ask_fill.append(0)
            y_ask_toxic.append(0)
            y_ask_edge.append(0.0)
            label_valid.append(False)
            continue

        y_catchup.append(1e4 * math.log(m_act / m_seen))
        y_fwd_5s.append(1e4 * math.log(m_fv / m_act))
        y_fwd_30s.append(1e4 * math.log(m_30 / m_act))

        # Candidate bid/ask fills inside (t_act, t_act + quote_window_s]
        bid_px = m_seen * (1.0 - hs_frac)
        ask_px = m_seen * (1.0 + hs_frac)
        tr_lo = bisect_right(trades_venue_ts, t_act)
        tr_hi = bisect_right(trades_venue_ts, t_act + quote_window_s)

        bid_filled = 0
        bid_tox = 0
        bid_e = 0.0
        ask_filled = 0
        ask_tox = 0
        ask_e = 0.0

        for j in range(tr_lo, tr_hi):
            tr = trades[j]
            tr_t = trades_venue_ts[j]
            if not bid_filled and tr.side == "sell" and tr.price < bid_px:
                post_m = _latest_at_or_before(v_ts, v_mid, tr_t + horizon_r5_s) if (tr_t + horizon_r5_s) <= max_v_ts else None
                pre_m = _latest_at_or_before(v_ts, v_mid, tr_t) or m_act
                if post_m is not None:
                    lbl = compute_fill_edge("bid", bid_px, pre_m, post_m, maker_fee_bp=fee_bp)
                    bid_filled = 1
                    bid_tox = 1 if lbl.toxic else 0
                    bid_e = lbl.edge_bp
            if not ask_filled and tr.side == "buy" and tr.price > ask_px:
                post_m = _latest_at_or_before(v_ts, v_mid, tr_t + horizon_r5_s) if (tr_t + horizon_r5_s) <= max_v_ts else None
                pre_m = _latest_at_or_before(v_ts, v_mid, tr_t) or m_act
                if post_m is not None:
                    lbl = compute_fill_edge("ask", ask_px, pre_m, post_m, maker_fee_bp=fee_bp)
                    ask_filled = 1
                    ask_tox = 1 if lbl.toxic else 0
                    ask_e = lbl.edge_bp
            if bid_filled and ask_filled:
                break

        y_bid_fill.append(bid_filled)
        y_bid_toxic.append(bid_tox)
        y_bid_edge.append(bid_e)
        y_ask_fill.append(ask_filled)
        y_ask_toxic.append(ask_tox)
        y_ask_edge.append(ask_e)
        label_valid.append(True)

    usable_pct = 100.0 * usable_count / len(grid_ts) if grid_ts else 0.0
    day_rets = [
        1e4 * math.log(seen_mids[i] / seen_mids[i - 1])
        for i in range(1, len(seen_mids))
        if seen_mids[i] > 0.0 and seen_mids[i - 1] > 0.0
    ]
    realized_vol_day = (
        math.sqrt(sum(r * r for r in day_rets) / len(day_rets)) if day_rets else 0.0
    )

    return P1DayDataset(
        utc_day=segments.utc_day,
        target=segments.target,
        coin=segments.coin,
        grid_ts=tuple(grid_ts),
        x_ext=tuple(x_ext_rows),
        x_local=tuple(x_local_rows),
        y_catchup_bp=tuple(y_catchup),
        y_fwd_5s_bp=tuple(y_fwd_5s),
        y_fwd_30s_bp=tuple(y_fwd_30s),
        y_bid_fill=tuple(y_bid_fill),
        y_bid_toxic=tuple(y_bid_toxic),
        y_bid_edge=tuple(y_bid_edge),
        y_ask_fill=tuple(y_ask_fill),
        y_ask_toxic=tuple(y_ask_toxic),
        y_ask_edge=tuple(y_ask_edge),
        label_valid=tuple(label_valid),
        external_healthy=tuple(ext_healthy_flags),
        fx_stale=tuple(fx_stale_flags),
        local_vol_60s_bps=tuple(vol_60s_list),
        usable_pct=usable_pct,
        clock_uncertainty_s=clock_u,
        median_mid=lob.median_mid,
        inferred_price_tick=lob.inferred_price_tick,
        discovery_full_spread_5k_bps=lob.discovery_full_spread_5k_bps,
        is_weekend=_is_weekend_day(segments.utc_day),
        realized_vol_day_bps=realized_vol_day,
        books=books if retain_lob else (),
        trades=trades if retain_lob else (),
        funding=funding,
    )


# ---------------------------------------------------------------------------
# Config builder, model fitting, scoring, and end-to-end pipeline
# ---------------------------------------------------------------------------


def build_p1_pair_config(
    target: str,
    coin: str,
    *,
    median_mid: float,
    base_half_spread_bps: float,
    price_tick: float | None = None,
    place_latency_s: float = 0.0,
    cancel_latency_s: float = 0.0,
    quote_notional_usd: float = 100.0,
    max_quotes_inventory: int = 5,
    leverage: int = 4,
) -> PerpPairConfig:
    """Build §4 P1 replay PerpPairConfig for Lighter Standard or Hyperliquid."""
    target_norm = target.strip().lower()
    if target_norm not in VALID_TARGETS:
        raise ValueError(f"Unknown target {target!r}")
    if not (math.isfinite(median_mid) and median_mid > 0.0):
        raise ValueError(f"median_mid must be positive, got {median_mid!r}")
    exchange = "lighter" if target_norm == "lighter" else "hyperliquid"
    maker_fee = 0.0 if target_norm == "lighter" else 1.5
    taker_fee = 0.0 if target_norm == "lighter" else 4.5
    quote_size = quote_notional_usd / median_mid
    max_pos = quote_size * float(max_quotes_inventory)
    return PerpPairConfig(
        coin=coin.strip().upper(),
        exchange=exchange,
        pricing_model="fixed",
        fixed_half_spread_bps=float(base_half_spread_bps),
        maker_fee_bps=maker_fee,
        taker_fee_bps=taker_fee,
        min_edge_bps=0.0,
        quote_post_only_buffer_bps=1.0,
        quote_reprice_bps=2.0,
        quote_size=quote_size,
        leverage=leverage,
        place_latency_s=float(place_latency_s),
        cancel_latency_s=float(cancel_latency_s),
        close_slippage_bps=2.0,
        price_tick=price_tick,
        caps=Caps(max_position=max_pos, critical_position=2.0 * max_pos),
        risk=RiskConfig(max_drawdown_pct=1.0),
    )


def _fit_safe_logistic(X: Sequence[Sequence[float]], y: Sequence[int], l2: float) -> LogisticModel:
    if not X:
        return LogisticModel(intercept=0.0, coef=[], l2=l2)
    p = len(X[0])
    pos = sum(y)
    if pos == 0:
        return LogisticModel(intercept=-8.0, coef=[0.0] * p, l2=l2)
    if pos == len(y):
        return LogisticModel(intercept=8.0, coef=[0.0] * p, l2=l2)
    return LogisticModel.fit(X, y, l2=l2)


def _fit_safe_ridge(X: Sequence[Sequence[float]], y: Sequence[float], l2: float) -> RidgeModel:
    if not X:
        return RidgeModel(intercept=0.0, coef=[], l2=l2)
    if len(X) < 3:
        return RidgeModel(intercept=statistics.fmean(y), coef=[0.0] * len(X[0]), l2=l2)
    return RidgeModel.fit(X, y, l2=l2)


def _fit_toxicity_model(
    X_all: Sequence[Sequence[float]],
    y_fill: Sequence[int],
    y_toxic: Sequence[int],
    y_edge: Sequence[float],
    l2: float,
) -> ToxicityRiskModel:
    fill_model = _fit_safe_logistic(X_all, y_fill, l2=l2)
    filled_idx = [i for i, f in enumerate(y_fill) if f == 1]
    if len(filled_idx) >= 5:
        x_f = [X_all[i] for i in filled_idx]
        t_f = [y_toxic[i] for i in filled_idx]
        e_f = [y_edge[i] for i in filled_idx]
    else:
        x_f, t_f, e_f = X_all, y_toxic, y_edge
    toxic_model = _fit_safe_logistic(x_f, t_f, l2=l2)
    edge_model = _fit_safe_ridge(x_f, e_f, l2=l2)
    return ToxicityRiskModel(fill_model=fill_model, toxic_model=toxic_model, edge_model=edge_model)


@dataclass(frozen=True)
class FittedP1Models:
    ext_fv: FairValueForecast
    loc_fv: FairValueForecast
    ext_r5_30s: RidgeModel
    loc_r5_30s: RidgeModel
    ext_bid_tox: ToxicityRiskModel
    ext_ask_tox: ToxicityRiskModel
    loc_bid_tox: ToxicityRiskModel
    loc_ask_tox: ToxicityRiskModel
    local_max_vol_60s_bps: float
    n_train_rows: int


def fit_p1_models(
    train_datasets: Sequence[P1DayDataset],
    *,
    split_ts: float | None = None,
    l2: float = 10.0,
    action_delay_s: float = 0.0,
    quote_lifetime_s: float = 5.0,
    horizon_s: float = 30.0,
) -> FittedP1Models:
    """Fit external and local §3 Ridge + ToxicityRiskModel strictly on purged training rows."""
    ts_all: list[float] = []
    x_ext: list[tuple[float, ...]] = []
    x_loc: list[tuple[float, ...]] = []
    y_cu: list[float] = []
    y_5: list[float] = []
    y_30: list[float] = []
    bf: list[int] = []
    bt: list[int] = []
    be: list[float] = []
    af: list[int] = []
    at: list[int] = []
    ae: list[float] = []
    vols: list[float] = []

    for ds in train_datasets:
        for i, valid in enumerate(ds.label_valid):
            if not valid:
                continue
            ts_all.append(ds.grid_ts[i])
            x_ext.append(ds.x_ext[i])
            x_loc.append(ds.x_local[i])
            y_cu.append(ds.y_catchup_bp[i])
            y_5.append(ds.y_fwd_5s_bp[i])
            y_30.append(ds.y_fwd_30s_bp[i])
            bf.append(ds.y_bid_fill[i])
            bt.append(ds.y_bid_toxic[i])
            be.append(ds.y_bid_edge[i])
            af.append(ds.y_ask_fill[i])
            at.append(ds.y_ask_toxic[i])
            ae.append(ds.y_ask_edge[i])
            vols.append(ds.local_vol_60s_bps[i])

    if not ts_all:
        raise ValueError("No valid training rows available to fit P1 models")

    if split_ts is not None:
        keep_idx, _ = purge_crossing_labels(
            ts_all,
            split_ts=split_ts,
            horizon_s=horizon_s,
            action_delay_s=action_delay_s,
            quote_lifetime_s=quote_lifetime_s,
        )
        if not keep_idx:
            keep_idx = list(range(len(ts_all)))
    else:
        keep_idx = list(range(len(ts_all)))

    xe = [x_ext[i] for i in keep_idx]
    xl = [x_loc[i] for i in keep_idx]
    yc = [y_cu[i] for i in keep_idx]
    y5 = [y_5[i] for i in keep_idx]
    y30 = [y_30[i] for i in keep_idx]

    ext_fv = FairValueForecast(
        catchup_model=_fit_safe_ridge(xe, yc, l2=l2),
        forward_model=_fit_safe_ridge(xe, y5, l2=l2),
    )
    loc_fv = FairValueForecast(
        catchup_model=_fit_safe_ridge(xl, yc, l2=l2),
        forward_model=_fit_safe_ridge(xl, y5, l2=l2),
    )
    ext_r5 = _fit_safe_ridge(xe, y30, l2=l2)
    loc_r5 = _fit_safe_ridge(xl, y30, l2=l2)

    ext_bid = _fit_toxicity_model(
        xe, [bf[i] for i in keep_idx], [bt[i] for i in keep_idx], [be[i] for i in keep_idx], l2=l2
    )
    ext_ask = _fit_toxicity_model(
        xe, [af[i] for i in keep_idx], [at[i] for i in keep_idx], [ae[i] for i in keep_idx], l2=l2
    )
    loc_bid = _fit_toxicity_model(
        xl, [bf[i] for i in keep_idx], [bt[i] for i in keep_idx], [be[i] for i in keep_idx], l2=l2
    )
    loc_ask = _fit_toxicity_model(
        xl, [af[i] for i in keep_idx], [at[i] for i in keep_idx], [ae[i] for i in keep_idx], l2=l2
    )

    sorted_vols = sorted(vols[i] for i in keep_idx)
    p95_vol = sorted_vols[min(len(sorted_vols) - 1, int(0.95 * len(sorted_vols)))] if sorted_vols else 1e6

    return FittedP1Models(
        ext_fv=ext_fv,
        loc_fv=loc_fv,
        ext_r5_30s=ext_r5,
        loc_r5_30s=loc_r5,
        ext_bid_tox=ext_bid,
        ext_ask_tox=ext_ask,
        loc_bid_tox=loc_bid,
        loc_ask_tox=loc_ask,
        local_max_vol_60s_bps=max(p95_vol, 1.0),
        n_train_rows=len(keep_idx),
    )


def score_day_signals(
    dataset: P1DayDataset,
    models: FittedP1Models,
) -> list[ExternalSignalPoint]:
    """Score one day's feature rows into ExternalSignalPoint records for ArmPolicyStrategy."""
    out: list[ExternalSignalPoint] = []
    for i, ts in enumerate(dataset.grid_ts):
        xe = dataset.x_ext[i]
        xl = dataset.x_local[i]
        eb = models.ext_bid_tox.score_side(xe)
        ea = models.ext_ask_tox.score_side(xe)
        lb = models.loc_bid_tox.score_side(xl)
        la = models.loc_ask_tox.score_side(xl)
        out.append(
            ExternalSignalPoint(
                rx_ts=ts,
                predicted_total_bp=models.ext_fv.predict_total_bp(xe),
                bid_score_bp=eb.expected_edge_bp,
                ask_score_bp=ea.expected_edge_bp,
                bid_remaining_edge_bp=eb.expected_edge_given_fill_bp,
                ask_remaining_edge_bp=ea.expected_edge_given_fill_bp,
                external_healthy=dataset.external_healthy[i],
                local_vol_60s_bps=dataset.local_vol_60s_bps[i],
                local_bid_score_bp=lb.expected_edge_bp,
                local_ask_score_bp=la.expected_edge_bp,
                local_predicted_total_bp=models.loc_fv.predict_total_bp(xl),
                local_bid_remaining_edge_bp=lb.expected_edge_given_fill_bp,
                local_ask_remaining_edge_bp=la.expected_edge_given_fill_bp,
            )
        )
    return out


def _to_day_arm_result(
    ds: P1DayDataset,
    res: ArmReplayResult,
    wall_s: float,
    *,
    is_high_vol: bool,
) -> DayArmResult:
    return DayArmResult(
        utc_day=ds.utc_day,
        target=ds.target,
        coin=ds.coin,
        arm=res.arm,
        net_pnl_usd=res.net_pnl,
        gross_notional_usd=res.gross_notional,
        spread_capture_usd=res.spread_capture,
        markout_pnl_usd=res.markout_pnl,
        fee_pnl_usd=res.fee_pnl,
        funding_pnl_usd=res.funding_pnl,
        n_maker_fills=res.n_fills,
        max_drawdown=res.max_drawdown,
        peak_initial_margin_fraction=res.peak_initial_margin_fraction,
        wall_seconds=wall_s,
        resting_union_seconds=res.uptime_union * wall_s,
        bid_resting_seconds=res.uptime_bid * wall_s,
        ask_resting_seconds=res.uptime_ask * wall_s,
        two_sided_seconds=res.uptime_two_sided * wall_s,
        inventory_hours=res.inventory_hours,
        is_weekend=ds.is_weekend,
        is_high_vol=is_high_vol,
        valid=(wall_s > 0.0),
    )


def _quantile_threshold_grid(
    signal_lists: Sequence[Sequence[ExternalSignalPoint]],
    *,
    is_local: bool,
    target_uptime: float = 0.10,
    local_max_vol_60s_bps: float | None = None,
) -> tuple[float, ...]:
    """Build a compact sorted 5-point score bracket around the empirical (1 - target_uptime) quantile."""
    scores: list[float] = []
    for sigs in signal_lists:
        for s in sigs:
            if is_local:
                if local_max_vol_60s_bps is not None and s.local_vol_60s_bps > local_max_vol_60s_bps:
                    continue
                sc = min(s.local_bid_score_bp, s.local_ask_score_bp)
            else:
                if not s.external_healthy:
                    continue
                sc = min(s.bid_score_bp, s.ask_score_bp)
            if math.isfinite(sc):
                scores.append(sc)
    if not scores:
        return (-15.0, -5.0, 0.0, 5.0, 15.0)
    scores.sort()
    n = len(scores)

    def _q(frac: float) -> float:
        clamped = min(max(frac, 0.0), 1.0)
        pos = clamped * (n - 1)
        lo = math.floor(pos)
        hi = math.ceil(pos)
        if lo == hi:
            return float(scores[lo])
        return float(scores[lo] + (pos - lo) * (scores[hi] - scores[lo]))

    # Active fraction roughly corresponds to top target_uptime of healthy scores,
    # accounting for risk stops/reentry by bracketing [3.0x .. 0.25x] of target_uptime.
    u = min(max(float(target_uptime), 0.01), 0.95)
    raw = [
        _q(max(0.0, 1.0 - 3.0 * u)),
        _q(max(0.0, 1.0 - 1.6 * u)),
        _q(max(0.0, 1.0 - 1.0 * u)),
        _q(min(1.0, 1.0 - 0.55 * u)),
        _q(min(1.0, 1.0 - 0.20 * u)),
    ]
    # Deduplicate near-identical points while keeping at least 3 distinct values if possible.
    uniq: list[float] = []
    for v in sorted(raw):
        if not uniq or abs(v - uniq[-1]) > 1e-9:
            uniq.append(v)
    if len(uniq) < 3:
        center = uniq[0]
        uniq = [center - 2.0, center - 0.5, center, center + 0.5, center + 2.0]
    return tuple(uniq)


def _interpolate_threshold_for_uptime(
    threshold_uptime_pairs: Sequence[tuple[float, float]],
    target_uptime: float,
) -> float:
    """Estimate threshold achieving target_uptime from (threshold, realized_uptime) samples."""
    if not threshold_uptime_pairs:
        return 0.0
    pts = sorted(((float(th), float(u)) for th, u in threshold_uptime_pairs), key=lambda x: x[0])
    if len(pts) == 1:
        return pts[0][0]
    # Look for a pair bracketing target_uptime (uptime generally decreases with threshold).
    for (th_a, u_a), (th_b, u_b) in zip(pts, pts[1:]):
        lo_u, hi_u = (u_a, u_b) if u_a <= u_b else (u_b, u_a)
        if lo_u <= target_uptime <= hi_u and abs(u_b - u_a) > 1e-12:
            frac = (target_uptime - u_a) / (u_b - u_a)
            return th_a + frac * (th_b - th_a)
    # Otherwise pick the closest evaluated threshold.
    best_th, _ = min(pts, key=lambda item: abs(item[1] - target_uptime))
    return best_th


def _interpolate_uptime_at_threshold(
    threshold_uptime_pairs: Sequence[tuple[float, float]],
    threshold: float,
) -> float:
    """Interpolate realized uptime at ``threshold`` from (threshold, uptime) samples."""
    if not threshold_uptime_pairs:
        return 0.0
    pts = sorted(((float(th), float(u)) for th, u in threshold_uptime_pairs), key=lambda x: x[0])
    if threshold <= pts[0][0]:
        return pts[0][1]
    if threshold >= pts[-1][0]:
        return pts[-1][1]
    for (th_a, u_a), (th_b, u_b) in zip(pts, pts[1:]):
        if th_a <= threshold <= th_b and abs(th_b - th_a) > 1e-12:
            frac = (threshold - th_a) / (th_b - th_a)
            return u_a + frac * (u_b - u_a)
    return pts[0][1]


def run_p1_pipeline(
    *,
    archive_root: Path,
    target: str,
    coin: str,
    train_days: Sequence[str],
    eval_days: Sequence[str],
    output_dir: Path,
    base_half_spread_bps: float = 2.5,
    arms: Sequence[str] = ("A", "B", "C_D", "C_E", "C_F", "D", "E", "F"),
    target_uptime: float = 0.10,
    decision_interval_s: float = 1.0,
    action_delay_s: float = 0.0,
    place_latency_s: float = 0.0,
    cancel_latency_s: float = 0.0,
    strict_trade_through: bool | None = None,
    run_stresses: bool = False,
    run_latency_sweep_flag: bool = False,
    bootstrap_reps: int = DEFAULT_BOOTSTRAP_REPS,
    bootstrap_seed: int = DEFAULT_BOOTSTRAP_SEED,
    monthly_opex_usd: float = 0.0,
    allow_holdout: bool = False,
    l2: float = 10.0,
) -> dict[str, Any]:
    """Run full real-tape P1 discovery/eval pipeline with bounded 1-day LOB memory."""
    import gc

    if not train_days or not eval_days:
        raise ValueError("Both train_days and eval_days must be non-empty")

    target_norm = target.strip().lower()
    coin_up = coin.strip().upper()
    strict_tt = (target_norm == "hl") if strict_trade_through is None else bool(strict_trade_through)

    # 1. Discover & enforce holdout seal guard up front (fail fast before heavy I/O)
    train_segs = [
        discover_day_segments(archive_root, d, target_norm, coin_up, allow_holdout=allow_holdout)
        for d in train_days
    ]
    eval_segs = [
        discover_day_segments(archive_root, d, target_norm, coin_up, allow_holdout=allow_holdout)
        for d in eval_days
    ]

    # 2. Extract compact training datasets (retain_lob=False -> ~15 MB/day instead of 10-30 GB/day)
    train_ds = [
        extract_day_dataset(
            seg,
            base_half_spread_bps=base_half_spread_bps,
            decision_interval_s=decision_interval_s,
            action_delay_s=action_delay_s,
            retain_lob=False,
        )
        for seg in train_segs
    ]

    valid_mids = [ds.median_mid for ds in train_ds if ds.median_mid > 0.0]
    if not valid_mids:
        raise ValueError("No non-empty target LOB data found in train_days")
    median_mid = statistics.median(valid_mids)
    price_tick = min(ds.inferred_price_tick for ds in train_ds if ds.grid_ts)
    disc_5k_spread = statistics.median(
        [ds.discovery_full_spread_5k_bps for ds in train_ds if ds.discovery_full_spread_5k_bps > 0.0] or [0.0]
    )
    high_vol_cut = statistics.median([ds.realized_vol_day_bps for ds in train_ds])

    cfg = build_p1_pair_config(
        target_norm,
        coin_up,
        median_mid=median_mid,
        base_half_spread_bps=base_half_spread_bps,
        price_tick=price_tick,
        place_latency_s=place_latency_s,
        cancel_latency_s=cancel_latency_s,
    )

    # 3. Fit models strictly on purged training rows (split_ts = first eval UTC day start)
    first_eval_ts = min(_day_bounds_epoch_s(seg.utc_day)[0] for seg in eval_segs)
    models = fit_p1_models(
        train_ds,
        split_ts=first_eval_ts,
        l2=l2,
        action_delay_s=action_delay_s,
    )

    # 4. Score training signals and build quantile-bracketed calibration grids
    train_sigs = [score_day_signals(ds, models) for ds in train_ds]
    ext_grid = _quantile_threshold_grid(train_sigs, is_local=False, target_uptime=target_uptime)
    c_arms_requested = tuple(a for a in ("C_D", "C_E", "C_F") if a in arms)
    loc_grid = (
        _quantile_threshold_grid(
            train_sigs,
            is_local=True,
            target_uptime=target_uptime,
            local_max_vol_60s_bps=models.local_max_vol_60s_bps,
        )
        if c_arms_requested
        else ()
    )

    # 5. Single-pass day-by-day LOB loading for training threshold calibration (<= 1 day LOB in RAM!)
    ext_rest_by_th: dict[float, float] = {th: 0.0 for th in ext_grid}
    ext_wall_total = 0.0
    c_rest_by_arm_th: dict[str, dict[float, float]] = {
        c_arm: {th: 0.0 for th in loc_grid} for c_arm in c_arms_requested
    }

    for seg, ds, sigs in zip(train_segs, train_ds, train_sigs):
        if not ds.grid_ts:
            continue
        lob = load_target_day_lob(
            seg.target_dirs,
            seg.target,
            seg.coin,
            day_bounds_s=_day_bounds_epoch_s(seg.utc_day),
        )
        if not lob.books:
            continue
        wall_s = max(ds.grid_ts[-1] - ds.grid_ts[0], decision_interval_s)
        ext_wall_total += wall_s
        for th in ext_grid:
            res = run_arm_replay(
                cfg,
                lob.books,
                lob.trades,
                ds.funding,
                "D",
                sigs,
                decision_interval_s=decision_interval_s,
                strict_trade_through=strict_tt,
                clock_uncertainty_s=ds.clock_uncertainty_s,
                entry_threshold_bp=th,
                local_max_vol_60s_bps=None,
                duration_s=wall_s,
            )
            ext_rest_by_th[th] += res.uptime_union * wall_s
        for c_arm in c_arms_requested:
            for th in loc_grid:
                res = run_arm_replay(
                    cfg,
                    lob.books,
                    lob.trades,
                    ds.funding,
                    c_arm,
                    sigs,
                    decision_interval_s=decision_interval_s,
                    strict_trade_through=strict_tt,
                    clock_uncertainty_s=ds.clock_uncertainty_s,
                    entry_threshold_bp=th,
                    local_max_vol_60s_bps=models.local_max_vol_60s_bps,
                    duration_s=wall_s,
                )
                c_rest_by_arm_th[c_arm][th] += res.uptime_union * wall_s
        del lob
        gc.collect()

    ext_pairs = [
        (th, (ext_rest_by_th[th] / ext_wall_total) if ext_wall_total > 0.0 else 0.0)
        for th in ext_grid
    ]
    ext_threshold = _interpolate_threshold_for_uptime(ext_pairs, target_uptime)
    # Realized D training uptime at ext_threshold (via interpolation on the same monotone curve)
    d_train_u = _interpolate_uptime_at_threshold(ext_pairs, ext_threshold)
    c_target_u = d_train_u if d_train_u > 0.0 else target_uptime
    c_thresholds: dict[str, float] = {}
    for c_arm in c_arms_requested:
        c_pairs = [
            (th, (c_rest_by_arm_th[c_arm][th] / ext_wall_total) if ext_wall_total > 0.0 else 0.0)
            for th in loc_grid
        ]
        c_thresholds[c_arm] = _interpolate_threshold_for_uptime(c_pairs, c_target_u)

    # Free training signals & feature arrays before streaming eval days
    train_day_names = [ds.utc_day for ds in train_ds]
    del train_sigs, train_ds
    gc.collect()

    # 6. Stream eval days ONE AT A TIME (extract -> R5 diag -> replay -> free LOB immediately)
    day_results_by_arm: dict[str, list[DayArmResult]] = {arm: [] for arm in arms}
    all_ledger_rows: list[DayArmResult] = []
    stress_maps_by_arm: dict[str, list[dict[str, ArmReplayResult]]] = {
        arm: [] for arm in CANDIDATE_ARMS if arm in arms
    }
    latency_totals_ms: dict[int, float] = {d: 0.0 for d in DEFAULT_LATENCY_SWEEP_MS}
    eval_y30: list[float] = []
    eval_p_ext: list[float] = []
    eval_p_loc: list[float] = []
    eval_day_names: list[str] = []
    eval_usable_pct: dict[str, float] = {}
    eval_clock_u: dict[str, float] = {}

    for day_idx, seg in enumerate(eval_segs):
        ds = extract_day_dataset(
            seg,
            base_half_spread_bps=base_half_spread_bps,
            decision_interval_s=decision_interval_s,
            action_delay_s=action_delay_s,
            retain_lob=True,
        )
        eval_day_names.append(ds.utc_day)
        eval_usable_pct[ds.utc_day] = ds.usable_pct
        eval_clock_u[ds.utc_day] = ds.clock_uncertainty_s

        for i, valid in enumerate(ds.label_valid):
            if not valid:
                continue
            eval_y30.append(ds.y_fwd_30s_bp[i])
            eval_p_ext.append(models.ext_r5_30s.predict_one(ds.x_ext[i]))
            eval_p_loc.append(models.loc_r5_30s.predict_one(ds.x_local[i]))

        sigs = score_day_signals(ds, models)
        wall_s = max(ds.grid_ts[-1] - ds.grid_ts[0], decision_interval_s) if ds.grid_ts else 0.0
        is_hv = ds.realized_vol_day_bps > high_vol_cut

        for arm in arms:
            th = c_thresholds.get(arm, ext_threshold)
            loc_vol_cap = models.local_max_vol_60s_bps if arm.startswith("C_") else None
            res = run_arm_replay(
                cfg,
                ds.books,
                ds.trades,
                ds.funding,
                arm,
                sigs,
                decision_interval_s=decision_interval_s,
                strict_trade_through=strict_tt,
                clock_uncertainty_s=ds.clock_uncertainty_s,
                entry_threshold_bp=th,
                local_max_vol_60s_bps=loc_vol_cap,
                random_target_uptime=target_uptime,
                random_seed=bootstrap_seed + day_idx,
                duration_s=wall_s,
            )
            row = _to_day_arm_result(ds, res, wall_s, is_high_vol=is_hv)
            day_results_by_arm[arm].append(row)
            all_ledger_rows.append(row)

            if run_stresses and arm in stress_maps_by_arm:
                s_map = run_economic_stresses(
                    cfg,
                    ds.books,
                    ds.trades,
                    ds.funding,
                    arm,
                    sigs,
                    discovery_full_spread_5k_bps=disc_5k_spread,
                    p95_place_latency_s=max(cfg.place_latency_s, 0.3),
                    p95_cancel_latency_s=max(cfg.cancel_latency_s, 0.3),
                    stress_clock_uncertainty_s=max(ds.clock_uncertainty_s, 0.01),
                    decision_interval_s=decision_interval_s,
                    strict_trade_through=strict_tt,
                    clock_uncertainty_s=ds.clock_uncertainty_s,
                    entry_threshold_bp=th,
                    duration_s=wall_s,
                )
                stress_maps_by_arm[arm].append(s_map)

        if run_latency_sweep_flag and ("F" in arms or "D" in arms):
            lat_arm = "F" if "F" in arms else "D"
            sweep = run_latency_sweep(
                cfg,
                ds.books,
                ds.trades,
                ds.funding,
                lat_arm,
                sigs,
                delays_ms=DEFAULT_LATENCY_SWEEP_MS,
                decision_interval_s=decision_interval_s,
                strict_trade_through=strict_tt,
                clock_uncertainty_s=ds.clock_uncertainty_s,
                entry_threshold_bp=ext_threshold,
                duration_s=wall_s,
            )
            for d_ms, s_res in sweep.items():
                latency_totals_ms[d_ms] += s_res.net_pnl

        del ds, sigs
        gc.collect()

    r5_r2_ext = r2_vs_zero(eval_y30, eval_p_ext) if eval_y30 else 0.0
    r5_r2_loc = r2_vs_zero(eval_y30, eval_p_loc) if eval_y30 else 0.0
    r5_inc_r2 = incremental_r2(eval_y30, eval_p_ext, eval_p_loc) if eval_y30 else 0.0
    r5_verdict = "supported" if (r5_r2_ext > 0.0 and r5_inc_r2 > 0.0) else "no_external_lead"

    # 7. Selection & Confirmation using frozen 8-pair Bonferroni alpha (0.05/8 = 0.00625)
    stresses_by_arm: dict[str, StressOutcomes | None] = {}
    for arm, maps in stress_maps_by_arm.items():
        if maps:
            stresses_by_arm[arm] = StressOutcomes(
                halved_fills_net_pnl=sum(m["halved_fills"].net_pnl for m in maps),
                doubled_adverse_markout_net_pnl=sum(m["doubled_adverse_markout"].net_pnl for m in maps),
                stressed_close_slippage_net_pnl=sum(m["stressed_close_slippage"].net_pnl for m in maps),
                pessimistic_queue_net_pnl=sum(m["pessimistic_queue"].net_pnl for m in maps),
                p95_latency_clock_net_pnl=sum(m["p95_latency_clock"].net_pnl for m in maps),
                combined_stress_net_pnl=sum(m["combined"].net_pnl for m in maps),
            )
        else:
            stresses_by_arm[arm] = None

    candidates: dict[str, CandidateResult] = {}
    for arm in CANDIDATE_ARMS:
        twin_arm = f"C_{arm}"
        if arm in day_results_by_arm and twin_arm in day_results_by_arm and stresses_by_arm.get(arm) is not None:
            candidates[arm] = CandidateResult(
                arm=arm,
                candidate_days=tuple(day_results_by_arm[arm]),
                twin_c_days=tuple(day_results_by_arm[twin_arm]),
                stresses=stresses_by_arm[arm],  # type: ignore[arg-type]
            )
    winning_arm = select_winning_arm(candidates) if candidates else None

    primary_arm = winning_arm or next((a for a in ("D", "E", "F") if a in day_results_by_arm), arms[0])
    primary_twin = f"C_{primary_arm}" if f"C_{primary_arm}" in day_results_by_arm else ("C_D" if "C_D" in day_results_by_arm else primary_arm)

    confirmation = evaluate_confirmation(
        day_results_by_arm[primary_arm],
        day_results_by_arm[primary_twin],
        stresses=stresses_by_arm.get(primary_arm),
        n_replicates=bootstrap_reps,
        seed=bootstrap_seed,
        alpha=P1_PAIR_ALPHA,
        monthly_opex_usd=monthly_opex_usd,
    )

    route_floor = (
        ROUTE_FLOORS_MS["lighter_standard"]
        if target_norm == "lighter"
        else ROUTE_FLOORS_MS["hl_api_non_tokyo"]
    )
    latency_summary = (
        summarize_latency_curve(latency_totals_ms, route_floor_ms=route_floor)
        if run_latency_sweep_flag
        else None
    )

    scorecard_md = render_scorecard_markdown(
        confirmation,
        r5_verdict=r5_verdict,
        winning_arm=winning_arm,
        latency=latency_summary,
        notes=(
            f"Panel: 8 target/coin pairs (alpha={P1_PAIR_ALPHA:.5f}). "
            f"Half-spread={base_half_spread_bps:.2f} bp, strict_trade_through={strict_tt}, "
            f"ext_threshold={ext_threshold:.4f} bp. Timing status: timing unresolved."
        ),
    )

    r5_diag = {
        "target": target_norm,
        "coin": coin_up,
        "n_train_rows": models.n_train_rows,
        "n_eval_rows": len(eval_y30),
        "r5_30s_r2_ext": r5_r2_ext,
        "r5_30s_r2_local": r5_r2_loc,
        "r5_30s_incremental_r2": r5_inc_r2,
        "r5_verdict": r5_verdict,
    }

    summary = {
        "target": target_norm,
        "coin": coin_up,
        "train_days": train_day_names,
        "eval_days": eval_day_names,
        "n_train_days": len(train_day_names),
        "n_eval_days": len(eval_day_names),
        "pair_alpha": P1_PAIR_ALPHA,
        "base_half_spread_bps": base_half_spread_bps,
        "strict_trade_through": strict_tt,
        "median_mid": median_mid,
        "inferred_price_tick": price_tick,
        "discovery_full_spread_5k_bps": disc_5k_spread,
        "ext_threshold_bp": ext_threshold,
        "c_thresholds_bp": c_thresholds,
        "r5_30s_r2_ext": r5_r2_ext,
        "r5_30s_r2_local": r5_r2_loc,
        "r5_30s_incremental_r2": r5_inc_r2,
        "r5_verdict": r5_verdict,
        "winning_arm": winning_arm,
        "primary_arm": primary_arm,
        "confirmation_passed": confirmation.passed,
        "confirmation_inconclusive": confirmation.inconclusive,
        "eval_usable_pct": eval_usable_pct,
        "eval_clock_uncertainty_s": eval_clock_u,
        "eval_arm_fills": {
            arm: sum(r.n_maker_fills for r in rows) for arm, rows in day_results_by_arm.items()
        },
        "eval_arm_net_pnl_usd": {
            arm: sum(r.net_pnl_usd for r in rows) for arm, rows in day_results_by_arm.items()
        },
    }

    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "scorecard.md").write_text(scorecard_md, encoding="utf-8")
    (output_dir / "day_ledger.json").write_text(export_day_ledger_json(all_ledger_rows), encoding="utf-8")
    (output_dir / "r5_diagnostics.json").write_text(
        json.dumps(r5_diag, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    (output_dir / "run_summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True, allow_nan=False) + "\n", encoding="utf-8"
    )
    return summary


__all__ = [
    "FROZEN_FRESHNESS_S",
    "P1_HOLDOUT_WINDOW",
    "P1_N_TARGET_COIN_PAIRS",
    "P1_PAIR_ALPHA",
    "P1_PANEL_COINS",
    "P1_TRAIN_WINDOW",
    "P1_VAL_WINDOW",
    "DaySegmentPaths",
    "FittedP1Models",
    "P1DayDataset",
    "TargetDayLob",
    "build_p1_pair_config",
    "discover_day_segments",
    "extract_day_dataset",
    "fit_p1_models",
    "is_sealed_holdout_day",
    "load_clock_uncertainty_s",
    "load_funding_rows",
    "load_okx_contract_multiplier",
    "load_target_day_lob",
    "normalize_utc_day",
    "parse_chronyc_seconds",
    "run_p1_pipeline",
    "score_day_signals",
]
