"""Settled Lighter funding fetched after a capture (replaces the live sidecar).

2026-11-12: the sidecar stored `/funding-rates` (an 8h-normalised forecast) as
an hourly rate, 8x the settled value. `/fundings` returns settled hourly rows in
percent with an unsigned rate and a paying-side `direction`.
"""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from fetch_lighter_funding import fetch_capture_funding, hour_buckets, parse_fundings  # noqa: E402

H = 1793977200  # 2026-11-06 15:00 UTC


def _payload(rows, code=200):
    return {"code": code, "resolution": "1h", "fundings": rows}


def _row(ts, rate, direction="long"):
    return {"timestamp": ts, "value": "0.0268", "rate": rate, "direction": direction}


def test_hour_buckets_match_calibration_expected_hours():
    first_book, last_book = H - 3600 + 257.7, H + 5 * 3600 + 557.7
    expected = set(range(math.floor(first_book / 3600) + 1, math.floor(last_book / 3600) + 1))
    assert {ts // 3600 for ts in hour_buckets(first_book, last_book)} == expected


def test_parse_fundings_signs_by_paying_side_and_converts_percent():
    rates = parse_fundings(_payload([_row(H, "0.0012"), _row(H + 3600, "0.0046", "short")]))
    assert rates == {H: pytest.approx(1.2e-5), H + 3600: pytest.approx(-4.6e-5)}


@pytest.mark.parametrize("payload", [
    _payload([_row(H, "0.0012")], code=500),
    {"code": 200},
    _payload([_row(H, "0.0012", "flat")]),
    _payload([_row(H, "nan")]),
])
def test_parse_fundings_rejects_bad_payloads(payload):
    with pytest.raises(ValueError):
        parse_fundings(payload)


def _capture(tmp_path, symbols=("ETH", "CRCL")):
    capture = tmp_path / "lighter_lob_x"
    capture.mkdir()
    (capture / "summary.json").write_text(json.dumps({
        "symbols": list(symbols),
        "started_at_ms": (H - 3600 + 257) * 1000,
        "finished_at_ms": (H + 2 * 3600 + 557) * 1000,
    }))
    return capture


def test_writes_settled_hourly_rows_for_the_capture_window(tmp_path):
    capture = _capture(tmp_path)
    calls = []

    def fetch(market_id, start_ts, end_ts):
        calls.append((market_id, start_ts, end_ts))
        # Extra rows outside the window must be dropped.
        return _payload([_row(H - 3600, "0.0100")]
                        + [_row(H + i * 3600, "0.0004", "short") for i in range(4)])

    summary = fetch_capture_funding(capture, fetch=fetch)

    assert summary["passed"] is True
    assert summary["expected_hours"] == [H, H + 3600, H + 7200]
    assert [c[0] for c in calls] == [0, 121]
    assert all(start <= H and end >= H + 7200 for _, start, end in calls)
    with (capture / "rules" / "CRCL_funding.csv").open() as stream:
        rows = list(csv.DictReader(stream))
    assert [int(r["ts"]) for r in rows] == [H, H + 3600, H + 7200]
    assert float(rows[0]["rate"]) == pytest.approx(-4e-6)
    assert json.loads((capture / "rules" / "funding_summary.json").read_text())["passed"] is True


def test_missing_settlement_hour_fails_coverage_and_is_not_invented(tmp_path):
    capture = _capture(tmp_path, symbols=("ETH",))

    def fetch(market_id, start_ts, end_ts):
        return _payload([_row(H, "0.0012"), _row(H + 7200, "0.0012")])

    summary = fetch_capture_funding(capture, fetch=fetch)

    assert summary["passed"] is False
    assert summary["missing"] == [{"coin": "ETH", "ts": H + 3600}]
    with (capture / "rules" / "ETH_funding.csv").open() as stream:
        assert [int(r["ts"]) for r in csv.DictReader(stream)] == [H, H + 7200]


def test_sub_hour_segment_expects_no_hours_and_fetches_nothing(tmp_path):
    """A daily segment restarted at 23:20 spans no settlement hour."""
    capture = tmp_path / "seg"
    capture.mkdir()
    (capture / "summary.json").write_text(json.dumps({
        "symbols": ["ETH"], "started_at_ms": (H + 60) * 1000, "finished_at_ms": (H + 660) * 1000,
    }))

    def fetch(*_):
        raise AssertionError("no settlement hour in window; must not fetch")

    summary = fetch_capture_funding(capture, fetch=fetch)
    assert (summary["passed"], summary["expected_hours"]) == (True, [])


def test_hour_not_yet_published_is_retried_then_recovered(tmp_path):
    """2026-11-13: the daily runner fetched 1 s after midnight; AAVE's 00:00 row appeared later."""
    capture = _capture(tmp_path, symbols=("ETH",))
    full = [_row(H + i * 3600, "0.0012") for i in range(3)]
    replies = iter([_payload(full[:2]), _payload(full)])
    naps = []

    summary = fetch_capture_funding(capture, fetch=lambda *_: next(replies),
                                    attempts=3, retry_delay_s=60, sleep=naps.append)

    assert (summary["passed"], summary["missing"], naps) == (True, [], [60])


def test_hour_that_never_appears_still_fails_after_the_attempts(tmp_path):
    capture = _capture(tmp_path, symbols=("ETH",))
    naps = []

    summary = fetch_capture_funding(capture, fetch=lambda *_: _payload([_row(H, "0.0012")]),
                                    attempts=3, retry_delay_s=60, sleep=naps.append)

    assert summary["passed"] is False and len(summary["missing"]) == 2
    assert naps == [60, 60]
