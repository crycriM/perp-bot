"""Tests for real-tape P1 segment discovery, streaming feature extraction, and CLI."""

from __future__ import annotations

import gzip
import json
import math
import random
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from perp_bot.p1_real_tape import (
    P1_N_TARGET_COIN_PAIRS,
    P1_PAIR_ALPHA,
    build_p1_pair_config,
    discover_day_segments,
    extract_day_dataset,
    fit_p1_models,
    is_sealed_holdout_day,
    load_clock_uncertainty_s,
    load_funding_rows,
    load_okx_contract_multiplier,
    load_target_day_lob,
    run_p1_pipeline,
)
import p1_run_discovery as cli


def _write_gz(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", compresslevel=1) as fh:
        for rec in records:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _day_epoch_s(utc_day: str) -> int:
    dt = datetime.strptime(utc_day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _write_synthetic_real_day(
    archive: Path,
    utc_day: str,
    *,
    coin: str = "ETH",
    duration_s: int = 120,
    seed: int = 1,
    split_external: bool = True,
    fx_stale_after_s: int | None = None,
    future_shock_at_s: int | None = None,
    include_hl: bool = True,
) -> None:
    """Create a realistic multi-segment archive day for external_leaders, lighter_lob, and hl_lob."""
    rng = random.Random(seed)
    compact = utc_day.replace("-", "")
    t0_s = _day_epoch_s(utc_day)
    t0_ms = t0_s * 1000

    ext_all: list[dict] = []
    lighter_all: list[dict] = []
    hl_all: list[dict] = []

    target_mid = 2000.0
    disloc_bp = 0.0
    trade_id = 1000 * seed

    for s in range(duration_s):
        v_ms = t0_ms + s * 1000
        shock = rng.gauss(0.0, 2.0)
        if future_shock_at_s is not None and s == future_shock_at_s:
            shock += 50.0
        disloc_bp = 0.5 * disloc_bp + shock
        fx = 1.0005
        leader_mid = target_mid * fx * math.exp(disloc_bp / 1e4)

        # OKX bbo-tbt, books5, trades (sizes in contracts; ctVal=0.1 -> 10 contracts = 1.0 ETH)
        ext_all.append({
            "venue": "okx",
            "channel": "bbo-tbt",
            "symbol": coin,
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 30,
            "data": {
                "instId": f"{coin}-USDT-SWAP",
                "bids": [[round(leader_mid - 0.05, 2), 20.0]],
                "asks": [[round(leader_mid + 0.05, 2), 15.0]],
            },
        })
        ext_all.append({
            "venue": "okx",
            "channel": "books5",
            "symbol": coin,
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 35,
            "data": {
                "instId": f"{coin}-USDT-SWAP",
                "bids": [[round(leader_mid - 0.05 * (i + 1), 2), 20.0] for i in range(5)],
                "asks": [[round(leader_mid + 0.05 * (i + 1), 2), 15.0] for i in range(5)],
            },
        })
        ext_all.append({
            "venue": "okx",
            "channel": "trades",
            "symbol": coin,
            "venue_ts_ms": v_ms + 10,
            "received_at_ms": v_ms + 40,
            "data": {
                "instId": f"{coin}-USDT-SWAP",
                "tradeId": str(trade_id),
                "px": round(leader_mid, 2),
                "sz": 10.0,  # 10 contracts * ctVal(0.1) = 1.0 base
                "aggressor_side": "buy" if disloc_bp >= 0 else "sell",
                "side": "B" if disloc_bp >= 0 else "A",
            },
        })

        # Binance USD-M bookTicker, depth5, aggTrade (sizes already in base units)
        ext_all.append({
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": coin,
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 25,
            "data": {
                "bids": [[round(leader_mid - 0.04, 2), 3.0]],
                "asks": [[round(leader_mid + 0.04, 2), 2.5]],
            },
        })
        ext_all.append({
            "venue": "binance_usdm",
            "channel": "depth5",
            "symbol": coin,
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 30,
            "data": {
                "bids": [[round(leader_mid - 0.04 * (i + 1), 2), 3.0] for i in range(5)],
                "asks": [[round(leader_mid + 0.04 * (i + 1), 2), 2.5] for i in range(5)],
            },
        })
        ext_all.append({
            "venue": "binance_usdm",
            "channel": "aggTrade",
            "symbol": coin,
            "venue_ts_ms": v_ms + 10,
            "received_at_ms": v_ms + 35,
            "data": {
                "agg_trade_id": trade_id,
                "px": round(leader_mid, 2),
                "sz": 1.2,
                "m": disloc_bp < 0,
                "aggressor_side": "buy" if disloc_bp >= 0 else "sell",
                "side": "B" if disloc_bp >= 0 else "A",
            },
        })

        # Spot USDCUSDT FX
        if fx_stale_after_s is None or s < fx_stale_after_s:
            ext_all.append({
                "venue": "binance_spot",
                "channel": "bookTicker",
                "symbol": "USDCUSDT",
                "venue_ts_ms": v_ms,
                "received_at_ms": v_ms + 20,
                "data": {
                    "bids": [[fx - 0.00005, 50000.0]],
                    "asks": [[fx + 0.00005, 50000.0]],
                    "venue_ts_estimated": True,
                },
            })

        # Unrelated coin noise to test coin filtering
        ext_all.append({
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": "SUI",
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 25,
            "data": {"bids": [[1.5, 100.0]], "asks": [[1.51, 100.0]]},
        })

        # Lighter l2Book + trades (5 levels, >= $5k depth)
        l_bids = [{"px": f"{target_mid - 0.10 - 0.10 * i:.2f}", "sz": "2.0"} for i in range(5)]
        l_asks = [{"px": f"{target_mid + 0.10 + 0.10 * i:.2f}", "sz": "2.0"} for i in range(5)]
        lighter_all.append({
            "received_at_ms": v_ms + 100,
            "channel": "l2Book",
            "data": {"coin": coin, "time": v_ms, "levels": [l_bids, l_asks]},
        })
        if s >= 3 and s % 2 == 0:
            trade_id += 1
            is_sell = (s // 2) % 2 == 0
            px = target_mid - 1.20 if is_sell else target_mid + 1.20
            lighter_all.append({
                "received_at_ms": v_ms + 600,
                "channel": "trades",
                "data": [{
                    "coin": coin,
                    "side": "A" if is_sell else "B",
                    "px": f"{px:.2f}",
                    "sz": "3.0",
                    "time": v_ms + 500,
                    "trade_id": trade_id,
                }],
            })

        # HL bbo (1s) + l2Book (every 10s, well within 25s freshness) + trades
        if include_hl:
            hl_all.append({
                "received_at_ms": v_ms + 200,
                "channel": "bbo",
                "data": {
                    "coin": coin,
                    "time": v_ms,
                    "bbo": [
                        {"px": f"{target_mid - 0.10:.2f}", "sz": "2.0"},
                        {"px": f"{target_mid + 0.10:.2f}", "sz": "2.0"},
                    ],
                },
            })
            if s % 10 == 0:
                hl_all.append({
                    "received_at_ms": v_ms + 220,
                    "channel": "l2Book",
                    "data": {"coin": coin, "time": v_ms, "levels": [l_bids, l_asks]},
                })
            if s >= 3 and s % 2 == 0:
                hl_all.append({
                    "received_at_ms": v_ms + 700,
                    "channel": "trades",
                    "data": [{
                        "coin": coin,
                        "side": "A" if ((s // 2) % 2 == 0) else "B",
                        "px": f"{(target_mid - 1.20 if ((s // 2) % 2 == 0) else target_mid + 1.20):.2f}",
                        "sz": "3.0",
                        "time": v_ms + 500,
                        "tid": trade_id,
                    }],
                })

        # Target partially catches up to leader dislocation
        target_mid = round(target_mid * math.exp((0.35 * disloc_bp + rng.gauss(0.0, 0.3)) / 1e4), 2)

    # Write external segments (split into 2 segments to test stitching)
    instruments = {
        "coins": ["ETH", "ENA", "SUI", "AAVE"],
        "okx": {
            f"{coin}-USDT-SWAP": {
                "instId": f"{coin}-USDT-SWAP",
                "symbol": coin,
                "ctVal": "0.1",
                "ctMult": "1",
            }
        },
    }
    clock_lines = (
        json.dumps({
            "received_at_ms": t0_ms,
            "available": True,
            "system_time": "0.000100 seconds fast of NTP time",
            "rms_offset": "0.000200 seconds",
            "root_delay": "0.020000 seconds",
            "root_dispersion": "0.001000 seconds",
            "leap_status": "Normal",
        }) + "\n"
    )

    if split_external:
        mid_ms = t0_ms + (duration_s // 2) * 1000
        seg1 = archive / "external_leaders" / f"ext_leaders_{compact}T000000"
        seg2 = archive / "external_leaders" / f"ext_leaders_{compact}T120000"
        _write_gz(seg1 / "events.jsonl.gz", [r for r in ext_all if r["received_at_ms"] < mid_ms])
        _write_gz(seg2 / "events.jsonl.gz", [r for r in ext_all if r["received_at_ms"] >= mid_ms])
        for seg in (seg1, seg2):
            (seg / "instruments.json").write_text(json.dumps(instruments))
            (seg / "clock_bounds.jsonl").write_text(clock_lines)
    else:
        seg = archive / "external_leaders" / f"ext_leaders_{compact}T000000"
        _write_gz(seg / "events.jsonl.gz", ext_all)
        (seg / "instruments.json").write_text(json.dumps(instruments))
        (seg / "clock_bounds.jsonl").write_text(clock_lines)

    # Write Lighter segment + funding
    l_seg = archive / "lighter_lob" / f"lighter_lob_{compact}T000000"
    _write_gz(l_seg / "events.jsonl.gz", lighter_all)
    (l_seg / "rules").mkdir(parents=True, exist_ok=True)
    (l_seg / "rules" / f"{coin}_funding.csv").write_text(
        f"ts,rate\n{t0_s + 30},1e-05\n{t0_s + 60},1.2e-05\n"
    )

    if include_hl:
        h_seg = archive / "hl_lob" / f"hl_lob_{compact}T000000"
        _write_gz(h_seg / "events.jsonl.gz", hl_all)
        (h_seg / "rules").mkdir(parents=True, exist_ok=True)
        (h_seg / "rules" / f"{coin}_funding.csv").write_text(
            f"ts,rate\n{t0_s + 30},1.25e-05\n"
        )


def test_holdout_seal_guard_and_pair_alpha(tmp_path):
    assert P1_N_TARGET_COIN_PAIRS == 8
    assert P1_PAIR_ALPHA == pytest.approx(0.05 / 8.0)

    assert is_sealed_holdout_day("2027-01-13") is False
    assert is_sealed_holdout_day("2027-01-14") is True
    assert is_sealed_holdout_day("20270127") is True
    assert is_sealed_holdout_day("2027-01-28") is False

    _write_synthetic_real_day(tmp_path, "2027-01-14", duration_s=20, split_external=False)
    with pytest.raises(PermissionError, match="sealed holdout"):
        discover_day_segments(tmp_path, "2027-01-14", "lighter", "ETH")

    segs = discover_day_segments(tmp_path, "2027-01-14", "lighter", "ETH", allow_holdout=True)
    assert segs.utc_day == "2027-01-14"
    assert len(segs.external_dirs) == 1
    assert len(segs.target_dirs) == 1


def test_discovery_metadata_okx_ctval_clock_bounds_and_funding(tmp_path):
    _write_synthetic_real_day(tmp_path, "2026-12-24", duration_s=40, split_external=True)
    segs = discover_day_segments(tmp_path, "2026-12-24", "lighter", "ETH")
    assert len(segs.external_dirs) == 2
    assert len(segs.target_dirs) == 1

    # OKX ETH-USDT-SWAP ctVal=0.1, ctMult=1 -> 0.1
    assert load_okx_contract_multiplier(segs.external_dirs, "ETH") == pytest.approx(0.1)
    # |0.0001| + 0.5*0.02 + 0.001 = 0.0111 s
    assert load_clock_uncertainty_s(segs.external_dirs) == pytest.approx(0.0111)

    funding = load_funding_rows(segs.target_dirs, "ETH")
    assert len(funding) == 2
    assert funding[0]["rate"] == pytest.approx(1e-5)

    lob = load_target_day_lob(segs.target_dirs, "lighter", "ETH")
    assert len(lob.books) == 40
    assert len(lob.trades) > 0
    assert lob.discovery_full_spread_5k_bps > 0.0
    assert lob.inferred_price_tick == pytest.approx(0.01)

    cfg = build_p1_pair_config("hl", "ETH", median_mid=2000.0, base_half_spread_bps=2.5)
    # RiskConfig.max_drawdown_pct is in percent (1.0 == 1% daily stop, NOT 0.01 == 0.01%).
    assert cfg.risk.max_drawdown_pct == pytest.approx(1.0)
    assert cfg.maker_fee_bps == pytest.approx(1.5)
    assert cfg.taker_fee_bps == pytest.approx(4.5)
    assert cfg.quote_size == pytest.approx(100.0 / 2000.0)
    assert cfg.caps.max_position == pytest.approx(5.0 * (100.0 / 2000.0))


def test_extract_day_dataset_causal_no_lookahead_and_fx_fallback(tmp_path):
    arch_a = tmp_path / "a"
    arch_b = tmp_path / "b"
    # Identical up to s=80, then huge external shock at s=80 in arch_b only.
    _write_synthetic_real_day(arch_a, "2026-12-24", duration_s=100, seed=7, future_shock_at_s=None)
    _write_synthetic_real_day(arch_b, "2026-12-24", duration_s=100, seed=7, future_shock_at_s=80)

    ds_a = extract_day_dataset(
        discover_day_segments(arch_a, "2026-12-24", "lighter", "ETH"),
        base_half_spread_bps=2.5,
    )
    ds_b = extract_day_dataset(
        discover_day_segments(arch_b, "2026-12-24", "lighter", "ETH"),
        base_half_spread_bps=2.5,
    )
    assert len(ds_a.grid_ts) >= 90
    assert ds_a.usable_pct >= 95.0
    # Strictly causal: features for every tick strictly before s=80 must be identical!
    t0 = _day_epoch_s("2026-12-24")
    for idx, ts in enumerate(ds_a.grid_ts):
        if ts < t0 + 80.0:
            assert ds_a.x_ext[idx] == pytest.approx(ds_b.x_ext[idx])
            assert ds_a.x_local[idx] == pytest.approx(ds_b.x_local[idx])

    # HL target with 10s l2Book cadence must pass the frozen 25s HL l2Book freshness gate!
    ds_hl = extract_day_dataset(
        discover_day_segments(arch_a, "2026-12-24", "hl", "ETH"),
        base_half_spread_bps=2.5,
    )
    assert ds_hl.usable_pct >= 90.0
    assert sum(ds_hl.external_healthy) > 0

    # Stale FX after s=30 must trigger returns-only fallback (no NaNs, fx_fresh=0)
    arch_fx = tmp_path / "fx"
    _write_synthetic_real_day(arch_fx, "2026-12-24", duration_s=60, seed=7, fx_stale_after_s=30)
    ds_fx = extract_day_dataset(
        discover_day_segments(arch_fx, "2026-12-24", "lighter", "ETH"),
        base_half_spread_bps=2.5,
    )
    assert all(all(math.isfinite(v) for v in row) for row in ds_fx.x_ext)
    # After s=36 (more than 5s stale), fx_stale flag should be True
    late_stale = [ds_fx.fx_stale[i] for i, ts in enumerate(ds_fx.grid_ts) if ts >= t0 + 36.0]
    assert late_stale and all(late_stale)


def test_p1_pipeline_and_cli_end_to_end_and_holdout_refusal(tmp_path):
    archive = tmp_path / "archive"
    train_days = ("2026-12-24", "2026-12-25")
    eval_days = ("2026-12-26", "2026-12-27")
    for i, day in enumerate(train_days + eval_days):
        _write_synthetic_real_day(archive, day, duration_s=90, seed=100 + i)

    out_dir = tmp_path / "out"
    rc = cli.main([
        "--archive-root", str(archive),
        "--target", "lighter",
        "--coin", "ETH",
        "--train-days", *train_days,
        "--eval-days", *eval_days,
        "--half-spread-bps", "2.5",
        "--arms", "A,C_D,D,E,F",
        "--bootstrap-reps", "200",
        "--output-dir", str(out_dir),
    ])
    assert rc == 0
    assert (out_dir / "scorecard.md").exists()
    assert (out_dir / "day_ledger.json").exists()
    assert (out_dir / "r5_diagnostics.json").exists()
    assert (out_dir / "run_summary.json").exists()

    summary = json.loads((out_dir / "run_summary.json").read_text())
    assert summary["target"] == "lighter"
    assert summary["coin"] == "ETH"
    assert summary["pair_alpha"] == pytest.approx(0.05 / 8.0)
    assert summary["n_train_days"] == 2
    assert summary["n_eval_days"] == 2
    assert math.isfinite(summary["r5_30s_r2_ext"])
    assert math.isfinite(summary["r5_30s_r2_local"])
    assert math.isfinite(summary["r5_30s_incremental_r2"])

    ledger = json.loads((out_dir / "day_ledger.json").read_text())
    assert ledger["n_records"] == 10  # 2 eval days * 5 arms

    # CLI must refuse sealed holdout day without --allow-holdout
    _write_synthetic_real_day(archive, "2027-01-14", duration_s=30, seed=999)
    with pytest.raises(PermissionError, match="sealed holdout"):
        cli.main([
            "--archive-root", str(archive),
            "--target", "lighter",
            "--coin", "ETH",
            "--train-days", "2026-12-24",
            "--eval-days", "2027-01-14",
            "--half-spread-bps", "2.5",
            "--arms", "A,D",
            "--output-dir", str(tmp_path / "blocked"),
        ])


def test_extract_retain_lob_false_and_change_only_midcap_liveness(tmp_path):
    """retain_lob=False drops books/trades while preserving features; quiet change-only hl:bbo/okx:bbo-tbt
    stay usable when hl:l2Book/okx:books5 heartbeats remain fresh."""
    from perp_bot.p1_real_tape import (
        _interpolate_threshold_for_uptime,
        _quantile_threshold_grid,
    )
    from perp_bot.p1_arms import ExternalSignalPoint

    compact = "20261224"
    t0_s = _day_epoch_s("2026-12-24")
    t0_ms = t0_s * 1000
    ext_recs = []
    hl_recs = []
    for s in range(60):
        v_ms = t0_ms + s * 1000
        ext_recs.append({
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": "AAVE",
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 20,
            "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
        })
        ext_recs.append({
            "venue": "binance_spot",
            "channel": "bookTicker",
            "symbol": "USDCUSDT",
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 20,
            "data": {"bids": [[1.0, 50000.0]], "asks": [[1.0001, 50000.0]]},
        })
        # OKX bbo-tbt only every 4s, okx:books5 every 1s
        if s % 4 == 0:
            ext_recs.append({
                "venue": "okx",
                "channel": "bbo-tbt",
                "symbol": "AAVE",
                "venue_ts_ms": v_ms,
                "received_at_ms": v_ms + 25,
                "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
            })
        ext_recs.append({
            "venue": "okx",
            "channel": "books5",
            "symbol": "AAVE",
            "venue_ts_ms": v_ms,
            "received_at_ms": v_ms + 30,
            "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
        })
        # HL bbo only every 5s, hl:l2Book heartbeats every 1s
        if s % 5 == 0:
            hl_recs.append({
                "received_at_ms": v_ms + 100,
                "channel": "bbo",
                "data": {
                    "coin": "AAVE",
                    "time": v_ms,
                    "bbo": [{"px": "100.0", "sz": "2.0"}, {"px": "100.1", "sz": "2.0"}],
                },
            })
        hl_recs.append({
            "received_at_ms": v_ms + 110,
            "channel": "l2Book",
            "data": {
                "coin": "AAVE",
                "time": v_ms,
                "levels": [[{"px": "100.0", "sz": "2.0"}], [{"px": "100.1", "sz": "2.0"}]],
            },
        })

    _write_gz(tmp_path / "external_leaders" / f"ext_leaders_{compact}T000000" / "events.jsonl.gz", ext_recs)
    _write_gz(tmp_path / "hl_lob" / f"hl_lob_{compact}T000000" / "events.jsonl.gz", hl_recs)

    segs = discover_day_segments(tmp_path, "2026-12-24", "hl", "AAVE")
    ds = extract_day_dataset(segs, base_half_spread_bps=2.5, retain_lob=False)
    assert ds.books == ()
    assert ds.trades == ()
    assert len(ds.grid_ts) >= 55
    assert ds.usable_pct >= 95.0
    assert sum(ds.external_healthy) >= 55

    # Quantile grid + monotone interpolation unit check
    sigs = [
        ExternalSignalPoint(
            rx_ts=float(i),
            predicted_total_bp=0.0,
            bid_score_bp=float(i) / 10.0,
            ask_score_bp=float(i) / 10.0,
            bid_remaining_edge_bp=0.0,
            ask_remaining_edge_bp=0.0,
            external_healthy=True,
        )
        for i in range(100)
    ]
    grid = _quantile_threshold_grid([sigs], is_local=False, target_uptime=0.10)
    assert 3 <= len(grid) <= 7
    assert grid == tuple(sorted(grid))
    # Empirical 90th percentile of 0.0..9.9 is ~8.9 -> must lie inside the bracket
    assert grid[0] <= 8.9 <= grid[-1]

    th = _interpolate_threshold_for_uptime([(1.0, 0.25), (3.0, 0.15), (5.0, 0.05)], target_uptime=0.10)
    assert th == pytest.approx(4.0)
