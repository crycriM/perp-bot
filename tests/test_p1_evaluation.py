"""Tests for §5 P1 economic gates, paired UTC-day bootstrap (IUT), selection, and scorecard."""

from __future__ import annotations

import json
import math

import pytest

from perp_bot.p1_evaluation import (
    CANDIDATE_ARMS,
    DEFAULT_BOOTSTRAP_REPS,
    DEFAULT_BOOTSTRAP_SEED,
    FAMILY_ALPHA,
    LATENCY_GRID_MS,
    N_TARGET_COIN_PAIRS,
    PAIR_ALPHA,
    ROUTE_FLOORS_MS,
    BootstrapCI,
    CandidateResult,
    DayArmResult,
    StressOutcomes,
    aggregate_arm_days,
    evaluate_confirmation,
    evaluate_economic_gates,
    export_day_ledger_json,
    load_day_ledger_json,
    paired_day_bootstrap,
    render_scorecard_markdown,
    select_winning_arm,
    summarize_latency_curve,
)


def _make_day(
    utc_day: str,
    *,
    target: str = "lighter",
    coin: str = "ETH",
    arm: str = "D",
    net_pnl_usd: float = 12.0,
    gross_notional_usd: float = 10_000.0,
    spread_capture_usd: float = 20.0,
    markout_pnl_usd: float = -4.0,
    fee_pnl_usd: float = 0.0,
    funding_pnl_usd: float = 0.0,
    n_maker_fills: int = 20,
    max_drawdown: float = 0.002,
    peak_initial_margin_fraction: float = 0.2,
    wall_seconds: float = 86_400.0,
    resting_union_seconds: float = 8_640.0,
    bid_resting_seconds: float = 7_000.0,
    ask_resting_seconds: float = 7_000.0,
    two_sided_seconds: float = 5_360.0,
    inventory_hours: float = 2.0,
    is_weekend: bool = False,
    is_high_vol: bool = False,
    valid: bool = True,
) -> DayArmResult:
    return DayArmResult(
        utc_day=utc_day,
        target=target,
        coin=coin,
        arm=arm,
        net_pnl_usd=net_pnl_usd,
        gross_notional_usd=gross_notional_usd,
        spread_capture_usd=spread_capture_usd,
        markout_pnl_usd=markout_pnl_usd,
        fee_pnl_usd=fee_pnl_usd,
        funding_pnl_usd=funding_pnl_usd,
        n_maker_fills=n_maker_fills,
        max_drawdown=max_drawdown,
        peak_initial_margin_fraction=peak_initial_margin_fraction,
        wall_seconds=wall_seconds,
        resting_union_seconds=resting_union_seconds,
        bid_resting_seconds=bid_resting_seconds,
        ask_resting_seconds=ask_resting_seconds,
        two_sided_seconds=two_sided_seconds,
        inventory_hours=inventory_hours,
        is_weekend=is_weekend,
        is_high_vol=is_high_vol,
        valid=valid,
    )


def _passing_stresses() -> StressOutcomes:
    return StressOutcomes(
        halved_fills_net_pnl=10.0,
        doubled_adverse_markout_net_pnl=8.0,
        stressed_close_slippage_net_pnl=7.0,
        pessimistic_queue_net_pnl=6.0,
        p95_latency_clock_net_pnl=5.0,
        combined_stress_net_pnl=-1.0,  # diagnostic only; must not fail gates
    )


