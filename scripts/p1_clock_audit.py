"""Offline P1 clock-audit analyzer over captured external, Lighter, and HL segments.

Computes per-venue/channel frame counts, inter-arrival intervals, decode latency,
receipt lag (rx_ts - venue_ts), differential receipt lag (rx_leader - rx_target
and offset-controlled delta_rx_lag), jointly usable seconds vs the 99% data gate,
operational events (reconnects, gaps, dropped records), and projected 3-coin
daily compressed storage budget.
"""

from __future__ import annotations

import argparse
import bisect
import gzip
import json
import math
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True, slots=True)
class _Obs:
    venue: str
    channel: str
    symbol: str
    rx_ms: int
    venue_ts_ms: Optional[int]
    venue_ts_estimated: bool
    rx_mono_ns: Optional[int]
    decode_ready_mono_ns: Optional[int]
    mid: Optional[float]


def _percentile_sorted(sorted_vals: list[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return float(sorted_vals[lo])
    frac = pos - lo
    return float(sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo]))


def _stats(values: list[float]) -> Optional[dict[str, float]]:
    if not values:
        return None
    s = sorted(values)
    return {
        "count": len(s),
        "p50": _percentile_sorted(s, 50.0),
        "p95": _percentile_sorted(s, 95.0),
        "p99": _percentile_sorted(s, 99.0),
        "min": float(s[0]),
        "max": float(s[-1]),
    }


def _mid_from_levels(levels: Any) -> Optional[float]:
    if not isinstance(levels, list) or len(levels) < 2:
        return None
    bids, asks = levels[0], levels[1]
    if not bids or not asks:
        return None
    b = bids[0]
    a = asks[0]
    b_px = float(b["px"]) if isinstance(b, dict) else float(b[0])
    a_px = float(a["px"]) if isinstance(a, dict) else float(a[0])
    if b_px <= 0 or a_px <= 0:
        return None
    return 0.5 * (b_px + a_px)


def _mid_from_bbo(bbo: Any) -> Optional[float]:
    if not isinstance(bbo, list) or len(bbo) < 2 or bbo[0] is None or bbo[1] is None:
        return None
    b_px = float(bbo[0]["px"]) if isinstance(bbo[0], dict) else float(bbo[0][0])
    a_px = float(bbo[1]["px"]) if isinstance(bbo[1], dict) else float(bbo[1][0])
    if b_px <= 0 or a_px <= 0:
        return None
    return 0.5 * (b_px + a_px)


def _mid_from_ext_book(data: dict[str, Any]) -> Optional[float]:
    bids = data.get("bids") or []
    asks = data.get("asks") or []
    if not bids or not asks:
        return None
    b_px = float(bids[0][0])
    a_px = float(asks[0][0])
    if b_px <= 0 or a_px <= 0:
        return None
    return 0.5 * (b_px + a_px)


