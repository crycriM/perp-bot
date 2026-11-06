"""Hourly Lighter funding sampler for a LOB capture window.

Lighter exposes only the *current* funding rate (``/api/v1/funding-rates``),
not a history. This sidecar runs alongside ``capture_lighter_lob.py`` and
samples that endpoint at each UTC hour boundary, writing
``rules/<COIN>_funding.csv`` with ``ts,rate`` rows covering exactly the hour
buckets ``scripts/calibrate_hl_lob.py`` requires for its ``funding_coverage``
gate.

A missed hour is never backfilled with a later rate: it stays missing and
``funding_summary.json`` reports ``passed: false``, so calibration fails loudly
instead of silently accruing wrong funding. Rows are stamped at the hour
boundary they were sampled for, even when a retry lands a few seconds later.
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

FUNDING_URL = "https://mainnet.zklighter.elliot.ai/api/v1/funding-rates"
DEFAULT_MARKET_IDS = {"ETH": 0, "BTC": 1, "SOL": 2, "CRCL": 121, "NATGAS": 158}


def hour_buckets(start_ts: float, end_ts: float) -> tuple[int, ...]:
    """Exact UTC hour boundaries required by calibrate_hl_lob.py's coverage gate.

    The gate computes ``range(floor(books[0].ts/3600)+1,
    floor(books[-1].ts/3600)+1)``. If the sidecar is launched within a few
    seconds before an hour boundary the capture's first book can fall in the
    next hour, shifting that set by one; launch away from the boundary.
    """
    start_ts, end_ts = float(start_ts), float(end_ts)
    if not 0 < end_ts - start_ts <= 86400:
        raise ValueError("duration must be in (0, 86400] seconds")
    first = math.floor(start_ts / 3600) + 1
    last = math.floor(end_ts / 3600) + 1
    return tuple(h * 3600 for h in range(first, last))


def parse_rates(payload: Any) -> dict[int, float]:
    """Map market_id -> finite hourly rate; reject a malformed response."""
    if not isinstance(payload, dict) or str(payload.get("code")) != "200":
        raise ValueError("funding-rates response code is not 200")
    rows = payload.get("funding_rates")
    if not isinstance(rows, list):
        raise ValueError("funding_rates is not a list")
    rates: dict[int, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            market_id = int(row["market_id"])
            rate = float(row["rate"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(rate):
            continue
        rates[market_id] = rate
    return rates


def fetch_rates(url: str = FUNDING_URL, timeout: float = 10.0) -> Any:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


class FundingSidecar:
    """Sample funding at each hour boundary, never backfilling a missed hour."""

    def __init__(
        self,
        output_dir: Path,
        market_ids: dict[str, int] | None = None,
        *,
        fetch: Callable[[], Any] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        now: Callable[[], float] = time.time,
        attempts: int = 3,
        retry_delay_s: float = 5.0,
    ) -> None:
        if attempts < 1:
            raise ValueError("attempts must be >= 1")
        self.output_dir = Path(output_dir)
        self.market_ids = dict(market_ids or DEFAULT_MARKET_IDS)
        self.fetch = fetch or fetch_rates
        self.sleep = sleep
        self.now = now
        self.attempts = attempts
        self.retry_delay_s = retry_delay_s
        self._writers: dict[str, tuple[Any, Any]] = {}

    def _append(self, coin: str, ts: int, rate: float) -> None:
        if coin not in self._writers:
            handle = (self.output_dir / f"{coin}_funding.csv").open("w", newline="")
            writer = csv.writer(handle)
            writer.writerow(["ts", "rate"])
            self._writers[coin] = (handle, writer)
        handle, writer = self._writers[coin]
        writer.writerow([ts, rate])
        handle.flush()

    def run(self, start_ts: float, duration_s: float) -> dict:
        end_ts = float(start_ts) + float(duration_s)
        buckets = hour_buckets(start_ts, end_ts)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        missing: list[dict] = []
        errors: list[dict] = []
        sampled: list[dict] = []

        try:
            for hour in buckets:
                delay = hour - self.now()
                if delay > 0:
                    self.sleep(delay)
                elif delay < -60:
                    # Already past this boundary: a current rate is not this
                    # hour's rate. Leave it missing rather than invent one.
                    missing.extend({"coin": c, "ts": hour} for c in self.market_ids)
                    errors.append({"ts": hour, "reason": "hour boundary missed"})
                    continue

                rates = None
                for attempt in range(self.attempts):
                    try:
                        rates = parse_rates(self.fetch())
                        break
                    except Exception as exc:  # noqa: BLE001 - diagnostic only
                        errors.append({
                            "ts": hour, "attempt": attempt + 1,
                            "reason": f"{type(exc).__name__}: {exc}",
                        })
                        if attempt + 1 < self.attempts:
                            self.sleep(self.retry_delay_s)
                if rates is None:
                    missing.extend({"coin": c, "ts": hour} for c in self.market_ids)
                    continue

                for coin, market_id in self.market_ids.items():
                    if market_id not in rates:
                        missing.append({"coin": coin, "ts": hour})
                        continue
                    self._append(coin, hour, rates[market_id])
                    sampled.append({"coin": coin, "ts": hour})
        finally:
            for handle, _ in self._writers.values():
                handle.close()

        summary = {
            "source": FUNDING_URL,
            "market_ids": self.market_ids,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "expected_hours": list(buckets),
            "sampled": sampled,
            "missing": missing,
            "errors": errors,
            "passed": not missing,
        }
        (self.output_dir / "funding_summary.json").write_text(
            json.dumps(summary, indent=2) + "\n"
        )
        return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True,
                        help="capture rules/ directory (receives <COIN>_funding.csv)")
    parser.add_argument("--start-ts", type=float, default=None,
                        help="capture start, epoch seconds (default: now)")
    parser.add_argument("--duration-s", type=float, default=21900.0)
    parser.add_argument("--symbols", nargs="+", default=list(DEFAULT_MARKET_IDS))
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--retry-delay-s", type=float, default=5.0)
    parser.add_argument("--url", default=FUNDING_URL)
    args = parser.parse_args()
    unknown = [s for s in args.symbols if s.upper() not in DEFAULT_MARKET_IDS]
    if unknown:
        parser.error(f"unknown symbols: {unknown}")
    market_ids = {s.upper(): DEFAULT_MARKET_IDS[s.upper()] for s in args.symbols}
    start = args.start_ts if args.start_ts is not None else time.time()
    sidecar = FundingSidecar(
        args.output_dir, market_ids,
        fetch=lambda: fetch_rates(args.url),
        attempts=args.attempts, retry_delay_s=args.retry_delay_s,
    )
    summary = sidecar.run(start, args.duration_s)
    print(json.dumps(summary, indent=2))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
