"""§5 P1 economic gates, paired UTC-day bootstrap (IUT), selection, and scorecard.

Pure-Python stdlib implementation of the evaluation protocol defined in
``project-internal/p1-informed-flow-research-plan.md`` (§2, §4, §5).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
import json
import math
import random
import statistics


DEFAULT_BOOTSTRAP_REPS: int = 10_000
DEFAULT_BOOTSTRAP_SEED: int = 20261221
FAMILY_ALPHA: float = 0.05
N_TARGET_COIN_PAIRS: int = 6
PAIR_ALPHA: float = FAMILY_ALPHA / float(N_TARGET_COIN_PAIRS)

CANDIDATE_ARMS: tuple[str, ...] = ("D", "E", "F")

UPTIME_MIN: float = 0.05
UPTIME_MAX: float = 0.20
UPTIME_MATCH_TOLERANCE: float = 0.02
MIN_NET_EDGE_BPS: float = 2.0
MAX_MARKOUT_RATIO: float = 0.5
MIN_MAKER_FILLS: int = 100
MAX_DAILY_DRAWDOWN: float = 0.01
MAX_PEAK_INITIAL_MARGIN_FRACTION: float = 0.5
DAYS_PER_MONTH: float = 30.0

LATENCY_GRID_MS: tuple[int, ...] = (0, 50, 100, 300, 500, 1000, 1500)
ROUTE_FLOORS_MS: dict[str, float] = {
    "lighter_standard": 300.0,
    "hl_api_tokyo": 750.0,
    "hl_api_non_tokyo": 1000.0,
    "hl_non_validator": 200.0,
    "tokyo_colocation": 50.0,
    "diagnostic": 0.0,
}

DAY_LEDGER_SCHEMA_VERSION: str = "1.0"


@dataclass(frozen=True)
class DayArmResult:
    """Per-UTC-day replay ledger and uptime summary for one target/coin/arm."""

    utc_day: str
    target: str
    coin: str
    arm: str
    net_pnl_usd: float
    gross_notional_usd: float
    spread_capture_usd: float
    markout_pnl_usd: float
    fee_pnl_usd: float
    funding_pnl_usd: float
    n_maker_fills: int
    max_drawdown: float
    peak_initial_margin_fraction: float
    wall_seconds: float
    resting_union_seconds: float
    bid_resting_seconds: float = 0.0
    ask_resting_seconds: float = 0.0
    two_sided_seconds: float = 0.0
    inventory_hours: float = 0.0
    is_weekend: bool = False
    is_high_vol: bool = False
    valid: bool = True


@dataclass(frozen=True)
class StressOutcomes:
    """Total net PnL (USD) under each §5 robustness stress scenario."""

    halved_fills_net_pnl: float
    doubled_adverse_markout_net_pnl: float
    stressed_close_slippage_net_pnl: float
    pessimistic_queue_net_pnl: float
    p95_latency_clock_net_pnl: float
    combined_stress_net_pnl: float | None = None


@dataclass(frozen=True)
class GateCheck:
    """Single economic or robustness gate result."""

    name: str
    passed: bool
    value: float | int | str | None
    threshold: str
    detail: str = ""


@dataclass(frozen=True)
class AggregatedArmMetrics:
    """Pooled economic, uptime, activity, and risk metrics across valid UTC days."""

    n_days: int
    n_valid_days: int
    n_invalid_days: int
    has_non_finite: bool
    has_duplicate_keys: bool
    total_net_pnl_usd: float
    mean_net_pnl_usd_per_day: float
    total_gross_notional_usd: float
    total_spread_capture_usd: float
    total_positive_spread_capture_usd: float
    total_markout_pnl_usd: float
    total_adverse_markout_usd: float
    total_fee_pnl_usd: float
    total_funding_pnl_usd: float
    total_maker_fills: int
    max_daily_drawdown: float
    peak_initial_margin_fraction: float
    total_wall_seconds: float
    total_resting_union_seconds: float
    uptime: float
    bid_uptime: float
    ask_uptime: float
    two_sided_uptime: float
    total_inventory_hours: float
    net_edge_bps: float | None
    markout_ratio: float | None


@dataclass(frozen=True)
class EconomicGateReport:
    """Structured outcome of all §5 economic and stress gates."""

    passed: bool
    metrics: AggregatedArmMetrics
    gates: tuple[GateCheck, ...]
    failed_gates: tuple[str, ...]
    stresses: StressOutcomes | None


@dataclass(frozen=True)
class BootstrapCI:
    """Paired UTC-day bootstrap estimate and confidence bounds."""

    mean: float
    one_sided_lower: float
    ci_low_two_sided: float
    ci_high_two_sided: float
    alpha: float
    n_days: int
    n_replicates: int
    block_size: int


@dataclass(frozen=True)
class SubsetBreakdown:
    """Summary of daily PnL and paired delta over a named day subset."""

    name: str
    n_days: int
    mean_net_usd_per_day: float | None
    mean_delta_vs_c_usd_per_day: float | None
    total_net_usd: float
    total_delta_vs_c_usd: float


@dataclass(frozen=True)
class ConfirmationReport:
    """§5.3 confirmation evaluation pairing a candidate arm against its C twin."""

    target: str
    coin: str
    arm: str
    twin_arm: str
    n_paired_days: int
    passed: bool
    inconclusive: bool
    inconclusive_reasons: tuple[str, ...]
    candidate_uptime: float
    twin_c_uptime: float
    uptime_gap: float
    uptime_matched: bool
    monthly_opex_usd: float
    daily_opex_usd: float
    mean_gross_net_usd_per_day: float
    mean_net_after_opex_usd_per_day: float
    mean_delta_vs_c_usd_per_day: float
    economic_gates: EconomicGateReport
    net_usd_per_day_ci: BootstrapCI | None
    delta_vs_c_ci: BootstrapCI | None
    block2_net_usd_per_day_ci: BootstrapCI | None
    block2_delta_vs_c_ci: BootstrapCI | None
    leave_out_best_day: SubsetBreakdown | None
    worst_day_utc: str | None
    worst_day_net_usd: float | None
    worst_day_delta_vs_c_usd: float | None
    weekend_breakdown: SubsetBreakdown
    high_vol_breakdown: SubsetBreakdown
    paired_days: tuple[str, ...]


@dataclass(frozen=True)
class CandidateResult:
    """Bundle of candidate, C-twin days, and stresses for §5.2 selection."""

    arm: str
    candidate_days: tuple[DayArmResult, ...]
    twin_c_days: tuple[DayArmResult, ...]
    stresses: StressOutcomes


@dataclass(frozen=True)
class LatencyBreakEven:
    """Latency break-even summary relative to a route's floor delay."""

    pnl_by_delay_ms: dict[int, float]
    route_floor_ms: float
    break_even_ms: float | None
    max_positive_grid_ms: int | None
    reachable: bool
    verdict: str


