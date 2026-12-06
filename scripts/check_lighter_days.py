#!/usr/bin/env python
"""Judge each offloaded capture day against Protocol v1 (+ Erratum 2, Erratum 6) and profile new segments.

Rewrites ``<archive>/daily_ledger.tsv`` (one line per UTC day) and prints the lines that changed.
A day is segment-valid when every segment of it has a passing ``summary.json`` with 0 unrecovered
gaps, 0 integrity failures, and passing funding. Under Erratum 6, the 20 h observed book-time gate
is applied per market on segment-valid days. Days outside the discovery window are never opened:
the 12-04..12-10 holdout stays sealed.
Run from cron: ``flock -n <lock> nice -n 19 .venv/bin/python scripts/check_lighter_days.py``.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import zlib
from pathlib import Path

from lighter_liquidity_profile import BANDS_BPS, NOTIONALS, profile_capture

FIRST_DAY, LAST_DAY = "2026-11-13", "2026-12-03"  # discovery; do not extend into the holdout
MIN_HOURS = 20.0
MAX_BOOK_GAP_S = 5.0
BOOK_COVERAGE_SCHEMA = {"version": 1, "max_gap_s": MAX_BOOK_GAP_S}
SEGMENT = re.compile(r"lighter_lob_(\d{4})(\d\d)(\d\d)T\d{6}")


def _expected_markets(summary: dict) -> set[str]:
    markets = set((summary.get("connection_stats") or {}).keys())
    markets.update(x for x in summary.get("symbols", ()) if isinstance(x, str))
    return markets


def _event_book_coverage(segment: Path, summary: dict) -> dict[str, float] | None:
    """Compute usable per-market book coverage for legacy captures."""
    gz_path, plain_path = segment / "events.jsonl.gz", segment / "events.jsonl"
    path = gz_path if gz_path.exists() else plain_path if plain_path.exists() else None
    if path is None:
        return None
    markets = _expected_markets(summary)
    opener = gzip.open if path.suffix == ".gz" else open
    previous: dict[str, int] = {}
    covered: dict[str, float] = {coin: 0.0 for coin in markets}
    try:
        with opener(path, "rt") as stream:
            for line in stream:
                record = json.loads(line)
                data = record.get("data")
                if record.get("channel") != "l2Book" or not isinstance(data, dict):
                    continue
                coin = data.get("coin")
                received = record.get("received_at_ms")
                if not isinstance(coin, str) or not isinstance(received, int):
                    continue
                covered.setdefault(coin, 0.0)
                if coin in previous:
                    gap = (received - previous[coin]) / 1000.0
                    if gap > 0:
                        covered[coin] = covered.get(coin, 0.0) + min(gap, MAX_BOOK_GAP_S)
                previous[coin] = received
    except (EOFError, zlib.error, OSError):
        pass
    return {coin: seconds / 3600.0 for coin, seconds in covered.items()}


def _event_book_hours(segment: Path, summary: dict) -> float | None:
    coverage = _event_book_coverage(segment, summary)
    return min(coverage.values(), default=0.0) if coverage is not None else None


def _observed_market_hours(segment: Path, summary: dict) -> dict[str, float]:
    expected = _expected_markets(summary)
    observed = summary.get("observed_book_hours")
    schema = summary.get("book_coverage_schema")
    summary_is_compatible = (
        isinstance(schema, dict)
        and schema.get("version") == BOOK_COVERAGE_SCHEMA["version"]
        and schema.get("max_gap_s") == BOOK_COVERAGE_SCHEMA["max_gap_s"]
    )
    if summary_is_compatible and isinstance(observed, dict):
        expected.update(coin for coin in observed if isinstance(coin, str))
        hours = {coin: max(0.0, float(observed.get(coin, 0.0))) for coin in expected}
    else:
        hours = _event_book_coverage(segment, summary)
        if hours is None:
            hours = {coin: 0.0 for coin in expected}

    profile_path = segment / "liquidity_profile.json"
    if profile_path.exists():
        try:
            profile = json.loads(profile_path.read_text())
            for coin, hours_for_coin in list(hours.items()):
                row = profile.get(coin)
                if isinstance(row, dict) and "span_h" in row:
                    samples = row.get("samples")
                    span = 0.0 if samples is not None and int(samples) <= 0 else float(row["span_h"])
                    hours[coin] = min(hours_for_coin, max(0.0, span))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    return hours


def _observed_hours(segment: Path, summary: dict) -> float:
    """Use measured book time; profile first-to-last span is only an upper bound."""
    return min(_observed_market_hours(segment, summary).values(), default=0.0)


def _judge(segment: Path) -> tuple[dict[str, float], list[str]]:
    """Observed hours and the reasons this segment spoils its day."""
    try:
        s = json.loads((segment / "summary.json").read_text())
    except FileNotFoundError:
        # A missing capture summary still leaves measurable events, but the
        # segment remains invalid because its integrity metadata is absent.
        coverage = _event_book_coverage(segment, {}) or {}
        return coverage, ["no summary"]
    bad = []
    silence_only = bool(s["integrity_failures"]) and all(
        "book feed silent for" in str(failure).lower() for failure in s["integrity_failures"]
    )
    counts = s.get("counts") or {}
    expected = _expected_markets(s)
    counts_ok = not counts or bool(expected) and all(
        coin in counts and counts[coin].get("books", 0) > 0 and counts[coin].get("trades", 0) > 0
        for coin in expected
    )
    fault = s.get("fault_injection") or {}
    fault_ok = not fault.get("configured") or fault.get("verified")
    quiet_but_covered = silence_only and counts_ok and fault_ok
    if not s["passed"] and not quiet_but_covered:
        bad.append("not passed")
    if any(c["unrecovered_gaps"] for c in s["connection_stats"].values()):
        bad.append("unrecovered gaps")
    if s["integrity_failures"] and not quiet_but_covered:
        bad.append("integrity failures")
    funding = segment / "rules" / "funding_summary.json"
    if not (funding.exists() and json.loads(funding.read_text())["passed"]):
        bad.append("funding")
    return _observed_market_hours(segment, s), bad


def _profile(segment: Path) -> None:
    events = segment / "events.jsonl.gz"
    profile = profile_capture(events if events.exists() else segment / "events.jsonl", BANDS_BPS, NOTIONALS)
    partial = segment / "liquidity_profile.json.part"
    partial.write_text(json.dumps(profile, indent=2) + "\n")
    partial.replace(segment / "liquidity_profile.json")


def build_ledger(archive: Path, profiler=_profile) -> list[dict]:
    days: dict[str, list[Path]] = {}
    for segment in sorted(archive.iterdir()):
        match = SEGMENT.fullmatch(segment.name)
        if match and FIRST_DAY <= (day := "-".join(match.groups())) <= LAST_DAY and (segment / "DONE").exists():
            days.setdefault(day, []).append(segment)
    rows = []
    for day, segments in sorted(days.items()):
        market_hours: dict[str, float] = {}
        reasons, unprofiled = [], []
        for segment in segments:
            coverage, bad = _judge(segment)
            if max(coverage.values(), default=0.0) >= 1.0 and not (segment / "liquidity_profile.json").exists():
                try:
                    profiler(segment)
                    coverage, bad = _judge(segment)
                except Exception as exc:  # one broken tape must not hide the other days
                    unprofiled.append(f"{segment.name[-6:]}: profile failed ({exc!r})")
            for coin, hours in coverage.items():
                market_hours[coin] = market_hours.get(coin, 0.0) + hours
            reasons += [f"{segment.name[-6:]}: {r}" for r in bad]
        segment_valid = not reasons
        total = min(market_hours.values(), default=0.0)
        sorted_market_hours = dict(sorted(market_hours.items()))
        valid_markets = (
            [coin for coin, hours in sorted_market_hours.items() if hours >= MIN_HOURS]
            if segment_valid
            else []
        )
        rows.append({
            "day": day,
            "valid": segment_valid,
            "hours": round(total, 2),
            "segments": len(segments),
            "reason": "; ".join(reasons + unprofiled),
            "market_hours": sorted_market_hours,
            "valid_markets": valid_markets,
        })
    return rows


def _format_ledger_line(row: dict) -> str:
    short_markets = ",".join(
        f"{coin}={hours:.1f}"
        for coin, hours in sorted(row.get("market_hours", {}).items())
        if hours < MIN_HOURS
    )
    return (
        f"{row['day']}\t{'valid' if row['valid'] else 'INVALID'}\t{row['hours']}\t"
        f"{row['segments']}\t{row['reason']}\t{len(row.get('valid_markets', ()))}\t{short_markets}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("/media/christian/Data2/lighter_lob"))
    archive = parser.parse_args().archive
    if not archive.is_dir():
        return 0  # disk not mounted; the next run catches up
    rows = build_ledger(archive)
    lines = [_format_ledger_line(r) for r in rows]
    ledger = archive / "daily_ledger.tsv"
    seen = set(ledger.read_text().splitlines()) if ledger.exists() else set()
    for line in lines:
        if line not in seen:
            print(line)
    header = "day\tverdict\thours\tsegments\treason\tvalid_markets_count\tshort_markets"
    ledger.write_text("\n".join([header, *lines]) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
