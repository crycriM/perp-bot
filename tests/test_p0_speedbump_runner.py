import json

import pytest

import p0_speedbump as p0


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def _fake_v1(root):
    _write(root / "run_config.json", {"code_sha256": {}})
    _write(root / "selection.json", {"markets": {"ETH": {
        "status": "not_viable",
        "train_days": ["2026-11-27", "2026-11-26"],
        "validation_days": ["2026-11-28"],
        "estimates": {"sigma_bps_sqrt_s": 0.8, "kappa_per_bps": 1.2,
                      "arrival_rate_per_s": 0.9, "receipt_lag_p95_s": 0.1,
                      "median_mid": 1990.0},
        "quote_size": 0.05, "leverage": 4, "min_edge_bps": 3.2,
        "floor_bps": 3.2,
        "policy": {"exchange": "lighter", "target_inventory": 0, "leverage": 4,
                   "size_step": 0.001, "max_market_data_age_s": 2,
                   "min_quote_notional": 10.0, "maker_fee_bps": 0.0,
                   "taker_fee_bps": 0.0, "min_edge_bps": 3.2,
                   "quote_reprice_bps": 2, "quote_post_only_buffer_bps": 1,
                   "cancel_latency_s": 1.026, "place_latency_s": 0.716,
                   "close_slippage_bps": 2.0},
        "candidates": [{
            "id": "fixed_3", "parameters": {
                "pricing_model": "fixed", "gamma": 0.02, "kappa": 1.25,
                "fixed_half_spread_bps": 3,
            }, "effective_half_spread_bps": 3.2,
        }, {"id": "fixed_6", "parameters": {
                "pricing_model": "fixed", "gamma": 0.02, "kappa": 1.25,
                "fixed_half_spread_bps": 6,
            }, "effective_half_spread_bps": 6,
        }],
        "selected": None,
    }}})


def test_plan_market_aggregates_v1_train_estimates_and_sizes(tmp_path):
    _fake_v1(tmp_path)
    plan = p0.plan_market("ETH", tmp_path)
    assert plan["quote_size"] == 0.05
    assert plan["leverage"] == 4
    assert plan["sigma_bps_sqrt_s"] == 0.8
    assert plan["receipt_lag_p95_s"] == 0.1
    assert plan["floor_bps"] == 3.2


@pytest.mark.parametrize("name", ["C1", "premium_t0.02_mid_k1_h4"])
def test_candidate_policy_matches_effective_half_spread_and_reflex_fields(name):
    config = next(c for c in p0.build_configs() if c["name"] == name)
    plan = {"sigma_bps_sqrt_s": 0.8, "receipt_lag_p95_s": 0.1,
            "v1_min_edge_bps": 3.2, "floor_bps": 3.2,
            "policy": {"min_edge_bps": 3.2, "maker_fee_bps": 0.0}}
    rule = {"maker_fee_bps": config["maker_fee_bps"], "taker_fee_bps": config["taker_fee_bps"]}
    policy = p0.candidate_policy(config, plan, rule)
    if config["name"] == "C1":
        assert policy["min_edge_bps"] == 3.2
        assert policy["fixed_half_spread_bps"] == 4
    else:
        expected = p0.fast_floor_bps(0.8, config["tau_s"],
                                     config["venue_cancel_delay_s"], 0.1,
                                     config["maker_fee_bps"])
        assert policy["min_edge_bps"] == pytest.approx(expected - config["maker_fee_bps"])
    assert policy["reflex_trigger"] == config["trigger"]
    assert policy["reflex_tau_s"] == (config["tau_s"] or 0.0)
    assert policy["reflex_venue_cancel_delay_s"] == config["venue_cancel_delay_s"]


def test_c1_parity_spec_reads_nearest_fixed_candidate(tmp_path):
    _fake_v1(tmp_path)
    spec = p0.c1_parity_spec("ETH", tmp_path)
    assert spec["id"] == "fixed_3"
    assert spec["parameters"] == {"pricing_model": "fixed", "gamma": 0.02,
                                   "kappa": 1.25, "fixed_half_spread_bps": 3}


@pytest.mark.asyncio
async def test_run_market_day_writes_atomically_resumes_and_checks_inputs(tmp_path, monkeypatch):
    v1_dir = tmp_path / "v1"
    _fake_v1(v1_dir)
    calls = []
    safe = []

    async def fake_replay_candidate(*args, **kwargs):
        calls.append(kwargs)
        return {"net_pnl": 1.0}

    monkeypatch.setattr(p0, "replay_candidate", fake_replay_candidate)
    monkeypatch.setattr(p0, "assert_safe_path", lambda path: safe.append(path) or path)
    out = tmp_path / "out"
    job = {"market": "ETH", "day": "2026-11-28", "out": str(out),
           "configs": p0.build_configs(), "input_paths": ["cache/ETH.jsonl.gz"],
           "v1_dir": str(v1_dir),
           "data": object(), "plan": {"quote_size": 0.05, "leverage": 4,
             "kappa_per_bps": 1.2,
             "sigma_bps_sqrt_s": 0.8, "receipt_lag_p95_s": 0.1,
             "v1_min_edge_bps": 3.2, "floor_bps": 3.2, "policy": {}},
           "rule": {"price_tick": 0.01, "min_notional": 10.0,
                    "maker_fee_bps": 0.0, "taker_fee_bps": 0.0}}
    result = await p0.run_market_day(job)
    artifacts = list((out / "ETH" / "2026-11-28").glob("*.json"))
    assert result["written"] == 38
    assert len(artifacts) == 38
    assert len(safe) >= 1
    await p0.run_market_day(job)
    assert len(calls) == 38
