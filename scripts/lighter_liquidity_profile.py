"""Per-market liquidity profile of a Lighter capture: spread, depth, trade flow.

One pass over ``events.jsonl[.gz]``. Book state is held on a 1 s grid (an
update gap repeats the last book), so quiet markets are weighted by time, not
by message count. Capture keeps only the top 20 levels per side: a depth band
reaching past the 20th level is truncated, so ``band_covered_frac`` reports how
often each band was fully visible; read depth only where it is ~1.0.

Usage: ``python scripts/lighter_liquidity_profile.py <capture_dir> [...]``
Writes ``<capture_dir>/liquidity_profile.json`` and prints a markdown table.
"""

from __future__ import annotations

import argparse
import gzip
import json
from pathlib import Path

BANDS_BPS = (5, 10, 25)
LEVELS = 20  # capture depth per side; fewer shown means the whole book is visible


def _pct(values: list[float], q: float):
    return sorted(values)[min(len(values) - 1, int(q * len(values)))] if values else None


def _book_state(levels, bands_bps):
    (bids, asks) = levels
    if not bids or not asks:
        return None
    bid = [(float(x["px"]), float(x["sz"])) for x in bids]
    ask = [(float(x["px"]), float(x["sz"])) for x in asks]
    mid = (bid[0][0] + ask[0][0]) / 2
    depth, covered = {}, {}
    for b in bands_bps:
        lo, hi = mid * (1 - b / 1e4), mid * (1 + b / 1e4)
        depth[b] = sum(p * s for p, s in bid if p >= lo) + sum(p * s for p, s in ask if p <= hi)
        covered[b] = ((len(bid) < LEVELS or bid[-1][0] <= lo)
                      and (len(ask) < LEVELS or ask[-1][0] >= hi))
    return (ask[0][0] - bid[0][0]) / mid * 1e4, depth, covered


def profile_capture(path: Path, bands_bps=BANDS_BPS) -> dict:
    stats: dict[str, dict] = {}
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rt") as stream:
        for line in stream:
            record = json.loads(line)
            channel, data, rx = record.get("channel"), record.get("data"), record["received_at_ms"]
            if channel == "l2Book" and isinstance(data, dict):
                s = stats.setdefault(data["coin"], _new(rx, bands_bps))
                s["last"] = rx
                while s["state"] and rx >= s["next"]:
                    spread, depth, covered = s["state"]
                    s["spread"].append(spread)
                    for b in bands_bps:
                        s["depth"][b].append(depth[b])
                        s["covered"][b].append(covered[b])
                    s["next"] += 1000
                if s["state"] is None:
                    s["next"] = rx + 1000
                s["state"] = _book_state(data["levels"], bands_bps) or s["state"]
            elif channel == "trades" and isinstance(data, list):
                for trade in data:
                    s = stats.setdefault(trade["coin"], _new(rx, bands_bps))
                    s["last"] = rx
                    if trade["tid"] in s["tids"]:
                        continue
                    s["tids"].add(trade["tid"])
                    s["usd"] += trade.get("usd_amount") or trade["px"] * trade["sz"]
                    s["minutes"].add((rx - s["first"]) // 60_000)
    return {coin: _summary(s, bands_bps) for coin, s in stats.items()}


def _new(first_ms: int, bands_bps) -> dict:
    return {"first": first_ms, "last": first_ms, "state": None, "next": 0, "spread": [], "tids": set(),
            "usd": 0.0, "minutes": set(), "depth": {b: [] for b in bands_bps}, "covered": {b: [] for b in bands_bps}}


def _summary(s: dict, bands_bps) -> dict:
    span_s = (s["last"] - s["first"]) / 1000
    n = len(s["spread"])
    return {
        "span_h": span_s / 3600,
        "samples": n,
        "spread_bps_p50": _pct(s["spread"], .5),
        "spread_bps_p95": _pct(s["spread"], .95),
        "depth_usd_p50": {str(b): _pct(s["depth"].get(b, []), .5) for b in bands_bps},
        "band_covered_frac": {str(b): (sum(s["covered"].get(b, [])) / n if n else None) for b in bands_bps},
        "trades": len(s["tids"]),
        "trades_usd": s["usd"],
        "trades_usd_per_hour": s["usd"] / (span_s / 3600) if span_s > 0 else None,
        "minutes_with_trades_frac": len(s["minutes"]) / (int(span_s // 60) + 1),
    }


def _table(profile: dict, bands_bps) -> str:
    head = ["coin", "spread p50", "spread p95"] + [f"depth ±{b}bp $k (cov)" for b in bands_bps] + ["trades", "$/h", "min w/ trades"]
    rows = ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for coin, p in sorted(profile.items(), key=lambda kv: kv[1]["spread_bps_p50"] or 1e9):
        if not p["samples"]:
            continue
        cells = [coin, f"{p['spread_bps_p50']:.2f}", f"{p['spread_bps_p95']:.2f}"]
        cells += [f"{p['depth_usd_p50'][str(b)] / 1e3:.1f} ({p['band_covered_frac'][str(b)]:.2f})" for b in bands_bps]
        cells += [str(p["trades"]), f"{p['trades_usd_per_hour']:,.0f}", f"{p['minutes_with_trades_frac']:.2f}"]
        rows.append("| " + " | ".join(cells) + " |")
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture_dirs", nargs="+", type=Path)
    parser.add_argument("--bands", nargs="+", type=int, default=list(BANDS_BPS))
    args = parser.parse_args()
    for directory in args.capture_dirs:
        events = directory / "events.jsonl.gz"
        profile = profile_capture(events if events.exists() else directory / "events.jsonl", tuple(args.bands))
        (directory / "liquidity_profile.json").write_text(json.dumps(profile, indent=2) + "\n")
        print(f"## {directory.name}\n\n{_table(profile, tuple(args.bands))}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
