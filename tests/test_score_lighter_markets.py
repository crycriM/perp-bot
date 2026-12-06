import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import score_lighter_markets as scorer


def _segment(archive, day, name, *, hours, passed=True, profile=None,
             observed_book_hours=None, unrecovered_gaps=None):
    segment = archive / f"lighter_lob_{day.replace('-', '')}T{name}"
    segment.mkdir(parents=True)
    (segment / "DONE").touch()

    start_ms = 1_000_000
    if observed_book_hours is None:
        market_names = list(profile) if profile else ["ETH"]
        observed_book_hours = {m: hours for m in market_names}
    gaps = unrecovered_gaps or {}
    summary = {
        "passed": passed,
        "started_at_ms": start_ms,
        "finished_at_ms": start_ms + int(hours * 3_600_000),
        "integrity_failures": 0,
        "book_coverage_schema": {"version": 1, "max_gap_s": 5.0},
        "observed_book_hours": observed_book_hours,
        "connection_stats": {
            m: {"unrecovered_gaps": gaps.get(m, 0)} for m in observed_book_hours
        },
    }
    (segment / "summary.json").write_text(json.dumps(summary))
    rules = segment / "rules"
    rules.mkdir()
    (rules / "funding_summary.json").write_text(json.dumps({"passed": True}))
    if profile is not None:
        (segment / "liquidity_profile.json").write_text(json.dumps(profile))
    return segment


def _profile(*, span, spread=10.0, fill=1.0, volume_per_hour=6000.0):
    return {
        "ETH": {
            "span_h": span,
            "size_spread_bps_p50": {"5000": spread},
            "size_fillable_frac": {"5000": fill},
            "spread_bps_p50": None if spread is None else spread / 2,
            "trades_usd_per_hour": volume_per_hour,
        }
    }


