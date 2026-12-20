"""Build the P0 screen report from per-market/day/config JSON artifacts."""

from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path

import select_lighter


V1_VALIDATION_DAYS = ["2026-11-28", "2026-11-29", "2026-11-30",
                      "2026-12-01", "2026-12-02", "2026-12-03"]


def _fmt(x: float | None, nd: int = 3) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def build_report(run_dir: str | Path, *, feasible_tau_ms: float,
                 days: list[str] | None = None) -> str:
    """Pool each market x config over the validation days with v1's pool_and_pick."""
    root = Path(run_dir)
    days = list(days or V1_VALIDATION_DAYS)
    configs: dict[str, dict[str, dict]] = defaultdict(dict)
    effective: dict[tuple[str, str], float | None] = {}
    results: dict[str, dict[tuple[str, str], dict]] = defaultdict(dict)
    for path in sorted(root.glob("*/*/*.json")):
        try:
            artifact = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(artifact, dict) or "config" not in artifact:
            continue
        market, name = artifact["market"], artifact["config"]["name"]
        configs[market][name] = artifact["config"]
        effective[(market, name)] = artifact.get("effective_half_spread_bps")
        results[market][(artifact["day"], name)] = artifact

    expected = sum(len(c) for c in configs.values()) * len(days)
    present = sum(1 for m in results for (d, _n) in results[m] if d in days)
    partial = present < expected
    lines = ["# P0 speed-bump replay results", "", f"Run: `{root}`",
             f"Status: **{'PARTIAL' if partial else 'COMPLETE'}**; {present}/{expected} market-day-config artifacts; "
             f"{expected - present} missing. Pooling: `select_lighter.pool_and_pick` (v1 gates).",
             f"Feasible one-way latency: {feasible_tau_ms:g} ms.", "",
             "| Market | Config | Days ok | Net edge (bp) | Markout ratio | Fills | Max DD | Max IM frac | USD/day | Turnover | PnL excl best day | Half-spread bp | Failed gates | Pass |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|"]
    pooled: dict[tuple[str, str], dict] = {}
    for market in sorted(configs):
        candidates = [{"id": n, "parameters": c, "effective_half_spread_bps": effective[(market, n)]}
                      for n, c in sorted(configs[market].items())]
        picked = select_lighter.pool_and_pick(candidates, days, results[market])
        for row in picked["candidates"]:
            name, p = row["id"], row["pooled"]
            day_pnls = [d["metrics"].get("net_pnl") for d in row["days"].values() if d["status"] == "ok"]
            day_pnls = [float(x) for x in day_pnls if isinstance(x, (int, float)) and math.isfinite(x)]
            n_ok = len(day_pnls)
            excl_best = sum(day_pnls) - max(day_pnls) if day_pnls else None
            pooled[(market, name)] = {"config": configs[market][name], "edge": p["net_edge_bps"],
                                      "markout": p["markout_ratio"], "pass": row["passed"]}
            lines.append(
                f"| {market} | {name} | {n_ok}/{len(days)} | {_fmt(p['net_edge_bps'])} | {_fmt(p['markout_ratio'])} | "
                f"{p['n_fills']} | {_fmt(p['max_drawdown'], 4)} | {_fmt(p['max_initial_margin_fraction'])} | "
                f"{_fmt(p['net_pnl'] / n_ok if n_ok else None)} | {p['gross_notional']:.2f} | {_fmt(excl_best)} | "
                f"{_fmt(effective[(market, name)], 2)} | {', '.join(row['failed_gates']) or '-'} | {'yes' if row['passed'] else 'no'} |")

    stage_b = any(math.isfinite(v["markout"]) and v["markout"] < 1.0 for v in pooled.values())
    lines.extend(["", "## Stage B trigger", "",
                  f"{'Triggered' if stage_b else 'Not triggered'}: some market x config has pooled markout ratio < 1.0: {stage_b}.",
                  "", "## Tau-curves", ""])
    for market in sorted(configs):
        lines.extend([f"### {market}", "", "| Tier | τ ms | Best edge bp | Best markout ratio | Any pass |", "|---|---:|---:|---:|---|"])
        curve: dict[tuple[str, float], list[dict]] = defaultdict(list)
        for (m, _n), v in pooled.items():
            if m == market and v["config"].get("trigger") and v["config"].get("tau_s") is not None:
                curve[(v["config"]["tier"], v["config"]["tau_s"])].append(v)
        for (tier, tau), vs in sorted(curve.items()):
            lines.append(f"| {tier} | {tau * 1000:g} | {_fmt(max(v['edge'] for v in vs))} | "
                         f"{_fmt(min(v['markout'] for v in vs))} | {'yes' if any(v['pass'] for v in vs) else 'no'} |")
        lines.append("")
    premium = [v for v in pooled.values() if v["config"].get("tier") == "premium" and v["pass"]]
    reachable = [v for v in premium if (v["config"].get("tau_s") or 0) * 1000 <= feasible_tau_ms]
    verdict = "KILL" if not premium else ("PASS" if reachable else "COLOCATION-ONLY")
    lines.extend(["## Fixed interpretation verdict", "",
                  f"**{verdict}**: premium passing configs {len(premium)}; reachable at feasible τ {feasible_tau_ms:g} ms: {len(reachable)}."
                  + (" Run is PARTIAL: verdict provisional." if partial else ""),
                  "", "## Limits", "",
                  "Visible-queue replay omits hidden orders and own impact. Takers may react to our reflex; ignored. "
                  "Liquidation prints are absent. Taker delay is already in the tape prints and is not simulated. "
                  "Cancel timing in replay is approximate (v1 saw false fills after cancel requests). "
                  "In-sample screen over 38 configs: a pass only authorises a preregistered v2 holdout test."])
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--feasible-tau-ms", type=float, required=True)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--days", nargs="+")
    args = parser.parse_args(argv)
    report = build_report(args.run_dir, feasible_tau_ms=args.feasible_tau_ms, days=args.days)
    target = args.out or args.run_dir / "p0-speedbump-results.md"
    target.write_text(report, encoding="utf-8")
    print(target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
