"""Tests for scripts/lighter_session_profile.py.

The session profile answers "when is this market quotable": per UTC
hour-of-day trade flow, touch spread and $5k executable spread, split
weekday/weekend, plus a derived active-hours window. Synthetic events pin the
time weighting (a book sample is credited to the hour of the grid point, not
of the arriving message) and the cross-day merge (flow is total USD over total
observed book time, never the mean of daily ratios).
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import lighter_session_profile as sp


def _ts(year, month, day, hour, minute=0, second=0):
    return int(
        datetime(year, month, day, hour, minute, second, tzinfo=timezone.utc).timestamp() * 1000
    )


def _book(coin, ts_ms, bid="100.00", ask="100.02", size="100"):
    return {
        "received_at_ms": ts_ms,
        "channel": "l2Book",
        "data": {
            "coin": coin,
            "levels": [[{"px": bid, "sz": size}], [{"px": ask, "sz": size}]],
        },
    }


def _trade(coin, ts_ms, usd, tid):
    return {
        "received_at_ms": ts_ms,
        "channel": "trades",
        "data": [{"coin": coin, "tid": tid, "px": "100.00", "sz": str(usd / 100), "usd_amount": usd}],
    }


def _write(path, records):
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


# 60 s grid keeps the synthetic arithmetic readable; a generous gap cap lets the
# tests place books minutes apart without tripping the stale-book guard.
_KNOBS = dict(grid_ms=60_000, max_gap_ms=900_000, bands_bps=(10,), notionals=(5_000,))


def test_hour_bucket_is_utc_and_splits_weekend():
    assert sp.hour_bucket(_ts(2026, 11, 20, 14)) == (14, "weekday")  # Friday
    assert sp.hour_bucket(_ts(2026, 11, 21, 14)) == (14, "weekend")  # Saturday
    assert sp.hour_bucket(_ts(2026, 11, 22, 0)) == (0, "weekend")  # Sunday
    assert sp.hour_bucket(_ts(2026, 11, 23, 0)) == (0, "weekday")  # Monday


def test_profile_buckets_flow_spread_and_book_time_by_utc_hour(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("ETH", _ts(2026, 11, 20, 14, 0)),
            _book("ETH", _ts(2026, 11, 20, 14, 2)),
            _book("ETH", _ts(2026, 11, 20, 14, 4)),
            _trade("ETH", _ts(2026, 11, 20, 14, 2), 6_000.0, 1),
        ],
    )

    profile = sp.session_profile(events, **_KNOBS)
    hour = profile["markets"]["ETH"]["weekday"]["14"]

    # Each book repeats on the 60 s grid until the next one: 14:01..14:04.
    assert hour["book_h"] == pytest.approx(4 / 60)
    assert hour["days"] == 1
    assert hour["trades"] == 1
    assert hour["trades_usd"] == pytest.approx(6_000.0)
    assert hour["trades_usd_per_hour"] == pytest.approx(90_000.0)
    assert hour["spread_bps_p50"] == pytest.approx(2.0, rel=1e-3)
    assert hour["minutes_with_trades_frac"] == pytest.approx(0.25)


def test_grid_point_is_credited_to_the_hour_it_falls_in(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("QQQ", _ts(2026, 11, 20, 14, 59)),
            _book("QQQ", _ts(2026, 11, 20, 15, 0)),
        ],
    )

    markets = sp.session_profile(events, **_KNOBS)[
        "markets"
    ]["QQQ"]["weekday"]

    # The 14:59 book is still the live one at 15:00, but the sample belongs to hour 15.
    assert markets["15"]["book_h"] == pytest.approx(1 / 60)
    assert "14" not in markets


def test_same_hour_across_days_is_time_weighted(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("CRCL", _ts(2026, 11, 20, 14, 0)),
            _book("CRCL", _ts(2026, 11, 20, 14, 5)),
            _trade("CRCL", _ts(2026, 11, 20, 14, 2), 6_000.0, 1),
            _book("CRCL", _ts(2026, 11, 23, 14, 0)),
            _book("CRCL", _ts(2026, 11, 23, 14, 5)),
            _trade("CRCL", _ts(2026, 11, 23, 14, 2), 12_000.0, 2),
        ],
    )

    hour = sp.session_profile(events, **_KNOBS)[
        "markets"
    ]["CRCL"]["weekday"]["14"]

    assert hour["days"] == 2
    # 14:01..14:05 twice: the book that arrives at 14:05 is still credited to 14:05.
    assert hour["book_h"] == pytest.approx(10 / 60)
    assert hour["trades_usd"] == pytest.approx(18_000.0)
    assert hour["trades_usd_per_hour"] == pytest.approx(108_000.0)


def test_duplicate_trade_ids_count_once_and_other_markets_are_skipped(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("ETH", _ts(2026, 11, 20, 14, 0)),
            _book("ETH", _ts(2026, 11, 20, 14, 5)),
            _trade("ETH", _ts(2026, 11, 20, 14, 2), 6_000.0, 1),
            _trade("ETH", _ts(2026, 11, 20, 14, 3), 6_000.0, 1),  # same tid, second socket
            _book("SOL", _ts(2026, 11, 20, 14, 1)),
            _trade("SOL", _ts(2026, 11, 20, 14, 2), 5_000.0, 9),
        ],
    )

    profile = sp.session_profile(
        events, **_KNOBS, coins=("ETH",)
    )

    assert set(profile["markets"]) == {"ETH"}
    assert profile["markets"]["ETH"]["weekday"]["14"]["trades"] == 1
    assert profile["markets"]["ETH"]["weekday"]["14"]["trades_usd"] == pytest.approx(6_000.0)


def test_a_long_book_gap_is_not_credited_as_observed_time(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("ETH", _ts(2026, 11, 20, 14, 0)),
            _book("ETH", _ts(2026, 11, 20, 15, 0)),
        ],
    )

    short = sp.session_profile(events, grid_ms=60_000, max_gap_ms=60_000)["markets"]["ETH"]["weekday"]
    assert "15" not in short

    long = sp.session_profile(events, grid_ms=60_000, max_gap_ms=7_200_000)["markets"]["ETH"]["weekday"]
    assert long["15"]["book_h"] == pytest.approx(1 / 60)
    assert long["14"]["book_h"] == pytest.approx(59 / 60)


def test_all_bucket_merges_weekday_and_weekend(tmp_path):
    events = tmp_path / "events.jsonl"
    _write(
        events,
        [
            _book("XAU", _ts(2026, 11, 20, 13, 0)),
            _book("XAU", _ts(2026, 11, 20, 13, 5)),
            _book("XAU", _ts(2026, 11, 21, 13, 0)),
            _book("XAU", _ts(2026, 11, 21, 13, 5)),
        ],
    )

    markets = sp.session_profile(events, **_KNOBS)[
        "markets"
    ]
    hour = markets["XAU"]["all"]["13"]

    assert hour["book_h"] == pytest.approx(10 / 60)
    assert hour["days"] == 2
    # all == weekday + weekend, not a second pass over the tape
    assert set(markets["XAU"]) >= {"all", "weekday", "weekend"}


def test_active_hours_returns_contiguous_ranges_and_off_hours_ratio():
    flow = {hour: 1_000.0 for hour in range(24)}
    for hour in (1, 2, 14, 15):
        flow[hour] = 10_000.0
    flow[13] = 12_000.0

    result = sp.active_hours(flow, share=0.5)

    assert result["peak_hour"] == 13
    assert result["ranges"] == ["01:00-03:00", "13:00-16:00"]
    assert result["off_hours_flow_ratio"] == pytest.approx(0.1)


def test_active_hours_wraps_across_midnight():
    flow = {hour: 1_000.0 for hour in range(24)}
    for hour in (23, 0, 1):
        flow[hour] = 10_000.0

    assert sp.active_hours(flow)["ranges"] == ["23:00-02:00"]


def test_active_hours_reports_off_hours_spread_penalty():
    flow = {hour: 1_000.0 for hour in range(24)}
    flow[14] = 10_000.0
    spread = {hour: 20.0 for hour in range(24)}
    spread[14] = 4.0

    result = sp.active_hours(flow, spread=spread, share=0.5)

    assert result["off_hours_spread_ratio"] == pytest.approx(5.0)


def test_active_hours_without_flow_is_empty_and_never_divides_by_zero():
    result = sp.active_hours({hour: None for hour in range(24)})

    assert result["ranges"] == []
    assert result["peak_hour"] is None
    assert result["off_hours_flow_ratio"] is None


def test_segment_paths_refuse_the_sealed_holdout(tmp_path):
    holdout = tmp_path / "lighter_lob_holdout" / "lighter_lob_20261204T000001"
    holdout.mkdir(parents=True)
    (holdout / "events.jsonl.gz").write_bytes(b"")

    with pytest.raises(ValueError, match="holdout"):
        sp.expand_paths([holdout])


def test_archive_expansion_keeps_discovery_window_and_complete_segments(tmp_path):
    for name in (
        "lighter_lob_20261120T000001",
        "lighter_lob_20261204T000001",  # holdout
        "lighter_lob_20261121T000001",  # no DONE marker
    ):
        segment = tmp_path / name
        segment.mkdir()
        (segment / "events.jsonl.gz").write_bytes(b"")
        if name != "lighter_lob_20261121T000001":
            (segment / "DONE").touch()

    paths = sp.expand_paths([tmp_path])

    assert [path.name for path in paths] == ["lighter_lob_20261120T000001"]


def test_candle_flow_profile_buckets_hourly_quote_volume():
    candles = [
        {"t": _ts(2026, 11, 20, 14), "V": 100_000.0},
        {"t": _ts(2026, 11, 23, 14), "V": 500_000.0},
        {"t": _ts(2026, 11, 21, 14), "V": 300_000.0},
    ]

    profile = sp.candle_flow_profile("CRCL", candles)

    assert profile["weekday"]["14"]["trades_usd_per_hour"] == pytest.approx(300_000.0)
    assert profile["weekday"]["14"]["samples"] == 2
    assert profile["weekend"]["14"]["trades_usd_per_hour"] == pytest.approx(300_000.0)
    assert profile["weekend"]["14"]["samples"] == 1
    assert profile["all"]["14"]["samples"] == 3


def test_candle_sessions_uses_injected_fetch_and_marks_missing_markets():
    calls = []

    def fake_fetch(url):
        calls.append(url)
        return {"code": 200, "c": [{"t": _ts(2026, 11, 20, 14), "V": 1_000_000.0}]}

    profile = sp.candle_sessions(("CRCL",), {"CRCL": 121, "MISSING": None}, fake_fetch, days=7)

    assert "CRCL" in profile["markets"]
    assert "MISSING" not in profile["markets"]
    assert profile["markets"]["CRCL"]["active_hours"]["peak_hour"] == 14
    assert len(calls) == 1


def test_markdown_report_names_markets_and_active_window():
    markets = {
        "CRCL": {
            "weekday": {"14": {"trades_usd_per_hour": 700_000.0, "spread_bps_p50": 5.0,
                               "size_spread_bps_p50": {"5000": 8.0}, "size_fillable_frac": {"5000": 1.0},
                               "depth_usd_p50": {"10": 40_000.0}, "book_h": 1.0, "days": 1,
                               "trades": 10, "minutes_with_trades_frac": 0.5}},
            "weekend": {},
            "all": {},
            "active_hours": {"peak_hour": 14, "ranges": ["13:00-16:00"], "off_hours_flow_ratio": 0.2,
                             "off_hours_spread_ratio": 2.0},
        }
    }

    report = sp.render_report(markets, bands_bps=(10,), notionals=(5_000,))

    assert "CRCL" in report
    assert "13:00-16:00" in report
    assert "0.20" in report or "0.2" in report


def test_profile_paths_pools_segments_into_weekday_weekend_and_all(tmp_path):
    friday = tmp_path / "lighter_lob_20261120T000001"
    friday.mkdir()
    _write(
        friday / "events.jsonl",
        [
            _book("CRCL", _ts(2026, 11, 20, 14, 0)),
            _book("CRCL", _ts(2026, 11, 20, 14, 2)),
            _book("CRCL", _ts(2026, 11, 20, 14, 4)),
        ],
    )
    saturday = tmp_path / "lighter_lob_20261121T000001"
    saturday.mkdir()
    _write(
        saturday / "events.jsonl",
        [
            _book("CRCL", _ts(2026, 11, 21, 14, 0)),
            _book("CRCL", _ts(2026, 11, 21, 14, 2)),
            _trade("CRCL", _ts(2026, 11, 21, 14, 1), 6_000.0, 1),
        ],
    )

    markets = sp.profile_paths([friday, saturday], **_KNOBS)["markets"]["CRCL"]

    assert markets["weekday"]["14"]["book_h"] == pytest.approx(4 / 60)
    assert markets["weekend"]["14"]["book_h"] == pytest.approx(2 / 60)
    assert markets["all"]["14"]["book_h"] == pytest.approx(6 / 60)
    assert markets["all"]["14"]["days"] == 2
    assert markets["all"]["14"]["trades_usd_per_hour"] == pytest.approx(60_000.0)


def test_archive_expansion_honours_explicit_dates(tmp_path):
    for name in ("lighter_lob_20261120T000001", "lighter_lob_20261121T000001"):
        segment = tmp_path / name
        segment.mkdir()
        (segment / "events.jsonl.gz").write_bytes(b"")
        (segment / "DONE").touch()

    paths = sp.expand_paths([tmp_path], dates=["2026-11-21"])

    assert [path.name for path in paths] == ["lighter_lob_20261121T000001"]


def test_missing_path_fails_with_a_clear_message(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        sp.expand_paths([tmp_path / "nope"])
