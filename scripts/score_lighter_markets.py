#!/usr/bin/env python
"""Score discovery-window Lighter markets under frozen Protocol v1.

Only valid days from ``check_lighter_days.build_ledger`` are scored. The
ledger receives a profiler that always raises, so this script cannot create
or update a profile in the archive. It reads profiles only for discovery
segments belonging to valid days; it never opens data outside 2026-11-13
through 2026-12-03 and never accesses ``lighter_lob_holdout``.

When a day contains multiple profiled segments, each daily metric is the
span_h-weighted mean of the segment values. This combines rates over observed
book time and gives the daily spread and fillable fraction the same
time-weighted treatment. Segments without a profile, such as short restart
stubs, contribute no profile value. Daily market statistics are then
computed over valid days; a market's day count (threshold 14) is the number
of valid days it has profile data for. Missing daily $5k spread values are excluded from
the S5 median and listed explicitly.

Percentile ranks use average ranks for ties, scaled to [0, 1] with
rank(method="average") / (n - 1); a single ranked market receives 0.5.
The L ranking pool is the scored non-control markets that have both F and
S5. If fewer than 16 qualify, all available markets form the pool. Crypto
markets are discovered profile symbols other than the controls and the four
named RWA markets. Cohorts sort by descending L, then market name; when
fewer than 12 crypto markets are scored, they are divided into three
near-equal groups in that order. RWA markets retain their own label.
V uses population standard deviation divided by the mean of daily touch
spreads; it is null when the mean is zero or unavailable.
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
from pathlib import Path
from typing import Any

from check_lighter_days import FIRST_DAY, LAST_DAY, SEGMENT, build_ledger

MIN_VALID_DAYS = 14
CONTROLS = {"ETH", "BTC", "SOL"}
RWA = {"CRCL", "COIN", "XAU", "QQQ"}


def _no_profile(_segment: Path) -> None:
    raise RuntimeError("scoring must not profile or write to the archive")


def _read_profile(segment: Path) -> dict[str, Any] | None:
    profile_path = segment / "liquidity_profile.json"
    if not profile_path.is_file():
        return None
    try:
        data = json.loads(profile_path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _lookup_number(mapping: Any, key: str) -> float | None:
    if not isinstance(mapping, dict):
        return None
    return _number(mapping.get(key))


def _segment_values(profile: dict[str, Any], span_h: float) -> dict[str, dict[str, float | None]]:
    values: dict[str, dict[str, float | None]] = {}
    for market, row in profile.items():
        if not isinstance(market, str) or not isinstance(row, dict):
            continue

        profile_span = _number(row.get("span_h"))
        weight = profile_span if profile_span is not None and profile_span > 0 else span_h
        if weight <= 0:
            continue

        s5 = _lookup_number(row.get("size_spread_bps_p50"), "5000")
        fill = _lookup_number(row.get("size_fillable_frac"), "5000")
        touch = _number(row.get("spread_bps_p50"))

        rate = _number(row.get("trades_usd_per_hour"))
        if rate is None:
            volume = _number(row.get("trades_usd"))
            rate = volume / weight if volume is not None else None

        values[market] = {
            "weight": weight,
            "s5_bps": s5,
            "trade_usd_per_hour": rate,
            "touch_spread_bps": touch,
            "fillable_frac_5k": fill,
        }
    return values


def _weighted_daily(rows: list[dict[str, float | None]]) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    for key in ("s5_bps", "trade_usd_per_hour", "touch_spread_bps", "fillable_frac_5k"):
        present = [
            (row[key], row["weight"])
            for row in rows
            if row.get(key) is not None and row.get("weight") is not None
        ]
        total_weight = sum(weight for _, weight in present)
        result[key] = (
            sum(value * weight for value, weight in present) / total_weight
            if total_weight > 0
            else None
        )
    return result


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _percentile_ranks(values: dict[str, float]) -> dict[str, float]:
    if not values:
        return {}
    ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
    result: dict[str, float] = {}
    i = 0
    while i < len(ordered):
        j = i + 1
        while j < len(ordered) and ordered[j][1] == ordered[i][1]:
            j += 1
        average_zero_based_rank = (i + j - 1) / 2
        percentile = (
            average_zero_based_rank / (len(ordered) - 1)
            if len(ordered) > 1
            else 0.5
        )
        for market, _ in ordered[i:j]:
            result[market] = percentile
        i = j
    return result


def score_archive(archive: Path, minimum_days: int = MIN_VALID_DAYS) -> dict[str, Any]:
    """Return discovery-only scores and the ledger's invalid-day records."""
    archive = Path(archive)
    ledger = build_ledger(archive, profiler=_no_profile) if archive.is_dir() else []
    valid_days = {row["day"] for row in ledger if row.get("valid")}
    valid_markets_by_day = {
        row["day"]: set(row.get("valid_markets", ()))
        for row in ledger
        if row.get("valid")
    }
    market_hours_by_day = {
        row["day"]: dict(row.get("market_hours", {}))
        for row in ledger
        if row.get("valid")
    }
    invalid_days = [
        {"day": row.get("day"), "hours": row.get("hours"), "reason": row.get("reason", "")}
        for row in ledger
        if not row.get("valid")
    ]

    segments_by_day: dict[str, list[Path]] = {}
    if archive.is_dir():
        for segment in sorted(archive.iterdir()):
            match = SEGMENT.fullmatch(segment.name)
            if not match:
                continue
            day = "-".join(match.groups())
            if FIRST_DAY <= day <= LAST_DAY and day in valid_days and (segment / "DONE").exists():
                segments_by_day.setdefault(day, []).append(segment)

    raw_daily: dict[str, list[dict[str, Any]]] = {}
    profiled_days: set[str] = set()
    profiled_days_by_market: dict[str, set[str]] = {}
    seen_markets: set[str] = set()
    for day in sorted(valid_days):
        seen_markets.update(market_hours_by_day.get(day, ()))
        day_valid_markets = valid_markets_by_day.get(day, set())
        for segment in segments_by_day.get(day, []):
            try:
                summary_data = json.loads((segment / "summary.json").read_text())
                start = int(summary_data["started_at_ms"])
                finish = int(summary_data["finished_at_ms"])
                segment_hours = max(0.0, (finish - start) / 3_600_000)
            except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
                continue
            profile = _read_profile(segment)
            if profile is None:
                continue
            profiled_days.add(day)
            for market, values in _segment_values(profile, segment_hours).items():
                seen_markets.add(market)
                profiled_days_by_market.setdefault(market, set()).add(day)
                if market in day_valid_markets:
                    raw_daily.setdefault(market, []).append({"day": day, **values})

    markets: dict[str, Any] = {}
    all_markets = sorted(seen_markets)
    for market in all_markets:
        by_day: dict[str, list[dict[str, float | None]]] = {}
        for row in raw_daily.get(market, ()):
            by_day.setdefault(row["day"], []).append(row)

        daily = []
        for day in sorted(valid_days):
            if market not in valid_markets_by_day.get(day, set()):
                continue
            rows = by_day.get(day, [])
            if not rows:
                continue
            daily.append({"day": day, **_weighted_daily(rows)})

        short_days = [
            day
            for day in sorted(valid_days)
            if market not in valid_markets_by_day.get(day, set())
            and (
                market in market_hours_by_day.get(day, {})
                or day in profiled_days_by_market.get(market, set())
            )
        ]

        s5_days = [row for row in daily if row["s5_bps"] is not None]
        missing_s5_days = [row["day"] for row in daily if row["s5_bps"] is None]
        fills = [row["fillable_frac_5k"] for row in daily if row["fillable_frac_5k"] is not None]
        rates = [row["trade_usd_per_hour"] for row in daily if row["trade_usd_per_hour"] is not None]
        touches = [row["touch_spread_bps"] for row in daily if row["touch_spread_bps"] is not None]

        mean_touch = statistics.mean(touches) if touches else None
        v = (
            statistics.pstdev(touches) / mean_touch
            if mean_touch not in (None, 0)
            else None
        )
        day_list = [row["day"] for row in daily]
        valid_day_count = len(day_list)  # per market: segment-valid days with >= 20h and profile data
        split = (2 * valid_day_count) // 3
        train_days = day_list[:split]
        validation_days = day_list[split:]
        scored = valid_day_count >= minimum_days

        markets[market] = {
            "status": "scored" if scored else "unscored",
            "scored": scored,
            "valid_days": valid_day_count,
            "short_days": short_days,
            "train_days": train_days,
            "validation_days": validation_days,
            "s5_bps": _median([row["s5_bps"] for row in s5_days]),
            "f_usd_per_hour": _median(rates),
            "v": v,
            "mean_fillable_frac_5k": statistics.mean(fills) if fills else None,
            "missing_s5_days": missing_s5_days,
            "candidate": bool(
                scored
                and fills
                and statistics.mean(fills) >= 0.95
                and _median(rates) is not None
                and _median(rates) >= 5000
            ),
            "daily": daily,
            "label": (
                "control"
                if market in CONTROLS
                else "RWA"
                if market in RWA
                else "crypto"
            ),
            "l": None,
            "cohort": "control" if market in CONTROLS else "RWA" if market in RWA else None,
        }

    scored_noncontrols = {
        market: data
        for market, data in markets.items()
        if market not in CONTROLS
        and data["status"] == "scored"
        and data["s5_bps"] is not None
        and data["f_usd_per_hour"] is not None
    }
    f_ranks = _percentile_ranks(
        {market: data["f_usd_per_hour"] for market, data in scored_noncontrols.items()}
    )
    s5_ranks = _percentile_ranks(
        {market: -data["s5_bps"] for market, data in scored_noncontrols.items()}
    )
    for market in scored_noncontrols:
        markets[market]["l"] = (f_ranks[market] + s5_ranks[market]) / 2

    crypto = [
        market
        for market in scored_noncontrols
        if market not in RWA
    ]
    crypto.sort(key=lambda market: (-markets[market]["l"], market))
    count = len(crypto)
    for index, market in enumerate(crypto):
        group = min(2, (index * 3) // count) if count else 0
        markets[market]["cohort"] = ("high", "mid", "low")[group]

    short_days_by_market = {
        market: data["short_days"]
        for market, data in markets.items()
        if data["short_days"]
    }

    return {
        "protocol": "Protocol v1 (2026-11-19)",
        "window": {"first_day": FIRST_DAY, "last_day": LAST_DAY},
        "status": "scored" if any(data["scored"] for data in markets.values()) else "provisional",
        "valid_days": len(valid_days),
        "minimum_valid_days": minimum_days,
        "invalid_days": invalid_days,
        "short_days_by_market": short_days_by_market,
        # valid days with no readable profile at all: run check_lighter_days.py first
        "unprofiled_days": sorted(valid_days - profiled_days),
        "markets": markets,
    }


def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "—"
    return f"{value:.{digits}f}" if isinstance(value, (int, float)) else str(value)


def render_markdown(result: dict[str, Any]) -> str:
    lines = [
        f"Status: **{result['status']}** ({result['valid_days']} valid discovery days; "
        f"{result['minimum_valid_days']} required).",
        "",
        "| Market | Label / cohort | Valid days | Short days | S5 (bps) | F (USD/h) | V | Mean $5k fillable | Candidate | Missing S5 days | L |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for market, data in sorted(result["markets"].items()):
        label = data["cohort"] or data["label"]
        lines.append(
            f"| {market} | {label} | {data['valid_days']} | {len(data['short_days'])} | {_fmt(data['s5_bps'])} | "
            f"{_fmt(data['f_usd_per_hour'], 1)} | {_fmt(data['v'])} | "
            f"{_fmt(data['mean_fillable_frac_5k'])} | "
            f"{'yes' if data['candidate'] else 'no'} | "
            f"{', '.join(data['missing_s5_days']) or '—'} | {_fmt(data['l'])} |"
        )
    if result["unprofiled_days"]:
        lines.extend(["", f"WARNING, valid days without a profile: {', '.join(result['unprofiled_days'])}"])
    short_by_market = result.get("short_days_by_market") or {}
    if short_by_market:
        lines.extend(["", "Short days (< 20 h observed book time):"])
        lines.extend(
            f"- {market}: {len(days)} ({', '.join(days)})"
            for market, days in sorted(short_by_market.items())
        )
    lines.extend(["", "Invalid days:"])
    if result["invalid_days"]:
        lines.extend(
            f"- {row['day']}: {row['reason'] or 'invalid'}"
            for row in result["invalid_days"]
        )
    else:
        lines.append("- None")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        type=Path,
        default=Path("/media/christian/Data2/lighter_lob"),
    )
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    result = score_archive(args.archive)
    print(render_markdown(result))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