def _is_finite_number(value: object) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _day_has_valid_numerics(day: DayArmResult) -> bool:
    float_fields = (
        day.net_pnl_usd,
        day.gross_notional_usd,
        day.spread_capture_usd,
        day.markout_pnl_usd,
        day.fee_pnl_usd,
        day.funding_pnl_usd,
        day.max_drawdown,
        day.peak_initial_margin_fraction,
        day.wall_seconds,
        day.resting_union_seconds,
        day.bid_resting_seconds,
        day.ask_resting_seconds,
        day.two_sided_seconds,
        day.inventory_hours,
    )
    if not all(_is_finite_number(v) for v in float_fields):
        return False
    if isinstance(day.n_maker_fills, bool) or not isinstance(day.n_maker_fills, int):
        return False
    if day.n_maker_fills < 0:
        return False
    if day.wall_seconds <= 0.0:
        return False
    if (
        day.resting_union_seconds < 0.0
        or day.bid_resting_seconds < 0.0
        or day.ask_resting_seconds < 0.0
        or day.two_sided_seconds < 0.0
        or day.gross_notional_usd < 0.0
        or day.inventory_hours < 0.0
    ):
        return False
    return True


def _stresses_are_finite(stresses: StressOutcomes) -> bool:
    required = (
        stresses.halved_fills_net_pnl,
        stresses.doubled_adverse_markout_net_pnl,
        stresses.stressed_close_slippage_net_pnl,
        stresses.pessimistic_queue_net_pnl,
        stresses.p95_latency_clock_net_pnl,
    )
    if not all(_is_finite_number(v) for v in required):
        return False
    if stresses.combined_stress_net_pnl is not None and not _is_finite_number(
        stresses.combined_stress_net_pnl
    ):
        return False
    return True


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    n = len(sorted_values)
    if n == 1:
        return sorted_values[0]
    pos = q * (n - 1)
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[lo]
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _build_subset_breakdown(
    name: str,
    pairs: Sequence[tuple[DayArmResult, DayArmResult]],
) -> SubsetBreakdown:
    n = len(pairs)
    if n == 0:
        return SubsetBreakdown(
            name=name,
            n_days=0,
            mean_net_usd_per_day=None,
            mean_delta_vs_c_usd_per_day=None,
            total_net_usd=0.0,
            total_delta_vs_c_usd=0.0,
        )
    total_net = sum(cand.net_pnl_usd for cand, _ in pairs)
    total_delta = sum(cand.net_pnl_usd - twin.net_pnl_usd for cand, twin in pairs)
    return SubsetBreakdown(
        name=name,
        n_days=n,
        mean_net_usd_per_day=total_net / n,
        mean_delta_vs_c_usd_per_day=total_delta / n,
        total_net_usd=total_net,
        total_delta_vs_c_usd=total_delta,
    )


def _index_valid_days_by_utc(
    days: Sequence[DayArmResult],
) -> tuple[dict[str, DayArmResult], bool, bool]:
    """Return (day_map, has_duplicate_utc_day, has_invalid_numerics)."""
    by_day: dict[str, DayArmResult] = {}
    has_dup = False
    has_bad_num = False
    for day in days:
        if not day.valid:
            continue
        if not _day_has_valid_numerics(day):
            has_bad_num = True
        if day.utc_day in by_day:
            has_dup = True
        else:
            by_day[day.utc_day] = day
    return by_day, has_dup, has_bad_num


