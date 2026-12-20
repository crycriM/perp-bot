"""Build the P0 screen report from per-market/day/config JSON artifacts."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path


def build_report(run_dir: str | Path, *, feasible_tau_ms: float) -> str:
    root = Path(run_dir)
    rows = []
    for path in sorted(root.glob("*/*/*.json")):
        if path.name == "run_config.json":
            continue
        try:
            artifact = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if artifact.get("status") == "ok" and isinstance(artifact.get("metrics"), dict):
            rows.append(artifact)
    groups = defaultdict(list)
    all_days = set()
    for row in rows:
        config = row["config"]
        key = (row["market"], config["name"])
        groups[key].append(row)
        all_days.add(row["day"])
    expected_days = 6
    partial = len(all_days) < expected_days or any(len(v) < expected_days for v in groups.values())
    missing_count = max(0, expected_days - len(all_days))

    pooled = {}
    lines = ["# P0 speed-bump replay results", "", f"Run: `{root}`",
             f"Status: **{'PARTIAL' if partial else 'COMPLETE'}**; {len(all_days)}/{expected_days} days observed; at least {missing_count} day(s) missing.",
             f"Feasible one-way latency: {feasible_tau_ms:g} ms.", "",
             "| Market | Config | Days | Net edge (bp) | Markout ratio | Fills | DD <1% every day | Max IM frac | USD/day | Turnover | PnL excl best day | Half-spread bp | Pass |",
             "|---|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|"]
    for (market, name), artifacts in sorted(groups.items()):
        ms = [a["metrics"] for a in artifacts]
        gross = sum(float(m.get("gross_notional") or 0) for m in ms)
        net = sum(float(m.get("net_pnl") or 0) for m in ms)
        fills = sum(int(m.get("n_fills") or 0) for m in ms)
        edge = net / gross * 1e4 if gross else float("nan")
        markout_vals = [(float(m["markout_ratio"]), float(m.get("gross_notional") or 0))
                        for m in ms if isinstance(m.get("markout_ratio"), (int, float))]
        markout = (sum(x * w for x, w in markout_vals) / sum(w for _, w in markout_vals)
                   if markout_vals and sum(w for _, w in markout_vals) else float("inf"))
        dd_ok = all(float(m.get("max_drawdown", math.inf)) < 0.01 for m in ms)
        imf = max(float(m.get("max_initial_margin_fraction", math.inf)) for m in ms)
        passed = edge > 2 and markout < 0.5 and fills >= 100 and dd_ok and imf < 0.5
        best_day = max(float(m.get("net_pnl") or 0) for m in ms)
        spread = artifacts[0].get("effective_half_spread_bps", "")
        pooled[(market, name)] = {"edge": edge, "markout": markout, "fills": fills,
                                  "pass": passed, "net": net, "best": best_day,
                                  "config": artifacts[0]["config"]}
        lines.append(f"| {market} | {name} | {len(ms)} | {edge:.3f} | {markout:.3f} | {fills} | {'yes' if dd_ok else 'no'} | {imf:.3f} | {net/len(ms):.3f} | {gross:.2f} | {net-best_day:.3f} | {spread} | {'yes' if passed else 'no'} |")

    stage_b = any(v["markout"] < 1.0 for v in pooled.values())
    lines.extend(["", f"## Stage B trigger", "", f"{'Triggered' if stage_b else 'Not triggered'}: at least one market/config pooled markout ratio below 1.0 = {stage_b}.", "", "## Tau-curves", ""])
    for market in sorted({k[0] for k in pooled}):
        lines.append(f"### {market}")
        lines.append("")
        lines.append("| Tier | τ ms | Best edge bp | Best markout ratio | Best pass |")
        lines.append("|---|---:|---:|---:|---|")
        combos = defaultdict(list)
        for (m, _), v in pooled.items():
            if m == market and v["config"].get("tau_s") is not None:
                c = v["config"]
                combos[(c["tier"], c["tau_s"])].append(v)
        for (tier, tau), vs in sorted(combos.items(), key=lambda x: (x[0][0], x[0][1])):
            lines.append(f"| {tier} | {tau*1000:g} | {max(v['edge'] for v in vs):.3f} | {min(v['markout'] for v in vs):.3f} | {'yes' if any(v['pass'] for v in vs) else 'no'} |")

    premium_passes = [v for v in pooled.values() if v["config"].get("tier") == "premium" and v["pass"]]
    reachable = [v for v in premium_passes if (v["config"].get("tau_s") or 0) * 1000 <= feasible_tau_ms]
    verdict = "KILL" if not premium_passes else ("PASS" if reachable else "COLOCATION-ONLY")
    lines.extend(["", "## Fixed interpretation verdict", "", f"**{verdict}** — premium passing configs: {len(premium_passes)}; reachable at supplied feasible τ: {len(reachable)}.", "", "## Limits", "", "Visible-queue replay omits hidden orders and own impact. Takers may react to our reflex but this is ignored. Liquidation prints are absent. Taker delay is already present in tape prints and is not simulated. Cancel replay is approximate; v1 observed false fills after cancel requests."])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--feasible-tau-ms", type=float, required=True)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    report = build_report(args.run_dir, feasible_tau_ms=args.feasible_tau_ms)
    target = args.out or args.run_dir / "p0-speedbump-results.md"
    target.write_text(report, encoding="utf-8")
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
