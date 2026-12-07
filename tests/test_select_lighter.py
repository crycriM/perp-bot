import datetime as dt
import gzip
import hashlib
import json
import math
import os
import signal
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import select_lighter as sel  # noqa: E402
from perp_bot.lob_calibration import build_candidates, compute_min_edge_bps  # noqa: E402


def _day_base_ms(day: str) -> int:
    d = dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc)
    return int(d.timestamp() * 1000)


def _book_line(coin: str, ts_ms: int, bid: float, ask: float, lag_ms: int = 10) -> str:
    rec = {
        "received_at_ms": ts_ms + lag_ms,
        "channel": "l2Book",
        "data": {
            "coin": coin,
            "time": ts_ms,
            "levels": [
                [{"px": f"{bid:.6f}", "sz": "50.0"}, {"px": f"{bid * 0.999:.6f}", "sz": "100.0"}],
                [{"px": f"{ask:.6f}", "sz": "50.0"}, {"px": f"{ask * 1.001:.6f}", "sz": "100.0"}],
            ],
        },
    }
    return json.dumps(rec, separators=(",", ":"))


def _trades_line(rows: list[tuple[str, str, float, float, int, int]]) -> str:
    rec = {
        "received_at_ms": rows[-1][4] + 5,
        "channel": "trades",
        "data": [
            {"coin": coin, "side": side, "px": f"{px:.6f}", "sz": f"{sz:.6f}", "time": ts_ms, "tid": tid}
            for coin, side, px, sz, ts_ms, tid in rows
        ],
    }
    return json.dumps(rec, separators=(",", ":"))


def _synthetic_coin_events(coin: str, day: str, mid_base: float, *, n_books: int = 80, lag_ms: int = 10) -> list[str]:
    base_ms = _day_base_ms(day) + 3_600_000
    lines: list[str] = []
    tid = 1
    for i in range(n_books):
        ts_ms = base_ms + i * 500
        # Slight oscillation (~0.5 bps) gives positive sigma and realistic fills without collapsing 6/8/12.
        offset = 0.00005 * mid_base if i % 2 == 0 else -0.00005 * mid_base
        mid = mid_base + offset
        bid = mid * (1.0 - 0.0001)
        ask = mid * (1.0 + 0.0001)
        lines.append(_book_line(coin, ts_ms, bid, ask, lag_ms=lag_ms))
        if i >= 4 and i % 4 == 0:
            # Place trades at varied distances (0.5, 2.5, 5.0, 10.0 bps) for identifiable kappa.
            for idx, dist_bps in enumerate((0.5, 0.5, 2.5, 5.0, 10.0)):
                buy_px = mid * (1.0 + dist_bps / 1e4)
                sell_px = mid * (1.0 - dist_bps / 1e4)
                t_ms = ts_ms + 100 + idx * 10
                lines.append(_trades_line([
                    (coin, "B", buy_px, 1.0, t_ms, tid),
                    (coin, "A", sell_px, 1.0, t_ms, tid + 1),
                ]))
                tid += 2
    return lines


def _write_day_segment(
    archive: Path,
    day: str,
    lines: list[str],
    funding: dict[str, list[tuple[int, float]]] | None = None,
) -> Path:
    stamp = day.replace("-", "") + "T000000"
    seg = archive / f"lighter_lob_{stamp}"
    seg.mkdir(parents=True, exist_ok=True)
    (seg / "DONE").write_text("capture_rc=0 funding_rc=0\n")
    with gzip.open(seg / "events.jsonl.gz", "wt", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line + "\n")
    if funding:
        rules_dir = seg / "rules"
        rules_dir.mkdir(exist_ok=True)
        for coin, rows in funding.items():
            body = ["ts,rate"] + [f"{ts},{rate}" for ts, rate in rows]
            (rules_dir / f"{coin}_funding.csv").write_text("\n".join(body) + "\n")
    return seg


