from perp_bot.lob_calibration import _slice_passes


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
