"""Fetch settled hourly Hyperliquid funding for a finished LOB capture.

Writes ``<capture>/rules/<COIN>_funding.csv`` (``ts,rate``, signed hourly
fraction, positive = longs pay) for exactly the hour buckets
``scripts/calibrate_hl_lob.py`` requires, plus ``funding_summary.json``.

Usage: ``python scripts/fetch_hl_funding.py data/hl_daily/hl_lob_<stamp>``
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable

INFO_URL = "https://api.hyperliquid.xyz/info"


def hour_buckets(start_ts: float, end_ts: float) -> tuple[int, ...]:
    """Hour boundaries calibrate_hl_lob.py's funding_coverage gate expects."""
    if not 0 < end_ts - start_ts <= 86400:
        raise ValueError("window must be in (0, 86400] seconds")
    return tuple(
        h * 3600
        for h in range(math.floor(start_ts / 3600) + 1, math.floor(end_ts / 3600) + 1)
    )


def parse_fundings(payload: Any) -> dict[int, float]:
    """Map settlement hour ts (seconds) -> signed hourly fraction."""
    if not isinstance(payload, list):
        raise ValueError("fundingHistory response is not a list")
    rates: dict[int, float] = {}
    for row in payload:
        if not isinstance(row, dict):
            raise ValueError(f"bad funding row: {row}")
        rate = float(row["fundingRate"])
        ts_ms = int(row["time"])
        if not math.isfinite(rate) or ts_ms <= 0:
            raise ValueError(f"bad funding row: {row}")
        # Hyperliquid settles on the hour with minor ms jitter; snap to hour bucket.
        hour_ts = int(round((ts_ms / 1000.0) / 3600.0)) * 3600
        rates[hour_ts] = rate
    return rates


def fetch_fundings(coin: str, start_ms: int, end_ms: int, timeout: float = 10.0) -> Any:
    body = json.dumps(
        {"type": "fundingHistory", "coin": coin, "startTime": start_ms, "endTime": end_ms}
    ).encode("utf-8")
    request = urllib.request.Request(
        INFO_URL,
        data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_capture_funding(
    capture_dir: Path,
    fetch: Callable[[str, int, int], Any] = fetch_fundings,
    attempts: int = 1,
    retry_delay_s: float = 120.0,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    summary = json.loads((capture_dir / "summary.json").read_text())
    start_ts = summary["started_at_ms"] / 1000.0
    end_ts = summary["finished_at_ms"] / 1000.0
    planned_end_ts = summary.get("planned_end_ts")
    if planned_end_ts is not None:
        if (
            not isinstance(planned_end_ts, (int, float))
            or not math.isfinite(planned_end_ts)
            or planned_end_ts <= start_ts
        ):
            raise ValueError("planned_end_ts must be finite and after started_at_ms")
        end_ts = min(end_ts, float(planned_end_ts))
    duration_s = summary.get("duration_s")
    if isinstance(duration_s, (int, float)) and duration_s > 0:
        end_ts = min(end_ts, start_ts + float(duration_s))

    hours = hour_buckets(start_ts, end_ts)
    coins = summary.get("symbols") or summary.get("coins") or []
    rules_dir = capture_dir / "rules"
    rules_dir.mkdir(exist_ok=True)
    missing = []
    for coin in coins:
        rates: dict[int, float] = {}
        for attempt in range(attempts if hours else 1):
            if hours:
                rates = parse_fundings(
                    fetch(coin, (hours[0] - 3600) * 1000, (hours[-1] + 3600) * 1000)
                )
            if all(h in rates for h in hours) or attempt + 1 == attempts:
                break
            sleep(retry_delay_s)
        with (rules_dir / f"{coin}_funding.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["ts", "rate"])
            for hour in hours:
                if hour in rates:
                    writer.writerow([hour, rates[hour]])
                else:
                    missing.append({"coin": coin, "ts": hour})

    result = {
        "source": INFO_URL,
        "units": "signed hourly fraction; positive = longs pay",
        "coins": list(coins),
        "expected_hours": list(hours),
        "missing": missing,
        "passed": not missing,
    }
    (rules_dir / "funding_summary.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dir", type=Path)
    result = fetch_capture_funding(parser.parse_args().capture_dir, attempts=6)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