def _iter_jsonl_gz(path: Path, *, needle: Optional[str] = None):
    if not path.exists():
        return
    with gzip.open(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if needle is not None and needle not in line:
                continue
            line = line.strip()
            if not line:
                continue
            yield json.loads(line)


def _load_external_obs(seg_dir: Path, coin: str) -> list[_Obs]:
    obs: list[_Obs] = []
    coin_up = coin.upper()
    coin_lo = coin.lower()
    events_path = seg_dir / "events.jsonl.gz"
    if not events_path.exists():
        return obs
    with gzip.open(events_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if coin_up not in line and coin_lo not in line and "USDCUSDT" not in line:
                continue
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            sym = str(rec.get("symbol") or "").upper()
            if sym != coin_up and sym != "USDCUSDT":
                continue
            data = rec.get("data") or {}
            channel = str(rec.get("channel") or "")
            mid = _mid_from_ext_book(data) if channel in ("bbo-tbt", "books5", "bookTicker", "depth5") else None
            raw_vts = rec.get("venue_ts_ms")
            obs.append(
                _Obs(
                    venue=str(rec.get("venue") or "unknown"),
                    channel=channel,
                    symbol=sym,
                    rx_ms=int(rec["received_at_ms"]),
                    venue_ts_ms=int(raw_vts) if raw_vts is not None else None,
                    venue_ts_estimated=bool(data.get("venue_ts_estimated", False)),
                    rx_mono_ns=int(rec["received_mono_ns"]) if rec.get("received_mono_ns") is not None else None,
                    decode_ready_mono_ns=(
                        int(rec["decode_ready_mono_ns"]) if rec.get("decode_ready_mono_ns") is not None else None
                    ),
                    mid=mid,
                )
            )
    return obs


def _load_venue_lob_obs(seg_dir: Path, venue: str, coin: str) -> list[_Obs]:
    obs: list[_Obs] = []
    coin_up = coin.upper()
    needle = f'"{coin_up}"'
    for rec in _iter_jsonl_gz(seg_dir / "events.jsonl.gz", needle=needle):
        rx_ms = rec.get("received_at_ms")
        if rx_ms is None:
            continue
        rx_ms_i = int(rx_ms)
        rx_mono = int(rec["received_mono_ns"]) if rec.get("received_mono_ns") is not None else None
        dec_mono = int(rec["decode_ready_mono_ns"]) if rec.get("decode_ready_mono_ns") is not None else None
        channel = str(rec.get("channel") or "")
        data = rec.get("data")
        if channel == "l2Book" and isinstance(data, dict):
            sym = str(data.get("coin") or "")
            if sym.upper() != coin_up:
                continue
            raw_t = data.get("time")
            obs.append(
                _Obs(
                    venue=venue,
                    channel="l2Book",
                    symbol=sym,
                    rx_ms=rx_ms_i,
                    venue_ts_ms=int(raw_t) if raw_t is not None else None,
                    venue_ts_estimated=raw_t is None,
                    rx_mono_ns=rx_mono,
                    decode_ready_mono_ns=dec_mono,
                    mid=_mid_from_levels(data.get("levels")),
                )
            )
        elif channel == "bbo" and isinstance(data, dict):
            sym = str(data.get("coin") or "")
            if sym.upper() != coin_up:
                continue
            raw_t = data.get("time")
            obs.append(
                _Obs(
                    venue=venue,
                    channel="bbo",
                    symbol=sym,
                    rx_ms=rx_ms_i,
                    venue_ts_ms=int(raw_t) if raw_t is not None else None,
                    venue_ts_estimated=raw_t is None,
                    rx_mono_ns=rx_mono,
                    decode_ready_mono_ns=dec_mono,
                    mid=_mid_from_bbo(data.get("bbo")),
                )
            )
        elif channel == "trades" and isinstance(data, list):
            for trade in data:
                if not isinstance(trade, dict):
                    continue
                sym = str(trade.get("coin") or "")
                if sym.upper() != coin_up:
                    continue
                raw_t = trade.get("time")
                obs.append(
                    _Obs(
                        venue=venue,
                        channel="trades",
                        symbol=sym,
                        rx_ms=rx_ms_i,
                        venue_ts_ms=int(raw_t) if raw_t is not None else None,
                        venue_ts_estimated=raw_t is None,
                        rx_mono_ns=rx_mono,
                        decode_ready_mono_ns=dec_mono,
                        mid=None,
                    )
                )
    return obs


def _load_ops_meta(seg_dir: Path, label: str) -> dict[str, Any]:
    events_path = seg_dir / "events.jsonl.gz"
    conn_path = seg_dir / "connections.jsonl"
    summary_path = seg_dir / "summary.json"
    summary = json.loads(summary_path.read_text(encoding="utf-8")) if summary_path.exists() else {}

    reconnects = 0
    connects_seen: set[str] = set()
    gaps = 0
    if conn_path.exists():
        for line in conn_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            ev = row.get("event")
            base_key = str(row.get("venue") or row.get("coin") or label)
            url = row.get("url")
            venue_key = f"{base_key}:{url}" if url else base_key
            if ev == "connect":
                if venue_key in connects_seen:
                    reconnects += 1
                else:
                    connects_seen.add(venue_key)
            elif ev == "gap":
                gaps += 1

    compressed_bytes = int(summary.get("compressed_bytes") or (events_path.stat().st_size if events_path.exists() else 0))
    elapsed_s = summary.get("elapsed_s")
    if elapsed_s is not None and float(elapsed_s) > 0:
        duration_s = float(elapsed_s)
    elif summary.get("started_at_ms") is not None and summary.get("finished_at_ms") is not None:
        span_s = (float(summary["finished_at_ms"]) - float(summary["started_at_ms"])) / 1000.0
        duration_s = span_s if span_s > 0 else float(summary.get("duration_s") or 0.0)
    else:
        duration_s = float(summary.get("duration_s") or 0.0)
    dropped_records = int(summary.get("dropped_records") or 0)
    coins = summary.get("coins") or summary.get("symbols") or []
    return {
        "label": label,
        "reconnects": reconnects,
        "gaps": gaps,
        "dropped_records": dropped_records,
        "compressed_bytes": compressed_bytes,
        "duration_s": duration_s,
        "measured_coins": len(coins) if isinstance(coins, list) and coins else 1,
    }


def _channel_metrics(items: list[_Obs]) -> dict[str, Any]:
    rx_times = sorted(o.rx_ms for o in items)
    inter_arrivals: list[float] = []
    # Prefer monotonic intervals when every record carries received_mono_ns.
    if len(items) >= 2 and all(o.rx_mono_ns is not None for o in items):
        monos = sorted(o.rx_mono_ns for o in items if o.rx_mono_ns is not None)
        inter_arrivals = [(monos[i] - monos[i - 1]) / 1e6 for i in range(1, len(monos))]
    elif len(rx_times) >= 2:
        inter_arrivals = [float(rx_times[i] - rx_times[i - 1]) for i in range(1, len(rx_times))]

    decode_latencies = [
        (o.decode_ready_mono_ns - o.rx_mono_ns) / 1e6
        for o in items
        if o.rx_mono_ns is not None and o.decode_ready_mono_ns is not None and o.decode_ready_mono_ns >= o.rx_mono_ns
    ]
    rx_lags = [
        float(o.rx_ms - o.venue_ts_ms)
        for o in items
        if o.venue_ts_ms is not None and not o.venue_ts_estimated
    ]
    return {
        "count": len(items),
        "inter_arrival_ms": _stats(inter_arrivals),
        "decode_latency_ms": _stats(decode_latencies),
        "rx_lag_ms": _stats(rx_lags),
    }


def _bucket_latest(items: list[_Obs], bucket_ms: int) -> dict[int, _Obs]:
    buckets: dict[int, _Obs] = {}
    for obs in items:
        if obs.venue_ts_ms is None or obs.venue_ts_estimated:
            continue
        b = obs.venue_ts_ms // bucket_ms
        prev = buckets.get(b)
        if prev is None or obs.venue_ts_ms >= (prev.venue_ts_ms or 0):
            buckets[b] = obs
    return buckets


def _pick_first_present(grouped: dict[str, list[_Obs]], candidates: tuple[str, ...]) -> tuple[Optional[str], list[_Obs]]:
    for key in candidates:
        if grouped.get(key):
            return key, grouped[key]
    return None, []


def _compute_differential_lags(
    grouped: dict[str, list[_Obs]],
    bucket_ms: int,
) -> dict[str, dict[str, Any]]:
    leaders = [
        ("okx", ("okx:bbo-tbt", "okx:books5")),
        ("binance_usdm", ("binance_usdm:bookTicker", "binance_usdm:depth5")),
    ]
    targets = [
        ("lighter", ("lighter:l2Book",)),
        ("hl", ("hl:bbo", "hl:l2Book")),
    ]
    out: dict[str, dict[str, Any]] = {}
    for l_name, l_keys in leaders:
        l_ch, l_items = _pick_first_present(grouped, l_keys)
        if not l_items:
            continue
        l_buckets = _bucket_latest(l_items, bucket_ms)
        for t_name, t_keys in targets:
            t_ch, t_items = _pick_first_present(grouped, t_keys)
            if not t_items:
                continue
            t_buckets = _bucket_latest(t_items, bucket_ms)
            common = sorted(set(l_buckets) & set(t_buckets))
            raw_diffs: list[float] = []
            delta_lags: list[float] = []
            for b in common:
                lo = l_buckets[b]
                to = t_buckets[b]
                raw_diffs.append(float(lo.rx_ms - to.rx_ms))
                if lo.venue_ts_ms is not None and to.venue_ts_ms is not None:
                    delta_lags.append(float((lo.rx_ms - lo.venue_ts_ms) - (to.rx_ms - to.venue_ts_ms)))
            out[f"{l_name}->{t_name}"] = {
                "leader_channel": l_ch,
                "target_channel": t_ch,
                "bucket_ms": bucket_ms,
                "matched_buckets": len(common),
                "raw_rx_diff_ms": _stats(raw_diffs),
                "delta_rx_lag_ms": _stats(delta_lags),
            }
    return out


def _channel_fresh_mask(rx_times_sorted: list[int], eval_times_ms: list[int], max_age_ms: int) -> list[bool]:
    mask: list[bool] = []
    if not rx_times_sorted:
        return [False] * len(eval_times_ms)
    for t_ms in eval_times_ms:
        idx = bisect.bisect_right(rx_times_sorted, t_ms) - 1
        if idx < 0:
            mask.append(False)
        else:
            mask.append((t_ms - rx_times_sorted[idx]) <= max_age_ms)
    return mask


def _channel_seen_mask(rx_times_sorted: list[int], eval_times_ms: list[int]) -> list[bool]:
    if not rx_times_sorted:
        return [False] * len(eval_times_ms)
    first_rx = rx_times_sorted[0]
    return [t_ms >= first_rx for t_ms in eval_times_ms]


def _merge_ops_meta(parts: list[dict[str, Any]], label: str) -> dict[str, Any]:
    return {
        "label": label,
        "segments": len(parts),
        "reconnects": sum(p["reconnects"] for p in parts),
        "gaps": sum(p["gaps"] for p in parts),
        "dropped_records": sum(p["dropped_records"] for p in parts),
        "compressed_bytes": sum(p["compressed_bytes"] for p in parts),
        "duration_s": sum(p["duration_s"] for p in parts),
        "measured_coins": max((p["measured_coins"] for p in parts), default=1),
    }


def discover_archive_day_dirs(
    archive_root: Path,
    utc_day: str,
) -> tuple[list[Path], list[Path], list[Path]]:
    """Discover sorted external, Lighter, and HL segment dirs for one UTC day."""
    compact = utc_day.replace("-", "").strip()
    if len(compact) != 8 or not compact.isdigit():
        raise ValueError(f"Expected YYYYMMDD or YYYY-MM-DD, got {utc_day!r}")

    def _find(sub: str, prefix: str) -> list[Path]:
        root = archive_root / sub
        if not root.exists():
            return []
        return sorted(
            p for p in root.glob(f"{prefix}_{compact}T*")
            if p.is_dir() and (p / "events.jsonl.gz").exists()
        )

    return (
        _find("external_leaders", "ext_leaders"),
        _find("lighter_lob", "lighter_lob"),
        _find("hl_lob", "hl_lob"),
    )


def _normalize_dirs(single: Optional[Path], multi: Optional[list[Path]]) -> list[Path]:
    dirs: list[Path] = []
    if single is not None:
        dirs.append(single)
    if multi:
        for d in multi:
            if d not in dirs:
                dirs.append(d)
    return dirs


def analyze_segments(
    *,
    external_dir: Optional[Path] = None,
    lighter_dir: Optional[Path] = None,
    hl_dir: Optional[Path] = None,
    external_dirs: Optional[list[Path]] = None,
    lighter_dirs: Optional[list[Path]] = None,
    hl_dirs: Optional[list[Path]] = None,
    coin: str = "ETH",
    l1_fresh_s: float = 2.0,
    okx_bbo_fresh_s: float = 5.0,
    target_book_fresh_s: float = 5.0,
    hl_book_fresh_s: float = 10.0,
    bucket_ms: int = 100,
    min_usable_pct: float = 99.0,
    panel_coins: int = 3,
    overlap_only: bool = False,
) -> dict[str, Any]:
    coin = coin.upper()
    ext_list = _normalize_dirs(external_dir, external_dirs)
    lighter_list = _normalize_dirs(lighter_dir, lighter_dirs)
    hl_list = _normalize_dirs(hl_dir, hl_dirs)

    all_obs: list[_Obs] = []
    source_obs_ranges: list[tuple[int, int]] = []
    ops_parts: list[dict[str, Any]] = []

    if ext_list:
        ext_obs: list[_Obs] = []
        ext_ops: list[dict[str, Any]] = []
        for d in ext_list:
            ext_obs.extend(_load_external_obs(d, coin))
            ext_ops.append(_load_ops_meta(d, "external"))
        all_obs.extend(ext_obs)
        if ext_obs:
            source_obs_ranges.append((min(o.rx_ms for o in ext_obs), max(o.rx_ms for o in ext_obs)))
        ops_parts.append(_merge_ops_meta(ext_ops, "external"))
    if lighter_list:
        l_obs: list[_Obs] = []
        l_ops: list[dict[str, Any]] = []
        for d in lighter_list:
            l_obs.extend(_load_venue_lob_obs(d, "lighter", coin))
            l_ops.append(_load_ops_meta(d, "lighter"))
        all_obs.extend(l_obs)
        if l_obs:
            source_obs_ranges.append((min(o.rx_ms for o in l_obs), max(o.rx_ms for o in l_obs)))
        ops_parts.append(_merge_ops_meta(l_ops, "lighter"))
    if hl_list:
        h_obs: list[_Obs] = []
        h_ops: list[dict[str, Any]] = []
        for d in hl_list:
            h_obs.extend(_load_venue_lob_obs(d, "hl", coin))
            h_ops.append(_load_ops_meta(d, "hl"))
        all_obs.extend(h_obs)
        if h_obs:
            source_obs_ranges.append((min(o.rx_ms for o in h_obs), max(o.rx_ms for o in h_obs)))
        ops_parts.append(_merge_ops_meta(h_ops, "hl"))

    ov_window_ms: Optional[tuple[int, int]] = None
    if overlap_only and len(source_obs_ranges) >= 2:
        ov_start_ms = max(r[0] for r in source_obs_ranges)
        ov_end_ms = min(r[1] for r in source_obs_ranges)
        ov_window_ms = (ov_start_ms, ov_end_ms)

    full_grouped_rx: dict[str, list[int]] = defaultdict(list)
    for obs in all_obs:
        full_grouped_rx[f"{obs.venue}:{obs.channel}"].append(obs.rx_ms)

    if ov_window_ms is not None:
        ov_start_ms, ov_end_ms = ov_window_ms
        all_obs = [o for o in all_obs if ov_start_ms <= o.rx_ms <= ov_end_ms]

    grouped: dict[str, list[_Obs]] = defaultdict(list)
    for obs in all_obs:
        grouped[f"{obs.venue}:{obs.channel}"].append(obs)

    channels = {key: _channel_metrics(grouped[key]) for key in sorted(grouped)}
    differential_rx_lag_ms = _compute_differential_lags(grouped, bucket_ms=bucket_ms)

    # Build required channel freshness spec from present dirs/channels.
    required_freshness_ms: dict[str, int] = {}
    if ext_list:
        for key in ("okx:bbo-tbt", "binance_usdm:bookTicker"):
            if key in grouped:
                required_freshness_ms[key] = int(l1_fresh_s * 1000)
    if lighter_list:
        required_freshness_ms["lighter:l2Book"] = int(target_book_fresh_s * 1000)
    if hl_list:
        if "hl:bbo" in grouped:
            required_freshness_ms["hl:bbo"] = int(l1_fresh_s * 1000)
        required_freshness_ms["hl:l2Book"] = int(hl_book_fresh_s * 1000)

    if all_obs and required_freshness_ms:
        if ov_window_ms is not None:
            min_rx_s = ov_window_ms[0] // 1000
            max_rx_s = ov_window_ms[1] // 1000
        else:
            min_rx_s = min(o.rx_ms for o in all_obs) // 1000
            max_rx_s = max(o.rx_ms for o in all_obs) // 1000
        total_seconds = max(1, (max_rx_s - min_rx_s) + 1)
        eval_times_ms = [(min_rx_s + i + 1) * 1000 for i in range(total_seconds)]
        per_ch_masks: dict[str, list[bool]] = {}
        per_ch_usable_pct: dict[str, float] = {}
        for ch_key, max_age_ms in required_freshness_ms.items():
            rx_sorted = sorted(full_grouped_rx.get(ch_key, []))
            mask = _channel_fresh_mask(rx_sorted, eval_times_ms, max_age_ms)
            per_ch_masks[ch_key] = mask
            per_ch_usable_pct[ch_key] = 100.0 * sum(mask) / total_seconds

        # Change-only-aware feed liveness masks for joint gate:
        # - OKX: okx:bbo-tbt <= okx_bbo_fresh_s OR (okx:bbo-tbt initialized AND okx:books5 <= l1_fresh_s)
        # - HL:  hl:bbo <= l1_fresh_s OR (hl:bbo initialized AND hl:l2Book <= target_book_fresh_s)
        joint_masks: dict[str, list[bool]] = dict(per_ch_masks)
        if "okx:bbo-tbt" in per_ch_masks:
            okx_bbo_rx = sorted(full_grouped_rx.get("okx:bbo-tbt", []))
            okx_bbo_relaxed = _channel_fresh_mask(okx_bbo_rx, eval_times_ms, int(okx_bbo_fresh_s * 1000))
            okx_seen = _channel_seen_mask(okx_bbo_rx, eval_times_ms)
            okx_books5_rx = sorted(full_grouped_rx.get("okx:books5", []))
            okx_books5_fresh = (
                _channel_fresh_mask(okx_books5_rx, eval_times_ms, int(l1_fresh_s * 1000))
                if okx_books5_rx
                else [False] * total_seconds
            )
            okx_live = [
                okx_bbo_relaxed[i] or (okx_seen[i] and okx_books5_fresh[i])
                for i in range(total_seconds)
            ]
            per_ch_usable_pct["okx:liveness"] = 100.0 * sum(okx_live) / total_seconds
            joint_masks["okx:bbo-tbt"] = okx_live

        if "hl:bbo" in per_ch_masks and "hl:l2Book" in per_ch_masks:
            hl_bbo_rx = sorted(full_grouped_rx.get("hl:bbo", []))
            hl_bbo_seen = _channel_seen_mask(hl_bbo_rx, eval_times_ms)
            hl_l2_rx = sorted(full_grouped_rx.get("hl:l2Book", []))
            hl_l2_hb = _channel_fresh_mask(hl_l2_rx, eval_times_ms, int(target_book_fresh_s * 1000))
            hl_live = [
                per_ch_masks["hl:bbo"][i] or (hl_bbo_seen[i] and hl_l2_hb[i])
                for i in range(total_seconds)
            ]
            per_ch_usable_pct["hl:bbo_liveness"] = 100.0 * sum(hl_live) / total_seconds
            joint_masks["hl:bbo"] = hl_live

        joint_usable = sum(
            1 for i in range(total_seconds) if all(joint_masks[ch][i] for ch in joint_masks)
        )
        usable_pct = 100.0 * joint_usable / total_seconds
    else:
        total_seconds = 0
        joint_usable = 0
        usable_pct = 0.0
        per_ch_usable_pct = {}

    data_gate = {
        "required_freshness_s": {k: v / 1000.0 for k, v in required_freshness_ms.items()},
        "total_seconds": total_seconds,
        "usable_seconds": joint_usable,
        "usable_pct": usable_pct,
        "min_usable_pct": min_usable_pct,
        "passes_data_gate": bool(total_seconds > 0 and usable_pct >= min_usable_pct),
        "per_channel_usable_pct": per_ch_usable_pct,
    }

    # Storage & operational rollups.
    total_reconnects = sum(p["reconnects"] for p in ops_parts)
    total_gaps = sum(p["gaps"] for p in ops_parts)
    total_dropped = sum(p["dropped_records"] for p in ops_parts)
    total_compressed_bytes = sum(p["compressed_bytes"] for p in ops_parts)
    total_bytes_per_day = 0.0
    projected_3coin_bytes_per_day = 0.0
    for p in ops_parts:
        dur = p["duration_s"]
        if dur <= 0 and total_seconds > 0:
            dur = float(total_seconds)
        bpd = p["compressed_bytes"] * (86400.0 / dur) if dur > 0 else 0.0
        p["compressed_bytes_per_day"] = bpd
        total_bytes_per_day += bpd
        projected_3coin_bytes_per_day += bpd * (float(panel_coins) / max(1, p["measured_coins"]))

    operations = {
        "sources": ops_parts,
        "reconnects": total_reconnects,
        "gaps": total_gaps,
        "dropped_records": total_dropped,
        "compressed_bytes": total_compressed_bytes,
        "compressed_bytes_per_day": total_bytes_per_day,
        "panel_coins": panel_coins,
        "projected_3coin_bytes_per_day": projected_3coin_bytes_per_day,
    }

    return {
        "coin": coin,
        "channels": channels,
        "differential_rx_lag_ms": differential_rx_lag_ms,
        "data_gate": data_gate,
        "operations": operations,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--external-dir", type=Path, action="append", default=None)
    parser.add_argument("--lighter-dir", type=Path, action="append", default=None)
    parser.add_argument("--hl-dir", type=Path, action="append", default=None)
    parser.add_argument("--archive-root", type=Path, default=None)
    parser.add_argument("--day", default=None, help="UTC day (YYYYMMDD or YYYY-MM-DD) for --archive-root discovery")
    parser.add_argument("--coin", default="ETH")
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--l1-fresh-s", type=float, default=2.0)
    parser.add_argument("--okx-bbo-fresh-s", type=float, default=5.0)
    parser.add_argument("--target-book-fresh-s", type=float, default=5.0)
    parser.add_argument(
        "--hl-book-fresh-s",
        type=float,
        default=10.0,
        help="max age (s) for hl:l2Book freshness gate; fast 5x5 (~0.54 s) passes default 10 s, legacy 20x20 (~18.3 s) requires >18.3 s",
    )
    parser.add_argument("--bucket-ms", type=int, default=100)
    parser.add_argument("--min-usable-pct", type=float, default=99.0)
    parser.add_argument("--panel-coins", type=int, default=4)
    parser.add_argument("--overlap-only", action="store_true")
    args = parser.parse_args(argv)

    ext_dirs: list[Path] = list(args.external_dir or [])
    lighter_dirs: list[Path] = list(args.lighter_dir or [])
    hl_dirs: list[Path] = list(args.hl_dir or [])

    if args.archive_root is not None:
        if not args.day:
            parser.error("--archive-root requires --day YYYYMMDD")
        d_ext, d_l, d_h = discover_archive_day_dirs(args.archive_root, args.day)
        if not ext_dirs:
            ext_dirs = d_ext
        if not lighter_dirs:
            lighter_dirs = d_l
        if not hl_dirs:
            hl_dirs = d_h

    if not ext_dirs and not lighter_dirs and not hl_dirs:
        parser.error("Provide at least one of --external-dir, --lighter-dir, --hl-dir, or --archive-root + --day")

    report = analyze_segments(
        external_dirs=ext_dirs or None,
        lighter_dirs=lighter_dirs or None,
        hl_dirs=hl_dirs or None,
        coin=args.coin,
        l1_fresh_s=args.l1_fresh_s,
        okx_bbo_fresh_s=args.okx_bbo_fresh_s,
        target_book_fresh_s=args.target_book_fresh_s,
        hl_book_fresh_s=args.hl_book_fresh_s,
        bucket_ms=args.bucket_ms,
        min_usable_pct=args.min_usable_pct,
        panel_coins=args.panel_coins,
        overlap_only=args.overlap_only,
    )
    rendered = json.dumps(report, indent=2) + "\n"
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered, encoding="utf-8")
    print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