def _make_panel(
    n_days: int = 10,
    *,
    arm: str = "D",
    target: str = "lighter",
    coin: str = "ETH",
    net_pnls: list[float] | None = None,
    resting_seconds: float = 8_640.0,
    fills_per_day: int = 20,
    markout_pnl_usd: float = -4.0,
    spread_capture_usd: float = 20.0,
    gross_notional_usd: float = 10_000.0,
    max_drawdown: float = 0.002,
    peak_im: float = 0.2,
) -> list[DayArmResult]:
    days: list[DayArmResult] = []
    for i in range(n_days):
        day_str = f"2026-12-{10 + i:02d}"
        pnl = net_pnls[i] if net_pnls is not None else 12.0 + (i % 3) * 0.5
        days.append(
            _make_day(
                day_str,
                target=target,
                coin=coin,
                arm=arm,
                net_pnl_usd=pnl,
                gross_notional_usd=gross_notional_usd,
                spread_capture_usd=spread_capture_usd,
                markout_pnl_usd=markout_pnl_usd,
                n_maker_fills=fills_per_day,
                max_drawdown=max_drawdown,
                peak_initial_margin_fraction=peak_im,
                resting_union_seconds=resting_seconds,
                is_weekend=(i % 7 in (5, 6)),
                is_high_vol=(i % 4 == 0),
            )
        )
    return days


class TestConstants:
    def test_defaults_and_iut_alpha(self) -> None:
        assert DEFAULT_BOOTSTRAP_REPS == 10_000
        assert DEFAULT_BOOTSTRAP_SEED == 20261221
        assert FAMILY_ALPHA == pytest.approx(0.05)
        assert N_TARGET_COIN_PAIRS == 6
        assert PAIR_ALPHA == pytest.approx(0.05 / 6.0)
        assert CANDIDATE_ARMS == ("D", "E", "F")
        assert LATENCY_GRID_MS == (0, 50, 100, 300, 500, 1000, 1500)
        assert ROUTE_FLOORS_MS["lighter_standard"] == 300.0
        assert ROUTE_FLOORS_MS["hl_api_tokyo"] == 750.0
        assert ROUTE_FLOORS_MS["hl_api_non_tokyo"] == 1000.0
        assert ROUTE_FLOORS_MS["hl_non_validator"] == 200.0
        assert ROUTE_FLOORS_MS["tokyo_colocation"] == 50.0
        assert ROUTE_FLOORS_MS["diagnostic"] == 0.0


