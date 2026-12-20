"""Offline receipt-lag and Stage 3 harness latency summaries for P0b."""

from __future__ import annotations

import argparse
import gzip
import json
import math
from collections import defaultdict
from pathlib import Path

from p0_speedbump import assert_safe_path


def percentile_summary(values: list[float]) -> dict:
    values = sorted(values)
    if not values:
        return {"p50_ms": None, "p95_ms": None, "p99_ms": None, "n": 0}

    def q(p):
        index = (len(values) - 1) * p
        lo, hi = math.floor(index), math.ceil(index)
        return round(values[lo] + (values[hi] - values[lo]) * (index - lo), 6)
    return {"p50_ms": q(.5), "p95_ms": q(.95), "p99_ms": q(.99), "n": len(values)}


def _read_capture(path: Path, market: str, every: int, store: dict, hourly: dict) -> None:
    open_fn = gzip.open if path.suffix == ".gz" else open
    with open_fn(path, "rt", encoding="utf-8") as stream:
        for line_no, line in enumerate(stream):
            if line_no % every:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            channel, data = record.get("channel"), record.get("data")
            received = record.get("received_at_ms")
            if received is None:
                continue
            rows = data if channel == "trades" and isinstance(data, list) else [data]
            for row in rows:
                if not isinstance(row, dict) or row.get("coin") != market:
                    continue
                if channel == "l2Book":
                    venue = row.get("time")
                    kind = "books"
                elif channel == "trades":
                    venue = row.get("time")
                    kind = "trades"
                else:
                    continue
                if venue is None:
                    continue
                lag = float(received) - float(venue)
                store[market][kind].append(lag)
                if market == "ETH":
                    hour = int(float(venue) // 3_600_000) % 24
                    hourly[hour][kind].append(lag)


def collect(cache: Path, v1_dir: Path, harness: Path, *, sample_every: int = 100,
            selected_days: list[str] | None = None) -> dict:
    selection = json.loads(assert_safe_path(v1_dir / "selection.json").read_text())["markets"]
    markets = [m for m in ("ETH", "BTC", "SOL", "HYPE", "ENA", "XAU", "COIN") if m in selection]
    all_days = sorted({d for m in markets for d in selection[m]["train_days"]})
    days = all_days if selected_days is None else sorted(set(selected_days) & set(all_days))
    values = defaultdict(lambda: {"books": [], "trades": []})
    hourly = defaultdict(lambda: {"books": [], "trades": []})
    sampled = 0
    for day in days:
        day_dir = assert_safe_path(cache / day)
        for market in markets:
            path = assert_safe_path(day_dir / f"{market}.jsonl.gz")
            if not path.is_file():
                continue
            _read_capture(path, market, sample_every, values, hourly)
            sampled += 1
    distributions = {m: {kind: percentile_summary(v[kind]) for kind in ("books", "trades")}
                     for m, v in values.items()}
    eth_hourly = {str(h): {k: percentile_summary(v[k]) for k in ("books", "trades")}
                  for h, v in sorted(hourly.items())}

    events = defaultdict(dict)
    lifecycle = assert_safe_path(harness / "lifecycle.jsonl")
    with lifecycle.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            event = row.get("event")
            key = row.get("client_order_index")
            if key is not None and event in {"submit", "resting_confirmed", "cancel_sent", "cancel_confirmed"}:
                events[str(key)][event] = row.get("ts_ms")
    place, cancel = [], []
    for row in events.values():
        if row.get("submit") is not None and row.get("resting_confirmed") is not None:
            place.append(row["resting_confirmed"] - row["submit"])
        if row.get("cancel_sent") is not None and row.get("cancel_confirmed") is not None:
            cancel.append(row["cancel_confirmed"] - row["cancel_sent"])
    return {"sampling": {"every_nth_line": sample_every, "market_day_files": sampled,
                         "days": days, "all_discovery_days": all_days,
                         "markets": markets, "partial_day_sample": len(days) != len(all_days)},
            "receipt_lag_ms": distributions, "eth_by_utc_hour_ms": eth_hourly,
            "harness_ms": {"submit_to_resting_confirmed": percentile_summary(place),
                           "cancel_sent_to_confirmed": percentile_summary(cancel),
                           "ws_ack_separable": False,
                           "notes": "Harness lifecycle exposes submit/resting confirmation and cancel sent/confirmed timestamps; WS ack is not separately logged."}}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path, default=Path("/media/christian/Data2/lighter_cache"))
    parser.add_argument("--v1-dir", type=Path, default=Path("/media/christian/Data2/lighter_selection"))
    parser.add_argument("--harness", type=Path, default=Path("/media/christian/Data2/lighter_soak/stage3/harness"))
    parser.add_argument("--out-dir", type=Path, default=Path("/media/christian/Data2/lighter_p0/p0b"))
    parser.add_argument("--sample-every", type=int, default=100)
    parser.add_argument("--days", nargs="+")
    args = parser.parse_args(argv)
    result = collect(args.cache, args.v1_dir, args.harness, sample_every=args.sample_every,
                     selected_days=args.days)
    args.out_dir.mkdir(parents=True, exist_ok=True)
    (args.out_dir / "part_a.json").write_text(json.dumps(result, indent=2) + "\n")
    lines = ["# P0b Part A — offline latency", "", f"Sampling: every {args.sample_every}th JSONL line; {result['sampling']['market_day_files']} market-day files, sequentially.", f"Days included: {', '.join(result['sampling']['days'])}; discovery days available: {len(result['sampling']['all_discovery_days'])}.", "", "## Receipt lag (ms)", "", "| Market | Stream | N | p50 | p95 | p99 |", "|---|---|---:|---:|---:|---:|"]
    for market, streams in result["receipt_lag_ms"].items():
        for stream, s in streams.items():
            lines.append(f"| {market} | {stream} | {s['n']} | {s['p50_ms']} | {s['p95_ms']} | {s['p99_ms']} |")
    lines += ["", "ETH hourly distributions and Stage 3 lifecycle decomposition are in `part_a.json`.", "", "WS acknowledgements are not separately logged in the harness; submit→resting-confirmed and cancel-sent→cancel-confirmed are the observable lifecycle intervals."]
    (args.out_dir / "part_a.md").write_text("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
