"""Fetch settled hourly Lighter funding for a finished LOB capture.

Writes ``<capture>/rules/<COIN>_funding.csv`` (``ts,rate``, signed hourly
fraction, the unit the backtest accrues) for exactly the hour buckets
``scripts/calibrate_hl_lob.py`` requires, plus ``funding_summary.json``.

Source is ``/api/v1/fundings`` (settled history): ``rate`` is in percent and
unsigned, ``direction`` names the paying side. Do not use ``/funding-rates``:
it is an 8h-normalised forecast of the next settlement (8x the hourly rate).
A missing settlement hour is never invented; it fails ``passed``.

Usage: ``python scripts/fetch_lighter_funding.py data/lighter_lob_<stamp>``
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable

from capture_lighter_lob import DEFAULT_SYMBOLS, MAINNET_REST

FUNDINGS_URL = f"{MAINNET_REST}/api/v1/fundings"
SIGN = {"long": 1.0, "short": -1.0}


def hour_buckets(start_ts: float, end_ts: float) -> tuple[int, ...]:
    """Hour boundaries calibrate_hl_lob.py's funding_coverage gate expects."""
    if not 0 < end_ts - start_ts <= 86400:
        raise ValueError("window must be in (0, 86400] seconds")
    return tuple(h * 3600 for h in range(math.floor(start_ts / 3600) + 1,
                                         math.floor(end_ts / 3600) + 1))


def parse_fundings(payload: Any) -> dict[int, float]:
    """Map settlement ts -> signed hourly fraction; reject anything malformed."""
    if not isinstance(payload, dict) or str(payload.get("code")) != "200":
        raise ValueError("fundings response code is not 200")
    rows = payload.get("fundings")
    if not isinstance(rows, list):
        raise ValueError("fundings is not a list")
    rates = {}
    for row in rows:
        rate = float(row["rate"]) / 100
        if not math.isfinite(rate) or row.get("direction") not in SIGN:
            raise ValueError(f"bad funding row: {row}")
        rates[int(row["timestamp"])] = SIGN[row["direction"]] * rate
    return rates


def fetch_fundings(market_id: int, start_ts: int, end_ts: int, timeout: float = 10.0) -> Any:
    query = urllib.parse.urlencode({
        "market_id": market_id, "resolution": "1h", "start_timestamp": start_ts,
        "end_timestamp": end_ts, "count_back": (end_ts - start_ts) // 3600 + 1,
    })
    request = urllib.request.Request(f"{FUNDINGS_URL}?{query}", headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def fetch_capture_funding(capture_dir: Path,
                          fetch: Callable[[int, int, int], Any] = fetch_fundings,
                          attempts: int = 1, retry_delay_s: float = 120.0,
                          sleep: Callable[[float], None] = time.sleep) -> dict:
    summary = json.loads((capture_dir / "summary.json").read_text())
    start_ts = summary["started_at_ms"] / 1000
    end_ts = summary["finished_at_ms"] / 1000
    planned_end_ts = summary.get("planned_end_ts")
    if planned_end_ts is not None:
        if (not isinstance(planned_end_ts, (int, float))
                or not math.isfinite(planned_end_ts) or planned_end_ts <= start_ts):
            raise ValueError("planned_end_ts must be finite and after started_at_ms")
        end_ts = min(end_ts, float(planned_end_ts))
    duration_s = summary.get("duration_s")
    if isinstance(duration_s, (int, float)) and duration_s > 0:
        end_ts = min(end_ts, start_ts + float(duration_s))
    hours = hour_buckets(start_ts, end_ts)
    rules_dir = capture_dir / "rules"
    rules_dir.mkdir(exist_ok=True)
    missing = []
    for coin in summary["symbols"]:
        market_id = DEFAULT_SYMBOLS[coin]
        # Pad by an hour each side; the endpoint's end bound is exclusive.
        for attempt in range(attempts if hours else 1):
            rates = parse_fundings(fetch(market_id, hours[0] - 3600, hours[-1] + 3600)) if hours else {}
            if all(h in rates for h in hours) or attempt + 1 == attempts:
                break
            sleep(retry_delay_s)  # the newest settlement may not be published yet
        with (rules_dir / f"{coin}_funding.csv").open("w", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(["ts", "rate"])
            for hour in hours:
                if hour in rates:
                    writer.writerow([hour, rates[hour]])
                else:
                    missing.append({"coin": coin, "ts": hour})
    result = {
        "source": FUNDINGS_URL,
        "units": "signed hourly fraction; positive = longs pay",
        "market_ids": {coin: DEFAULT_SYMBOLS[coin] for coin in summary["symbols"]},
        "expected_hours": list(hours),
        "missing": missing,
        "passed": not missing,
    }
    (rules_dir / "funding_summary.json").write_text(json.dumps(result, indent=2) + "\n")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dir", type=Path)
    # A capture ending on the hour is fetched seconds after it: wait up to ~10 min for the last row.
    result = fetch_capture_funding(parser.parse_args().capture_dir, attempts=6)
    print(json.dumps(result, indent=2))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