def aggregate_arm_days(days: Sequence[DayArmResult]) -> AggregatedArmMetrics:
    """Pool economic, uptime, activity, and risk metrics across valid UTC days."""
    valid_days = [d for d in days if d.valid]
    n_invalid = len(days) - len(valid_days)

    seen_keys: set[tuple[str, str, str, str]] = set()
    has_dup = False
    has_non_finite = False
    for day in valid_days:
        key = (day.utc_day, day.target, day.coin, day.arm)
        if key in seen_keys:
            has_dup = True
        seen_keys.add(key)
        if not _day_has_valid_numerics(day):
            has_non_finite = True

    if not valid_days or has_non_finite:
        return AggregatedArmMetrics(
            n_days=len(days),
            n_valid_days=len(valid_days),
            n_invalid_days=n_invalid,
            has_non_finite=has_non_finite,
            has_duplicate_keys=has_dup,
            total_net_pnl_usd=0.0,
            mean_net_pnl_usd_per_day=0.0,
            total_gross_notional_usd=0.0,
            total_spread_capture_usd=0.0,
            total_positive_spread_capture_usd=0.0,
            total_markout_pnl_usd=0.0,
            total_adverse_markout_usd=0.0,
            total_fee_pnl_usd=0.0,
            total_funding_pnl_usd=0.0,
            total_maker_fills=0,
            max_daily_drawdown=math.nan if has_non_finite else 0.0,
            peak_initial_margin_fraction=math.nan if has_non_finite else 0.0,
            total_wall_seconds=0.0,
            total_resting_union_seconds=0.0,
            uptime=math.nan if has_non_finite else 0.0,
            bid_uptime=math.nan if has_non_finite else 0.0,
            ask_uptime=math.nan if has_non_finite else 0.0,
            two_sided_uptime=math.nan if has_non_finite else 0.0,
            total_inventory_hours=0.0,
            net_edge_bps=None,
            markout_ratio=None,
        )

    n_valid = len(valid_days)
    total_net = sum(d.net_pnl_usd for d in valid_days)
    total_notional = sum(d.gross_notional_usd for d in valid_days)
    total_spread = sum(d.spread_capture_usd for d in valid_days)
    total_pos_spread = sum(max(d.spread_capture_usd, 0.0) for d in valid_days)
    total_markout = sum(d.markout_pnl_usd for d in valid_days)
    total_adverse = sum(max(-d.markout_pnl_usd, 0.0) for d in valid_days)
    total_fee = sum(d.fee_pnl_usd for d in valid_days)
    total_funding = sum(d.funding_pnl_usd for d in valid_days)
    total_fills = sum(d.n_maker_fills for d in valid_days)
    max_dd = max(d.max_drawdown for d in valid_days)
    peak_im = max(d.peak_initial_margin_fraction for d in valid_days)
    total_wall = sum(d.wall_seconds for d in valid_days)
    total_resting = sum(d.resting_union_seconds for d in valid_days)
    total_bid = sum(d.bid_resting_seconds for d in valid_days)
    total_ask = sum(d.ask_resting_seconds for d in valid_days)
    total_two_sided = sum(d.two_sided_seconds for d in valid_days)
    total_inv_hours = sum(d.inventory_hours for d in valid_days)

    net_edge_bps = (
        10_000.0 * total_net / total_notional if total_notional > 0.0 else None
    )
    markout_ratio = (
        total_adverse / total_pos_spread if total_pos_spread > 0.0 else None
    )

    return AggregatedArmMetrics(
        n_days=len(days),
        n_valid_days=n_valid,
        n_invalid_days=n_invalid,
        has_non_finite=False,
        has_duplicate_keys=has_dup,
        total_net_pnl_usd=total_net,
        mean_net_pnl_usd_per_day=total_net / n_valid,
        total_gross_notional_usd=total_notional,
        total_spread_capture_usd=total_spread,
        total_positive_spread_capture_usd=total_pos_spread,
        total_markout_pnl_usd=total_markout,
        total_adverse_markout_usd=total_adverse,
        total_fee_pnl_usd=total_fee,
        total_funding_pnl_usd=total_funding,
        total_maker_fills=total_fills,
        max_daily_drawdown=max_dd,
        peak_initial_margin_fraction=peak_im,
        total_wall_seconds=total_wall,
        total_resting_union_seconds=total_resting,
        uptime=total_resting / total_wall,
        bid_uptime=total_bid / total_wall,
        ask_uptime=total_ask / total_wall,
        two_sided_uptime=total_two_sided / total_wall,
        total_inventory_hours=total_inv_hours,
        net_edge_bps=net_edge_bps,
        markout_ratio=markout_ratio,
    )


