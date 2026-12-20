import json

from p0_report import build_report


def test_report_pools_gates_curves_and_marks_partial_run(tmp_path):
    market_dir = tmp_path / "ETH" / "2026-11-28"
    market_dir.mkdir(parents=True)
    for name, cfg, metrics in [
        ("premium_t0.02_mid_k1_h1", {"tier": "premium", "tau_s": 0.02,
          "half_spread_bps": 1}, {"net_pnl": 3, "gross_notional": 1000,
          "net_edge_bps": 3, "markout_ratio": 0.2, "n_fills": 110,
          "max_drawdown": 0.005, "max_initial_margin_fraction": 0.2}),
        ("C1", {"tier": "standard", "tau_s": None, "half_spread_bps": 4},
          {"net_pnl": -1, "gross_notional": 400, "net_edge_bps": -1,
           "markout_ratio": 1.2, "n_fills": 30, "max_drawdown": 0.02,
           "max_initial_margin_fraction": 0.3}),
    ]:
        (market_dir / f"{name}.json").write_text(json.dumps({
            "market": "ETH", "day": "2026-11-28", "config": {"name": name, **cfg},
            "effective_half_spread_bps": cfg["half_spread_bps"], "status": "ok",
            "metrics": metrics,
        }))
    report = build_report(tmp_path, feasible_tau_ms=50)
    assert "PARTIAL" in report
    assert "missing" in report.lower()
    assert "ETH" in report and "C1" in report
    assert "Stage B" in report and "PASS" in report
    assert "tau" in report.lower()
