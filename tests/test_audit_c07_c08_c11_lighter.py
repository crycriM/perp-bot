"""Regression tests for Audit #7 (silent/outage capture), #8 (funding window), #11 (DONE-only scoring)."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import check_lighter_days as cld
import fetch_lighter_funding as flf
import score_lighter_markets as slm


def _write_segment(
    archive: Path,
    name: str,
    *,
    started_ms: int = 1763000000000,
    duration_s: float = 86400.0,
    finished_ms: int | None = None,
    passed: bool = True,
    unrecovered_gaps: int = 0,
    done: bool = True,
    profile_span_s: float | None = 86000.0,
    s5_bps: float = 2.0,
    fillable_5k: float = 1.0,
    observed_book_hours: float | None = None,
) -> Path:
    seg = archive / name
    seg.mkdir(parents=True, exist_ok=True)
    if finished_ms is None:
        finished_ms = started_ms + int(duration_s * 1000)
    summary = {
        "symbols": ["ETH"],
        "duration_s": duration_s,
        "stopped_early": False,
        "started_at_ms": started_ms,
        "finished_at_ms": finished_ms,
        "book_coverage_schema": {"version": 1, "max_gap_s": 5.0},
        "observed_book_hours": {"ETH": duration_s / 3600.0 if observed_book_hours is None else observed_book_hours},
        "connection_stats": {"ETH": {"unrecovered_gaps": unrecovered_gaps}},
        "integrity_failures": [],
        "passed": passed,
    }
    if observed_book_hours is not None:
        summary["observed_book_hours"] = {"ETH": observed_book_hours}
    (seg / "summary.json").write_text(json.dumps(summary))
    rules = seg / "rules"
    rules.mkdir(exist_ok=True)
    (rules / "funding_summary.json").write_text(json.dumps({"passed": True}))
    if profile_span_s is not None:
        profile = {
            "ETH": {
                "span_h": profile_span_s / 3600.0,
                "samples": 100 if profile_span_s > 0 else 0,
                "size_spread_bps_p50": {"5000": s5_bps},
                "size_fillable_frac": {"5000": fillable_5k},
                "spread_bps_p50": s5_bps / 2.0,
                "trades_usd_per_hour": 6000.0,
            }
        }
        (seg / "liquidity_profile.json").write_text(json.dumps(profile))
    if done:
        (seg / "DONE").write_text("")
    return seg


def test_audit_c07_zero_span_profile_does_not_pass_day_ledger(tmp_path):
    """A 24h wall-clock segment with 0s observed book span must NOT pass the 20h gate."""
    _write_segment(
        tmp_path,
        "lighter_lob_20261115T000000",
        duration_s=86400.0,
        profile_span_s=0.0,
    )
    rows = cld.build_ledger(tmp_path, profiler=lambda seg: None)
    assert len(rows) == 1
    assert rows[0]["valid_markets"] == []
    assert rows[0]["hours"] == 0.0


def test_audit_c08_funding_fetch_uses_intended_duration_boundary(tmp_path):
    """Teardown latency (+100ms past 86400s) must not raise ValueError or borrow next day."""
    start_s = 1763164800.0  # 2025-11-15T00:00:00Z
    seg = _write_segment(
        tmp_path,
        "lighter_lob_20261115T000000",
        started_ms=int(start_s * 1000),
        duration_s=86400.0,
        finished_ms=int((start_s + 86400.1) * 1000),  # +100ms teardown
    )

    def _fake_fetch(market_id, start_ts, end_ts):
        hours = range(int(start_s) + 3600, int(start_s) + 86400 + 3600, 3600)
        return {
            "code": 200,
            "fundings": [{"timestamp": h, "rate": "0.01", "direction": "long"} for h in hours],
        }

    res = flf.fetch_capture_funding(seg, fetch=_fake_fetch)
    assert res["passed"] is True


def test_audit_c11_scorer_ignores_segments_without_done_marker(tmp_path):
    """Scorer must only include DONE segments that the ledger accepted."""
    _write_segment(
        tmp_path,
        "lighter_lob_20261115T000000",
        duration_s=75600.0,  # 21h
        profile_span_s=75600.0,
        done=True,
        s5_bps=2.0,
    )
    # Second segment without DONE marker with wildly different spread
    _write_segment(
        tmp_path,
        "lighter_lob_20261115T210000",
        duration_s=3600.0,
        profile_span_s=75600.0,
        done=False,
        s5_bps=8.0,
    )
    score = slm.score_archive(tmp_path, minimum_days=1)
    eth = score["markets"]["ETH"]
    assert eth["s5_bps"] == pytest.approx(2.0)


def test_audit_c07_first_pass_unprofiled_silent_segment_is_invalid(tmp_path):
    """On first pass before liquidity_profile.json exists, build_ledger must use the freshly written profile's observed hours, not wall time."""
    seg = _write_segment(
        tmp_path,
        "lighter_lob_20261116T000000",
        duration_s=86400.0,
        profile_span_s=None,  # no profile yet
    )

    def _fake_profiler(segment: Path) -> None:
        (segment / "liquidity_profile.json").write_text(json.dumps({
            "ETH": {
                "span_h": 0.0,
                "samples": 0,
                "size_spread_bps_p50": {"5000": None},
                "size_fillable_frac": {"5000": 0.0},
            }
        }))

    rows = cld.build_ledger(tmp_path, profiler=_fake_profiler)
    assert len(rows) == 1
    assert rows[0]["valid_markets"] == []
    assert rows[0]["hours"] == 0.0


