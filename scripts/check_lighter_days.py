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
SEGMENT = re.compile(r"lighter_lob_(\d{4})(\d\d)(\d\d)T\d{6}")


def _event_book_hours(segment: Path, summary: dict) -> float | None:
    """Compute usable book coverage for legacy captures with a 5-second gap gate."""
    gz_path, plain_path = segment / "events.jsonl.gz", segment / "events.jsonl"
    path = gz_path if gz_path.exists() else plain_path if plain_path.exists() else None
    if path is None:
        return None
    opener = gzip.open if path.suffix == ".gz" else open
    previous: dict[str, int] = {}
    covered: dict[str, float] = {}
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
    return min((seconds / 3600.0 for seconds in covered.values()), default=0.0)


def _observed_hours(segment: Path, summary: dict) -> float:
    """Use measured book time; profile first-to-last span is only an upper bound."""
    profile_path = segment / "liquidity_profile.json"
    profile_hours = None
    if profile_path.exists():
        try:
            profile = json.loads(profile_path.read_text())
            if isinstance(profile, dict) and profile:
                spans_h = []
                for m in profile.values():
                    if isinstance(m, dict) and "span_h" in m:
                        samples = m.get("samples")
                        if samples is not None and int(samples) <= 0:
                            spans_h.append(0.0)
                        else:
                            spans_h.append(float(m["span_h"]))
                if spans_h:
                    profile_hours = max(0.0, min(spans_h))
                elif profile:
                    profile_hours = 0.0
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            pass
    obs = summary.get("observed_book_hours")
    if isinstance(obs, dict) and obs:
        observed_hours = max(0.0, min(float(v) for v in obs.values()))
    else:
        observed_hours = _event_book_hours(segment, summary)
        if observed_hours is None:
            observed_hours = max(0.0, (summary["finished_at_ms"] - summary["started_at_ms"]) / 3.6e6)
    return min(observed_hours, profile_hours) if profile_hours is not None else observed_hours


def _judge(segment: Path) -> tuple[float, list[str]]:
    """Observed hours and the reasons this segment spoils its day."""
    try:
        s = json.loads((segment / "summary.json").read_text())
    except FileNotFoundError:
        return 0.0, ["no summary"]
    bad = []
    if not s["passed"]:
        bad.append("not passed")
    if any(c["unrecovered_gaps"] for c in s["connection_stats"].values()):
        bad.append("unrecovered gaps")
    if s["integrity_failures"]:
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
