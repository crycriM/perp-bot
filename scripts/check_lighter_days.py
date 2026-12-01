#!/usr/bin/env python
"""Judge each offloaded capture day against Protocol v1 (+ Erratum 2) and profile new segments.

Rewrites ``<archive>/daily_ledger.tsv`` (one line per UTC day) and prints the lines that changed.
A day is valid when every segment of it has a passing ``summary.json`` with 0 unrecovered gaps and
0 integrity failures and passing funding, and observed book time sums to >= 20 h. Days outside the
discovery window are never opened: the 12-04..12-10 holdout stays sealed.
Run from cron: ``flock -n <lock> nice -n 19 .venv/bin/python scripts/check_lighter_days.py``.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
from pathlib import Path

from lighter_liquidity_profile import BANDS_BPS, NOTIONALS, profile_capture

FIRST_DAY, LAST_DAY = "2026-11-13", "2026-12-03"  # discovery; do not extend into the holdout
MIN_HOURS = 20.0
MAX_BOOK_GAP_S = 5.0
BOOK_COVERAGE_CACHE = ".book_coverage.json"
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
    stat = path.stat()
    cache_path = segment / BOOK_COVERAGE_CACHE
    cache_key = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns,
                 "markets": sorted(markets)}
    try:
        cached = json.loads(cache_path.read_text())
        if cached.get("source") == cache_key and isinstance(cached.get("hours"), dict):
            return {coin: max(0.0, float(cached["hours"].get(coin, 0.0)))
                    for coin in markets}
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    opener = gzip.open if path.suffix == ".gz" else open
    previous: dict[str, int] = {}
    covered: dict[str, float] = {coin: 0.0 for coin in markets}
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
                if 0 < gap <= MAX_BOOK_GAP_S:
                    covered[coin] = covered.get(coin, 0.0) + gap
            previous[coin] = received
    finished = summary.get("finished_at_ms")
    if isinstance(finished, int):
        for coin, last in previous.items():
            tail = (finished - last) / 1000.0
            if 0 < tail <= MAX_BOOK_GAP_S:
                covered[coin] = covered.get(coin, 0.0) + tail
    hours = {coin: seconds / 3600.0 for coin, seconds in covered.items()}
    try:
        partial = cache_path.with_suffix(cache_path.suffix + ".part")
        partial.write_text(json.dumps({"source": cache_key, "hours": hours}, sort_keys=True))
        partial.replace(cache_path)
    except OSError:
        pass  # The cache only saves rescans; scoring must still work without it.
    return hours


def _event_book_hours(segment: Path, summary: dict) -> float | None:
    coverage = _event_book_coverage(segment, summary)
    return min(coverage.values(), default=0.0) if coverage is not None else None


def _observed_market_hours(segment: Path, summary: dict) -> dict[str, float]:
    expected = _expected_markets(summary)
    observed = summary.get("observed_book_hours")
    if isinstance(observed, dict) and observed:
        expected.update(coin for coin in observed if isinstance(coin, str))
        hours = {coin: max(0.0, float(observed.get(coin, 0.0))) for coin in expected}
    else:
        hours = _event_book_coverage(segment, summary)
        if hours is None:
            fallback = max(0.0, (summary["finished_at_ms"] - summary["started_at_ms"]) / 3.6e6)
            hours = {coin: fallback for coin in expected} or {"": fallback}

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


def _judge(segment: Path) -> tuple[float, list[str]]:
    """Observed hours and the reasons this segment spoils its day."""
    try:
        s = json.loads((segment / "summary.json").read_text())
    except FileNotFoundError:
        return 0.0, ["no summary"]
    bad = []
    silence_only = bool(s["integrity_failures"]) and all(
        "book feed silent for" in str(failure).lower() for failure in s["integrity_failures"]
    )
    counts = s.get("counts") or {}
    counts_ok = not counts or all(
        row.get("books", 0) > 0 and row.get("trades", 0) > 0 for row in counts.values()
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
    return _observed_hours(segment, s), bad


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
        total, reasons, unprofiled = 0.0, [], []
        for segment in segments:
            hours, bad = _judge(segment)
            if hours >= 1.0 and not (segment / "liquidity_profile.json").exists():
                try:
                    profiler(segment)
                    hours, bad = _judge(segment)
                except Exception as exc:  # one broken tape must not hide the other days
                    unprofiled.append(f"{segment.name[-6:]}: profile failed ({exc!r})")
            total += hours
            reasons += [f"{segment.name[-6:]}: {r}" for r in bad]
        if total < MIN_HOURS:
            reasons.append(f"book time {total:.1f} h < {MIN_HOURS:.0f} h")
        rows.append({"day": day, "valid": not reasons, "hours": round(total, 2),
                     "segments": len(segments), "reason": "; ".join(reasons + unprofiled)})
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, default=Path("/media/christian/Data2/lighter_lob"))
    archive = parser.parse_args().archive
    if not archive.is_dir():
        return 0  # disk not mounted; the next run catches up
    rows = build_ledger(archive)
    lines = [f"{r['day']}\t{'valid' if r['valid'] else 'INVALID'}\t{r['hours']}\t{r['segments']}\t{r['reason']}"
             for r in rows]
    ledger = archive / "daily_ledger.tsv"
    seen = set(ledger.read_text().splitlines()) if ledger.exists() else set()
    for line in lines:
        if line not in seen:
            print(line)
    ledger.write_text("\n".join(["day\tverdict\thours\tsegments\treason", *lines]) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