def evaluate_economic_gates(
    days: Sequence[DayArmResult],
    *,
    stresses: StressOutcomes | None = None,
) -> EconomicGateReport:
    """Evaluate all §5 economic, activity, risk, and robustness gates."""
    metrics = aggregate_arm_days(days)
    stresses_finite = stresses is None or _stresses_are_finite(stresses)

    integrity_issues: list[str] = []
    if metrics.n_valid_days == 0:
        integrity_issues.append("no valid UTC days")
    if metrics.has_non_finite:
        integrity_issues.append("non-finite or invalid numeric field in valid days")
    if metrics.has_duplicate_keys:
        integrity_issues.append("duplicate (utc_day, target, coin, arm) keys")
    if not stresses_finite:
        integrity_issues.append("non-finite stress outcome")

    integrity_ok = not integrity_issues
    gates: list[GateCheck] = [
        GateCheck(
            name="data_integrity",
            passed=integrity_ok,
            value="ok" if integrity_ok else "; ".join(integrity_issues),
            threshold="all valid days finite, non-empty, unique keys",
            detail="; ".join(integrity_issues),
        ),
        GateCheck(
            name="uptime",
            passed=(
                integrity_ok
                and math.isfinite(metrics.uptime)
                and UPTIME_MIN <= metrics.uptime <= UPTIME_MAX
            ),
            value=metrics.uptime if math.isfinite(metrics.uptime) else None,
            threshold=f"[{UPTIME_MIN:.2%}, {UPTIME_MAX:.2%}]",
        ),
        GateCheck(
            name="net_edge_bps",
            passed=(
                integrity_ok
                and metrics.net_edge_bps is not None
                and math.isfinite(metrics.net_edge_bps)
                and metrics.net_edge_bps > MIN_NET_EDGE_BPS
            ),
            value=metrics.net_edge_bps,
            threshold=f"> {MIN_NET_EDGE_BPS:.2f} bp",
            detail="" if metrics.net_edge_bps is not None else "gross notional <= 0",
        ),
        GateCheck(
            name="markout_ratio",
            passed=(
                integrity_ok
                and metrics.total_positive_spread_capture_usd > 0.0
                and metrics.markout_ratio is not None
                and math.isfinite(metrics.markout_ratio)
                and metrics.markout_ratio < MAX_MARKOUT_RATIO
            ),
            value=metrics.markout_ratio,
            threshold=f"< {MAX_MARKOUT_RATIO:.2f} (positive denominator required)",
            detail=(
                ""
                if metrics.total_positive_spread_capture_usd > 0.0
                else "non-positive spread capture denominator"
            ),
        ),
        GateCheck(
            name="maker_fills",
            passed=integrity_ok and metrics.total_maker_fills >= MIN_MAKER_FILLS,
            value=metrics.total_maker_fills,
            threshold=f">= {MIN_MAKER_FILLS}",
        ),
        GateCheck(
            name="max_daily_drawdown",
            passed=(
                integrity_ok
                and math.isfinite(metrics.max_daily_drawdown)
                and metrics.max_daily_drawdown < MAX_DAILY_DRAWDOWN
            ),
            value=(
                metrics.max_daily_drawdown
                if math.isfinite(metrics.max_daily_drawdown)
                else None
            ),
            threshold=f"< {MAX_DAILY_DRAWDOWN:.2%}",
        ),
        GateCheck(
            name="peak_initial_margin_fraction",
            passed=(
                integrity_ok
                and math.isfinite(metrics.peak_initial_margin_fraction)
                and metrics.peak_initial_margin_fraction < MAX_PEAK_INITIAL_MARGIN_FRACTION
            ),
            value=(
                metrics.peak_initial_margin_fraction
                if math.isfinite(metrics.peak_initial_margin_fraction)
                else None
            ),
            threshold=f"< {MAX_PEAK_INITIAL_MARGIN_FRACTION:.2f}",
        ),
    ]

    stress_specs = (
        ("stress_halved_fills", None if stresses is None else stresses.halved_fills_net_pnl),
        (
            "stress_doubled_adverse_markout",
            None if stresses is None else stresses.doubled_adverse_markout_net_pnl,
        ),
        (
            "stress_close_slippage",
            None if stresses is None else stresses.stressed_close_slippage_net_pnl,
        ),
        (
            "stress_pessimistic_queue",
            None if stresses is None else stresses.pessimistic_queue_net_pnl,
        ),
        (
            "stress_p95_latency_clock",
            None if stresses is None else stresses.p95_latency_clock_net_pnl,
        ),
    )
    for gate_name, val in stress_specs:
        passed = val is not None and _is_finite_number(val) and float(val) > 0.0
        gates.append(
            GateCheck(
                name=gate_name,
                passed=passed,
                value=val if (val is not None and _is_finite_number(val)) else None,
                threshold="> 0.00 USD",
                detail="missing stress outcomes" if stresses is None else "",
            )
        )

    failed = tuple(g.name for g in gates if not g.passed)
    return EconomicGateReport(
        passed=(len(failed) == 0),
        metrics=metrics,
        gates=tuple(gates),
        failed_gates=failed,
        stresses=stresses,
    )


def paired_day_bootstrap(
    day_deltas_by_series: Mapping[str, Sequence[float]],
    *,
    n_replicates: int = DEFAULT_BOOTSTRAP_REPS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    alpha: float = PAIR_ALPHA,
    block_size: int = 1,
) -> dict[str, BootstrapCI]:
    """Run paired UTC-day bootstrap using ONE shared sequence of resampled day indices.

    When ``block_size > 1``, uses circular moving blocks of length ``block_size``
    so every UTC day retains equal inclusion weight while keeping cross-series
    day alignment intact.
    """
    if not day_deltas_by_series:
        raise ValueError("day_deltas_by_series must be non-empty")
    if isinstance(n_replicates, bool) or not isinstance(n_replicates, int) or n_replicates < 1:
        raise ValueError("n_replicates must be an integer >= 1")
    if not _is_finite_number(alpha) or not (0.0 < float(alpha) < 1.0):
        raise ValueError("alpha must be finite and strictly between 0 and 1")
    if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size < 1:
        raise ValueError("block_size must be an integer >= 1")

    series_names = list(day_deltas_by_series.keys())
    series_values: dict[str, list[float]] = {}
    n_days: int | None = None
    for name in series_names:
        raw = day_deltas_by_series[name]
        vals = [float(x) for x in raw]
        if any(not _is_finite_number(x) for x in raw):
            raise ValueError(f"non-finite value in series {name!r}")
        if n_days is None:
            n_days = len(vals)
            if n_days < 1:
                raise ValueError(f"series {name!r} must have at least 1 day")
        elif len(vals) != n_days:
            raise ValueError(
                f"all series must share identical day count; {name!r} has {len(vals)} != {n_days}"
            )
        series_values[name] = vals

    assert n_days is not None
    alpha_f = float(alpha)
    rng = random.Random(seed)
    boot_means: dict[str, list[float]] = {name: [] for name in series_names}
    inv_n = 1.0 / float(n_days)

    for _ in range(n_replicates):
        if block_size == 1:
            indices = [rng.randrange(n_days) for _ in range(n_days)]
        else:
            indices = []
            while len(indices) < n_days:
                start = rng.randrange(n_days)
                for offset in range(block_size):
                    indices.append((start + offset) % n_days)
                    if len(indices) == n_days:
                        break
        for name in series_names:
            vals = series_values[name]
            boot_means[name].append(sum(vals[i] for i in indices) * inv_n)

    results: dict[str, BootstrapCI] = {}
    for name in series_names:
        sorted_means = sorted(boot_means[name])
        results[name] = BootstrapCI(
            mean=statistics.fmean(series_values[name]),
            one_sided_lower=_percentile(sorted_means, alpha_f),
            ci_low_two_sided=_percentile(sorted_means, alpha_f / 2.0),
            ci_high_two_sided=_percentile(sorted_means, 1.0 - alpha_f / 2.0),
            alpha=alpha_f,
            n_days=n_days,
            n_replicates=n_replicates,
            block_size=block_size,
        )
    return results


