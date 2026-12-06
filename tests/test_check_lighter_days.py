"""Daily validity ledger: Protocol v1 'valid market-day' with Erratum 2; holdout days stay untouched."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from check_lighter_days import build_ledger  # noqa: E402


def _segment(root, name, hours=24.0, passed=True, unrecovered=0, integrity=(), funding=True, summary=True,
             done=True):
    seg = root / f"lighter_lob_{name}"
    (seg / "rules").mkdir(parents=True)
    if summary:
        (seg / "summary.json").write_text(json.dumps({
            "passed": passed, "started_at_ms": 0, "finished_at_ms": int(hours * 3.6e6),
            "duration_s": 86400, "integrity_failures": list(integrity),
            "book_coverage_schema": {"version": 1, "max_gap_s": 5.0},
            "observed_book_hours": {"ETH": hours},
            "connection_stats": {"ETH": {"unrecovered_gaps": unrecovered}}}))
    if funding is not None:
        (seg / "rules" / "funding_summary.json").write_text(json.dumps({"passed": funding}))
    if done:
        (seg / "DONE").write_text("capture_rc=0\n")
    return seg


def _run(root):
    calls = []

    def profiler(seg):
        calls.append(seg.name)
        (seg / "liquidity_profile.json").write_text("{}")

    return {r["day"]: r for r in build_ledger(root, profiler)}, calls


def test_verdicts_follow_protocol_and_erratum_2(tmp_path):
    _segment(tmp_path, "20261113T000200")
    _segment(tmp_path, "20261114T000207", summary=False)           # incomplete first segment
    _segment(tmp_path, "20261114T063713", hours=17.4)
    _segment(tmp_path, "20261119T000007", hours=0.01)              # passed restart stub
    _segment(tmp_path, "20261119T000041", hours=23.9)
    _segment(tmp_path, "20261120T000001", hours=19.0)              # duration_s still says 24 h
    _segment(tmp_path, "20261122T000001", passed=False)
    _segment(tmp_path, "20261123T000001", funding=False)
    _segment(tmp_path, "20261124T000002", unrecovered=1)
    _segment(tmp_path, "20261125T000001", integrity=["x"])
    days, calls = _run(tmp_path)
    assert {d: r["valid"] for d, r in days.items()} == {
        "2026-11-13": True, "2026-11-14": False, "2026-11-19": True, "2026-11-20": True,
        "2026-11-22": False, "2026-11-23": False, "2026-11-24": False, "2026-11-25": False}
    assert days["2026-11-13"]["valid_markets"] == ["ETH"]
    assert days["2026-11-19"]["valid_markets"] == ["ETH"]
    assert days["2026-11-20"]["valid_markets"] == []
    assert days["2026-11-22"]["valid_markets"] == []
    assert "no summary" in days["2026-11-14"]["reason"]
    assert days["2026-11-19"]["hours"] == 23.91
    assert "lighter_lob_20261119T000007" not in calls             # stubs are not profiled
    assert "lighter_lob_20261114T000207" not in calls
    assert "lighter_lob_20261113T000200" in calls


def test_profiles_once_and_ignores_unfinished_segments(tmp_path):
    _segment(tmp_path, "20261113T000200")
    _segment(tmp_path, "20261115T000011", done=False)              # still being transferred
    _, first = _run(tmp_path)
    days, second = _run(tmp_path)
    assert first == ["lighter_lob_20261113T000200"] and second == []
    assert list(days) == ["2026-11-13"]


def test_holdout_and_pre_discovery_days_are_never_touched(tmp_path):
    for name in ("20261112T150513", "20261204T000001", "20261210T000001"):
        seg = _segment(tmp_path, name)
        (seg / "summary.json").write_text("not json: reading this would raise")
    (tmp_path / "lighter_lob_loadtest_20261112T144220").mkdir()
    days, calls = _run(tmp_path)
    assert days == {} and calls == []


def test_profile_span_cannot_override_observed_book_hours(tmp_path):
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261126T000001", hours=23.5)
    summary = json.loads((segment / "summary.json").read_text())
    summary["observed_book_hours"] = {"ETH": 2.0}
    (segment / "summary.json").write_text(json.dumps(summary))
    (segment / "liquidity_profile.json").write_text(json.dumps({
        "ETH": {"span_h": 23.5, "samples": 100},
    }))

    assert cld._observed_hours(segment, summary) == 2.0


def test_old_segment_recomputes_book_coverage_from_events(tmp_path):
    import gzip
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261127T000001", hours=24.0)
    event_path = segment / "events.jsonl.gz"
    with gzip.open(event_path, "wt") as stream:
        for second in range(2 * 3600 + 1):
            record = {"received_at_ms": second * 1000, "channel": "l2Book",
                      "data": {"coin": "ETH"}}
            stream.write(json.dumps(record) + "\n")
        record = {"received_at_ms": int(23.5 * 3600 * 1000), "channel": "l2Book",
                  "data": {"coin": "ETH"}}
        stream.write(json.dumps(record) + "\n")
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours")
    (segment / "liquidity_profile.json").write_text(json.dumps({
        "ETH": {"span_h": 23.5, "samples": 100},
    }))

    assert cld._observed_hours(segment, summary) == pytest.approx(2.0, abs=0.002)


def test_legacy_coverage_counts_expected_market_with_no_book_events(tmp_path):
    import gzip
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261128T000001", hours=24.0)
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours")
    summary["connection_stats"]["SOL"] = {"unrecovered_gaps": 0}
    summary["finished_at_ms"] = 24 * 3600 * 1000
    (segment / "summary.json").write_text(json.dumps(summary))
    with gzip.open(segment / "events.jsonl.gz", "wt") as stream:
        for second in range(24 * 3600 + 1):
            record = {"received_at_ms": second * 1000, "channel": "l2Book",
                      "data": {"coin": "ETH"}}
            stream.write(json.dumps(record) + "\n")

    assert cld._event_book_hours(segment, summary) == 0.0
    assert cld._observed_hours(segment, summary) == 0.0


def test_legacy_coverage_includes_summary_symbol_missing_from_connection_stats(tmp_path):
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261128T120001", hours=1.0)
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours")
    summary["symbols"] = ["ETH", "SOL"]
    summary["finished_at_ms"] = 3600 * 1000
    (segment / "summary.json").write_text(json.dumps(summary))
    (segment / "events.jsonl").write_text(json.dumps({
        "received_at_ms": 0, "channel": "l2Book", "data": {"coin": "ETH"},
    }) + "\n" + json.dumps({
        "received_at_ms": 1000, "channel": "l2Book", "data": {"coin": "ETH"},
    }) + "\n")

    assert cld._event_book_hours(segment, summary) == 0.0


def test_legacy_coverage_does_not_write_into_archive_segment(tmp_path):
    import gzip
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261129T000001", hours=1.0)
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours")
    summary["finished_at_ms"] = 4000
    summary["connection_stats"]["SOL"] = {"unrecovered_gaps": 0}
    (segment / "summary.json").write_text(json.dumps(summary))
    with gzip.open(segment / "events.jsonl.gz", "wt") as stream:
        for coin in ("ETH", "SOL"):
            for second in (0, 1, 2):
                stream.write(json.dumps({
                    "received_at_ms": second * 1000, "channel": "l2Book",
                    "data": {"coin": coin},
                }) + "\n")

    before_seg = sorted(p.name for p in segment.iterdir())
    before_root = sorted(p.name for p in tmp_path.iterdir())
    hours = cld._event_book_hours(segment, summary)
    cld.build_ledger(tmp_path, profiler=lambda _seg: None)

    assert hours == pytest.approx(2.0 / 3600.0)
    assert not (segment / ".book_coverage.json").exists()
    assert sorted(p.name for p in segment.iterdir()) == before_seg
    assert sorted(p.name for p in tmp_path.iterdir()) == before_root


def test_book_silence_does_not_spoil_otherwise_qualifying_market_day(tmp_path):
    segment = _segment(
        tmp_path, "20261130T000001", hours=24.0, passed=False,
        integrity=("ETH: book feed silent for 6.0s",),
    )
    summary = json.loads((segment / "summary.json").read_text())
    summary["observed_book_hours"] = {"ETH": 23.99}
    summary["counts"] = {"ETH": {"books": 100, "trades": 200}}
    (segment / "summary.json").write_text(json.dumps(summary))

    rows, _ = _run(tmp_path)

    assert rows["2026-11-30"]["valid"] is True


def test_split_segments_accumulate_coverage_per_market_before_day_minimum(tmp_path):
    for name, coverage in (("20261201T000000", {"A": 12.0, "B": 8.0}),
                           ("20261201T120000", {"A": 8.0, "B": 12.0})):
        segment = _segment(tmp_path, name, hours=24.0)
        summary = json.loads((segment / "summary.json").read_text())
        summary["connection_stats"] = {coin: {"unrecovered_gaps": 0} for coin in coverage}
        summary["observed_book_hours"] = coverage
        summary["symbols"] = list(coverage)
        (segment / "summary.json").write_text(json.dumps(summary))

    rows, _ = _run(tmp_path)

    assert rows["2026-12-01"]["hours"] == 20.0
    assert rows["2026-12-01"]["valid"] is True


def test_missing_book_evidence_does_not_fall_back_to_process_wall_time(tmp_path):
    segment = _segment(tmp_path, "20261202T000000", hours=24.0)
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours", None)
    (segment / "summary.json").write_text(json.dumps(summary))

    rows, _ = _run(tmp_path)

    assert rows["2026-12-02"]["hours"] == 0.0
    assert rows["2026-12-02"]["valid"] is True
    assert rows["2026-12-02"]["valid_markets"] == []


def test_normal_six_second_book_cadence_counts_capped_coverage(tmp_path):
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261203T000000", hours=24.0)
    summary = json.loads((segment / "summary.json").read_text())
    summary.pop("observed_book_hours", None)
    summary["symbols"] = ["ETH"]
    summary["finished_at_ms"] = 24 * 3600 * 1000
    (segment / "summary.json").write_text(json.dumps(summary))
    with (segment / "events.jsonl").open("w") as stream:
        for second in range(0, 24 * 3600 + 1, 6):
            stream.write(json.dumps({
                "received_at_ms": second * 1000, "channel": "l2Book",
                "data": {"coin": "ETH"},
            }) + "\n")

    rows, _ = _run(tmp_path)

    assert rows["2026-12-03"]["hours"] == 20.0
    assert rows["2026-12-03"]["valid"] is True


@pytest.mark.parametrize("schema", [None, {"version": 1, "max_gap_s": 60.0}])
def test_unversioned_or_incompatible_summary_recomputes_five_second_coverage_from_sparse_tape(tmp_path, schema):
    import check_lighter_days as cld

    segment = _segment(tmp_path, "20261203T120000", hours=23.99)
    summary = json.loads((segment / "summary.json").read_text())
    if schema is None:
        summary.pop("book_coverage_schema")
    else:
        summary["book_coverage_schema"] = schema
    (segment / "summary.json").write_text(json.dumps(summary))
    with (segment / "events.jsonl").open("w") as stream:
        for second in range(0, 24 * 3600 + 1, 30):
            stream.write(json.dumps({
                "received_at_ms": second * 1000, "channel": "l2Book",
                "data": {"coin": "ETH"},
            }) + "\n")

    assert cld._observed_hours(segment, summary) == pytest.approx(4.0, abs=0.002)


def test_missing_summary_still_derives_tape_coverage_but_keeps_segment_invalid(tmp_path):
    import check_lighter_days as cld

    segment = tmp_path / "lighter_lob_20261203T180000"
    segment.mkdir()
    with (segment / "events.jsonl").open("w") as stream:
        for second in range(0, 24 * 3600 + 1, 30):
            stream.write(json.dumps({
                "received_at_ms": second * 1000, "channel": "l2Book",
                "data": {"coin": "ETH"},
            }) + "\n")

    coverage, failures = cld._judge(segment)

    assert coverage["ETH"] == pytest.approx(4.0, abs=0.002)
    assert "no summary" in failures


def test_erratum_6_quiet_market_does_not_void_dense_markets_and_schemas_agree(tmp_path):
    legacy_root = tmp_path / "legacy"
    new_root = tmp_path / "new"
    legacy_root.mkdir()
    new_root.mkdir()

    # Legacy tape: ETH and SOL every 2 s (24 h), XAU every 8 s (24 * 5/8 = 15 h).
    legacy_seg = _segment(legacy_root, "20261115T000000", hours=24.0)
    legacy_summary = json.loads((legacy_seg / "summary.json").read_text())
    legacy_summary.pop("observed_book_hours")
    legacy_summary.pop("book_coverage_schema")
    legacy_summary["symbols"] = ["ETH", "SOL", "XAU"]
    legacy_summary["connection_stats"] = {c: {"unrecovered_gaps": 0} for c in ("ETH", "SOL", "XAU")}
    legacy_summary["finished_at_ms"] = 24 * 3600 * 1000
    (legacy_seg / "summary.json").write_text(json.dumps(legacy_summary))
    with (legacy_seg / "events.jsonl").open("w") as stream:
        for coin in ("ETH", "SOL"):
            for sec in range(0, 24 * 3600 + 1, 2):
                stream.write(json.dumps({
                    "received_at_ms": sec * 1000, "channel": "l2Book", "data": {"coin": coin},
                }) + "\n")
        for sec in range(0, 24 * 3600 + 1, 8):
            stream.write(json.dumps({
                "received_at_ms": sec * 1000, "channel": "l2Book", "data": {"coin": "XAU"},
            }) + "\n")

    # New schema: same per-market hours recorded in summary, with XAU silence-only integrity flag.
    new_seg = _segment(
        new_root, "20261115T000000", hours=24.0, passed=False,
        integrity=("XAU: book feed silent for 8.0s",),
    )
    new_summary = json.loads((new_seg / "summary.json").read_text())
    new_summary["symbols"] = ["ETH", "SOL", "XAU"]
    new_summary["connection_stats"] = {c: {"unrecovered_gaps": 0} for c in ("ETH", "SOL", "XAU")}
    new_summary["counts"] = {c: {"books": 100, "trades": 10} for c in ("ETH", "SOL", "XAU")}
    new_summary["observed_book_hours"] = {"ETH": 24.0, "SOL": 24.0, "XAU": 15.0}
    (new_seg / "summary.json").write_text(json.dumps(new_summary))

    legacy_row = _run(legacy_root)[0]["2026-11-15"]
    new_row = _run(new_root)[0]["2026-11-15"]

    for row in (legacy_row, new_row):
        assert row["valid"] is True
        assert row["hours"] == 15.0
        assert row["valid_markets"] == ["ETH", "SOL"]
        assert row["market_hours"]["ETH"] == pytest.approx(24.0)
        assert row["market_hours"]["SOL"] == pytest.approx(24.0)
        assert row["market_hours"]["XAU"] == pytest.approx(15.0)
    assert legacy_row["market_hours"] == pytest.approx(new_row["market_hours"])
    assert legacy_row["valid_markets"] == new_row["valid_markets"]


def test_erratum_6_segment_failure_voids_day_for_every_market(tmp_path):
    seg = _segment(tmp_path, "20261116T000000", hours=24.0)
    summary = json.loads((seg / "summary.json").read_text())
    summary["symbols"] = ["ETH", "SOL", "XAU"]
    summary["observed_book_hours"] = {"ETH": 24.0, "SOL": 24.0, "XAU": 15.0}
    summary["connection_stats"] = {
        "ETH": {"unrecovered_gaps": 0},
        "SOL": {"unrecovered_gaps": 0},
        "XAU": {"unrecovered_gaps": 1},
    }
    (seg / "summary.json").write_text(json.dumps(summary))

    row = _run(tmp_path)[0]["2026-11-16"]

    assert row["valid"] is False
    assert row["valid_markets"] == []
    assert "unrecovered gaps" in row["reason"]


def test_daily_ledger_tsv_includes_valid_markets_count_and_short_markets(tmp_path, monkeypatch):
    import check_lighter_days as cld

    seg = _segment(tmp_path, "20261117T000000", hours=24.0)
    summary = json.loads((seg / "summary.json").read_text())
    summary["symbols"] = ["ETH", "SOL", "XAU"]
    summary["observed_book_hours"] = {"ETH": 24.0, "SOL": 24.0, "XAU": 15.0}
    summary["connection_stats"] = {c: {"unrecovered_gaps": 0} for c in ("ETH", "SOL", "XAU")}
    (seg / "summary.json").write_text(json.dumps(summary))
    (seg / "liquidity_profile.json").write_text("{}")

    monkeypatch.setattr(sys, "argv", ["check_lighter_days.py", "--archive", str(tmp_path)])
    assert cld.main() == 0

    lines = (tmp_path / "daily_ledger.tsv").read_text().splitlines()
    assert lines[0] == "day\tverdict\thours\tsegments\treason\tvalid_markets_count\tshort_markets"
    assert lines[1] == "2026-11-17\tvalid\t15.0\t1\t\t2\tXAU=15.0"


def test_truncated_gzip_without_or_with_summary_does_not_crash_ledger(tmp_path):
    import gzip
    import check_lighter_days as cld

    payload = "".join(
        json.dumps({"received_at_ms": sec * 1000, "channel": "l2Book", "data": {"coin": "ETH"}}) + "\n"
        for sec in range(0, 10, 2)  # 4 intervals * 2s = 8s readable before truncation
    ).encode()
    truncated_gz = gzip.compress(payload)[:-8]  # drop gzip trailer -> EOFError on stream read

    # Case 1: incomplete segment with no summary.json and truncated events.jsonl.gz
    seg_no_summary = tmp_path / "lighter_lob_20261113T000005"
    seg_no_summary.mkdir()
    (seg_no_summary / "events.jsonl.gz").write_bytes(truncated_gz)
    (seg_no_summary / "DONE").write_text("capture_rc=1\n")

    # Case 2: legacy segment WITH summary.json and truncated events.jsonl.gz
    seg_with_summary = _segment(tmp_path, "20261114T000005", hours=1.0)
    summary = json.loads((seg_with_summary / "summary.json").read_text())
    summary.pop("observed_book_hours")
    summary.pop("book_coverage_schema")
    (seg_with_summary / "summary.json").write_text(json.dumps(summary))
    (seg_with_summary / "events.jsonl.gz").write_bytes(truncated_gz)

    rows = {r["day"]: r for r in cld.build_ledger(tmp_path, profiler=lambda _seg: None)}

    row_13 = rows["2026-11-13"]
    assert row_13["valid"] is False
    assert row_13["valid_markets"] == []
    assert "no summary" in row_13["reason"]
    assert row_13["market_hours"]["ETH"] == pytest.approx(8.0 / 3600.0)

    row_14 = rows["2026-11-14"]
    assert row_14["valid"] is True
    assert row_14["valid_markets"] == []
    assert row_14["market_hours"]["ETH"] == pytest.approx(8.0 / 3600.0)