def test_uses_valid_days_without_profiling_and_time_weights_segments(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    _segment(
        archive,
        "2026-11-13",
        "000000",
        hours=10,
        profile=_profile(span=10, spread=10, fill=0.9, volume_per_hour=4000),
    )
    _segment(
        archive,
        "2026-11-13",
        "120000",
        hours=11,
        profile=_profile(span=11, spread=20, fill=1.0, volume_per_hour=8000),
    )
    _segment(
        archive,
        "2026-11-14",
        "000000",
        hours=21,
        passed=False,
        profile=_profile(span=21, spread=99, fill=1.0, volume_per_hour=9000),
    )

    result = scorer.score_archive(archive, minimum_days=1)

    market = result["markets"]["ETH"]
    daily = market["daily"][0]
    assert daily["day"] == "2026-11-13"
    assert daily["s5_bps"] == pytest.approx((10 * 10 + 11 * 20) / 21)
    assert daily["trade_usd_per_hour"] == pytest.approx((10 * 4000 + 11 * 8000) / 21)
    assert daily["fillable_frac_5k"] == pytest.approx((10 * 0.9 + 11 * 1.0) / 21)
    assert market["valid_days"] == 1
    assert [row["day"] for row in result["invalid_days"]] == ["2026-11-14"]


def test_reports_days_with_missing_s5(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    _segment(
        archive,
        "2026-11-13",
        "000000",
        hours=21,
        profile=_profile(span=21, spread=None),
    )

    result = scorer.score_archive(archive, minimum_days=1)

    market = result["markets"]["ETH"]
    assert market["s5_bps"] is None
    assert market["missing_s5_days"] == ["2026-11-13"]


def test_result_is_provisional_before_fourteen_valid_days(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    _segment(archive, "2026-11-13", "000000", hours=21, profile=_profile(span=21))

    result = scorer.score_archive(archive)

    assert result["status"] == "provisional"
    assert result["markets"]["ETH"]["status"] == "unscored"


def test_ranking_cohorts_candidates_per_market_day_count_and_holdout(tmp_path):
    crypto = [f"C{i:02d}" for i in range(12)]  # C00 most liquid, C11 least
    for n in range(14):
        day = f"2026-11-{15 + n:02d}"
        rows = {}
        for i, name in enumerate(crypto + ["CRCL", "COIN", "XAU", "QQQ", "ETH"]):
            row = _profile(span=24, spread=1.0 + i, volume_per_hour=100_000 - 1000 * i)["ETH"]
            rows[name] = row
        rows["C01"]["size_fillable_frac"] = {"5000": 0.90}
        rows["C02"]["trades_usd_per_hour"] = 4000.0
        if n == 0:
            del rows["C03"]  # only 13 days of data
        _segment(tmp_path, day, "000001", hours=24, profile=rows)
    sealed = _segment(tmp_path, "2026-12-04", "000001", hours=24)
    (sealed / "summary.json").write_text("not json: reading this would raise")
    _segment(tmp_path, "2026-12-01", "000001", hours=24)  # valid but never profiled

    result = scorer.score_archive(tmp_path)
    markets = result["markets"]

    assert markets["C03"]["valid_days"] == 13 and markets["C03"]["status"] == "unscored"
    assert not markets["C03"]["candidate"] and markets["C03"]["l"] is None
    assert [markets[m]["cohort"] for m in ("C00", "C11")] == ["high", "low"]
    assert markets["CRCL"]["cohort"] == "RWA" and markets["CRCL"]["l"] is not None
    assert markets["ETH"]["cohort"] == "control" and markets["ETH"]["l"] is None
    assert not markets["C01"]["candidate"] and not markets["C02"]["candidate"]
    assert markets["C00"]["candidate"]
    assert result["unprofiled_days"] == ["2026-12-01"]
    assert not (tmp_path / "lighter_lob_20261201T000001" / "liquidity_profile.json").exists()


def test_erratum_6_per_market_valid_days_short_days_splits_and_report(tmp_path):
    # 15 segment-valid days: ETH/SOL always 24 h; XAU is 24 h on 10 days and 15 h (short) on 5 days.
    # Plus 1 segment-invalid day (unrecovered gap on XAU) that must void the day for every market.
    short_xau_days = {"2026-11-15", "2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"}
    for n in range(15):
        day = f"2026-11-{15 + n:02d}"
        xau_hours = 15.0 if day in short_xau_days else 24.0
        profile = {
            "ETH": _profile(span=24, spread=1.0, volume_per_hour=50_000.0)["ETH"],
            "SOL": _profile(span=24, spread=2.0, volume_per_hour=30_000.0)["ETH"],
            "XAU": _profile(
                span=xau_hours,
                spread=99.0 if day in short_xau_days else 4.0,
                volume_per_hour=10_000.0,
            )["ETH"],
        }
        _segment(
            tmp_path,
            day,
            "000001",
            hours=24,
            profile=profile,
            observed_book_hours={"ETH": 24.0, "SOL": 24.0, "XAU": xau_hours},
        )

    # Segment failure on XAU voids 2026-11-30 for ETH, SOL, and XAU alike.
    _segment(
        tmp_path,
        "2026-11-30",
        "000001",
        hours=24,
        profile={
            "ETH": _profile(span=24, spread=88.0, volume_per_hour=50_000.0)["ETH"],
            "SOL": _profile(span=24, spread=88.0, volume_per_hour=30_000.0)["ETH"],
            "XAU": _profile(span=24, spread=88.0, volume_per_hour=10_000.0)["ETH"],
        },
        observed_book_hours={"ETH": 24.0, "SOL": 24.0, "XAU": 24.0},
        unrecovered_gaps={"XAU": 1},
    )

    result = scorer.score_archive(tmp_path)

    assert result["valid_days"] == 15
    assert [row["day"] for row in result["invalid_days"]] == ["2026-11-30"]
    assert result["short_days_by_market"] == {"XAU": sorted(short_xau_days)}

    eth = result["markets"]["ETH"]
    sol = result["markets"]["SOL"]
    xau = result["markets"]["XAU"]

    assert eth["valid_days"] == 15 and eth["scored"] is True and eth["status"] == "scored"
    assert eth["short_days"] == []
    assert len(eth["train_days"]) == 10 and len(eth["validation_days"]) == 5
    assert "2026-11-30" not in eth["train_days"] + eth["validation_days"]

    assert sol["valid_days"] == 15 and sol["scored"] is True
    assert sol["short_days"] == []

    assert xau["valid_days"] == 10 and xau["scored"] is False and xau["status"] == "unscored"
    assert xau["short_days"] == sorted(short_xau_days)
    assert len(xau["train_days"]) == 6 and len(xau["validation_days"]) == 4
    # Short days (spread=99) were excluded from XAU's daily values.
    assert xau["s5_bps"] == pytest.approx(4.0)

    report = scorer.render_markdown(result)
    assert "Short days" in report
    assert "XAU" in report
    assert "2026-11-15" in report