def evaluate_confirmation(
    candidate_days: Sequence[DayArmResult],
    twin_c_days: Sequence[DayArmResult],
    *,
    stresses: StressOutcomes | None = None,
    n_replicates: int = DEFAULT_BOOTSTRAP_REPS,
    seed: int = DEFAULT_BOOTSTRAP_SEED,
    alpha: float = PAIR_ALPHA,
    monthly_opex_usd: float = 0.0,
) -> ConfirmationReport:
    """Evaluate a frozen candidate against its local C twin under the §5.3 IUT test."""
    if not _is_finite_number(monthly_opex_usd) or float(monthly_opex_usd) < 0.0:
        raise ValueError("monthly_opex_usd must be finite and >= 0")

    monthly_opex = float(monthly_opex_usd)
    daily_opex = monthly_opex / DAYS_PER_MONTH
    gate_report = evaluate_economic_gates(candidate_days, stresses=stresses)

    cand_by_day, cand_dup, cand_bad_num = _index_valid_days_by_utc(candidate_days)
    c_by_day, c_dup, c_bad_num = _index_valid_days_by_utc(twin_c_days)

    inconclusive_reasons: list[str] = []
    if cand_dup or c_dup:
        inconclusive_reasons.append("duplicate_utc_day")
    if cand_bad_num or c_bad_num:
        inconclusive_reasons.append("non_finite_input")
    if set(cand_by_day.keys()) != set(c_by_day.keys()):
        inconclusive_reasons.append("unmatched_utc_days")

    paired_keys = tuple(sorted(set(cand_by_day.keys()) & set(c_by_day.keys())))
    paired = [(cand_by_day[k], c_by_day[k]) for k in paired_keys]

    sample_cand = paired[0][0] if paired else (candidate_days[0] if candidate_days else None)
    sample_c = paired[0][1] if paired else (twin_c_days[0] if twin_c_days else None)
    target = sample_cand.target if sample_cand is not None else ""
    coin = sample_cand.coin if sample_cand is not None else ""
    arm = sample_cand.arm if sample_cand is not None else ""
    twin_arm = sample_c.arm if sample_c is not None else ""

    if not paired:
        inconclusive_reasons.append("no_paired_days")

    cand_metrics = aggregate_arm_days([p[0] for p in paired]) if paired else gate_report.metrics
    c_metrics = aggregate_arm_days([p[1] for p in paired]) if paired else aggregate_arm_days([])

    cand_uptime = cand_metrics.uptime
    c_uptime = c_metrics.uptime
    if math.isfinite(cand_uptime) and math.isfinite(c_uptime) and paired:
        uptime_gap = abs(cand_uptime - c_uptime)
        uptime_matched = uptime_gap <= UPTIME_MATCH_TOLERANCE
    else:
        uptime_gap = math.nan
        uptime_matched = False

    if paired and not uptime_matched:
        inconclusive_reasons.append("c_twin_uptime_mismatch")

    inconclusive = len(inconclusive_reasons) > 0

    net_ci: BootstrapCI | None = None
    delta_ci: BootstrapCI | None = None
    block2_net_ci: BootstrapCI | None = None
    block2_delta_ci: BootstrapCI | None = None
    mean_gross_net = 0.0
    mean_net_after_opex = 0.0
    mean_delta_vs_c = 0.0
    leave_out_best: SubsetBreakdown | None = None
    worst_day_utc: str | None = None
    worst_day_net: float | None = None
    worst_day_delta: float | None = None

    can_bootstrap = paired and not cand_bad_num and not c_bad_num
    if can_bootstrap:
        gross_net_series = [cand.net_pnl_usd for cand, _ in paired]
        net_after_opex_series = [cand.net_pnl_usd - daily_opex for cand, _ in paired]
        delta_series = [cand.net_pnl_usd - twin.net_pnl_usd for cand, twin in paired]

        mean_gross_net = statistics.fmean(gross_net_series)
        mean_net_after_opex = statistics.fmean(net_after_opex_series)
        mean_delta_vs_c = statistics.fmean(delta_series)

        cis = paired_day_bootstrap(
            {
                "net_usd_per_day": net_after_opex_series,
                "delta_vs_c_usd_per_day": delta_series,
            },
            n_replicates=n_replicates,
            seed=seed,
            alpha=alpha,
            block_size=1,
        )
        net_ci = cis["net_usd_per_day"]
        delta_ci = cis["delta_vs_c_usd_per_day"]

        b2_cis = paired_day_bootstrap(
            {
                "net_usd_per_day": net_after_opex_series,
                "delta_vs_c_usd_per_day": delta_series,
            },
            n_replicates=n_replicates,
            seed=seed,
            alpha=alpha,
            block_size=2,
        )
        block2_net_ci = b2_cis["net_usd_per_day"]
        block2_delta_ci = b2_cis["delta_vs_c_usd_per_day"]

        best_idx = max(range(len(paired)), key=lambda idx: paired[idx][0].net_pnl_usd)
        without_best = [pair for idx, pair in enumerate(paired) if idx != best_idx]
        leave_out_best = _build_subset_breakdown("leave_out_best_day", without_best)

        worst_cand, worst_twin = min(paired, key=lambda pair: pair[0].net_pnl_usd)
        worst_day_utc = worst_cand.utc_day
        worst_day_net = worst_cand.net_pnl_usd
        worst_day_delta = worst_cand.net_pnl_usd - worst_twin.net_pnl_usd

    weekend_pairs = [(c, t) for c, t in paired if c.is_weekend or t.is_weekend]
    high_vol_pairs = [(c, t) for c, t in paired if c.is_high_vol or t.is_high_vol]
    weekend_breakdown = _build_subset_breakdown("weekend", weekend_pairs)
    high_vol_breakdown = _build_subset_breakdown("high_vol", high_vol_pairs)

    passed = (
        not inconclusive
        and gate_report.passed
        and net_ci is not None
        and delta_ci is not None
        and net_ci.one_sided_lower > 0.0
        and delta_ci.one_sided_lower > 0.0
    )

    return ConfirmationReport(
        target=target,
        coin=coin,
        arm=arm,
        twin_arm=twin_arm,
        n_paired_days=len(paired),
        passed=passed,
        inconclusive=inconclusive,
        inconclusive_reasons=tuple(inconclusive_reasons),
        candidate_uptime=cand_uptime,
        twin_c_uptime=c_uptime,
        uptime_gap=uptime_gap,
        uptime_matched=uptime_matched,
        monthly_opex_usd=monthly_opex,
        daily_opex_usd=daily_opex,
        mean_gross_net_usd_per_day=mean_gross_net,
        mean_net_after_opex_usd_per_day=mean_net_after_opex,
        mean_delta_vs_c_usd_per_day=mean_delta_vs_c,
        economic_gates=gate_report,
        net_usd_per_day_ci=net_ci,
        delta_vs_c_ci=delta_ci,
        block2_net_usd_per_day_ci=block2_net_ci,
        block2_delta_vs_c_ci=block2_delta_ci,
        leave_out_best_day=leave_out_best,
        worst_day_utc=worst_day_utc,
        worst_day_net_usd=worst_day_net,
        worst_day_delta_vs_c_usd=worst_day_delta,
        weekend_breakdown=weekend_breakdown,
        high_vol_breakdown=high_vol_breakdown,
        paired_days=paired_keys,
    )


