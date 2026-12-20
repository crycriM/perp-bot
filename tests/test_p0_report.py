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
    assert "Stage B" in report and "**KILL**" in report  # 1 of 6 days: missing days fail every config
    assert "tau" in report.lower()


def _artifact(root, day, name, cfg, metrics):
    d = root / "ETH" / day
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.json").write_text(json.dumps({
        "market": "ETH", "day": day, "config": {"name": name, **cfg},
        "effective_half_spread_bps": cfg["half_spread_bps"], "status": "ok", "metrics": metrics,
    }))


def test_report_pools_markout_like_v1_and_keeps_infinite_days(tmp_path):
    cfg = {"tier": "premium", "tau_s": 0.1, "trigger": "mid_k1", "half_spread_bps": 1}
    base = {"n_fills": 80, "max_drawdown": 0.001, "max_initial_margin_fraction": 0.1,
            "funding_pnl": 0.0, "fee_pnl": 0.0}
    # Day 2 has markout_ratio null (inf: adverse markout, no spread capture). It must not be dropped.
    _artifact(tmp_path, "2026-11-28", "premium_t0.1_mid_k1_h1", cfg,
              {**base, "net_pnl": 1.0, "gross_notional": 1000.0, "spread_capture": 10.0,
               "markout_pnl": -1.0, "markout_ratio": 0.1})
    _artifact(tmp_path, "2026-11-29", "premium_t0.1_mid_k1_h1", cfg,
              {**base, "net_pnl": -5.0, "gross_notional": 1000.0, "spread_capture": 0.0,
               "markout_pnl": -5.0, "markout_ratio": None})
    report = build_report(tmp_path, feasible_tau_ms=200, days=["2026-11-28", "2026-11-29"])
    row = next(line for line in report.splitlines() if "premium_t0.1_mid_k1_h1" in line and line.startswith("| ETH"))
    assert "0.600" in row          # (1 + 5) / (10 + 0), v1 pool_and_pick convention
    assert row.rstrip().endswith("| no |")
    assert "COMPLETE" in report


def test_report_missing_day_fails_the_config(tmp_path):
    cfg = {"tier": "premium", "tau_s": 0.1, "trigger": "mid_k1", "half_spread_bps": 1}
    _artifact(tmp_path, "2026-11-28", "premium_t0.1_mid_k1_h1", cfg,
              {"n_fills": 500, "max_drawdown": 0.001, "max_initial_margin_fraction": 0.1,
               "net_pnl": 5.0, "gross_notional": 1000.0, "spread_capture": 10.0,
               "markout_pnl": 0.0, "markout_ratio": 0.0, "funding_pnl": 0.0, "fee_pnl": 0.0})
    report = build_report(tmp_path, feasible_tau_ms=200, days=["2026-11-28", "2026-11-29"])
    assert "PARTIAL" in report
    assert "missing_day" in report
    assert "**KILL**" in report
