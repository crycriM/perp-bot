"""Per-market liquidity profile of a Lighter capture (spread, depth, trade flow)."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from lighter_liquidity_profile import profile_capture  # noqa: E402

T0 = 1_800_000_000_000  # ms


def _book(t_ms, coin="ETH"):
    return {"received_at_ms": t_ms, "channel": "l2Book", "data": {"coin": coin, "time": t_ms, "levels": [
        [{"px": "99.95", "sz": "2"}, {"px": "99.5", "sz": "10"}],
        [{"px": "100.05", "sz": "2"}, {"px": "100.5", "sz": "10"}],
    ]}}


def _trade(t_ms, usd, tid, coin="ETH"):
    return {"received_at_ms": t_ms, "channel": "trades", "data": [
        {"coin": coin, "side": "B", "px": 100.0, "sz": usd / 100, "time": t_ms, "tid": tid, "usd_amount": usd}]}


@pytest.fixture
def tape(tmp_path):
    rows = [_book(T0 + 500 * i) for i in range(300)]  # 149.5 s -> three UTC-agnostic minutes
    rows += [_trade(T0 + 10_000, 100.0, 1), _trade(T0 + 20_000, 50.0, 2), _trade(T0 + 130_000, 25.0, 3)]
    rows.append({"received_at_ms": T0 + 1000, "channel": "trades", "data": [  # other coin ignored for ETH
        {"coin": "BTC", "side": "A", "px": 1.0, "sz": 1.0, "time": T0 + 1000, "tid": 9, "usd_amount": 1.0}]})
    rows.sort(key=lambda r: r["received_at_ms"])
    path = tmp_path / "events.jsonl.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_spread_and_depth_are_sampled_on_a_one_second_grid(tape):
    eth = profile_capture(tape, bands_bps=(10, 100))["ETH"]
    assert eth["spread_bps_p50"] == pytest.approx(10.0)
    assert eth["depth_usd_p50"] == {"10": pytest.approx(400.0), "100": pytest.approx(2400.0)}
    assert eth["samples"] == pytest.approx(149, abs=2)


def test_band_coverage_is_reported_because_only_top_levels_are_captured(tape):
    eth = profile_capture(tape, bands_bps=(10, 100))["ETH"]
    assert eth["band_covered_frac"] == {"10": 1.0, "100": 1.0}  # book shows 2 of 20 levels: not truncated


def test_a_truncated_band_is_flagged(tmp_path):
    levels = [[{"px": str(99.9 - 0.001 * i), "sz": "1"} for i in range(20)],
              [{"px": str(100.1 + 0.001 * i), "sz": "1"} for i in range(20)]]
    rows = [{"received_at_ms": T0 + 500 * i, "channel": "l2Book",
             "data": {"coin": "ETH", "time": T0 + 500 * i, "levels": levels}} for i in range(10)]
    path = tmp_path / "events.jsonl.gz"
    with gzip.open(path, "wt") as stream:
        stream.write("\n".join(json.dumps(r) for r in rows) + "\n")
    # 20 levels reach only ~2 bps beyond the touch; a 50 bp band is cut off.
    assert profile_capture(path, bands_bps=(50,))["ETH"]["band_covered_frac"] == {"50": 0.0}


def test_trade_flow_counts_unique_trades_and_active_minutes(tape):
    eth = profile_capture(tape, bands_bps=(10,))["ETH"]
    assert (eth["trades"], eth["trades_usd"]) == (3, 175.0)
    assert eth["minutes_with_trades_frac"] == pytest.approx(2 / 3)
    assert eth["trades_usd_per_hour"] == pytest.approx(175.0 / (149.5 / 3600))


def test_each_coin_is_profiled_independently(tape):
    out = profile_capture(tape, bands_bps=(10,))
    assert out["BTC"]["trades"] == 1 and out["BTC"]["samples"] == 0


def test_size_spread_equals_touch_spread_when_the_first_level_absorbs_the_size(tape):
    eth = profile_capture(tape, bands_bps=(10,), notionals=(100,))["ETH"]
    assert eth["size_spread_bps_p50"] == {"100": pytest.approx(10.0)}
    assert eth["size_fillable_frac"] == {"100": 1.0}


def test_size_spread_walks_into_the_second_level(tape):
    # $400 buys 2 @100.05 then $199.9 @100.5; sells 2 @99.95 then $200.1 @99.5.
    avg_ask = 400 / (2 + 199.9 / 100.5)
    avg_bid = 400 / (2 + 200.1 / 99.5)
    eth = profile_capture(tape, bands_bps=(10,), notionals=(400,))["ETH"]
    assert eth["size_spread_bps_p50"]["400"] == pytest.approx((avg_ask - avg_bid) / 100 * 1e4)


def test_size_beyond_the_stored_levels_is_unfillable_not_extrapolated(tape):
    eth = profile_capture(tape, bands_bps=(10,), notionals=(5000,))["ETH"]  # book holds ~$1.2k per side
    assert eth["size_spread_bps_p50"] == {"5000": None}
    assert eth["size_fillable_frac"] == {"5000": 0.0}