def test_audit_c08_delayed_start_with_planned_end_ts_does_not_spill_across_midnight(tmp_path):
    """Delayed Python start + duration_s would spill past UTC midnight; planned_end_ts prevents borrowing next day."""
    midnight_start = 1763164800.0  # 2025-11-15T00:00:00Z
    midnight_end = midnight_start + 86400.0
    seg = _write_segment(
        tmp_path,
        "lighter_lob_20261115T000000",
        started_ms=int((midnight_start + 2.0) * 1000),  # 2s delayed Python start
        duration_s=86400.0,
        finished_ms=int((midnight_end + 2.5) * 1000),
    )
    summary = json.loads((seg / "summary.json").read_text())
    summary["planned_end_ts"] = midnight_end
    (seg / "summary.json").write_text(json.dumps(summary))

    requested_ends = []

    def _fake_fetch(market_id, start_ts, end_ts):
        requested_ends.append(end_ts)
        hours = range(int(midnight_start) + 3600, int(midnight_end) + 3600, 3600)
        return {
            "code": 200,
            "fundings": [{"timestamp": h, "rate": "0.01", "direction": "long"} for h in hours],
        }

    res = flf.fetch_capture_funding(seg, fetch=_fake_fetch)
    assert res["passed"] is True
    # Must NOT borrow 01:00 of next day (midnight_end + 3600)
    assert int(midnight_end) + 3600 not in res.get("hours", [])
    csv_lines = (seg / "rules" / "ETH_funding.csv").read_text().strip().splitlines()
    assert len(csv_lines) == 25  # header + 24 hours, NOT 25 hours


def test_invalid_planned_end_does_not_fall_back_to_process_finish(tmp_path):
    seg = _write_segment(
        tmp_path, "lighter_lob_20261115T000000", started_ms=1_000_000,
        finished_ms=86_401_000, duration_s=86400.0,
    )
    summary = json.loads((seg / "summary.json").read_text())
    summary["planned_end_ts"] = summary["started_at_ms"] / 1000 - 1
    (seg / "summary.json").write_text(json.dumps(summary))

    with pytest.raises(ValueError, match="planned_end_ts"):
        flf.fetch_capture_funding(seg, fetch=lambda *_: {"code": 200, "fundings": []})