def _make_rules_file(path: Path) -> Path:
    payload = {
        "source": "test",
        "fetched_at": "2026-12-06T23:44:45Z",
        "input_sha256": "0" * 64,
        "markets": {
            "ETH": {
                "market_id": 0,
                "status": "active",
                "price_decimals": 2,
                "size_decimals": 4,
                "price_tick": 0.01,
                "size_step": 0.0001,
                "min_base_amount": 0.002,
                "min_notional": 10.0,
                "maker_fee": "0.0000",
                "taker_fee": "0.0000",
                "maker_fee_bps": 0.0,
                "taker_fee_bps": 0.0,
                "min_initial_margin_fraction": 200,
                "max_leverage": 50.0,
                "supports_4x": True,
            },
            "AERO": {
                "market_id": 65,
                "status": "active",
                "price_decimals": 4,
                "size_decimals": 1,
                "price_tick": 0.0001,
                "size_step": 0.1,
                "min_base_amount": 1.0,
                "min_notional": 10.0,
                "maker_fee": "0.0040",
                "taker_fee": "0.0280",
                "maker_fee_bps": 0.4,
                "taker_fee_bps": 2.8,
                "min_initial_margin_fraction": 3333,
                "max_leverage": 10000.0 / 3333.0,
                "supports_4x": False,
            },
            "BTC": {
                "market_id": 1,
                "status": "active",
                "price_decimals": 1,
                "size_decimals": 5,
                "price_tick": 0.1,
                "size_step": 0.00001,
                "min_base_amount": 0.001,
                "min_notional": 10.0,
                "maker_fee": "0.0000",
                "taker_fee": "0.0000",
                "maker_fee_bps": 0.0,
                "taker_fee_bps": 0.0,
                "min_initial_margin_fraction": 200,
                "max_leverage": 50.0,
                "supports_4x": True,
            },
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def _make_scores_file(
    path: Path,
    *,
    eth_train: list[str] | None = None,
    eth_val: list[str] | None = None,
    aero_train: list[str] | None = None,
    aero_val: list[str] | None = None,
) -> Path:
    payload = {
        "protocol": "Protocol v1 (2026-11-19)",
        "markets": {
            "ETH": {
                "candidate": True,
                "train_days": eth_train if eth_train is not None else ["2026-11-15", "2026-11-16"],
                "validation_days": eth_val if eth_val is not None else ["2026-11-17"],
                "s5_bps": 1.2,
            },
            "AERO": {
                "candidate": True,
                "train_days": aero_train if aero_train is not None else ["2026-11-15", "2026-11-16"],
                "validation_days": aero_val if aero_val is not None else ["2026-11-17"],
                "s5_bps": 4.5,
            },
            "BTC": {
                "candidate": False,
                "train_days": ["2026-11-15", "2026-11-16"],
                "validation_days": ["2026-11-17"],
                "s5_bps": 0.8,
            },
        },
    }
    path.write_text(json.dumps(payload, indent=2) + "\n")
    return path


def _build_fixture_archive(tmp_path: Path) -> tuple[Path, Path, Path]:
    archive = tmp_path / "archive"
    archive.mkdir()
    for day, eth_mid, aero_mid in [
        ("2026-11-15", 2000.0, 1.0),
        ("2026-11-16", 2000.0, 1.0),
        ("2026-11-17", 2000.0, 1.0),
    ]:
        base_s = _day_base_ms(day) // 1000 + 3600
        lines = (
            _synthetic_coin_events("ETH", day, eth_mid)
            + _synthetic_coin_events("AERO", day, aero_mid)
            + _synthetic_coin_events("BTC", day, 50000.0, n_books=10)
        )
        _write_day_segment(
            archive,
            day,
            lines,
            funding={"ETH": [(base_s, 0.0001)], "AERO": [(base_s, -0.0001)]},
        )
    scores_path = _make_scores_file(tmp_path / "scores.json")
    rules_path = _make_rules_file(tmp_path / "rules.json")
    return archive, scores_path, rules_path


def _candidate_specs(kappa=0.4, rate=2.0, sigma=1.0, maker_fee=0.0, min_edge=3.0):
    specs, _, _ = build_candidates(
        kappa_per_bps=kappa,
        arrival_rate_per_s=rate,
        sigma_bps_sqrt_s=sigma,
        maker_fee_bps=maker_fee,
        min_edge_bps=min_edge,
    )
    return specs


def _ok_day(
    *,
    net_pnl: float = 1.0,
    gross_notional: float = 1000.0,
    markout_pnl: float = -0.1,
    spread_capture: float = 1.0,
    n_fills: int = 60,
    max_drawdown: float = 0.005,
    max_initial_margin_fraction: float = 0.2,
    funding_pnl: float = 0.0,
    fee_pnl: float = 0.0,
) -> dict:
    return {
        "status": "ok",
        "metrics": {
            "net_pnl": net_pnl,
            "gross_notional": gross_notional,
            "net_edge_bps": (net_pnl / gross_notional) * 1e4 if gross_notional else 0.0,
            "markout_pnl": markout_pnl,
            "spread_capture": spread_capture,
            "n_fills": n_fills,
            "max_drawdown": max_drawdown,
            "max_initial_margin_fraction": max_initial_margin_fraction,
            "funding_pnl": funding_pnl,
            "fee_pnl": fee_pnl,
        },
    }


def test_compute_quote_size_rounds_and_enforces_venue_minimums():
    # Normal $100 / 2000 = 0.05
    assert sel.compute_quote_size(2000.0, size_step=0.0001, min_base_amount=0.002, min_notional=10.0) == pytest.approx(0.05)
    # Raised to min_base_amount when $100 / mid < min_base_amount
    assert sel.compute_quote_size(100000.0, size_step=0.001, min_base_amount=0.005, min_notional=10.0) == pytest.approx(0.005)
    # Raised to min_notional when min_notional > $100
    assert sel.compute_quote_size(2.0, size_step=0.1, min_base_amount=1.0, min_notional=150.0) == pytest.approx(75.0)
    # Rounded up to size_step to clear min_notional
    assert sel.compute_quote_size(3.0, size_step=1.0, min_base_amount=1.0, min_notional=100.0) == pytest.approx(34.0)


def test_pool_and_pick_gate_boundaries_and_tie_breaking():
    specs = _candidate_specs()[:4]
    c0, c1, c2, c3 = [s["id"] for s in specs]
    days = ["2026-11-17", "2026-11-18"]

    # Boundary tests on c0 (exact 2.0 bps fails), c1 (markout 0.5 fails),
    # c2 (n_fills=99 fails), c3 (passes with exact boundary thresholds cleared).
    results = {
        # c0: pooled net_edge_bps == 2.0 exactly -> fails (> 2 required)
        ("2026-11-17", c0): _ok_day(net_pnl=0.2, gross_notional=1000.0, n_fills=60),
        ("2026-11-18", c0): _ok_day(net_pnl=0.2, gross_notional=1000.0, n_fills=60),
        # c1: pooled markout_ratio == 0.5 exactly -> fails (< 0.5 required)
        # Note: day 1 adverse=-0.5, spread=0.5; day 2 adverse=+0.5 (good day, clamped to 0), spread=0.5.
        # Erratum 7.1: sum max(-markout_pnl, 0) / sum max(spread_capture, 0) = 0.5 / 1.0 = 0.5 -> fails!
        ("2026-11-17", c1): _ok_day(net_pnl=0.5, gross_notional=1000.0, markout_pnl=-0.5, spread_capture=0.5, n_fills=60),
        ("2026-11-18", c1): _ok_day(net_pnl=0.5, gross_notional=1000.0, markout_pnl=0.5, spread_capture=0.5, n_fills=60),
        # c2: summed n_fills == 99 -> fails (>= 100 required)
        ("2026-11-17", c2): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=50),
        ("2026-11-18", c2): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=49),
        # c3: passes (edge=2.5, markout=0.49, fills=100, dd<0.01, imf<0.5)
        ("2026-11-17", c3): _ok_day(net_pnl=0.25, gross_notional=1000.0, markout_pnl=-0.49, spread_capture=0.5, n_fills=50, max_drawdown=0.0099, max_initial_margin_fraction=0.499),
        ("2026-11-18", c3): _ok_day(net_pnl=0.25, gross_notional=1000.0, markout_pnl=0.0, spread_capture=0.5, n_fills=50, max_drawdown=0.001, max_initial_margin_fraction=0.1),
    }

    picked = sel.pool_and_pick(specs, days, results)
    assert picked["status"] == "selected"
    assert picked["selected"]["id"] == c3
    by_id = {c["id"]: c for c in picked["candidates"]}
    assert "net_edge_bps" in by_id[c0]["failed_gates"]
    assert "markout_ratio" in by_id[c1]["failed_gates"]
    assert "n_fills" in by_id[c2]["failed_gates"]
    assert by_id[c3]["failed_gates"] == []
    assert by_id[c3]["pooled"]["net_edge_bps"] == pytest.approx(2.5)
    assert by_id[c3]["pooled"]["markout_ratio"] == pytest.approx(0.49)
    assert by_id[c3]["pooled"]["n_fills"] == 100

    # Per-day max_drawdown == 0.01 fails; per-day max_initial_margin_fraction == 0.5 fails; tie picks first.
    tie_specs = _candidate_specs()[:4]
    t0, t1, t2, t3 = [s["id"] for s in tie_specs]
    tie_results = {
        # t0 fails max_drawdown == 0.01 on day 2
        ("2026-11-17", t0): _ok_day(net_pnl=1.0, gross_notional=1000.0, n_fills=60),
        ("2026-11-18", t0): _ok_day(net_pnl=1.0, gross_notional=1000.0, n_fills=60, max_drawdown=0.01),
        # t1 fails max_initial_margin_fraction == 0.5 on day 2
        ("2026-11-17", t1): _ok_day(net_pnl=1.0, gross_notional=1000.0, n_fills=60),
        ("2026-11-18", t1): _ok_day(net_pnl=1.0, gross_notional=1000.0, n_fills=60, max_initial_margin_fraction=0.5),
        # t2 & t3 both pass with identical pooled net_edge_bps -> t2 wins (first in candidate order)
        ("2026-11-17", t2): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=60),
        ("2026-11-18", t2): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=60),
        ("2026-11-17", t3): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=60),
        ("2026-11-18", t3): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=60),
    }
    tie_picked = sel.pool_and_pick(tie_specs, days, tie_results)
    assert tie_picked["status"] == "selected"
    assert tie_picked["selected"]["id"] == t2
    tie_by_id = {c["id"]: c for c in tie_picked["candidates"]}
    assert "max_drawdown" in tie_by_id[t0]["failed_gates"]
    assert "max_initial_margin_fraction" in tie_by_id[t1]["failed_gates"]


