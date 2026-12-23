"""CLI for real-tape P1 discovery, validation, and confirmation replay.

Streams multi-segment archives under ``/mnt/data2/{external_leaders,lighter_lob,hl_lob}``,
enforces the sealed holdout guard (2027-01-14..2027-01-27), fits strictly causal
``mm_core.informed_flow`` models on training days, replays Arms A-F via
``perp_bot.p1_arms``, evaluates §5 gates via ``perp_bot.p1_evaluation`` (8-pair IUT
Bonferroni alpha = 0.05/8), and writes scorecard + machine-readable artifacts.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Optional

from perp_bot.p1_evaluation import DEFAULT_BOOTSTRAP_REPS, DEFAULT_BOOTSTRAP_SEED
from perp_bot.p1_real_tape import run_p1_pipeline


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True, help="Root containing external_leaders/, lighter_lob/, hl_lob/")
    parser.add_argument("--target", choices=("lighter", "hl"), required=True)
    parser.add_argument("--coin", required=True, help="Panel coin symbol (e.g. ETH, ENA, SUI, AAVE)")
    parser.add_argument("--train-days", nargs="+", required=True, help="Training UTC days (YYYY-MM-DD or YYYYMMDD)")
    parser.add_argument("--eval-days", nargs="+", required=True, help="Evaluation UTC days (YYYY-MM-DD or YYYYMMDD)")
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--half-spread-bps", type=float, default=2.5)
    parser.add_argument("--arms", default="A,B,C_D,C_E,C_F,D,E,F", help="Comma-separated arms to replay")
    parser.add_argument("--target-uptime", type=float, default=0.10)
    parser.add_argument("--decision-interval-s", type=float, default=1.0)
    parser.add_argument("--action-delay-s", type=float, default=0.0)
    parser.add_argument("--place-latency-s", type=float, default=0.0)
    parser.add_argument("--cancel-latency-s", type=float, default=0.0)
    parser.add_argument("--strict-trade-through", action="store_true", default=None)
    parser.add_argument("--run-stresses", action="store_true")
    parser.add_argument("--run-latency-sweep", action="store_true")
    parser.add_argument("--bootstrap-reps", type=int, default=DEFAULT_BOOTSTRAP_REPS)
    parser.add_argument("--bootstrap-seed", type=int, default=DEFAULT_BOOTSTRAP_SEED)
    parser.add_argument("--monthly-opex-usd", type=float, default=0.0)
    parser.add_argument("--l2", type=float, default=10.0)
    parser.add_argument(
        "--allow-holdout",
        action="store_true",
        help="Explicitly unlock sealed holdout days (2027-01-14..2027-01-27) for one-shot confirmation only.",
    )
    args = parser.parse_args(argv)

    arms = tuple(a.strip() for a in args.arms.split(",") if a.strip())
    summary = run_p1_pipeline(
        archive_root=args.archive_root,
        target=args.target,
        coin=args.coin,
        train_days=args.train_days,
        eval_days=args.eval_days,
        output_dir=args.output_dir,
        base_half_spread_bps=args.half_spread_bps,
        arms=arms,
        target_uptime=args.target_uptime,
        decision_interval_s=args.decision_interval_s,
        action_delay_s=args.action_delay_s,
        place_latency_s=args.place_latency_s,
        cancel_latency_s=args.cancel_latency_s,
        strict_trade_through=args.strict_trade_through,
        run_stresses=args.run_stresses,
        run_latency_sweep_flag=args.run_latency_sweep,
        bootstrap_reps=args.bootstrap_reps,
        bootstrap_seed=args.bootstrap_seed,
        monthly_opex_usd=args.monthly_opex_usd,
        allow_holdout=args.allow_holdout,
        l2=args.l2,
    )
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
