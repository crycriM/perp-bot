"""Tests for the hourly Lighter funding sidecar (synthetic fixtures)."""

from __future__ import annotations

import csv
import json
import math
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from capture_lighter_funding import (  # noqa: E402
    DEFAULT_MARKET_IDS,
    FundingSidecar,
    hour_buckets,
    parse_rates,
)

# 2026-11-05 18:17:17 UTC → 2026-11-06 00:22:17 UTC (the clean 6 h tape).
START = 1793902637.428
END = START + 21900


class FakeClock:
    def __init__(self, t: float) -> None:
        self.t = t

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def _fetch_factory(clock: FakeClock, *, failing_hours=(), missing_markets=()):
    def fetch():
        hour = int(clock.t // 3600) * 3600
        if hour in failing_hours:
            raise OSError("upstream 502")
        rows = [
            {"market_id": mid, "rate": 0.0001 + mid / 1e6}
            for mid in DEFAULT_MARKET_IDS.values()
            if mid not in missing_markets
        ]
        return {"code": 200, "funding_rates": rows}

    return fetch


def _read_csv(path: Path) -> list[dict]:
    with path.open() as stream:
        return list(csv.DictReader(stream))


def test_hour_buckets_match_calibration_expected_hours():
    buckets = hour_buckets(START, END)
    expected = {
        h * 3600
        for h in range(math.floor(START / 3600) + 1, math.floor(END / 3600) + 1)
    }
    assert set(buckets) == expected
    assert all(b % 3600 == 0 and START < b <= END for b in buckets)
    assert len(buckets) == 6


def test_parse_rates_maps_market_ids_and_rejects_bad_payloads():
    rates = parse_rates({
        "code": 200,
        "funding_rates": [
            {"market_id": 0, "rate": 0.0000125},
            {"market_id": 1, "rate": "0.0002"},
            {"market_id": 2, "rate": -0.0001},
        ],
    })
    assert rates[0] == pytest.approx(0.0000125)
    assert rates[1] == pytest.approx(0.0002)
    assert rates[2] == pytest.approx(-0.0001)

    with pytest.raises(ValueError):
        parse_rates({"code": 500, "funding_rates": []})
    with pytest.raises(ValueError):
        parse_rates({"code": 200, "funding_rates": "not-a-list"})
    assert parse_rates({
        "code": 200,
        "funding_rates": [
            {"market_id": 0, "rate": float("nan")},
            {"market_id": 1, "rate": None},
            {"market_id": 2, "rate": 0.0001},
        ],
    }) == {2: 0.0001}


def test_all_hours_sampled_writes_coverage(tmp_path):
    clock = FakeClock(START)
    sidecar = FundingSidecar(
        tmp_path, market_ids={"ETH": 0, "SOL": 2},
        fetch=_fetch_factory(clock), sleep=clock.sleep, now=clock.now,
    )
    summary = sidecar.run(START, 21900)

    assert summary["passed"] is True
    assert summary["missing"] == []
    assert summary["expected_hours"] == list(hour_buckets(START, END))
    assert json.loads((tmp_path / "funding_summary.json").read_text())["passed"] is True

    for coin in ("ETH", "SOL"):
        rows = _read_csv(tmp_path / f"{coin}_funding.csv")
        assert [int(float(r["ts"])) for r in rows] == list(hour_buckets(START, END))
        recorded = {round(float(r["ts"]) / 3600) for r in rows}
        assert recorded == {h // 3600 for h in hour_buckets(START, END)}
        assert all(float(r["rate"]) > 0 for r in rows)


def test_failed_hour_is_missing_not_backfilled_with_a_later_rate(tmp_path):
    clock = FakeClock(START)
    hours = hour_buckets(START, END)
    sidecar = FundingSidecar(
        tmp_path, market_ids={"ETH": 0},
        fetch=_fetch_factory(clock, failing_hours={hours[2]}),
        sleep=clock.sleep, now=clock.now, attempts=1,
    )
    summary = sidecar.run(START, 21900)

    assert summary["passed"] is False
    assert summary["missing"] == [{"coin": "ETH", "ts": hours[2]}]
    rows = _read_csv(tmp_path / "ETH_funding.csv")
    assert len(rows) == 5
    assert hours[2] not in [int(float(r["ts"])) for r in rows]
    assert json.loads((tmp_path / "funding_summary.json").read_text())["passed"] is False


def test_missing_market_in_payload_fails_coverage_for_that_coin(tmp_path):
    clock = FakeClock(START)
    sidecar = FundingSidecar(
        tmp_path, market_ids={"ETH": 0, "SOL": 2},
        fetch=_fetch_factory(clock, missing_markets={2}),
        sleep=clock.sleep, now=clock.now, attempts=1,
    )
    summary = sidecar.run(START, 21900)

    assert summary["passed"] is False
    assert all(m["coin"] == "SOL" for m in summary["missing"])
    assert len(summary["missing"]) == 6
    assert _read_csv(tmp_path / "ETH_funding.csv")
    assert not (tmp_path / "SOL_funding.csv").exists()


def test_retry_recovers_a_transient_fetch_failure(tmp_path):
    clock = FakeClock(START)
    calls = []

    def flaky_fetch():
        hour = int(clock.t // 3600) * 3600
        calls.append(hour)
        if len(calls) == 1:
            raise OSError("transient")
        return {"code": 200, "funding_rates": [{"market_id": 0, "rate": 0.0001}]}

    sidecar = FundingSidecar(
        tmp_path, market_ids={"ETH": 0}, fetch=flaky_fetch,
        sleep=clock.sleep, now=clock.now, attempts=3, retry_delay_s=5,
    )
    summary = sidecar.run(START, 21900)
    assert summary["passed"] is True
    assert calls[0] == calls[1] == hour_buckets(START, END)[0]