def select_winning_arm(candidates: Mapping[str, CandidateResult]) -> str | None:
    """Select the winning arm among predeclared ``("D", "E", "F")``.

    Requires passing economic gates, C-twin uptime within 2 percentage points,
    aligned valid UTC days, and strictly positive mean paired gain over the C
    twin. Breaks ties strictly ``D`` then ``E`` then ``F``. Returns ``None`` if
    no candidate qualifies.
    """
    eligible: list[tuple[float, int, str]] = []
    for priority, arm in enumerate(CANDIDATE_ARMS):
        entry = candidates.get(arm)
        if entry is None:
            continue
        gates = evaluate_economic_gates(entry.candidate_days, stresses=entry.stresses)
        if not gates.passed:
            continue

        cand_by_day, cand_dup, cand_bad_num = _index_valid_days_by_utc(entry.candidate_days)
        c_by_day, c_dup, c_bad_num = _index_valid_days_by_utc(entry.twin_c_days)
        if cand_dup or c_dup or cand_bad_num or c_bad_num:
            continue
        if not cand_by_day or set(cand_by_day.keys()) != set(c_by_day.keys()):
            continue

        paired_keys = sorted(cand_by_day.keys())
        cand_paired = [cand_by_day[k] for k in paired_keys]
        c_paired = [c_by_day[k] for k in paired_keys]

        cand_metrics = aggregate_arm_days(cand_paired)
        c_metrics = aggregate_arm_days(c_paired)
        if not (math.isfinite(cand_metrics.uptime) and math.isfinite(c_metrics.uptime)):
            continue
        if abs(cand_metrics.uptime - c_metrics.uptime) > UPTIME_MATCH_TOLERANCE:
            continue

        mean_delta = statistics.fmean(
            cand.net_pnl_usd - twin.net_pnl_usd
            for cand, twin in zip(cand_paired, c_paired)
        )
        if mean_delta <= 0.0:
            continue

        eligible.append((-mean_delta, priority, arm))

    if not eligible:
        return None
    eligible.sort()
    return eligible[0][2]


def summarize_latency_curve(
    pnl_by_delay_ms: Mapping[int, float],
    route_floor_ms: float,
) -> LatencyBreakEven:
    """Compute latency break-even delay and reachability vs a route's floor."""
    if not pnl_by_delay_ms:
        raise ValueError("pnl_by_delay_ms must be non-empty")
    if not _is_finite_number(route_floor_ms) or float(route_floor_ms) < 0.0:
        raise ValueError("route_floor_ms must be finite and >= 0")

    points: list[tuple[int, float]] = []
    for delay, pnl in pnl_by_delay_ms.items():
        if isinstance(delay, bool) or not isinstance(delay, int) or delay < 0:
            raise ValueError(f"delay must be a non-negative integer ms, got {delay!r}")
        if not _is_finite_number(pnl):
            raise ValueError(f"non-finite PnL at delay {delay} ms")
        points.append((delay, float(pnl)))

    points.sort(key=lambda item: item[0])
    sorted_map = dict(points)

    positive_indices = [idx for idx, (_, pnl) in enumerate(points) if pnl > 0.0]
    if not positive_indices:
        return LatencyBreakEven(
            pnl_by_delay_ms=sorted_map,
            route_floor_ms=float(route_floor_ms),
            break_even_ms=None,
            max_positive_grid_ms=None,
            reachable=False,
            verdict="rejected_unreachable",
        )

    max_pos_idx = positive_indices[-1]
    max_positive_grid_ms = points[max_pos_idx][0]

    if max_pos_idx == len(points) - 1:
        break_even_ms = float(points[-1][0])
    else:
        d_a, p_a = points[max_pos_idx]
        d_b, p_b = points[max_pos_idx + 1]
        # p_a > 0.0 and p_b <= 0.0, so p_a - p_b > 0.0
        break_even_ms = d_a + (p_a / (p_a - p_b)) * (d_b - d_a)

    floor = float(route_floor_ms)
    reachable = break_even_ms >= floor
    return LatencyBreakEven(
        pnl_by_delay_ms=sorted_map,
        route_floor_ms=floor,
        break_even_ms=break_even_ms,
        max_positive_grid_ms=max_positive_grid_ms,
        reachable=reachable,
        verdict="reachable" if reachable else "rejected_unreachable",
    )