def test_pool_and_pick_zero_spread_capture_missing_error_and_not_viable():
    specs = _candidate_specs()[:3]
    c0, c1, c2 = [s["id"] for s in specs]
    days = ["2026-11-17", "2026-11-18"]

    results = {
        # c0: zero spread_capture AND adverse markout > 0 -> markout_ratio fails
        ("2026-11-17", c0): _ok_day(net_pnl=0.5, gross_notional=1000.0, markout_pnl=-0.1, spread_capture=0.0, n_fills=60),
        ("2026-11-18", c0): _ok_day(net_pnl=0.5, gross_notional=1000.0, markout_pnl=0.0, spread_capture=-0.2, n_fills=60),
        # c1: zero spread_capture AND zero adverse markout -> markout_ratio is 0.0 (does NOT fail markout_ratio),
        #     but day 2 is errored -> candidate fails
        ("2026-11-17", c1): _ok_day(net_pnl=0.5, gross_notional=1000.0, markout_pnl=0.1, spread_capture=0.0, n_fills=120),
        ("2026-11-18", c1): {"status": "error", "error": "RuntimeError: boom"},
        # c2: day 2 missing -> candidate fails
        ("2026-11-17", c2): _ok_day(net_pnl=0.5, gross_notional=1000.0, n_fills=120),
    }
    picked = sel.pool_and_pick(specs, days, results)
    assert picked["status"] == "not_viable"
    assert picked["selected"] is None
    assert picked["reason"]
    by_id = {c["id"]: c for c in picked["candidates"]}
    assert "markout_ratio" in by_id[c0]["failed_gates"]
    assert "markout_ratio" not in by_id[c1]["failed_gates"]
    assert "replay_error" in by_id[c1]["failed_gates"]
    assert "missing_day" in by_id[c2]["failed_gates"]


