"""Per UTC hour-of-day session profile of a Lighter market.

Answers "when is this market quotable" from data the venue already publishes,
instead of a hand-maintained exchange calendar. RWA perps trade 24/7, but their
flow, touch spread and executable depth drop outside the underlying's hours,
and the drop is neither binary nor US-centric (XAU has an Asia leg and a
London/NY leg; a US equity keeps a weekend book). This profile measures that
shape directly, so a later session gate can be derived from the market's own
tape rather than from a symbol-to-calendar guess.

Two sources, same shape of answer:

* ``session_profile`` streams a capture's ``events.jsonl[.gz]`` and reports, per
  market and per UTC hour-of-day, trade flow, touch spread, $5k executable
  spread and depth. A book sample is credited to the hour of its grid point
  (the last book repeats across an update gap, up to ``max_gap_ms``), so quiet
  hours are weighted by time, not by message count. Same hour across days merges as total USD over
  total observed book time, never the mean of daily ratios.
* ``candle_sessions`` fetches the venue's hourly candles and reports flow only.
  Cheap cross-check when no tape exists for the market yet; it cannot see
  spread or depth.

``active_hours`` turns a 24-hour flow profile into a contiguous, wrap-around
window plus the off-hours penalty (flow ratio, and spread ratio when spreads
are supplied). Nothing here decides a policy: it reports the shape and the
window, and the caller chooses what to do with them.

Usage::

    python scripts/lighter_session_profile.py /path/to/archive \
        --markets CRCL QQQ XAU COIN ETH --out session-profile.json
    python scripts/lighter_session_profile.py --candles --markets CRCL QQQ XAU COIN ETH

Refuses any path under ``lighter_lob_holdout`` and any day outside the frozen
discovery window; there is no flag to override either.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import statistics
import sys
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from lighter_liquidity_profile import _book_state, _pct

FIRST_DAY, LAST_DAY = "2026-11-13", "2026-12-03"  # discovery window; holdout stays sealed
SEGMENT = re.compile(r"lighter_lob_(\d{4})(\d\d)(\d\d)T\d{6}")
MAINNET_REST = "https://mainnet.zklighter.elliot.ai"
CANDLES_URL = f"{MAINNET_REST}/api/v1/candles"
BOOK_DETAILS_URL = f"{MAINNET_REST}/api/v1/orderBookDetails"
DEFAULT_GRID_MS = 10_000  # book sampling grid; 1 s is unnecessary for hourly medians
DEFAULT_MAX_GAP_MS = 60_000  # a stale book stops crediting time after this; see capture ledger
DEDUPE_LIMIT = 20_000  # trade ids kept for the mux duplicate window, per coin
DEFAULT_SHARE = 0.5  # an hour is "active" at >= 50% of the peak-hour flow


# --------------------------------------------------------------------------- #
# bucketing
# --------------------------------------------------------------------------- #
def hour_bucket(ts_ms: int) -> tuple[int, str]:
    """UTC hour-of-day and whether the day is a weekend day."""
    moment = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc)
    return moment.hour, ("weekend" if moment.weekday() >= 5 else "weekday")


def _utc_date(ts_ms: int) -> date:
    return datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date()


def _new_bucket(bands_bps: Sequence[int], notionals: Sequence[int]) -> dict[str, Any]:
    return {
        "state": None,
        "next": 0,
        "book_samples": 0,
        "book_minutes": set(),
        "days": set(),
        "trades": 0,
        "usd": 0.0,
        "trade_minutes": set(),
        "spread": [],
        "depth": {band: [] for band in bands_bps},
        "covered": {band: [] for band in bands_bps},
        "size": {notional: [] for notional in notionals},
    }


def _record_sample(bucket: dict[str, Any], sample_at: int, state, bands_bps, notionals) -> None:
    spread, depth, covered, size = state
    bucket["book_samples"] += 1
    bucket["book_minutes"].add(sample_at // 60_000)
    bucket["days"].add(_utc_date(sample_at))
    bucket["spread"].append(spread)
    for band in bands_bps:
        bucket["depth"][band].append(depth[band])
        bucket["covered"][band].append(covered[band])
    for notional in notionals:
        if size[notional] is not None:
            bucket["size"][notional].append(size[notional])


def _merge(buckets: Iterable[dict[str, Any]], bands_bps, notionals) -> dict[str, Any]:
    merged = _new_bucket(bands_bps, notionals)
    for bucket in buckets:
        merged["book_samples"] += bucket["book_samples"]
        merged["book_minutes"] |= bucket["book_minutes"]
        merged["days"] |= bucket["days"]
        merged["trades"] += bucket["trades"]
        merged["usd"] += bucket["usd"]
        merged["trade_minutes"] |= bucket["trade_minutes"]
        merged["spread"].extend(bucket["spread"])
        for band in bands_bps:
            merged["depth"][band].extend(bucket["depth"][band])
            merged["covered"][band].extend(bucket["covered"][band])
        for notional in notionals:
            merged["size"][notional].extend(bucket["size"][notional])
    return merged


def _summary(bucket: dict[str, Any], grid_ms: int, bands_bps, notionals) -> dict[str, Any] | None:
    samples = bucket["book_samples"]
    if not samples and not bucket["trades"]:
        return None
    book_h = samples * grid_ms / 1000 / 3600
    book_minutes = len(bucket["book_minutes"])
    return {
        "book_h": book_h,
        "days": len(bucket["days"]),
        "samples": samples,
        "spread_bps_p50": _pct(bucket["spread"], 0.5),
        "spread_bps_p95": _pct(bucket["spread"], 0.95),
        "depth_usd_p50": {str(b): _pct(bucket["depth"][b], 0.5) for b in bands_bps},
        "band_covered_frac": {
            str(b): (sum(bucket["covered"][b]) / len(bucket["covered"][b]) if bucket["covered"][b] else None)
            for b in bands_bps
        },
        "size_spread_bps_p50": {str(n): _pct(bucket["size"][n], 0.5) for n in notionals},
        "size_fillable_frac": {
            str(n): (len(bucket["size"][n]) / samples if samples else None) for n in notionals
        },
        "trades": bucket["trades"],
        "trades_usd": bucket["usd"],
        "trades_usd_per_hour": bucket["usd"] / book_h if book_h > 0 else None,
        "minutes_with_trades_frac": (
            len(bucket["trade_minutes"]) / book_minutes if book_minutes else None
        ),
    }


# --------------------------------------------------------------------------- #
# tape source
# --------------------------------------------------------------------------- #
def session_profile(
    events_path: Path | str,
    *,
    coins: Iterable[str] | None = None,
    grid_ms: int = DEFAULT_GRID_MS,
    max_gap_ms: int = DEFAULT_MAX_GAP_MS,
    bands_bps: Sequence[int] = (10,),
    notionals: Sequence[int] = (5_000,),
    dedupe_limit: int = DEDUPE_LIMIT,
) -> dict[str, Any]:
    """One streaming pass over a capture, bucketed by market and UTC hour-of-day."""
    if grid_ms <= 0:
        raise ValueError("grid_ms must be positive")
    if max_gap_ms < grid_ms:
        raise ValueError("max_gap_ms must be at least grid_ms")
    bands_bps, notionals = tuple(bands_bps), tuple(notionals)
    wanted = set(coins) if coins else None
    markets: dict[str, dict[str, dict[int, dict[str, Any]]]] = {}
    streams: dict[str, dict[str, Any]] = {}  # one running book sampler per coin
    seen: dict[str, set] = {}
    order: dict[str, list] = {}

    opener = gzip.open if str(events_path).endswith(".gz") else open
    with opener(events_path, "rt") as stream:
        for line in stream:
            if wanted and not any(f'"{coin}"' in line for coin in wanted):
                continue
            record = json.loads(line)
            rx = record.get("received_at_ms")
            channel, data = record.get("channel"), record.get("data")
            if not isinstance(rx, int):
                continue

            if channel == "l2Book" and isinstance(data, dict):
                coin = data.get("coin")
                if not coin or (wanted and coin not in wanted):
                    continue
                sampler = streams.setdefault(coin, {"state": None, "next": 0, "last": None})
                if sampler["last"] is not None and rx - sampler["last"] > max_gap_ms:
                    # A books silence longer than the gate credits no time at all.
                    sampler["state"], sampler["next"] = None, 0
                sampler["last"] = rx
                hours = markets.setdefault(coin, {})
                hour, label = hour_bucket(rx)
                bucket = hours.setdefault(label, {}).setdefault(hour, _new_bucket(bands_bps, notionals))
                bucket["days"].add(_utc_date(rx))
                if sampler["state"] is None:
                    sampler["next"] = rx + grid_ms
                while sampler["state"] is not None and rx >= sampler["next"]:
                    sample_at = sampler["next"]
                    sample_hour, sample_label = hour_bucket(sample_at)
                    target = (
                        hours.setdefault(sample_label, {})
                        .setdefault(sample_hour, _new_bucket(bands_bps, notionals))
                    )
                    _record_sample(target, sample_at, sampler["state"], bands_bps, notionals)
                    sampler["next"] += grid_ms
                sampler["state"] = _book_state(data["levels"], bands_bps, notionals) or sampler["state"]

            elif channel == "trades" and isinstance(data, list):
                for trade in data:
                    coin = trade.get("coin")
                    if not coin or (wanted and coin not in wanted):
                        continue
                    tid = trade.get("tid")
                    known = seen.setdefault(coin, set())
                    if tid is not None:
                        if tid in known:
                            continue
                        known.add(tid)
                        ring = order.setdefault(coin, [])
                        ring.append(tid)
                        if len(ring) > dedupe_limit:
                            known.discard(ring.pop(0))
                    hour, label = hour_bucket(rx)
                    bucket = (
                        markets.setdefault(coin, {})
                        .setdefault(label, {})
                        .setdefault(hour, _new_bucket(bands_bps, notionals))
                    )
                    bucket["trades"] += 1
                    bucket["usd"] += trade.get("usd_amount") or trade["px"] * trade["sz"]
                    bucket["trade_minutes"].add(rx // 60_000)
                    bucket["days"].add(_utc_date(rx))

    profile: dict[str, Any] = {}
    for coin, labels in markets.items():
        rows: dict[str, Any] = {}
        for label, hours in labels.items():
            rows[label] = {
                str(hour): summary
                for hour, bucket in sorted(hours.items())
                if (summary := _summary(bucket, grid_ms, bands_bps, notionals)) is not None
            }
        merged: dict[str, Any] = {}
        for hour in range(24):
            parts = [hours[hour] for hours in labels.values() if hour in hours]
            if parts:
                summary = _summary(_merge(parts, bands_bps, notionals), grid_ms, bands_bps, notionals)
                if summary is not None:
                    merged[str(hour)] = summary
        rows["all"] = merged
        profile[coin] = rows
    return {
        "grid_ms": grid_ms,
        "bands_bps": list(bands_bps),
        "notionals": list(notionals),
        "markets": profile,
        "active_hours": _attach_hours(profile, notionals),
    }


def _attach_hours(profile: Mapping[str, Any], notionals: Sequence[int]) -> dict[str, Any]:
    """Derive the active-hours window per market from the merged 24 h profile."""
    size_key = str(notionals[0]) if notionals else None
    out = {}
    for coin, rows in profile.items():
        all_rows = rows.get("all", {})
        flow = {int(hour): row.get("trades_usd_per_hour") for hour, row in all_rows.items()}
        spread = {
            int(hour): (row.get("size_spread_bps_p50") or {}).get(size_key)
            for hour, row in all_rows.items()
        }
        weekday_rows = rows.get("weekday", {})
        weekday_flow = {int(hour): row.get("trades_usd_per_hour") for hour, row in weekday_rows.items()}
        window = active_hours(flow, spread=spread)
        weekday_window = active_hours(weekday_flow)
        out[coin] = {
            **window,
            "weekday_ranges": weekday_window["ranges"],
            "weekday_peak_hour": weekday_window["peak_hour"],
        }
    return out


# --------------------------------------------------------------------------- #
# active-hours classification
# --------------------------------------------------------------------------- #
def _ranges(active: set[int]) -> list[str]:
    if not active:
        return []
    if len(active) == 24:
        return ["00:00-24:00"]
    starts = sorted(hour for hour in active if (hour - 1) % 24 not in active)
    spans = []
    for start in starts:
        end = start
        while (end + 1) % 24 in active and (end + 1) % 24 != start:
            end = (end + 1) % 24
        spans.append(f"{start:02d}:00-{(end + 1) % 24:02d}:00")
    return spans


def active_hours(
    flow: Mapping[int, float | None],
    *,
    spread: Mapping[int, float | None] | None = None,
    share: float = DEFAULT_SHARE,
) -> dict[str, Any]:
    """Contiguous wrap-around window at >= ``share`` of peak flow, plus the off-hours penalty."""
    values = {hour: float(value) for hour, value in flow.items() if hour in range(24) and value is not None}
    if not values:
        return {
            "peak_hour": None,
            "hours": [],
            "ranges": [],
            "threshold_usd_per_hour": None,
            "off_hours_flow_ratio": None,
            "off_hours_spread_ratio": None,
        }
    if not 0 < share <= 1:
        raise ValueError("share must be in (0, 1]")
    peak_hour, peak = max(values.items(), key=lambda kv: kv[1])
    threshold = peak * share
    active = {hour for hour, value in values.items() if value >= threshold}
    off_values = [value for hour, value in values.items() if hour not in active]
    result = {
        "peak_hour": peak_hour,
        "hours": sorted(active),
        "ranges": _ranges(active),
        "threshold_usd_per_hour": threshold,
        "off_hours_flow_ratio": (
            statistics.median(off_values) / statistics.median(
                [value for hour, value in values.items() if hour in active]
            )
            if off_values else None
        ),
        "off_hours_spread_ratio": None,
    }
    if spread:
        on_spread = [float(spread[h]) for h in active if spread.get(h) is not None]
        off_spread = [float(spread[h]) for h in values if h not in active and spread.get(h) is not None]
        if on_spread and off_spread and statistics.median(on_spread) > 0:
            result["off_hours_spread_ratio"] = statistics.median(off_spread) / statistics.median(on_spread)
    return result


# --------------------------------------------------------------------------- #
# candle source
# --------------------------------------------------------------------------- #
def candle_flow_profile(symbol: str, candles: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Mean hourly quote volume by UTC hour-of-day from venue candles (flow only)."""
    buckets: dict[str, dict[int, list[float]]] = {"weekday": defaultdict(list), "weekend": defaultdict(list)}
    for candle in candles:
        ts = candle.get("t")
        volume = candle.get("V")
        if not isinstance(ts, int) or volume is None:
            continue
        hour, label = hour_bucket(ts)
        buckets[label][hour].append(float(volume))
        buckets.setdefault("all", defaultdict(list))[hour].append(float(volume))
    rows: dict[str, Any] = {}
    for label, hours in buckets.items():
        rows[label] = {
            str(hour): {
                "trades_usd_per_hour": statistics.mean(values),
                "samples": len(values),
            }
            for hour, values in sorted(hours.items())
        }
    return rows


