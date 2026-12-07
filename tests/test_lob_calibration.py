import pytest

from perp_bot.lob_calibration import (
    FIXED_GRID_BPS,
    _slice_passes,
    build_candidates,
    compute_min_edge_bps,
)


def test_slice_passes_checks_gates_and_fill_floor():
    passing = {
        "net_edge_bps": 3.0,
        "markout_ratio": 0.2,
        "max_drawdown": 0.01,
        "max_initial_margin_fraction": 0.1,
        "n_fills": 10,
    }

    assert _slice_passes(passing, min_fills=10)
    assert not _slice_passes({**passing, "n_fills": 9}, min_fills=10)
    assert not _slice_passes({**passing, "net_edge_bps": -1.0}, min_fills=10)
    assert not _slice_passes({**passing, "max_initial_margin_fraction": 0.6}, min_fills=10)


def test_build_candidates_collapses_fixed_grid_and_emits_12_glft():
    assert FIXED_GRID_BPS == (3, 4, 6, 8, 12)
    min_edge = compute_min_edge_bps(
        sigma_bps_sqrt_s=1.0,
        decision_interval_s=1.0,
        cancel_latency_s=0.5,
        receipt_lag_p95_s=0.5,
        base_min_edge_bps=3.0,
    )
    assert min_edge == pytest.approx(1.64 * (2.0 ** 0.5) + 2.0)

    specs, skipped, floor = build_candidates(
        kappa_per_bps=0.4,
        arrival_rate_per_s=2.0,
        sigma_bps_sqrt_s=1.0,
        maker_fee_bps=0.5,
        min_edge_bps=min_edge,
    )
    # floor = 0.5 + ~4.319 = ~4.819, so fixed 3 and 4 collapse (4 skipped), 6/8/12 remain.
    assert floor == pytest.approx(0.5 + min_edge)
    assert skipped == [4]
    fixed = [s for s in specs if s["parameters"]["pricing_model"] == "fixed"]
    glft = [s for s in specs if s["parameters"]["pricing_model"] == "glft"]
    assert [s["parameters"]["fixed_half_spread_bps"] for s in fixed] == [3, 6, 8, 12]
    assert [s["effective_half_spread_bps"] for s in fixed] == [floor, 6, 8, 12]
    assert len(glft) == 12
    assert len({s["id"] for s in specs}) == len(specs)
    assert all(s["effective_half_spread_bps"] is None for s in glft)