class TestEconomicGates:
    def test_passing_case_and_pooled_metrics(self) -> None:
        days = _make_panel(n_days=6)
        # Include a valid zero-fill day inside daily averages and uptime denominator.
        days.append(
            _make_day(
                "2026-12-16",
                net_pnl_usd=0.0,
                gross_notional_usd=0.0,
                spread_capture_usd=0.0,
                markout_pnl_usd=0.0,
                n_maker_fills=0,
                resting_union_seconds=8_640.0,
                bid_resting_seconds=8_000.0,
                ask_resting_seconds=8_000.0,
                two_sided_seconds=7_360.0,
                inventory_hours=0.0,
            )
        )
        metrics = aggregate_arm_days(days)
        assert metrics.n_valid_days == 7
        assert metrics.total_maker_fills == 120
        assert metrics.uptime == pytest.approx(0.10)
        assert metrics.mean_net_pnl_usd_per_day == pytest.approx(
            sum(d.net_pnl_usd for d in days) / 7.0
        )
        assert metrics.net_edge_bps == pytest.approx(
            10_000.0 * sum(d.net_pnl_usd for d in days) / 60_000.0
        )
        # Erratum 7: adverse markout / positive spread capture = 24 / 120 = 0.2
        assert metrics.markout_ratio == pytest.approx(0.2)
        assert metrics.bid_uptime > 0.0
        assert metrics.ask_uptime > 0.0
        assert metrics.two_sided_uptime > 0.0

        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.passed is True
        assert report.failed_gates == ()
        # Combined stress is diagnostic only (negative in _passing_stresses()).
        assert report.stresses is not None
        assert report.stresses.combined_stress_net_pnl == pytest.approx(-1.0)

    def test_uptime_below_5_pct_fails(self) -> None:
        days = _make_panel(n_days=6, resting_seconds=86_400.0 * 0.049)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.passed is False
        assert "uptime" in report.failed_gates

    def test_uptime_above_20_pct_fails(self) -> None:
        days = _make_panel(n_days=6, resting_seconds=86_400.0 * 0.201)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.passed is False
        assert "uptime" in report.failed_gates

    def test_uptime_exact_boundaries_pass(self) -> None:
        low_days = _make_panel(n_days=6, resting_seconds=86_400.0 * 0.05)
        high_days = _make_panel(n_days=6, resting_seconds=86_400.0 * 0.20)
        assert evaluate_economic_gates(low_days, stresses=_passing_stresses()).passed is True
        assert evaluate_economic_gates(high_days, stresses=_passing_stresses()).passed is True

    def test_net_edge_not_strictly_above_2bp_fails(self) -> None:
        # Exactly 2.0 bp: net_pnl = 2.0 on notional 10,000
        days = _make_panel(n_days=6, net_pnls=[2.0] * 6, gross_notional_usd=10_000.0)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.metrics.net_edge_bps == pytest.approx(2.0)
        assert report.passed is False
        assert "net_edge_bps" in report.failed_gates

    def test_markout_ratio_at_or_above_0_5_fails(self) -> None:
        days = _make_panel(n_days=6, spread_capture_usd=20.0, markout_pnl_usd=-10.0)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.metrics.markout_ratio == pytest.approx(0.5)
        assert report.passed is False
        assert "markout_ratio" in report.failed_gates

    def test_markout_ratio_uses_positive_spread_and_adverse_only(self) -> None:
        days = [
            _make_day("2026-12-10", spread_capture_usd=20.0, markout_pnl_usd=-8.0, n_maker_fills=25),
            # Positive markout should NOT offset the adverse residual.
            _make_day("2026-12-11", spread_capture_usd=20.0, markout_pnl_usd=+50.0, n_maker_fills=25),
            # Negative spread capture should NOT shrink denominator below 40.
            _make_day("2026-12-12", spread_capture_usd=-10.0, markout_pnl_usd=-8.0, n_maker_fills=25),
            _make_day("2026-12-13", spread_capture_usd=0.0, markout_pnl_usd=-2.0, n_maker_fills=25),
        ]
        metrics = aggregate_arm_days(days)
        # Adverse sum = 8 + 0 + 8 + 2 = 18; positive spread sum = 20 + 20 = 40 -> 0.45
        assert metrics.total_adverse_markout_usd == pytest.approx(18.0)
        assert metrics.total_positive_spread_capture_usd == pytest.approx(40.0)
        assert metrics.markout_ratio == pytest.approx(0.45)

    def test_markout_ratio_non_positive_denominator_fails(self) -> None:
        days = _make_panel(n_days=6, spread_capture_usd=0.0, markout_pnl_usd=0.0)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.metrics.markout_ratio is None
        assert report.passed is False
        assert "markout_ratio" in report.failed_gates

    def test_fewer_than_100_maker_fills_fails(self) -> None:
        days = _make_panel(n_days=5, fills_per_day=19)  # 95 fills
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.metrics.total_maker_fills == 95
        assert report.passed is False
        assert "maker_fills" in report.failed_gates

    def test_single_day_drawdown_at_or_above_1_pct_fails(self) -> None:
        days = _make_panel(n_days=6)
        bad = _make_day("2026-12-16", max_drawdown=0.01)
        report = evaluate_economic_gates([*days, bad], stresses=_passing_stresses())
        assert report.passed is False
        assert "max_daily_drawdown" in report.failed_gates

    def test_peak_initial_margin_at_or_above_0_5_fails(self) -> None:
        days = _make_panel(n_days=6, peak_im=0.5)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.passed is False
        assert "peak_initial_margin_fraction" in report.failed_gates

    def test_non_finite_metric_fails(self) -> None:
        days = _make_panel(n_days=6)
        days[2] = _make_day("2026-12-12", net_pnl_usd=math.nan)
        report = evaluate_economic_gates(days, stresses=_passing_stresses())
        assert report.metrics.has_non_finite is True
        assert report.passed is False
        assert "data_integrity" in report.failed_gates

    def test_empty_valid_days_fails(self) -> None:
        report = evaluate_economic_gates([], stresses=_passing_stresses())
        assert report.passed is False
        assert "data_integrity" in report.failed_gates

    @pytest.mark.parametrize(
        ("field_name", "expected_gate"),
        [
            ("halved_fills_net_pnl", "stress_halved_fills"),
            ("doubled_adverse_markout_net_pnl", "stress_doubled_adverse_markout"),
            ("stressed_close_slippage_net_pnl", "stress_close_slippage"),
            ("pessimistic_queue_net_pnl", "stress_pessimistic_queue"),
            ("p95_latency_clock_net_pnl", "stress_p95_latency_clock"),
        ],
    )
    def test_any_single_stress_non_positive_fails(
        self, field_name: str, expected_gate: str
    ) -> None:
        days = _make_panel(n_days=6)
        kwargs = {
            "halved_fills_net_pnl": 5.0,
            "doubled_adverse_markout_net_pnl": 5.0,
            "stressed_close_slippage_net_pnl": 5.0,
            "pessimistic_queue_net_pnl": 5.0,
            "p95_latency_clock_net_pnl": 5.0,
        }
        kwargs[field_name] = 0.0
        report = evaluate_economic_gates(days, stresses=StressOutcomes(**kwargs))
        assert report.passed is False
        assert expected_gate in report.failed_gates

    def test_missing_stresses_fails(self) -> None:
        days = _make_panel(n_days=6)
        report = evaluate_economic_gates(days, stresses=None)
        assert report.passed is False
        assert "stress_halved_fills" in report.failed_gates