def candle_sessions(
    coins: Sequence[str],
    market_ids: Mapping[str, int | None],
    fetch: Callable[[str], Any],
    *,
    days: int = 14,
    now_ms: int | None = None,
) -> dict[str, Any]:
    """Fetch hourly candles for each market and report the flow-only session shape."""
    now_ms = now_ms or int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    start_ms = now_ms - days * 86_400_000
    count_back = min(1000, days * 24 + 24)
    markets: dict[str, Any] = {}
    for coin in coins:
        market_id = market_ids.get(coin)
        if market_id is None:
            continue
        url = (
            f"{CANDLES_URL}?market_id={market_id}&resolution=1h"
            f"&start_timestamp={start_ms // 1000}&end_timestamp={now_ms // 1000}&count_back={count_back}"
        )
        payload = fetch(url)
        candles = payload.get("c") or [] if isinstance(payload, Mapping) else []
        rows = candle_flow_profile(coin, candles)
        flow = {int(hour): row.get("trades_usd_per_hour") for hour, row in rows.get("all", {}).items()}
        rows["active_hours"] = active_hours(flow)
        markets[coin] = rows
    return {"days": days, "markets": markets}


def _default_fetch(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.loads(response.read().decode())


def resolve_market_ids(fetch: Callable[[str], Any] = _default_fetch) -> dict[str, int]:
    payload = fetch(BOOK_DETAILS_URL)
    details = payload.get("order_book_details") if isinstance(payload, Mapping) else None
    ids: dict[str, int] = {}
    for entry in details or []:
        if entry.get("market_type") == "perp" and entry.get("symbol") and "market_id" in entry:
            ids[entry["symbol"]] = int(entry["market_id"])
    return ids


# --------------------------------------------------------------------------- #
# path expansion
# --------------------------------------------------------------------------- #
def expand_paths(paths: Iterable[Path], dates: Iterable[str] | None = None) -> list[Path]:
    """Expand archive directories to discovery-window segments; refuse the holdout.

    ``dates`` restricts the expansion to those UTC days (the archive holds a
    three-week discovery run and a full pass costs about 10 minutes per day).
    """
    wanted_days = set(dates) if dates else None
    segments: list[Path] = []
    for path in paths:
        if "lighter_lob_holdout" in str(path):
            raise ValueError(f"refusing to read the sealed holdout: {path}")
        if not path.exists():
            raise ValueError(f"path does not exist: {path}")
        if (path / "events.jsonl.gz").is_file() or (path / "events.jsonl").is_file():
            match = SEGMENT.fullmatch(path.name)
            day = "-".join(match.groups()) if match else None
            if wanted_days and day not in wanted_days:
                continue
            segments.append(path)
            continue
        for child in sorted(path.iterdir()):
            match = SEGMENT.fullmatch(child.name)
            if not match:
                continue
            day = "-".join(match.groups())
            if not FIRST_DAY <= day <= LAST_DAY:
                continue
            if wanted_days and day not in wanted_days:
                continue
            if not (child / "DONE").exists():
                continue
            if not ((child / "events.jsonl.gz").is_file() or (child / "events.jsonl").is_file()):
                continue
            segments.append(child)
    return segments


def profile_paths(
    segments: Sequence[Path],
    *,
    coins: Iterable[str] | None = None,
    grid_ms: int = DEFAULT_GRID_MS,
    max_gap_ms: int = DEFAULT_MAX_GAP_MS,
    bands_bps: Sequence[int] = (10,),
    notionals: Sequence[int] = (5_000,),
) -> dict[str, Any]:
    """Profile several segments and merge them by (market, label, hour)."""
    bands_bps, notionals = tuple(bands_bps), tuple(notionals)
    combined: dict[str, dict[str, dict[int, list[dict[str, Any]]]]] = defaultdict(
        lambda: defaultdict(lambda: defaultdict(list))
    )
    for segment in segments:
        events = segment / "events.jsonl.gz"
        one = session_profile(
            events if events.is_file() else segment / "events.jsonl",
            coins=coins,
            grid_ms=grid_ms,
            max_gap_ms=max_gap_ms,
            bands_bps=bands_bps,
            notionals=notionals,
        )
        for coin, labels in one["markets"].items():
            for label, hours in labels.items():
                # "all" is pooled per segment (exact within it) and then re-weighted
                # across segments, never rebuilt from the weekday/weekend rows.
                for hour, row in hours.items():
                    combined[coin][label][int(hour)].append(row)
    markets: dict[str, Any] = {}
    for coin, labels in combined.items():
        rows: dict[str, Any] = {}
        for label, hours in labels.items():
            rows[label] = {str(hour): _rescale(row) for hour, row in sorted(hours.items())}
        markets[coin] = rows
    return {
        "grid_ms": grid_ms,
        "bands_bps": list(bands_bps),
        "notionals": list(notionals),
        "segments": [str(segment) for segment in segments],
        "markets": markets,
        "active_hours": {},
    }


def _rescale(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-segment summaries of one hour.

    Totals are summed. Medians are book-time-weighted means of the per-segment
    medians, which is an approximation of the pooled median (the exact pooled
    median would need the raw samples); it is the same treatment the daily
    scorer uses for multi-segment days, and it never re-reads the tape.
    """
    total_h = sum(row.get("book_h") or 0.0 for row in rows)
    total_usd = sum(row.get("trades_usd") or 0.0 for row in rows)
    total_samples = sum(row.get("samples") or 0 for row in rows)
    return {
        "book_h": total_h,
        "days": sum(row.get("days") or 0 for row in rows),
        "samples": total_samples,
        "spread_bps_p50": _weighted(rows, "spread_bps_p50", total_h),
        "spread_bps_p95": _weighted(rows, "spread_bps_p95", total_h),
        "depth_usd_p50": _nested_weighted(rows, "depth_usd_p50", total_h),
        "band_covered_frac": _nested_weighted(rows, "band_covered_frac", total_h),
        "size_spread_bps_p50": _nested_weighted(rows, "size_spread_bps_p50", total_h),
        "size_fillable_frac": _nested_weighted(rows, "size_fillable_frac", total_samples),
        "trades": sum(row.get("trades") or 0 for row in rows),
        "trades_usd": total_usd,
        "trades_usd_per_hour": total_usd / total_h if total_h > 0 else None,
        "minutes_with_trades_frac": _weighted(rows, "minutes_with_trades_frac", total_h),
    }


def _weighted(rows: list[dict[str, Any]], key: str, total_weight: float) -> float | None:
    pairs = [(row[key], row.get("book_h") or 0.0) for row in rows if row.get(key) is not None]
    if not pairs:
        return None
    if total_weight <= 0:
        return statistics.mean(value for value, _ in pairs)
    return sum(value * weight for value, weight in pairs) / total_weight


def _nested_weighted(rows: list[dict[str, Any]], key: str, total_weight: float) -> dict[str, float]:
    subkeys = sorted({sub for row in rows for sub in (row.get(key) or {})})
    out: dict[str, float] = {}
    for sub in subkeys:
        pairs = [
            (row[key][sub], row.get("book_h") or 0.0)
            for row in rows
            if isinstance(row.get(key), dict) and row[key].get(sub) is not None
        ]
        if not pairs:
            continue
        if total_weight > 0:
            out[sub] = sum(value * w for value, w in pairs) / total_weight
        else:
            out[sub] = statistics.mean(value for value, _ in pairs)
    return out


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #
def render_report(
    markets: Mapping[str, Any],
    *,
    bands_bps: Sequence[int] = (10,),
    notionals: Sequence[int] = (5_000,),
    label: str = "weekday",
) -> str:
    def window(rows: Mapping[str, Any]) -> Mapping[str, Any]:
        hours = rows.get("active_hours") or {}
        return hours

    lines = [f"## Active hours ({label} flow, all days)", ""]
    head = ["market", "peak UTC", "active window", "off/on flow", "off/on spread", "weekend flow ratio"]
    lines.append("| " + " | ".join(head) + " |")
    lines.append("|" + "---|" * len(head))
    for coin, rows in markets.items():
        hours = window(rows)
        weekday = rows.get("weekday") or {}
        weekend = rows.get("weekend") or {}
        weekday_flow = statistics.mean(
            [row["trades_usd_per_hour"] for row in weekday.values() if row.get("trades_usd_per_hour") is not None]
            or [0.0]
        )
        weekend_flow = statistics.mean(
            [row["trades_usd_per_hour"] for row in weekend.values() if row.get("trades_usd_per_hour") is not None]
            or [0.0]
        )
        lines.append(
            "| "
            + " | ".join(
                [
                    coin,
                    "n/a" if hours.get("peak_hour") is None else f"{hours['peak_hour']:02d}:00",
                    ", ".join(hours.get("weekday_ranges") or hours.get("ranges") or []) or "n/a",
                    _fmt(hours.get("off_hours_flow_ratio"), "{:.2f}"),
                    _fmt(hours.get("off_hours_spread_ratio"), "{:.2f}"),
                    _fmt(weekend_flow / weekday_flow if weekday_flow else None, "{:.2f}"),
                ]
            )
            + " |"
        )

    for title, key, fmt in (
        ("Trade flow $/h", "trades_usd_per_hour", "{:,.0f}"),
        (f"Executable spread @${notionals[0] // 1000}k, bps", f"size:{notionals[0]}", "{:.2f}"),
    ):
        lines += ["", f"### {title} by UTC hour ({label})", ""]
        header = ["hour"] + list(markets)
        lines.append("| " + " | ".join(header) + " |")
        lines.append("|" + "---|" * len(header))
        for hour in range(24):
            cells = [f"{hour:02d}"]
            for rows in markets.values():
                row = (rows.get(label) or {}).get(str(hour)) or {}
                value = (row.get("size_spread_bps_p50") or {}).get(str(notionals[0])) if key.startswith("size:") else row.get(key)
                cells.append("" if value is None else fmt.format(value))
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _fmt(value: float | None, template: str) -> str:
    return "n/a" if value is None else template.format(value)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("paths", nargs="*", type=Path, help="archive directory or capture segment")
    parser.add_argument("--markets", nargs="+", default=None, help="restrict to these symbols")
    parser.add_argument("--grid-ms", type=int, default=DEFAULT_GRID_MS)
    parser.add_argument("--max-gap-ms", type=int, default=DEFAULT_MAX_GAP_MS)
    parser.add_argument("--bands", nargs="+", type=int, default=[10])
    parser.add_argument("--notionals", nargs="+", type=int, default=[5_000])
    parser.add_argument("--share", type=float, default=DEFAULT_SHARE)
    parser.add_argument("--dates", nargs="+", default=None, help="restrict tape runs to these UTC days")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON profile here")
    parser.add_argument("--candles", action="store_true", help="use venue hourly candles instead of tapes")
    parser.add_argument("--days", type=int, default=14, help="candle window in days")
    args = parser.parse_args(argv)

    if args.candles:
        needed = args.markets or ["CRCL", "QQQ", "XAU", "COIN", "ETH"]
        ids = resolve_market_ids()
        result = candle_sessions(needed, ids, _default_fetch, days=args.days)
        for rows in result["markets"].values():
            window = active_hours(
                {int(h): row["trades_usd_per_hour"] for h, row in rows["all"].items()},
                share=args.share,
            )
            rows["active_hours"] = {**window, "weekday_ranges": window["ranges"]}
        print(render_report(result["markets"], notionals=tuple(args.notionals)))
        if args.out:
            args.out.write_text(json.dumps(result, indent=2) + "\n")
        return 0

    if not args.paths:
        parser.error("paths are required unless --candles is given")
    segments = expand_paths(args.paths, dates=args.dates)
    if not segments:
        print("no segments matched", file=sys.stderr)
        return 1
    result = profile_paths(
        segments,
        coins=args.markets,
        grid_ms=args.grid_ms,
        max_gap_ms=args.max_gap_ms,
        bands_bps=tuple(args.bands),
        notionals=tuple(args.notionals),
    )
    markets = result["markets"]
    for coin, rows in markets.items():
        all_rows = rows.get("all") or {}
        flow = {int(hour): row.get("trades_usd_per_hour") for hour, row in all_rows.items()}
        spread = {
            int(hour): (row.get("size_spread_bps_p50") or {}).get(str(args.notionals[0]))
            for hour, row in all_rows.items()
        }
        window = active_hours(flow, spread=spread, share=args.share)
        weekday = {int(hour): row.get("trades_usd_per_hour") for hour, row in (rows.get("weekday") or {}).items()}
        rows["active_hours"] = {
            **window,
            "weekday_ranges": active_hours(weekday, share=args.share)["ranges"],
        }
    result["active_hours"] = {coin: rows["active_hours"] for coin, rows in markets.items()}
    print(render_report(markets, bands_bps=tuple(args.bands), notionals=tuple(args.notionals)))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
