"""Tests for scripts/fetch_hl_funding.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import fetch_hl_funding


def test_parse_hl_fundings_maps_hour_epoch_seconds_and_signed_rate():
    rows = [
        {"coin": "ETH", "fundingRate": "0.0000125", "premium": "0.0001", "time": 1797501600000},
        {"coin": "ETH", "fundingRate": "-0.000025", "premium": "-0.0002", "time": 1797505200012},
    ]
    parsed = fetch_hl_funding.parse_fundings(rows)
    # Rounded to nearest hour bucket (HL timestamps can have a few ms jitter past :00:00)
    assert parsed == {
        1797501600: pytest.approx(0.0000125),
        1797505200: pytest.approx(-0.000025),
    }


def test_fetch_capture_funding_writes_csv_and_summary(tmp_path):
    cap = tmp_path / "hl_lob_20261217T000000"
    cap.mkdir()
    start_s = 1797500000  # between 1797498000 and 1797501600
    h1 = 1797501600
    h2 = 1797505200
    end_s = h2 + 60
    (cap / "summary.json").write_text(json.dumps({
        "coins": ["ETH", "SOL"],
        "symbols": ["ETH", "SOL"],
        "started_at_ms": start_s * 1000,
        "finished_at_ms": end_s * 1000,
        "duration_s": end_s - start_s,
        "planned_end_ts": end_s,
    }))

    calls = []

    def fake_fetch(coin: str, start_ms: int, end_ms: int):
        calls.append((coin, start_ms, end_ms))
        return [
            {"coin": coin, "fundingRate": "0.00001", "time": h1 * 1000},
            {"coin": coin, "fundingRate": "-0.00002", "time": h2 * 1000 + 5},
        ]

    res = fetch_hl_funding.fetch_capture_funding(cap, fetch=fake_fetch, attempts=2, sleep=lambda _: None)
    assert res["passed"] is True
    assert res["missing"] == []
    assert res["expected_hours"] == [h1, h2]
    assert (cap / "rules" / "ETH_funding.csv").read_text().splitlines() == [
        "ts,rate",
        f"{h1},1e-05",
        f"{h2},-2e-05",
    ]
    assert (cap / "rules" / "SOL_funding.csv").exists()
    assert json.loads((cap / "rules" / "funding_summary.json").read_text())["passed"] is True
    assert len(calls) == 2