def test_refuses_holdout_days_with_no_override(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    rules = _make_rules_file(tmp_path / "rules.json")
    scores = _make_scores_file(
        tmp_path / "scores.json",
        eth_train=["2026-11-15", "2026-12-03"],
        eth_val=["2026-12-04"],
    )
    with pytest.raises(ValueError, match="2026-12-04"):
        sel.run_selection(
            scores_path=scores,
            rules_path=rules,
            archive=archive,
            cache=tmp_path / "cache",
            out=tmp_path / "out",
            markets=["ETH"],
        )

    scores_train_holdout = _make_scores_file(
        tmp_path / "scores2.json",
        eth_train=["2026-12-05"],
        eth_val=["2026-11-17"],
    )
    with pytest.raises(ValueError, match="2026-12-05"):
        sel.run_selection(
            scores_path=scores_train_holdout,
            rules_path=rules,
            archive=archive,
            cache=tmp_path / "cache",
            out=tmp_path / "out",
            markets=["ETH"],
        )


def test_refuses_non_candidate_market_subset(tmp_path):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    with pytest.raises(ValueError, match="BTC"):
        sel.run_selection(
            scores_path=scores_path,
            rules_path=rules_path,
            archive=archive,
            cache=tmp_path / "cache",
            out=tmp_path / "out",
            markets=["BTC"],
        )


def test_end_to_end_split_estimate_validate_selection_resume_and_determinism(tmp_path, capsys, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    cache = tmp_path / "cache"
    out = tmp_path / "out"

    rc = sel.main([
        "--scores", str(scores_path),
        "--rules", str(rules_path),
        "--archive", str(archive),
        "--cache", str(cache),
        "--out", str(out),
        "--workers", "2",
        "--mem-budget-gb", "4.0",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    # One progress line per finished job: 4 estimate jobs (2 markets x 2 train days) + 2 validation jobs (2 markets x 1 val day).
    progress_lines = [ln for ln in captured.out.splitlines() if ln.strip()]
    assert len(progress_lines) >= 6

    sel_path = out / "selection.json"
    assert sel_path.is_file()
    report = json.loads(sel_path.read_text())

    assert report["protocol_hash"] == "de519d1d1c779523cfe8a116f45a880d372040a70cdadccb792d3f56a1631c4e"
    assert len(report["git_head"]["perp_bot"]) == 40
    assert len(report["git_head"]["mm_core"]) == 40
    assert isinstance(report["source_fingerprint"], dict) and report["source_fingerprint"]
    assert report["inputs"]["scores_sha256"] == hashlib.sha256(scores_path.read_bytes()).hexdigest()
    assert report["inputs"]["rules_sha256"] == hashlib.sha256(rules_path.read_bytes()).hexdigest()

    # Only candidate markets ETH and AERO are processed (BTC has candidate=False).
    assert set(report["markets"]) == {"ETH", "AERO"}

    eth = report["markets"]["ETH"]
    assert eth["leverage"] == 4
    assert eth["quote_size"] == pytest.approx(0.05)  # $100 / ~2000 rounded to 0.0001
    assert eth["estimate_failures"] == []
    assert eth["estimates"]["succeeded_days"] == 2
    assert eth["status"] in ("selected", "not_viable")
    assert len(eth["candidates"]) > 12  # fixed + 12 GLFT
    # Capture quality failure (80 books < 6h & < 1000 trades) is reported without dropping the day.
    assert eth["estimate_days"]["2026-11-15"]["quality"]["passed"] is False

    aero = report["markets"]["AERO"]
    assert aero["leverage"] == 3  # floor(10000/3333) when supports_4x is False
    assert aero["quote_size"] == pytest.approx(100.0)
    assert aero["policy"]["maker_fee_bps"] == pytest.approx(0.4)
    assert aero["policy"]["taker_fee_bps"] == pytest.approx(2.8)
    assert aero["policy"]["min_quote_notional"] == pytest.approx(10.0)
    assert aero["policy"]["place_latency_s"] == pytest.approx(0.716)
    assert aero["policy"]["cancel_latency_s"] == pytest.approx(1.026)

    # Split cache created for all 3 days with manifests.
    for day in ("2026-11-15", "2026-11-16", "2026-11-17"):
        assert (cache / day / "manifest.json").is_file()

    # Individual validation JSON artifacts exist for every (market, day, candidate_id).
    for mkt_name, mkt_data in report["markets"].items():
        for cand in mkt_data["candidates"]:
            art = out / "validation" / mkt_name / "2026-11-17" / f"{cand['id']}.json"
            assert art.is_file()

    # Fresh run into a separate output directory yields identical metrics.
    out2 = tmp_path / "out2"
    fresh = sel.run_selection(
        scores_path=scores_path,
        rules_path=rules_path,
        archive=archive,
        cache=cache,
        out=out2,
        workers=1,
        mem_budget_gb=4.0,
    )
    assert fresh["markets"]["ETH"]["candidates"] == report["markets"]["ETH"]["candidates"]
    assert fresh["markets"]["AERO"]["candidates"] == report["markets"]["AERO"]["candidates"]

    # Resume with already-completed artifacts skips split/estimate/validate work.
    def boom(*args, **kwargs):
        raise AssertionError("resume must skip already-completed artifacts")

    monkeypatch.setattr(sel.split_lighter_day, "split_day", boom)
    monkeypatch.setattr(sel, "estimate_parameters", boom)
    monkeypatch.setattr(sel, "replay_candidate", boom)
    resumed = sel.run_selection(
        scores_path=scores_path,
        rules_path=rules_path,
        archive=archive,
        cache=cache,
        out=out,
        workers=2,
        mem_budget_gb=4.0,
    )
    assert resumed["markets"]["ETH"]["candidates"] == report["markets"]["ETH"]["candidates"]
    assert resumed["markets"]["AERO"]["candidates"] == report["markets"]["AERO"]["candidates"]


def test_dropped_market_when_fewer_than_half_train_days_succeed(tmp_path):
    archive = tmp_path / "archive"
    archive.mkdir()
    # Day 1 succeeds for ETH, Day 2 & Day 3 have insufficient books (<3) for ETH.
    # AERO succeeds on all 3 train days.
    for day, eth_n in [("2026-11-15", 80), ("2026-11-16", 1), ("2026-11-17", 1)]:
        lines = _synthetic_coin_events("ETH", day, 2000.0, n_books=eth_n) + _synthetic_coin_events("AERO", day, 1.0, n_books=80)
        _write_day_segment(archive, day, lines)
    _write_day_segment(
        archive,
        "2026-11-18",
        _synthetic_coin_events("ETH", "2026-11-18", 2000.0) + _synthetic_coin_events("AERO", "2026-11-18", 1.0),
        funding={"ETH": [(_day_base_ms("2026-11-18") // 1000 + 3600, 0.0001)],
                 "AERO": [(_day_base_ms("2026-11-18") // 1000 + 3600, -0.0001)]},
    )

    scores_path = _make_scores_file(
        tmp_path / "scores.json",
        eth_train=["2026-11-15", "2026-11-16", "2026-11-17"],
        eth_val=["2026-11-18"],
        aero_train=["2026-11-15", "2026-11-16", "2026-11-17"],
        aero_val=["2026-11-18"],
    )
    rules_path = _make_rules_file(tmp_path / "rules.json")
    out = tmp_path / "out"

    report = sel.run_selection(
        scores_path=scores_path,
        rules_path=rules_path,
        archive=archive,
        cache=tmp_path / "cache",
        out=out,
        workers=2,
        mem_budget_gb=4.0,
    )
    eth = report["markets"]["ETH"]
    assert eth["status"] == "dropped"
    assert eth["reason"]
    assert len(eth["estimate_failures"]) == 2
    assert {f["day"] for f in eth["estimate_failures"]} == {"2026-11-16", "2026-11-17"}
    assert eth["candidates"] == []
    assert not (out / "validation" / "ETH").exists()
    assert report["markets"]["AERO"]["status"] in ("selected", "not_viable")


def test_errored_replay_recorded_not_retried_and_fails_candidate(tmp_path, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    out = tmp_path / "out"
    cache = tmp_path / "cache"

    orig_replay = sel.replay_candidate
    call_log: list[tuple[str, float | None]] = []

    async def flaky_replay(data, *, gamma, kappa, policy, **common):
        half = policy.get("fixed_half_spread_bps")
        call_log.append((common["coin"], half))
        if policy.get("pricing_model") == "fixed" and half == 6:
            raise RuntimeError("synthetic replay explosion")
        return await orig_replay(data, gamma=gamma, kappa=kappa, policy=policy, **common)

    monkeypatch.setattr(sel, "replay_candidate", flaky_replay)

    report = sel.run_selection(
        scores_path=scores_path,
        rules_path=rules_path,
        archive=archive,
        cache=cache,
        out=out,
        markets=["ETH"],
        workers=1,
        mem_budget_gb=4.0,
    )
    eth = report["markets"]["ETH"]
    by_id = {c["id"]: c for c in eth["candidates"]}
    assert "fixed_6" in by_id
    assert by_id["fixed_6"]["passed"] is False
    assert "replay_error" in by_id["fixed_6"]["failed_gates"]
    assert by_id["fixed_6"]["days"]["2026-11-17"]["status"] == "error"
    assert "synthetic replay explosion" in by_id["fixed_6"]["days"]["2026-11-17"]["error"]

    # Resuming must NOT silently retry the errored fixed_6 artifact.
    err_artifact = out / "validation" / "ETH" / "2026-11-17" / "fixed_6.json"
    assert err_artifact.is_file()
    marker = tmp_path / "retried.txt"

    async def fail_if_called(*args, **kwargs):
        marker.write_text("called")
        raise AssertionError("should not retry recorded error artifact")

    monkeypatch.setattr(sel, "replay_candidate", fail_if_called)
    sel.run_selection(
        scores_path=scores_path,
        rules_path=rules_path,
        archive=archive,
        cache=cache,
        out=out,
        markets=["ETH"],
        workers=1,
        mem_budget_gb=4.0,
    )
    assert not marker.exists()


def test_memory_scheduler_respects_budget_workers_and_solo_oversize(tmp_path):
    log_path = tmp_path / "events.jsonl"

    def worker(job: dict) -> dict:
        pid = os.getpid()
        with log_path.open("a") as f:
            f.write(json.dumps({"event": "start", "id": job["id"], "mem_gb": job["mem_gb"], "pid": pid, "ts": time.monotonic()}) + "\n")
        time.sleep(job["sleep"])
        with log_path.open("a") as f:
            f.write(json.dumps({"event": "end", "id": job["id"], "mem_gb": job["mem_gb"], "pid": pid, "ts": time.monotonic()}) + "\n")
        return {"id": job["id"], "pid": pid}

    jobs = [
        {"id": "oversize", "mem_gb": 12.0, "sleep": 0.15},
        {"id": "med_a", "mem_gb": 6.0, "sleep": 0.15},
        {"id": "med_b", "mem_gb": 4.0, "sleep": 0.15},
        {"id": "small_1", "mem_gb": 3.0, "sleep": 0.10},
        {"id": "small_2", "mem_gb": 3.0, "sleep": 0.10},
    ]

    completed, dead = sel.run_jobs_with_memory_budget(
        jobs,
        worker,
        max_workers=3,
        mem_budget_gb=10.0,
    )
    assert dead == []
    assert len(completed) == 5
    # Each job ran in its own process.
    assert len({r["pid"] for r in completed}) == 5

    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    active: dict[str, float] = {}
    for ev in events:
        if ev["event"] == "start":
            active[ev["id"]] = ev["mem_gb"]
            assert len(active) <= 3
            if "oversize" in active:
                # Oversize job (> budget) must run completely alone.
                assert list(active) == ["oversize"]
            else:
                assert sum(active.values()) <= 10.0 + 1e-9
        else:
            del active[ev["id"]]


def test_estimate_job_memory_gb_from_manifest():
    manifest = {"line_counts": {"ETH": 2_000_000, "AERO": 500_000}}
    eth_mem = sel.estimate_job_memory_gb(manifest, "ETH")
    aero_mem = sel.estimate_job_memory_gb(manifest, "AERO")
    assert 14.0 <= eth_mem <= 15.5
    assert 3.5 <= aero_mem <= 4.5


def test_dead_worker_preserves_finished_artifacts_exits_nonzero_and_reruns_on_resume(tmp_path, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    cache = tmp_path / "cache"
    out = tmp_path / "out"

    orig_replay = sel.replay_candidate
    killed_once = tmp_path / "killed_once"

    async def oom_on_first_aero(data, *, gamma, kappa, policy, **common):
        if common["coin"] == "AERO" and not killed_once.exists():
            killed_once.write_text("1")
            os.kill(os.getpid(), signal.SIGKILL)
        return await orig_replay(data, gamma=gamma, kappa=kappa, policy=policy, **common)

    monkeypatch.setattr(sel, "replay_candidate", oom_on_first_aero)

    rc = sel.main([
        "--scores", str(scores_path),
        "--rules", str(rules_path),
        "--archive", str(archive),
        "--cache", str(cache),
        "--out", str(out),
        "--workers", "2",
        "--mem-budget-gb", "4.0",
    ])
    assert rc != 0
    assert not (out / "selection.json").exists()
    # Finished ETH validation artifacts from sibling worker were NOT lost.
    assert any((out / "validation" / "ETH" / "2026-11-17").glob("*.json"))
    # Killed AERO worker left no artifact for AERO validation.
    aero_val_dir = out / "validation" / "AERO" / "2026-11-17"
    assert not aero_val_dir.exists() or list(aero_val_dir.glob("*.json")) == []

    # Resume reruns the killed AERO job and writes selection.json.
    rc2 = sel.main([
        "--scores", str(scores_path),
        "--rules", str(rules_path),
        "--archive", str(archive),
        "--cache", str(cache),
        "--out", str(out),
        "--workers", "2",
        "--mem-budget-gb", "4.0",
    ])
    assert rc2 == 0
    assert (out / "selection.json").is_file()
    report = json.loads((out / "selection.json").read_text())
    assert set(report["markets"]) == {"ETH", "AERO"}


def test_estimate_worker_propagates_infrastructure_errors_and_records_estimator_errors(tmp_path, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    cache = tmp_path / "cache"
    out = tmp_path / "out"

    # Prepare split cache for 2026-11-15.
    import split_lighter_day
    split_lighter_day.split_day("2026-11-15", archive=archive, cache=cache)
    art = out / "estimates" / "ETH" / "2026-11-15.json"

    def make_job(capture_path: Path) -> dict:
        return {
            "id": "est:ETH:2026-11-15",
            "market": "ETH",
            "day": "2026-11-15",
            "capture_path": str(capture_path),
            "artifact_path": str(art),
            "mem_gb": 0.5,
        }

    # Missing capture file propagates without writing artifact.
    with pytest.raises(FileNotFoundError):
        sel._estimate_worker(make_job(cache / "2026-11-15" / "MISSING.jsonl.gz"))
    assert not art.exists()

    # Bad gzip file propagates without writing artifact.
    bad_gz = tmp_path / "bad.jsonl.gz"
    bad_gz.write_bytes(b"not a gzip stream")
    with pytest.raises(OSError):
        sel._estimate_worker(make_job(bad_gz))
    assert not art.exists()

    # Load-time EOFError / MemoryError / OSError propagate without writing artifact.
    for exc_cls in (EOFError, MemoryError, OSError):
        monkeypatch.setattr(sel, "load_lob_capture", lambda *a, _e=exc_cls, **kw: (_ for _ in ()).throw(_e("load boom")))
        with pytest.raises(exc_cls):
            sel._estimate_worker(make_job(cache / "2026-11-15" / "ETH.jsonl.gz"))
        assert not art.exists()

    # Restore real loader; MemoryError / OSError during estimate_parameters propagate without artifact.
    from perp_bot.hl_lob import load_lob_capture
    monkeypatch.setattr(sel, "load_lob_capture", load_lob_capture)
    for exc_cls in (MemoryError, OSError):
        monkeypatch.setattr(sel, "estimate_parameters", lambda *a, _e=exc_cls, **kw: (_ for _ in ()).throw(_e("est infra")))
        with pytest.raises(exc_cls):
            sel._estimate_worker(make_job(cache / "2026-11-15" / "ETH.jsonl.gz"))
        assert not art.exists()

    # Non-infra ValueError during estimate_parameters IS recorded as an error artifact.
    monkeypatch.setattr(sel, "estimate_parameters", lambda *a, **kw: (_ for _ in ()).throw(ValueError("bad intensity")))
    res = sel._estimate_worker(make_job(cache / "2026-11-15" / "ETH.jsonl.gz"))
    assert res["status"] == "error"
    assert art.is_file()
    assert json.loads(art.read_text())["status"] == "error"


def test_validate_worker_propagates_infrastructure_errors_and_missing_empty_funding(tmp_path, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    cache = tmp_path / "cache"
    out = tmp_path / "out"

    import split_lighter_day
    split_lighter_day.split_day("2026-11-17", archive=archive, cache=cache)
    cap_path = cache / "2026-11-17" / "ETH.jsonl.gz"
    fund_path = cache / "2026-11-17" / "ETH_funding.csv"
    art_path = out / "validation" / "ETH" / "2026-11-17" / "fixed_3.json"

    specs = _candidate_specs()[:1]
    job = {
        "id": "val:ETH:2026-11-17",
        "market": "ETH",
        "day": "2026-11-17",
        "capture_path": str(cap_path),
        "funding_path": str(fund_path),
        "common_policy": {
            "exchange": "lighter", "target_inventory": 0, "leverage": 4,
            "size_step": 0.0001, "max_market_data_age_s": 2, "min_quote_notional": 10.0,
            "maker_fee_bps": 0.0, "taker_fee_bps": 0.0, "min_edge_bps": 3.0,
            "quote_reprice_bps": 2, "quote_post_only_buffer_bps": 1,
            "cancel_latency_s": 1.026, "place_latency_s": 0.716, "close_slippage_bps": 2.0,
        },
        "common": {
            "coin": "ETH", "quote_size": 0.05, "price_tick": 0.01, "start_equity": 300.0,
            "tick_s": 0.25, "decision_interval_s": 1.0, "quote_refresh_s": 5.0,
            "max_position_multiple": 5, "flatten_at_end": True,
        },
        "candidates": [{**specs[0], "artifact_path": str(art_path)}],
        "mem_gb": 0.5,
    }

    # Missing funding CSV propagates, no artifact written.
    saved_funding = fund_path.read_text()
    fund_path.unlink()
    with pytest.raises(FileNotFoundError):
        sel._validate_worker(job)
    assert not art_path.exists()

    # Empty (header-only) funding CSV propagates, no artifact written.
    fund_path.write_text("ts,rate\n")
    with pytest.raises(ValueError, match="funding"):
        sel._validate_worker(job)
    assert not art_path.exists()
    fund_path.write_text(saved_funding)

    # Bad gzip / EOFError / MemoryError / OSError during load propagate, no artifact written.
    for exc_cls in (EOFError, MemoryError, OSError):
        monkeypatch.setattr(sel, "load_lob_capture", lambda *a, _e=exc_cls, **kw: (_ for _ in ()).throw(_e("load boom")))
        with pytest.raises(exc_cls):
            sel._validate_worker(job)
        assert not art_path.exists()

    from perp_bot.hl_lob import load_lob_capture
    monkeypatch.setattr(sel, "load_lob_capture", load_lob_capture)

    # MemoryError / OSError during replay_candidate propagate, no artifact written.
    from perp_bot.lob_calibration import replay_candidate as real_replay_candidate
    for exc_cls in (MemoryError, OSError):
        async def infra_boom(*a, _e=exc_cls, **kw):
            raise _e("replay infra")
        monkeypatch.setattr(sel, "replay_candidate", infra_boom)
        with pytest.raises(exc_cls):
            sel._validate_worker(job)
        assert not art_path.exists()
    monkeypatch.setattr(sel, "replay_candidate", real_replay_candidate)

    # End-to-end: missing funding fails worker (exit nonzero, no artifact), restoring funding allows resume to succeed.
    fund_path.unlink()
    rc = sel.main([
        "--scores", str(scores_path),
        "--rules", str(rules_path),
        "--archive", str(archive),
        "--cache", str(cache),
        "--out", str(out),
        "--markets", "ETH",
        "--workers", "1",
        "--mem-budget-gb", "4.0",
    ])
    assert rc != 0
    assert not art_path.exists()
    assert not (out / "selection.json").exists()

    fund_path.write_text(saved_funding)
    rc2 = sel.main([
        "--scores", str(scores_path),
        "--rules", str(rules_path),
        "--archive", str(archive),
        "--cache", str(cache),
        "--out", str(out),
        "--markets", "ETH",
        "--workers", "1",
        "--mem-budget-gb", "4.0",
    ])
    assert rc2 == 0
    assert art_path.is_file()
    assert (out / "selection.json").is_file()


def test_resume_guard_run_config_and_manifest_segments_in_selection(tmp_path, monkeypatch):
    archive, scores_path, rules_path = _build_fixture_archive(tmp_path)
    cache = tmp_path / "cache"
    out = tmp_path / "out"

    # Existing estimates or validation artifacts without run_config.json -> refuse before doing any work.
    bad_out = tmp_path / "bad_out"
    (bad_out / "estimates" / "ETH").mkdir(parents=True)
    (bad_out / "estimates" / "ETH" / "2026-11-15.json").write_text("{}\n")
    split_called = []
    orig_split = sel.split_lighter_day.split_day
    monkeypatch.setattr(sel.split_lighter_day, "split_day", lambda *a, **kw: split_called.append(1) or orig_split(*a, **kw))
    with pytest.raises(ValueError, match="run_config"):
        sel.run_selection(
            scores_path=scores_path, rules_path=rules_path,
            archive=archive, cache=cache, out=bad_out, markets=["ETH"],
        )
    assert split_called == []

    bad_out2 = tmp_path / "bad_out2"
    (bad_out2 / "validation" / "ETH" / "2026-11-17").mkdir(parents=True)
    (bad_out2 / "validation" / "ETH" / "2026-11-17" / "fixed_3.json").write_text("{}\n")
    with pytest.raises(ValueError, match="run_config"):
        sel.run_selection(
            scores_path=scores_path, rules_path=rules_path,
            archive=archive, cache=cache, out=bad_out2, markets=["ETH"],
        )
    assert split_called == []

    # First run with subset --markets ETH and --workers 1 writes run_config.json.
    report_eth = sel.run_selection(
        scores_path=scores_path, rules_path=rules_path,
        archive=archive, cache=cache, out=out, markets=["ETH"], workers=1, mem_budget_gb=4.0,
    )
    run_cfg_path = out / "run_config.json"
    assert run_cfg_path.is_file()
    run_cfg = json.loads(run_cfg_path.read_text())

    # Check required hashes in run_config.json.
    import mm_core
    import perp_bot
    expected_perp_bot = {f"perp_bot/{p.name}" for p in Path(perp_bot.__file__).resolve().parent.glob("*.py")}
    expected_mm_core = {f"mm_core/{p.name}" for p in Path(mm_core.__file__).resolve().parent.glob("*.py")}
    assert expected_perp_bot.issubset(run_cfg["code_sha256"])
    assert expected_mm_core.issubset(run_cfg["code_sha256"])
    assert "scripts/select_lighter.py" in run_cfg["code_sha256"]
    assert "scripts/split_lighter_day.py" in run_cfg["code_sha256"]
    assert run_cfg["scores_sha256"] == hashlib.sha256(scores_path.read_bytes()).hexdigest()
    assert run_cfg["rules_sha256"] == hashlib.sha256(rules_path.read_bytes()).hexdigest()
    assert report_eth["run_config"] == run_cfg

    # Check split manifest source segment sha256s per day in selection.json.
    for day in ("2026-11-15", "2026-11-16", "2026-11-17"):
        manifest = json.loads((cache / day / "manifest.json").read_text())
        expected_segs = [
            {"name": s["name"], "events_file": s["events_file"], "sha256": s["sha256"]}
            for s in manifest["segments"]
        ]
        assert report_eth["split_manifest_segments"][day] == expected_segs

    # Resuming with different --markets and --workers succeeds (--markets and --workers excluded).
    report_all = sel.run_selection(
        scores_path=scores_path, rules_path=rules_path,
        archive=archive, cache=cache, out=out, markets=["ETH", "AERO"], workers=2, mem_budget_gb=4.0,
    )
    assert set(report_all["markets"]) == {"ETH", "AERO"}

    # Changing rules or run_config refuses BEFORE doing any work.
    cache2 = tmp_path / "cache2"
    split_called.clear()
    rules_edited = tmp_path / "rules_edited.json"
    rules_data = json.loads(rules_path.read_text())
    rules_data["fetched_at"] = "2026-12-07T00:00:00Z"
    rules_edited.write_text(json.dumps(rules_data))
    with pytest.raises(ValueError, match="run_config"):
        sel.run_selection(
            scores_path=scores_path, rules_path=rules_edited,
            archive=archive, cache=cache2, out=out, markets=["ETH"],
        )
    assert split_called == []

    # Simulated code mismatch in run_config.json refuses before any work.
    saved_cfg = run_cfg_path.read_text()
    tampered = json.loads(saved_cfg)
    tampered["code_sha256"]["scripts/select_lighter.py"] = "0" * 64
    run_cfg_path.write_text(json.dumps(tampered))
    with pytest.raises(ValueError, match="run_config"):
        sel.run_selection(
            scores_path=scores_path, rules_path=rules_path,
            archive=archive, cache=cache2, out=out, markets=["ETH"],
        )
    assert split_called == []

    # Mid-run tampering detected before writing selection.json.
    run_cfg_path.write_text(saved_cfg)
    sel_out = out / "selection.json"
    sel_out.unlink()
    orig_pool = sel.pool_and_pick

    def tamper_mid_run(*args, **kwargs):
        run_cfg_path.write_text(json.dumps(tampered))
        return orig_pool(*args, **kwargs)

    monkeypatch.setattr(sel, "pool_and_pick", tamper_mid_run)
    with pytest.raises(ValueError, match="run_config"):
        sel.run_selection(
            scores_path=scores_path, rules_path=rules_path,
            archive=archive, cache=cache, out=out, markets=["ETH"],
        )
    assert not sel_out.exists()