class TestPairedBootstrapAndConfirmation:
    def test_determinism_and_shared_draw_pairing(self) -> None:
        # Opposite-sign series: sum is identically 0.0 on EVERY shared draw.
        s1 = [1.0, -2.0, 3.0, -4.0, 5.0, 2.0, -1.0]
        s2 = [-x for x in s1]
        s_sum = [a + b for a, b in zip(s1, s2)]

        res_a = paired_day_bootstrap(
            {"s1": s1, "s2": s2, "sum": s_sum},
            n_replicates=1_000,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        res_b = paired_day_bootstrap(
            {"s1": s1, "s2": s2, "sum": s_sum},
            n_replicates=1_000,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        assert res_a == res_b
        assert isinstance(res_a["s1"], BootstrapCI)
        # If day draws are shared identically across series, sum CI is degenerate at 0.
        assert res_a["sum"].one_sided_lower == pytest.approx(0.0)
        assert res_a["sum"].ci_low_two_sided == pytest.approx(0.0)
        assert res_a["sum"].ci_high_two_sided == pytest.approx(0.0)
        # Exact mirror symmetry under shared draws.
        assert res_a["s1"].mean == pytest.approx(-res_a["s2"].mean)
        assert res_a["s1"].ci_low_two_sided == pytest.approx(-res_a["s2"].ci_high_two_sided)
        assert res_a["s1"].ci_high_two_sided == pytest.approx(-res_a["s2"].ci_low_two_sided)
        assert res_a["s1"].alpha == pytest.approx(PAIR_ALPHA)

        # Single-series run with identical seed yields the exact same CI for s1.
        solo = paired_day_bootstrap({"s1": s1}, n_replicates=1_000, seed=DEFAULT_BOOTSTRAP_SEED)
        assert solo["s1"] == res_a["s1"]

    def test_block_size_2_metadata_and_sensitivity(self) -> None:
        series = [10.0, 1.0, 10.0, 1.0, 10.0, 1.0, 10.0, 1.0]
        iid = paired_day_bootstrap({"x": series}, n_replicates=2_000, seed=20261221, block_size=1)
        blk = paired_day_bootstrap({"x": series}, n_replicates=2_000, seed=20261221, block_size=2)
        assert blk["x"].block_size == 2
        assert blk["x"].n_days == 8
        assert blk["x"].mean == pytest.approx(iid["x"].mean)
        # Alternating high/low paired into 2-day blocks drastically reduces variance.
        assert blk["x"].one_sided_lower > iid["x"].one_sided_lower

    def test_confirmation_passes_when_both_iut_claims_positive(self) -> None:
        cand = _make_panel(
            n_days=14,
            arm="D",
            net_pnls=[15.0, 16.0, 14.5, 15.5, 16.2, 14.8, 15.1, 15.9, 14.7, 15.3, 16.0, 14.9, 15.2, 15.4],
            resting_seconds=86_400.0 * 0.10,
        )
        twin = _make_panel(
            n_days=14,
            arm="C_D",
            net_pnls=[8.0, 8.5, 7.5, 8.0, 8.2, 7.8, 8.1, 8.4, 7.7, 8.3, 8.0, 7.9, 8.2, 8.1],
            resting_seconds=86_400.0 * 0.115,  # 1.5 pp gap <= 2 pp
        )
        rep = evaluate_confirmation(
            cand,
            twin,
            stresses=_passing_stresses(),
            n_replicates=2_000,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        assert rep.passed is True
        assert rep.inconclusive is False
        assert rep.uptime_matched is True
        assert rep.uptime_gap == pytest.approx(0.015)
        assert rep.net_usd_per_day_ci is not None
        assert rep.delta_vs_c_ci is not None
        assert rep.net_usd_per_day_ci.alpha == pytest.approx(PAIR_ALPHA)
        assert rep.delta_vs_c_ci.alpha == pytest.approx(PAIR_ALPHA)
        assert rep.net_usd_per_day_ci.one_sided_lower > 0.0
        assert rep.delta_vs_c_ci.one_sided_lower > 0.0
        assert rep.block2_net_usd_per_day_ci is not None
        assert rep.block2_delta_vs_c_ci is not None
        assert rep.leave_out_best_day is not None
        assert rep.leave_out_best_day.n_days == 13
        assert rep.worst_day_utc is not None
        assert rep.worst_day_net_usd == pytest.approx(14.5)
        assert rep.weekend_breakdown.n_days > 0
        assert rep.high_vol_breakdown.n_days > 0

    def test_confirmation_iut_requires_both_claims_positive(self) -> None:
        # Positive net PnL, but C twin makes MORE -> delta lower bound <= 0.
        cand = _make_panel(n_days=14, arm="D", net_pnls=[12.0] * 14)
        twin = _make_panel(n_days=14, arm="C_D", net_pnls=[13.0] * 14)
        rep = evaluate_confirmation(
            cand,
            twin,
            stresses=_passing_stresses(),
            n_replicates=1_000,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        assert rep.net_usd_per_day_ci is not None
        assert rep.delta_vs_c_ci is not None
        assert rep.net_usd_per_day_ci.one_sided_lower > 0.0
        assert rep.delta_vs_c_ci.one_sided_lower <= 0.0
        assert rep.passed is False

    def test_confirmation_opex_deduction_can_fail_net_claim(self) -> None:
        # Gross +15 USD/day, beats C by +10 USD/day, but $600/mo opex = $20/day -> net -5 USD/day.
        cand = _make_panel(n_days=14, arm="E", net_pnls=[15.0] * 14)
        twin = _make_panel(n_days=14, arm="C_E", net_pnls=[5.0] * 14)
        rep = evaluate_confirmation(
            cand,
            twin,
            stresses=_passing_stresses(),
            n_replicates=1_000,
            seed=DEFAULT_BOOTSTRAP_SEED,
            monthly_opex_usd=600.0,
        )
        assert rep.daily_opex_usd == pytest.approx(20.0)
        assert rep.mean_gross_net_usd_per_day == pytest.approx(15.0)
        assert rep.mean_net_after_opex_usd_per_day == pytest.approx(-5.0)
        assert rep.delta_vs_c_ci is not None
        assert rep.delta_vs_c_ci.one_sided_lower > 0.0
        assert rep.net_usd_per_day_ci is not None
        assert rep.net_usd_per_day_ci.one_sided_lower < 0.0
        assert rep.passed is False

    def test_c_twin_uptime_drift_above_2pp_marks_inconclusive(self) -> None:
        cand = _make_panel(n_days=10, arm="D", resting_seconds=86_400.0 * 0.10)
        twin = _make_panel(n_days=10, arm="C_D", resting_seconds=86_400.0 * 0.125)  # 2.5 pp > 2 pp
        rep = evaluate_confirmation(
            cand,
            twin,
            stresses=_passing_stresses(),
            n_replicates=500,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        assert rep.uptime_matched is False
        assert rep.inconclusive is True
        assert "c_twin_uptime_mismatch" in rep.inconclusive_reasons
        assert rep.passed is False


class TestCandidateSelection:
    def test_selects_largest_paired_gain_over_c_twin(self) -> None:
        c_days = _make_panel(n_days=6, arm="C_D", net_pnls=[5.0] * 6)
        d_days = _make_panel(n_days=6, arm="D", net_pnls=[10.0] * 6)
        e_days = _make_panel(n_days=6, arm="E", net_pnls=[14.0] * 6)
        f_days = _make_panel(n_days=6, arm="F", net_pnls=[12.0] * 6)
        stresses = _passing_stresses()
        winner = select_winning_arm(
            {
                "D": CandidateResult("D", tuple(d_days), tuple(c_days), stresses),
                "E": CandidateResult("E", tuple(e_days), tuple(c_days), stresses),
                "F": CandidateResult("F", tuple(f_days), tuple(c_days), stresses),
            }
        )
        assert winner == "E"

    def test_tie_breaking_d_then_e_then_f(self) -> None:
        c_days = _make_panel(n_days=6, arm="C", net_pnls=[5.0] * 6)
        d_days = _make_panel(n_days=6, arm="D", net_pnls=[12.0] * 6)
        e_days = _make_panel(n_days=6, arm="E", net_pnls=[12.0] * 6)
        f_days = _make_panel(n_days=6, arm="F", net_pnls=[12.0] * 6)
        stresses = _passing_stresses()

        assert select_winning_arm(
            {
                "F": CandidateResult("F", tuple(f_days), tuple(c_days), stresses),
                "E": CandidateResult("E", tuple(e_days), tuple(c_days), stresses),
                "D": CandidateResult("D", tuple(d_days), tuple(c_days), stresses),
            }
        ) == "D"

        assert select_winning_arm(
            {
                "F": CandidateResult("F", tuple(f_days), tuple(c_days), stresses),
                "E": CandidateResult("E", tuple(e_days), tuple(c_days), stresses),
            }
        ) == "E"

    def test_none_passing_returns_none(self) -> None:
        c_days = _make_panel(n_days=6, arm="C", net_pnls=[15.0] * 6)
        d_days = _make_panel(n_days=6, arm="D", net_pnls=[12.0] * 6)  # loses to C
        e_days = _make_panel(n_days=6, arm="E", net_pnls=[20.0] * 6, peak_im=0.6)  # fails gate
        f_days = _make_panel(n_days=6, arm="F", net_pnls=[20.0] * 6, resting_seconds=86_400.0 * 0.10)
        c_f_drift = _make_panel(n_days=6, arm="C_F", net_pnls=[10.0] * 6, resting_seconds=86_400.0 * 0.14)
        stresses = _passing_stresses()

        assert select_winning_arm(
            {
                "D": CandidateResult("D", tuple(d_days), tuple(c_days), stresses),
                "E": CandidateResult("E", tuple(e_days), tuple(c_days), stresses),
                "F": CandidateResult("F", tuple(f_days), tuple(c_f_drift), stresses),
            }
        ) is None

    def test_ignores_non_candidate_arms(self) -> None:
        c_days = _make_panel(n_days=6, arm="C", net_pnls=[5.0] * 6)
        a_days = _make_panel(n_days=6, arm="A", net_pnls=[50.0] * 6)
        assert select_winning_arm(
            {"A": CandidateResult("A", tuple(a_days), tuple(c_days), _passing_stresses())}
        ) is None


class TestLatencyCurveAndScorecard:
    def test_latency_break_even_reachable_vs_unreachable(self) -> None:
        curve = {
            0: 20.0,
            50: 15.0,
            100: 10.0,
            300: 5.0,
            500: -5.0,
            1000: -15.0,
            1500: -25.0,
        }
        # Zero crossing between 300 (+5) and 500 (-5) is 400 ms.
        lighter = summarize_latency_curve(curve, ROUTE_FLOORS_MS["lighter_standard"])
        assert lighter.break_even_ms == pytest.approx(400.0)
        assert lighter.max_positive_grid_ms == 300
        assert lighter.reachable is True
        assert lighter.verdict == "reachable"

        hl_tokyo = summarize_latency_curve(curve, ROUTE_FLOORS_MS["hl_api_tokyo"])
        assert hl_tokyo.break_even_ms == pytest.approx(400.0)
        assert hl_tokyo.reachable is False
        assert hl_tokyo.verdict == "rejected_unreachable"

    def test_latency_curve_all_negative_is_unreachable(self) -> None:
        curve = {d: -1.0 for d in LATENCY_GRID_MS}
        res = summarize_latency_curve(curve, ROUTE_FLOORS_MS["diagnostic"])
        assert res.break_even_ms is None
        assert res.max_positive_grid_ms is None
        assert res.reachable is False
        assert res.verdict == "rejected_unreachable"

    def test_render_scorecard_markdown_separates_r5_and_p1_and_lists_failures(self) -> None:
        cand = _make_panel(n_days=6, arm="D", net_pnls=[12.0] * 6, peak_im=0.6)
        twin = _make_panel(n_days=6, arm="C_D", net_pnls=[6.0] * 6)
        rep = evaluate_confirmation(
            cand,
            twin,
            stresses=_passing_stresses(),
            n_replicates=500,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        secondary = paired_day_bootstrap(
            {"E - D": [1.0, 2.0, 1.5, 0.5, 1.2, 0.8], "F - E": [-0.5, 0.2, 0.0, -0.1, 0.3, -0.2]},
            n_replicates=500,
            seed=DEFAULT_BOOTSTRAP_SEED,
        )
        lat = summarize_latency_curve(
            {0: 15.0, 50: 10.0, 100: 8.0, 300: 4.0, 500: -2.0, 1000: -8.0, 1500: -12.0},
            ROUTE_FLOORS_MS["lighter_standard"],
        )
        md = render_scorecard_markdown(
            rep,
            r5_verdict="unsupported",
            winning_arm="D",
            latency=lat,
            secondary_deltas=secondary,
        )
        assert "R5 Prediction Verdict" in md
        assert "unsupported" in md
        assert "Winning P1 Action" in md
        assert "peak_initial_margin_fraction" in md
        assert "E - D" in md
        assert "F - E" in md
        assert "reachable" in md
        assert "stress_halved_fills" in md
        assert "Leave-Out Best Day" in md

    def test_export_and_load_day_ledger_json_round_trip(self) -> None:
        days = _make_panel(n_days=4, arm="D")
        payload_1 = export_day_ledger_json(list(reversed(days)))
        payload_2 = export_day_ledger_json(days)
        assert payload_1 == payload_2  # deterministic ordering
        parsed = json.loads(payload_1)
        assert parsed["n_records"] == 4
        assert [r["utc_day"] for r in parsed["records"]] == sorted(d.utc_day for d in days)
        reloaded = load_day_ledger_json(payload_1)
        assert reloaded == days

    def test_export_day_ledger_json_rejects_non_finite(self) -> None:
        bad = [_make_day("2026-12-10", net_pnl_usd=math.inf)]
        with pytest.raises(ValueError, match="non-finite"):
            export_day_ledger_json(bad)
