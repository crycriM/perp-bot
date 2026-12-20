import math

import pytest
from mm_core.risk_policy import RiskConfig

from p0_speedbump import assert_safe_path, build_configs, fast_floor_bps, risk_config


def test_build_configs_has_36_factor_runs_and_two_controls():
    configs = build_configs()
    assert len(configs) == 38
    factor = [c for c in configs if c["name"] not in {"C1", "C2"}]
    assert len(factor) == 36
    assert {
        (c["tier"], c["tau_s"], c["trigger"], c["half_spread_bps"])
        for c in factor
    } == {
        (tier, tau, trigger, spread)
        for tier, taus in (("premium", (0.02, 0.1, 1.0)), ("standard", (0.02,)))
        for tau in taus
        for trigger in ("mid_k1", "mid_k2", "touch")
        for spread in (1, 2, 4)
    }


def test_build_configs_encodes_fees_and_latency_components():
    configs = build_configs()
    for c in configs:
        if c["name"] == "C1":
            assert (c["tier"], c["trigger"]) == ("standard", None)
            assert (c["place_latency_s"], c["cancel_latency_s"]) == (0.716, 1.026)
            assert c["floor"] == "v1"
            assert c["half_spread_bps"] == 4
        elif c["name"] == "C2":
            assert (c["tier"], c["tau_s"], c["trigger"]) == ("premium", 0.02, None)
            assert c["half_spread_bps"] == 2
        else:
            assert c["maker_fee_bps"] == (0.4 if c["tier"] == "premium" else 0.0)
            assert c["taker_fee_bps"] == (2.8 if c["tier"] == "premium" else 0.0)
            venue_delay = 0.0 if c["tier"] == "premium" else 0.3
            assert c["venue_cancel_delay_s"] == venue_delay
            assert c["place_latency_s"] == c["tau_s"]
            assert c["cancel_latency_s"] == c["tau_s"] + venue_delay


@pytest.mark.parametrize(
    "args, expected",
    [
        ((0.8, 0.02, 0.0, 0.1, 0.4), max(1.0, 1.64 * 0.8 * math.sqrt(0.12) + 0.5) + 0.4),
        ((0.1, 0.02, 0.0, 0.0, 0.0), 1.0),  # base min edge binds
    ],
)
def test_fast_floor_formula(args, expected):
    assert fast_floor_bps(*args) == pytest.approx(expected)


def test_risk_config_defaults_to_one_percent_and_has_parity_option():
    normal = risk_config()
    parity = risk_config(parity=True)
    assert isinstance(normal, RiskConfig)
    assert normal.max_drawdown_pct == 1.0
    assert parity.max_drawdown_pct == 10.0


def test_runner_rejects_paths_under_sealed_holdout():
    assert_safe_path("/media/christian/Data2/lighter_cache/ETH.jsonl.gz")
    with pytest.raises(ValueError):
        assert_safe_path("/media/christian/Data2/lighter_lob_holdout/ETH.jsonl.gz")
    with pytest.raises(ValueError):
        assert_safe_path("/tmp/../media/christian/Data2/lighter_lob_holdout/ETH.jsonl.gz")