def _fmt_float(value: float | int | str | None, precision: int = 4) -> str:
    if value is None:
        return "N/A"
    if isinstance(value, str):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if not math.isfinite(float(value)):
        return str(value)
    return f"{float(value):.{precision}f}"


def _fmt_ci_row(label: str, ci: BootstrapCI | None) -> str:
    if ci is None:
        return f"| {label} | N/A | N/A | N/A | N/A | N/A |"
    return (
        f"| {label} | {ci.mean:.4f} | {ci.one_sided_lower:.4f} | "
        f"[{ci.ci_low_two_sided:.4f}, {ci.ci_high_two_sided:.4f}] | "
        f"{ci.alpha:.5f} | {ci.block_size}d / {ci.n_replicates} |"
    )


def render_scorecard_markdown(
    confirmation: ConfirmationReport,
    *,
    r5_verdict: str,
    winning_arm: str | None,
    latency: LatencyBreakEven | None = None,
    secondary_deltas: Mapping[str, BootstrapCI] | None = None,
    notes: str | None = None,
) -> str:
    """Render a §5 decision-record Markdown scorecard."""
    gates = confirmation.economic_gates
    m = gates.metrics
    lines: list[str] = [
        f"# P1 Decision Scorecard — {confirmation.target} / {confirmation.coin} / Arm {confirmation.arm}",
        "",
        "## Decision Summary",
        "",
        f"- **R5 Prediction Verdict:** `{r5_verdict}`",
        f"- **Winning P1 Action:** `{winning_arm if winning_arm is not None else 'none (holdout closed)'}`",
        f"- **Confirmation IUT Passed:** `{'PASS' if confirmation.passed else 'FAIL'}`",
        f"- **Inconclusive:** `{confirmation.inconclusive}`"
        + (
            f" ({', '.join(confirmation.inconclusive_reasons)})"
            if confirmation.inconclusive_reasons
            else ""
        ),
        f"- **Paired UTC Days:** {confirmation.n_paired_days}",
        f"- **Uptime (Candidate vs {confirmation.twin_arm}):** "
        f"{_fmt_float(confirmation.candidate_uptime, 4)} vs "
        f"{_fmt_float(confirmation.twin_c_uptime, 4)} "
        f"(gap {_fmt_float(confirmation.uptime_gap, 4)}, "
        f"matched={confirmation.uptime_matched})",
        f"- **Side Uptimes (bid / ask / two-sided):** "
        f"{_fmt_float(m.bid_uptime, 4)} / {_fmt_float(m.ask_uptime, 4)} / "
        f"{_fmt_float(m.two_sided_uptime, 4)}",
        f"- **Operating Costs:** ${_fmt_float(confirmation.monthly_opex_usd, 2)}/mo "
        f"(${_fmt_float(confirmation.daily_opex_usd, 2)}/day)",
        f"- **Net USD/day (gross / after opex / delta vs C):** "
        f"{_fmt_float(confirmation.mean_gross_net_usd_per_day, 4)} / "
        f"{_fmt_float(confirmation.mean_net_after_opex_usd_per_day, 4)} / "
        f"{_fmt_float(confirmation.mean_delta_vs_c_usd_per_day, 4)}",
        f"- **Inventory-Hours:** {_fmt_float(m.total_inventory_hours, 2)}",
        "",
        "## Economic Gates",
        "",
        "| Gate | Value | Threshold | Status | Detail |",
        "|---|---|---|---|---|",
    ]
    for g in gates.gates:
        lines.append(
            f"| `{g.name}` | {_fmt_float(g.value, 4)} | {g.threshold} | "
            f"{'PASS' if g.passed else 'FAIL'} | {g.detail} |"
        )

    lines.extend(
        [
            "",
            f"**Failed Gates:** "
            + (
                ", ".join(f"`{name}`" for name in gates.failed_gates)
                if gates.failed_gates
                else "none"
            ),
            "",
            "## Paired UTC-Day Bootstrap (IUT)",
            "",
            "| Claim | Mean (USD/d) | One-Sided Lower | Two-Sided CI | Alpha | Block / Reps |",
            "|---|---|---|---|---|---|",
            _fmt_ci_row("net_usd_per_day (after opex)", confirmation.net_usd_per_day_ci),
            _fmt_ci_row("delta_vs_c_usd_per_day", confirmation.delta_vs_c_ci),
            _fmt_ci_row("net_usd_per_day (2d block)", confirmation.block2_net_usd_per_day_ci),
            _fmt_ci_row("delta_vs_c_usd_per_day (2d block)", confirmation.block2_delta_vs_c_ci),
            "",
            "## Daily Breakdowns",
            "",
            "| Breakdown | Days | Mean Net (USD/d) | Mean Delta vs C (USD/d) | Total Net (USD) |",
            "|---|---|---|---|---|",
        ]
    )
    if confirmation.leave_out_best_day is not None:
        b = confirmation.leave_out_best_day
        lines.append(
            f"| Leave-Out Best Day | {b.n_days} | {_fmt_float(b.mean_net_usd_per_day, 4)} | "
            f"{_fmt_float(b.mean_delta_vs_c_usd_per_day, 4)} | {_fmt_float(b.total_net_usd, 4)} |"
        )
    else:
        lines.append("| Leave-Out Best Day | 0 | N/A | N/A | N/A |")

    lines.append(
        f"| Worst Day ({confirmation.worst_day_utc or 'N/A'}) | "
        f"{1 if confirmation.worst_day_utc is not None else 0} | "
        f"{_fmt_float(confirmation.worst_day_net_usd, 4)} | "
        f"{_fmt_float(confirmation.worst_day_delta_vs_c_usd, 4)} | "
        f"{_fmt_float(confirmation.worst_day_net_usd, 4)} |"
    )
    for label, sub in (
        ("Weekend", confirmation.weekend_breakdown),
        ("High-Vol", confirmation.high_vol_breakdown),
    ):
        lines.append(
            f"| {label} | {sub.n_days} | {_fmt_float(sub.mean_net_usd_per_day, 4)} | "
            f"{_fmt_float(sub.mean_delta_vs_c_usd_per_day, 4)} | {_fmt_float(sub.total_net_usd, 4)} |"
        )

    lines.extend(["", "## Stress Outcomes", ""])
    if gates.stresses is None:
        lines.append("Stress outcomes not provided.")
    else:
        s = gates.stresses
        lines.extend(
            [
                "| Stress Scenario | Total Net PnL (USD) | Gate |",
                "|---|---|---|",
                f"| `stress_halved_fills` | {_fmt_float(s.halved_fills_net_pnl, 4)} | {'PASS' if s.halved_fills_net_pnl > 0 else 'FAIL'} |",
                f"| `stress_doubled_adverse_markout` | {_fmt_float(s.doubled_adverse_markout_net_pnl, 4)} | {'PASS' if s.doubled_adverse_markout_net_pnl > 0 else 'FAIL'} |",
                f"| `stress_close_slippage` | {_fmt_float(s.stressed_close_slippage_net_pnl, 4)} | {'PASS' if s.stressed_close_slippage_net_pnl > 0 else 'FAIL'} |",
                f"| `stress_pessimistic_queue` | {_fmt_float(s.pessimistic_queue_net_pnl, 4)} | {'PASS' if s.pessimistic_queue_net_pnl > 0 else 'FAIL'} |",
                f"| `stress_p95_latency_clock` | {_fmt_float(s.p95_latency_clock_net_pnl, 4)} | {'PASS' if s.p95_latency_clock_net_pnl > 0 else 'FAIL'} |",
                f"| `combined_stress` (diagnostic) | {_fmt_float(s.combined_stress_net_pnl, 4)} | diagnostic |",
            ]
        )

    if secondary_deltas:
        lines.extend(
            [
                "",
                "## Secondary Diagnostics",
                "",
                "| Contrast | Mean (USD/d) | One-Sided Lower | Two-Sided CI | Alpha | Block / Reps |",
                "|---|---|---|---|---|---|",
            ]
        )
        for label, ci in secondary_deltas.items():
            lines.append(_fmt_ci_row(label, ci))

    if latency is not None:
        lines.extend(
            [
                "",
                "## Latency Break-Even Curve",
                "",
                f"- **Route Floor:** {_fmt_float(latency.route_floor_ms, 1)} ms",
                f"- **Break-Even Delay:** {_fmt_float(latency.break_even_ms, 1)} ms",
                f"- **Reachable:** `{latency.reachable}` (`{latency.verdict}`)",
                "",
                "| Total Delay (ms) | Net PnL (USD) |",
                "|---|---|",
            ]
        )
        for delay_ms, pnl in sorted(latency.pnl_by_delay_ms.items()):
            lines.append(f"| {delay_ms} | {_fmt_float(pnl, 4)} |")

    if notes:
        lines.extend(["", "## Notes", "", notes])

    return "\n".join(lines) + "\n"


