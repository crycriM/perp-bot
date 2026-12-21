"""End-to-end Phase 3 integration test: mm_core.informed_flow -> p1_arms -> p1_evaluation."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
import random

from mm_core.informed_flow import (
    DislocationTracker,
    LogisticModel,
    RidgeModel,
    ToxicityRiskModel,
    compute_fill_edge,
    microprice_displacement_bps,
    purge_crossing_labels,
    short_return_bps,
)
from mm_core.inventory import Caps
from mm_core.risk_policy import RiskConfig

from perp_bot.backtest import BacktestBook, Backtrade
from perp_bot.config import PerpPairConfig
from perp_bot.p1_arms import (
    DEFAULT_LATENCY_SWEEP_MS,
    ArmReplayResult,
    ExternalSignalPoint,
    run_arm_replay,
    run_economic_stresses,
    run_latency_sweep,
)
from perp_bot.p1_evaluation import (
    CandidateResult,
    DayArmResult,
    ROUTE_FLOORS_MS,
    StressOutcomes,
    evaluate_confirmation,
    evaluate_economic_gates,
    export_day_ledger_json,
    load_day_ledger_json,
    render_scorecard_markdown,
    select_winning_arm,
    summarize_latency_curve,
)


@dataclass(frozen=True)
class _SyntheticDay:
    utc_day: str
    is_weekend: bool
    is_high_vol: bool
    books: tuple[BacktestBook, ...]
    trades: tuple[Backtrade, ...]
    funding: tuple[dict[str, float], ...]
    leader_mids_usdt: tuple[float, ...]
    fx_mids_usdcusdt: tuple[float, ...]
    timestamps: tuple[float, ...]
    target_mids: tuple[float, ...]


def _cfg() -> PerpPairConfig:
    return PerpPairConfig(
        coin="ETH",
        exchange="lighter",
        pricing_model="fixed",
        fixed_half_spread_bps=2.5,
        maker_fee_bps=0.0,
        taker_fee_bps=0.0,
        min_edge_bps=0.0,
        quote_post_only_buffer_bps=1.0,
        quote_reprice_bps=2.0,
        quote_size=0.05,
        leverage=4,
        place_latency_s=0.05,
        cancel_latency_s=0.05,
        close_slippage_bps=2.0,
        price_tick=0.01,
        caps=Caps(max_position=0.25, critical_position=0.50),
        risk=RiskConfig(max_drawdown_pct=1.0),
    )


def _generate_synthetic_days(n_days: int = 12, ticks_per_day: int = 24) -> list[_SyntheticDay]:
    """Build a deterministic 12-day multi-tick dataset with a leader dislocation signal."""
    rng = random.Random(20261222)
    base_epoch = 1_767_225_600.0  # 2026-01-01T00:00:00Z
    days: list[_SyntheticDay] = []

    for d in range(n_days):
        utc_day = f"2026-12-{d + 1:02d}"
        t0 = base_epoch + d * 86_400.0
        target_mid = 2000.0 + (d % 4) * 5.0
        leader_offset_bp = 0.0
        books: list[BacktestBook] = []
        trades: list[Backtrade] = []
        leader_mids: list[float] = []
        fx_mids: list[float] = []
        timestamps: list[float] = []
        target_mids: list[float] = []

        for k in range(ticks_per_day):
            ts = t0 + float(k)
            # Leader receives a persistent dislocation shock that target partially catches up to.
            shock_bp = rng.gauss(0.0, 2.5)
            leader_offset_bp = 0.6 * leader_offset_bp + shock_bp
            fx = 1.0005 + 0.0001 * math.sin(0.2 * k)
            leader_mid_usdt = target_mid * fx * math.exp(leader_offset_bp / 1e4)

            half_spread_bps = 0.8
            imb = 0.4 * math.tanh(leader_offset_bp / 2.0)
            bid_sz = max(0.5, 2.0 * (1.0 + imb))
            ask_sz = max(0.5, 2.0 * (1.0 - imb))
            bids = tuple(
                (round(target_mid * (1.0 - (half_spread_bps + i) / 1e4), 2), bid_sz)
                for i in range(5)
            )
            asks = tuple(
                (round(target_mid * (1.0 + (half_spread_bps + i) / 1e4), 2), ask_sz)
                for i in range(5)
            )
            books.append(BacktestBook(ts=ts, bids=bids, asks=asks, venue_ts=ts, rx_ts=ts))
            leader_mids.append(leader_mid_usdt)
            fx_mids.append(fx)
            timestamps.append(ts)
            target_mids.append(target_mid)

            # Alternate resting-crossing trades every few ticks to generate maker fills.
            if k >= 4 and k % 3 == 0:
                trade_side = "sell" if (k // 3) % 2 == 0 else "buy"
                px = bids[0][0] - 0.50 if trade_side == "sell" else asks[0][0] + 0.50
                trades.append(
                    Backtrade(
                        ts=ts + 0.5,
                        side=trade_side,
                        price=round(px, 2),
                        size=0.05,
                        venue_ts=ts + 0.5,
                        rx_ts=ts + 0.5,
                    )
                )

            # Target mid partially follows the prior leader dislocation.
            target_mid = target_mid * math.exp((0.35 * leader_offset_bp + rng.gauss(0.0, 0.4)) / 1e4)

        days.append(
            _SyntheticDay(
                utc_day=utc_day,
                is_weekend=(d % 7 in (5, 6)),
                is_high_vol=(d % 4 == 3),
                books=tuple(books),
                trades=tuple(trades),
                funding=({"ts": t0 + 12.0, "rate": 0.00001},),
                leader_mids_usdt=tuple(leader_mids),
                fx_mids_usdcusdt=tuple(fx_mids),
                timestamps=tuple(timestamps),
                target_mids=tuple(target_mids),
            )
        )
    return days


def _extract_features_and_labels(
    days: list[_SyntheticDay],
    tracker: DislocationTracker,
    horizon_ticks: int = 2,
) -> tuple[list[float], list[list[float]], list[list[float]], list[float], list[int], list[int], list[float]]:
    """Run causal DislocationTracker and extract (ts, X_ext, X_local, y_fwd, y_fill, y_toxic, y_edge)."""
    ts_all: list[float] = []
    x_ext: list[list[float]] = []
    x_loc: list[list[float]] = []
    y_fwd: list[float] = []
    y_fill: list[int] = []
    y_toxic: list[int] = []
    y_edge: list[float] = []

    for day in days:
        mid_series = list(zip(day.timestamps, day.target_mids))
        n = len(day.timestamps)
        for k in range(n):
            ts = day.timestamps[k]
            book = day.books[k]
            reading = tracker.update(
                ts_s=ts,
                leader_mid_usdt=day.leader_mids_usdt[k],
                target_mid_usdc=day.target_mids[k],
                usdcusdt_mid=day.fx_mids_usdcusdt[k],
                fx_age_s=0.1,
                max_fx_age_s=10.0,
            )
            assert not reading.fx_stale
            disloc = float(reading.dislocation_bp or 0.0)
            assert math.isfinite(disloc)

            mp_disp = microprice_displacement_bps(
                book.bids[0][0], book.bids[0][1], book.asks[0][0], book.asks[0][1]
            )
            loc_ret = short_return_bps(mid_series[: k + 1], now_s=ts, window_s=2.0)

            future_idx = min(k + horizon_ticks, n - 1)
            fwd_bp = 1e4 * math.log(day.target_mids[future_idx] / day.target_mids[k])
            bid_px = book.bids[0][0] * (1.0 - 2.0 / 1e4)
            label = compute_fill_edge(
                side="bid",
                fill_price=bid_px,
                pre_fill_mid=day.target_mids[k],
                post_mid=day.target_mids[future_idx],
                maker_fee_bp=0.0,
            )
            filled = 1 if (abs(disloc) > 1.5 or k % 4 == 0) else 0

            ts_all.append(ts)
            x_ext.append([disloc, mp_disp, loc_ret])
            x_loc.append([mp_disp, loc_ret])
            y_fwd.append(fwd_bp)
            y_fill.append(filled)
            y_toxic.append(1 if label.toxic else 0)
            y_edge.append(label.edge_bp)

    return ts_all, x_ext, x_loc, y_fwd, y_fill, y_toxic, y_edge


def _to_day_arm_result(day: _SyntheticDay, res: ArmReplayResult, wall_s: float) -> DayArmResult:
    return DayArmResult(
        utc_day=day.utc_day,
        target="lighter",
        coin="ETH",
        arm=res.arm,
        net_pnl_usd=res.net_pnl,
        gross_notional_usd=res.gross_notional,
        spread_capture_usd=res.spread_capture,
        markout_pnl_usd=res.markout_pnl,
        fee_pnl_usd=res.fee_pnl,
        funding_pnl_usd=res.funding_pnl,
        n_maker_fills=res.n_fills,
        max_drawdown=res.max_drawdown,
        peak_initial_margin_fraction=res.peak_initial_margin_fraction,
        wall_seconds=wall_s,
        resting_union_seconds=res.uptime_union * wall_s,
        bid_resting_seconds=res.uptime_bid * wall_s,
        ask_resting_seconds=res.uptime_ask * wall_s,
        two_sided_seconds=res.uptime_two_sided * wall_s,
        inventory_hours=res.inventory_hours,
        is_weekend=day.is_weekend,
        is_high_vol=day.is_high_vol,
        valid=True,
    )


def _sum_stresses(stress_maps: list[dict[str, ArmReplayResult]]) -> StressOutcomes:
    return StressOutcomes(
        halved_fills_net_pnl=sum(m["halved_fills"].net_pnl for m in stress_maps),
        doubled_adverse_markout_net_pnl=sum(m["doubled_adverse_markout"].net_pnl for m in stress_maps),
        stressed_close_slippage_net_pnl=sum(m["stressed_close_slippage"].net_pnl for m in stress_maps),
        pessimistic_queue_net_pnl=sum(m["pessimistic_queue"].net_pnl for m in stress_maps),
        p95_latency_clock_net_pnl=sum(m["p95_latency_clock"].net_pnl for m in stress_maps),
        combined_stress_net_pnl=sum(m["combined"].net_pnl for m in stress_maps),
    )


def test_p1_e2e_signal_to_scorecard() -> None:
    days = _generate_synthetic_days(n_days=12, ticks_per_day=24)
    split_day_idx = 6
    split_ts = days[split_day_idx].timestamps[0]

    # 1. Causal feature extraction + purged train/eval split via mm_core.informed_flow.
    tracker = DislocationTracker(tau_s=1800.0)
    ts_all, x_ext, x_loc, y_fwd, y_fill, y_toxic, y_edge = _extract_features_and_labels(
        days, tracker, horizon_ticks=2
    )
    train_idx, eval_idx = purge_crossing_labels(ts_all, split_ts=split_ts, horizon_s=2.0)
    assert len(train_idx) > 0
    assert len(eval_idx) == sum(len(d.timestamps) for d in days[split_day_idx:])
    assert 0 < sum(y_fill[i] for i in train_idx) < len(train_idx)
    assert 0 < sum(y_toxic[i] for i in train_idx) < len(train_idx)

    # 2. Fit external and local Ridge + ToxicityRiskModel strictly on purged training rows.
    ext_fwd_model = RidgeModel.fit([x_ext[i] for i in train_idx], [y_fwd[i] for i in train_idx], l2=1.0)
    loc_fwd_model = RidgeModel.fit([x_loc[i] for i in train_idx], [y_fwd[i] for i in train_idx], l2=1.0)

    ext_tox_model = ToxicityRiskModel(
        fill_model=LogisticModel.fit([x_ext[i] for i in train_idx], [y_fill[i] for i in train_idx], l2=1.0),
        toxic_model=LogisticModel.fit([x_ext[i] for i in train_idx], [y_toxic[i] for i in train_idx], l2=1.0),
        edge_model=RidgeModel.fit([x_ext[i] for i in train_idx], [y_edge[i] for i in train_idx], l2=1.0),
    )
    loc_tox_model = ToxicityRiskModel(
        fill_model=LogisticModel.fit([x_loc[i] for i in train_idx], [y_fill[i] for i in train_idx], l2=1.0),
        toxic_model=LogisticModel.fit([x_loc[i] for i in train_idx], [y_toxic[i] for i in train_idx], l2=1.0),
        edge_model=RidgeModel.fit([x_loc[i] for i in train_idx], [y_edge[i] for i in train_idx], l2=1.0),
    )

    # Map eval indices into per-day ExternalSignalPoint lists.
    eval_signals_by_day: dict[str, list[ExternalSignalPoint]] = {d.utc_day: [] for d in days[split_day_idx:]}
    cursor = 0
    for day in days:
        for _ in day.timestamps:
            if day.utc_day in eval_signals_by_day:
                xe = x_ext[cursor]
                xl = x_loc[cursor]
                pred_ext = ext_fwd_model.predict_one(xe)
                pred_loc = loc_fwd_model.predict_one(xl)
                score_ext = ext_tox_model.score_side(xe)
                score_loc = loc_tox_model.score_side(xl)
                assert all(
                    math.isfinite(v)
                    for v in (
                        pred_ext,
                        pred_loc,
                        score_ext.expected_edge_bp,
                        score_ext.expected_edge_given_fill_bp,
                        score_loc.expected_edge_bp,
                        score_loc.expected_edge_given_fill_bp,
                    )
                )
                eval_signals_by_day[day.utc_day].append(
                    ExternalSignalPoint(
                        rx_ts=ts_all[cursor],
                        predicted_total_bp=pred_ext,
                        bid_score_bp=score_ext.expected_edge_given_fill_bp,
                        ask_score_bp=score_ext.expected_edge_given_fill_bp,
                        bid_remaining_edge_bp=score_ext.expected_edge_given_fill_bp,
                        ask_remaining_edge_bp=score_ext.expected_edge_given_fill_bp,
                        external_healthy=True,
                        local_vol_60s_bps=abs(xl[1]),
                        local_bid_score_bp=score_loc.expected_edge_given_fill_bp,
                        local_ask_score_bp=score_loc.expected_edge_given_fill_bp,
                        local_predicted_total_bp=pred_loc,
                        local_bid_remaining_edge_bp=score_loc.expected_edge_given_fill_bp,
                        local_ask_remaining_edge_bp=score_loc.expected_edge_given_fill_bp,
                    )
                )
            cursor += 1

    # 3. Replay Arms A, B, C_D, D, E, F across eval days via perp_bot.p1_arms.
    cfg = _cfg()
    arms_to_run = ("A", "B", "C_D", "D", "E", "F")
    day_results_by_arm: dict[str, list[DayArmResult]] = {arm: [] for arm in arms_to_run}
    stress_runs_by_arm: dict[str, list[dict[str, ArmReplayResult]]] = {"D": [], "E": [], "F": []}
    latency_totals_ms: dict[int, float] = {d_ms: 0.0 for d_ms in DEFAULT_LATENCY_SWEEP_MS}

    for day in days[split_day_idx:]:
        sigs = eval_signals_by_day[day.utc_day]
        wall_s = day.timestamps[-1] - day.timestamps[0]
        for arm in arms_to_run:
            res = run_arm_replay(
                cfg,
                day.books,
                day.trades,
                day.funding,
                arm,
                sigs,
                entry_threshold_bp=-100.0,
                reentry_consecutive=1,
                random_target_uptime=0.5,
                random_seed=42,
                duration_s=wall_s,
            )
            assert math.isfinite(res.net_pnl)
            assert math.isfinite(res.uptime_union)
            assert math.isfinite(res.max_drawdown)
            assert math.isfinite(res.peak_initial_margin_fraction)
            assert math.isfinite(res.inventory_hours)
            day_results_by_arm[arm].append(_to_day_arm_result(day, res, wall_s))

        for arm in ("D", "E", "F"):
            stresses_map = run_economic_stresses(
                cfg,
                day.books,
                day.trades,
                day.funding,
                arm,
                sigs,
                discovery_full_spread_5k_bps=1.6,
                p95_place_latency_s=0.15,
                p95_cancel_latency_s=0.15,
                stress_clock_uncertainty_s=0.02,
                entry_threshold_bp=-100.0,
                reentry_consecutive=1,
                duration_s=wall_s,
            )
            assert set(stresses_map.keys()) == {
                "halved_fills",
                "doubled_adverse_markout",
                "stressed_close_slippage",
                "pessimistic_queue",
                "p95_latency_clock",
                "combined",
            }
            for s_res in stresses_map.values():
                assert math.isfinite(s_res.net_pnl)
            stress_runs_by_arm[arm].append(stresses_map)

        sweep = run_latency_sweep(
            cfg,
            day.books,
            day.trades,
            day.funding,
            "F",
            sigs,
            delays_ms=DEFAULT_LATENCY_SWEEP_MS,
            entry_threshold_bp=-100.0,
            reentry_consecutive=1,
            duration_s=wall_s,
        )
        assert tuple(sorted(sweep.keys())) == DEFAULT_LATENCY_SWEEP_MS
        for d_ms, sw_res in sweep.items():
            assert math.isfinite(sw_res.net_pnl)
            latency_totals_ms[d_ms] += sw_res.net_pnl

    # 4. Feed DayArmResult + StressOutcomes into perp_bot.p1_evaluation.
    stresses_by_arm = {arm: _sum_stresses(runs) for arm, runs in stress_runs_by_arm.items()}
    gate_report_f = evaluate_economic_gates(day_results_by_arm["F"], stresses=stresses_by_arm["F"])
    assert len(gate_report_f.gates) == 12
    assert gate_report_f.metrics.total_maker_fills > 0
    assert gate_report_f.metrics.uptime > 0.0
    assert math.isfinite(gate_report_f.metrics.total_net_pnl_usd)
    assert math.isfinite(gate_report_f.metrics.uptime)

    twin_c_d = tuple(day_results_by_arm["C_D"])
    candidates = {
        arm: CandidateResult(
            arm=arm,
            candidate_days=tuple(day_results_by_arm[arm]),
            twin_c_days=twin_c_d,
            stresses=stresses_by_arm[arm],
        )
        for arm in ("D", "E", "F")
    }
    winner = select_winning_arm(candidates)
    assert winner is None or winner in {"D", "E", "F"}

    confirmation = evaluate_confirmation(
        day_results_by_arm["F"],
        twin_c_d,
        stresses=stresses_by_arm["F"],
        n_replicates=200,
        seed=123,
    )
    assert confirmation.n_paired_days == len(days[split_day_idx:])
    assert math.isfinite(confirmation.mean_gross_net_usd_per_day)
    assert math.isfinite(confirmation.mean_delta_vs_c_usd_per_day)
    assert confirmation.net_usd_per_day_ci is not None
    assert confirmation.delta_vs_c_ci is not None

    latency_summary = summarize_latency_curve(
        latency_totals_ms,
        route_floor_ms=ROUTE_FLOORS_MS["lighter_standard"],
    )
    assert latency_summary.verdict in {"reachable", "rejected_unreachable"}

    scorecard_md = render_scorecard_markdown(
        confirmation,
        r5_verdict="e2e_synthetic_smoke",
        winning_arm=winner,
        latency=latency_summary,
    )
    assert scorecard_md.strip()
    assert "## Economic Gates" in scorecard_md
    assert "## Latency Break-Even Curve" in scorecard_md

    all_day_rows = [row for arm in arms_to_run for row in day_results_by_arm[arm]]
    ledger_json = export_day_ledger_json(all_day_rows)
    parsed = json.loads(ledger_json)
    assert parsed["n_records"] == len(all_day_rows)
    round_tripped = load_day_ledger_json(ledger_json)
    assert len(round_tripped) == len(all_day_rows)