def export_day_ledger_json(days: Sequence[DayArmResult]) -> str:
    """Serialize per-day ledger records to deterministic, strict RFC 8259 JSON."""
    ordered = sorted(days, key=lambda d: (d.utc_day, d.target, d.coin, d.arm))
    records = [asdict(day) for day in ordered]
    payload = {
        "schema_version": DAY_LEDGER_SCHEMA_VERSION,
        "n_records": len(records),
        "records": records,
    }
    try:
        return json.dumps(payload, sort_keys=True, indent=2, allow_nan=False)
    except ValueError as exc:
        raise ValueError(f"cannot export day ledger with non-finite values: {exc}") from exc


def load_day_ledger_json(payload: str) -> list[DayArmResult]:
    """Deserialize a day ledger produced by :func:`export_day_ledger_json`."""
    data = json.loads(payload)
    records = data["records"]
    return [DayArmResult(**rec) for rec in records]


__all__ = [
    "CANDIDATE_ARMS",
    "DAYS_PER_MONTH",
    "DAY_LEDGER_SCHEMA_VERSION",
    "DEFAULT_BOOTSTRAP_REPS",
    "DEFAULT_BOOTSTRAP_SEED",
    "FAMILY_ALPHA",
    "LATENCY_GRID_MS",
    "MAX_DAILY_DRAWDOWN",
    "MAX_MARKOUT_RATIO",
    "MAX_PEAK_INITIAL_MARGIN_FRACTION",
    "MIN_MAKER_FILLS",
    "MIN_NET_EDGE_BPS",
    "N_TARGET_COIN_PAIRS",
    "PAIR_ALPHA",
    "ROUTE_FLOORS_MS",
    "UPTIME_MATCH_TOLERANCE",
    "UPTIME_MAX",
    "UPTIME_MIN",
    "AggregatedArmMetrics",
    "BootstrapCI",
    "CandidateResult",
    "ConfirmationReport",
    "DayArmResult",
    "EconomicGateReport",
    "GateCheck",
    "LatencyBreakEven",
    "StressOutcomes",
    "SubsetBreakdown",
    "aggregate_arm_days",
    "evaluate_confirmation",
    "evaluate_economic_gates",
    "export_day_ledger_json",
    "load_day_ledger_json",
    "paired_day_bootstrap",
    "render_scorecard_markdown",
    "select_winning_arm",
    "summarize_latency_curve",
]
