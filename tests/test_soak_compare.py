"""Tests for WP-A5: scripts/soak_compare.py."""

from __future__ import annotations

import asyncio
import gzip
import json
from pathlib import Path

import pytest

from mm_core.inventory import Caps
from mm_core.regime import GateConfig
from mm_core.risk_policy import RiskConfig

from perp_bot.backtest import Backtest, BacktestBook, Backtrade, Strategy
from perp_bot.config import PerpPairConfig


def _write_gz_events(path: Path, events: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev) + "\n")


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_sanitize_tape_removes_own_trades_and_subtracts_resting_size(tmp_path):
    from soak_compare import load_and_sanitize_tape

    tape_dir = tmp_path / "tape"
    # Books at t=1.0, 2.0, 3.0, 4.0 (ms: 1000..4000)
    # Order rests at bid 1999.0 size 0.05 from t=1.5 (1500ms) to t=3.5 (3500ms).
    events = [
        {"channel": "l2Book", "data": {"coin": "ETH", "time": 1000, "levels": [[{"px": "1999.0", "sz": "0.10"}], [{"px": "2001.0", "sz": "0.20"}]]}},
        {"channel": "l2Book", "data": {"coin": "ETH", "time": 2000, "levels": [[{"px": "1999.0", "sz": "0.10"}, {"px": "1998.0", "sz": "0.50"}], [{"px": "2001.0", "sz": "0.20"}]]}},
        {"channel": "l2Book", "data": {"coin": "ETH", "time": 3000, "levels": [[{"px": "1999.0", "sz": "0.05"}, {"px": "1998.0", "sz": "0.50"}], [{"px": "2001.0", "sz": "0.20"}]]}},
        {"channel": "l2Book", "data": {"coin": "ETH", "time": 4000, "levels": [[{"px": "1999.0", "sz": "0.10"}], [{"px": "2001.0", "sz": "0.20"}]]}},
        {"channel": "trades", "data": [
            {"coin": "ETH", "side": "A", "px": 1999.0, "sz": 0.05, "time": 2500, "tid": 111},
            {"coin": "ETH", "side": "B", "px": 2001.0, "sz": 0.02, "time": 2600, "tid": 222, "liquidation": True},
        ]},
    ]
    _write_gz_events(tape_dir / "events.jsonl.gz", events)

    lifecycle = [
        {"event": "resting_confirmed", "ts_ms": 1500, "client_order_index": "1", "side": "bid", "price": 1999.0, "size": 0.05},
        {"event": "cancel_confirmed", "ts_ms": 3500, "client_order_index": "1", "side": "bid", "price": 1999.0, "size": 0.05},
    ]
    fills = [
        {"ts_ms": 2500, "trade_id": 111, "client_order_index": "1", "side": "buy", "price": 1999.0, "size": 0.05, "fee": 0.0},
    ]

    sanitized = load_and_sanitize_tape(tape_dir, "ETH", fills=fills, lifecycle=lifecycle)

    # Own trade 111 removed; trade 222 kept
    assert [(t.ts, t.side, t.price, t.size) for t in sanitized.replay.trades] == [
        (2.6, "buy", 2001.0, 0.02),
    ]
    assert sanitized.liquidation_trade_ids == {222}

    # Book 0 (t=1.0): before resting_confirmed -> untouched (0.10)
    assert sanitized.replay.books[0].bids == ((1999.0, 0.10),)
    # Book 1 (t=2.0): during resting -> 0.10 - 0.05 = 0.05
    assert sanitized.replay.books[1].bids == ((1999.0, pytest.approx(0.05)), (1998.0, 0.50))
    # Book 2 (t=3.0): during resting -> 0.05 - 0.05 = 0.0 -> level removed, 1998.0 becomes best bid
    assert sanitized.replay.books[2].bids == ((1998.0, 0.50),)
    # Book 3 (t=4.0): after cancel_confirmed -> untouched (0.10)
    assert sanitized.replay.books[3].bids == ((1999.0, 0.10),)


def _build_synthetic_soak(tmp_path: Path, *, shift_live_price_bps: float = 0.0, drop_live_fills: bool = False):
    """Build an 8-hour synthetic tape and matching run_dir where replay == live (when shift=0)."""
    base_ts = 1700006400  # exact UTC hour boundary (2023-11-14T22:00:00Z)
    cfg_dict = {
        "coin": "ETH",
        "market_id": 0,
        "exchange": "lighter",
        "start_equity": 300.0,
        "leverage": 4,
        "tick_s": 60.0,
        "decision_interval_s": 60.0,
        "quote_refresh_s": 120.0,
        "quote_size": 0.01,
        "price_tick": 0.01,
        "size_step": 0.0001,
        "min_quote_notional": 10.0,
        "max_position_multiple": 5.0,
        "max_creates_per_min": 36,
        "max_cancels_per_min": 36,
        "place_latency_s": 0.0,
        "cancel_latency_s": 0.0,
        "policy": {
            "pricing_model": "fixed",
            "gamma": 0.02,
            "kappa": 0.5,
            "fixed_half_spread_bps": 10.0,
            "maker_fee_bps": 0.0,
            "taker_fee_bps": 0.0,
            "min_edge_bps": 3.0,
            "quote_reprice_bps": 2.0,
            "quote_post_only_buffer_bps": 1.0,
            "max_market_data_age_s": 120.0,
        },
        "risk": {
            "max_drawdown_pct": 1.0,
            "toxic_markout_bps": -1.0,
            "regime_stop": False,
        },
    }

    # Emit books every 60s across 8 hours with alternating sell/buy trades
    events = []
    books = []
    trades = []
    tid = 1000
    for hour in range(8):
        for step in range(0, 3600, 60):
            t_s = base_ts + hour * 3600 + step
            t_ms = t_s * 1000
            events.append({
                "channel": "l2Book",
                "data": {
                    "coin": "ETH",
                    "time": t_ms,
                    "levels": [
                        [{"px": "1999.5", "sz": "1.0"}],
                        [{"px": "2000.5", "sz": "1.0"}],
                    ],
                },
            })
            books.append(BacktestBook(ts=float(t_s), bids=((1999.5, 1.0),), asks=((2000.5, 1.0),)))
            if step in (300, 900, 1500):
                tid += 1
                events.append({
                    "channel": "trades",
                    "data": [{
                        "coin": "ETH", "side": "A", "px": 1997.0, "sz": 0.05,
                        "time": t_ms + 1000, "tid": tid,
                    }],
                })
                trades.append(Backtrade(ts=float(t_s + 1), side="sell", price=1997.0, size=0.05))
            elif step in (600, 1200, 1800):
                tid += 1
                events.append({
                    "channel": "trades",
                    "data": [{
                        "coin": "ETH", "side": "B", "px": 2003.0, "sz": 0.05,
                        "time": t_ms + 1000, "tid": tid,
                    }],
                })
                trades.append(Backtrade(ts=float(t_s + 1), side="buy", price=2003.0, size=0.05))

    # Run clean Backtest to obtain the exact ground-truth replay fills
    cfg = PerpPairConfig(
        coin="ETH",
        pricing_model="fixed",
        gamma=0.02,
        kappa=0.5,
        fixed_half_spread_bps=10.0,
        maker_fee_bps=0.0,
        taker_fee_bps=0.0,
        min_edge_bps=3.0,
        quote_reprice_bps=2.0,
        quote_post_only_buffer_bps=1.0,
        max_market_data_age_s=120.0,
        quote_size=0.01,
        price_tick=0.01,
        min_quote_notional=10.0,
        caps=Caps(max_position=0.05, critical_position=0.10),
        risk=RiskConfig(gate=GateConfig(regime_stop=False), max_drawdown_pct=1.0, toxic_markout_bps=-1.0),
    )
    bt = Backtest(
        cfg, start_equity=300.0, decision_interval_s=60.0, quote_refresh_s=120.0,
        flatten_at_end=True, max_creates_per_min=36, max_cancels_per_min=36,
    )
    bt.set_strategy(Strategy(cfg))
    for b in books:
        bt.add_book(b)
    bt.load_trades(trades)
    asyncio.run(bt.run(duration_s=8 * 3600.0, tick_s=60.0))

    live_fills = []
    for idx, f in enumerate(bt._pnl.fills):
        if f.label != "maker":
            continue
        if drop_live_fills and idx % 2 == 0:
            continue
        px = f.price * (1.0 + (shift_live_price_bps / 1e4 if f.side == "buy" else -shift_live_price_bps / 1e4))
        live_fills.append({
            "ts_ms": int(f.ts * 1000),
            "trade_id": 900_000 + idx,
            "client_order_index": str(idx + 1),
            "side": f.side,
            "price": px,
            "size": f.size,
            "fee": f.fee,
            "label": "maker",
        })

    tape_dir = tmp_path / "tape"
    run_dir = tmp_path / "run"
    _write_gz_events(tape_dir / "events.jsonl.gz", events)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(json.dumps(cfg_dict, indent=2), encoding="utf-8")
    _write_jsonl(run_dir / "fills.jsonl", live_fills)
    _write_jsonl(run_dir / "lifecycle.jsonl", [
        {"event": "submit", "ts_ms": base_ts * 1000, "client_order_index": "1", "side": "bid", "price": 1998.0, "size": 0.01},
        {"event": "resting_confirmed", "ts_ms": base_ts * 1000 + 500, "client_order_index": "1", "side": "bid", "price": 1998.0, "size": 0.01},
        {"event": "cancel_sent", "ts_ms": base_ts * 1000 + 1000, "client_order_index": "1", "side": "bid", "price": 1998.0, "size": 0.01},
        {"event": "cancel_confirmed", "ts_ms": base_ts * 1000 + 1800, "client_order_index": "1", "side": "bid", "price": 1998.0, "size": 0.01},
    ])
    return tape_dir, run_dir


def test_soak_compare_synthetic_live_equals_replay_passes(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    out_dir = tmp_path / "report"
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=out_dir)

    assert report["equivalence"]["verdict"] == "pass"
    assert report["equivalence"]["fill_ratio"]["value"] == pytest.approx(1.0)
    assert report["equivalence"]["net_edge_diff_bps"]["ci"][0] >= -1.0
    assert report["equivalence"]["net_edge_diff_bps"]["ci"][1] <= 1.0
    assert report["equivalence"]["markout_30s_diff_bps"]["ci"][0] >= -1.0
    assert report["equivalence"]["markout_30s_diff_bps"]["ci"][1] <= 1.0
    assert report["diagnostics"]["matched_fill_share"] == pytest.approx(1.0)
    assert (out_dir / "report.json").is_file()
    assert (out_dir / "report.md").is_file()


def test_soak_compare_shifted_live_fails(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path, shift_live_price_bps=5.0)
    out_dir = tmp_path / "report_shifted"
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=out_dir)
    assert report["equivalence"]["verdict"] == "fail"

    tape_dir2, run_dir2 = _build_synthetic_soak(tmp_path / "drop", drop_live_fills=True)
    out_dir2 = tmp_path / "report_dropped"
    report2 = compare_soak(tape_dir=tape_dir2, run_dir=run_dir2, out_dir=out_dir2)
    assert report2["equivalence"]["verdict"] == "fail"


def test_soak_compare_wide_ci_is_inconclusive():
    from soak_compare import evaluate_equivalence

    res = evaluate_equivalence(
        hourly_net_edge_diffs=[-6.0] * 6 + [6.0] * 6,
        hourly_markout_diffs=[0.0] * 12,
        live_fills_total=100,
        replay_fills_total=100,
    )
    assert res["verdict"] == "inconclusive"


def test_soak_compare_diagnostics_latencies_rejects_429_and_liquidations(tmp_path):
    from soak_compare import compute_lifecycle_diagnostics

    lifecycle = [
        {"event": "submit", "ts_ms": 1000, "client_order_index": "1", "side": "bid", "price": 2000.0, "size": 0.01},
        {"event": "resting_confirmed", "ts_ms": 1500, "client_order_index": "1", "side": "bid", "price": 2000.0, "size": 0.01},
        {"event": "cancel_sent", "ts_ms": 2000, "client_order_index": "1", "side": "bid", "price": 2000.0, "size": 0.01},
        {"event": "cancel_confirmed", "ts_ms": 2800, "client_order_index": "1", "side": "bid", "price": 2000.0, "size": 0.01},
        {"event": "submit", "ts_ms": 3000, "client_order_index": "2", "side": "ask", "price": 2001.0, "size": 0.01},
        {"event": "resting_confirmed", "ts_ms": 4000, "client_order_index": "2", "side": "ask", "price": 2001.0, "size": 0.01},
        {"event": "reject", "ts_ms": 4500, "client_order_index": "3", "reason": "post-only would cross", "post_only": True},
        {"event": "rate_limit_429", "ts_ms": 5000, "endpoint": "sendTxBatch"},
    ]
    fills = [
        {"ts_ms": 1600, "trade_id": 10, "side": "buy", "price": 2000.0, "size": 0.01, "is_liquidation": True},
        {"ts_ms": 4200, "trade_id": 11, "side": "sell", "price": 2001.0, "size": 0.01, "is_liquidation": False},
    ]
    diag = compute_lifecycle_diagnostics(lifecycle, fills, liquidation_trade_ids={10})
    assert diag["place_latency_s"]["p50"] == pytest.approx(0.75)
    assert diag["cancel_latency_s"]["p50"] == pytest.approx(0.8)
    assert diag["post_only_rejects"] == 1
    assert diag["rate_limit_429s"] == 1
    assert diag["liquidation_fill_share"] == pytest.approx(0.5)


def test_h8_soak_risk_config_matches_select_lighter_defaults():
    from perp_bot.lob_calibration import soak_risk_config

    expected = RiskConfig(gate=GateConfig(regime_stop=False), toxic_markout_bps=-1)
    expected.max_drawdown_pct = 1.0
    assert soak_risk_config() == expected


def test_h7_soak_compare_replays_each_utc_day_separately_and_loads_one_day_at_a_time(tmp_path, monkeypatch):
    import soak_compare
    from soak_compare import compare_soak, load_and_sanitize_tape

    day1_start = 1700006400  # 2023-11-15T00:00:00Z
    day2_start = day1_start + 86400  # 2023-11-16T00:00:00Z

    events = []
    # Day 1: 2 hours, ends with a bid fill at 2001.0 (resting long 0.01 -> flattened at end of Day 1!)
    # Day 2: 2 hours, starts flat in a fresh Backtest
    tid = 5000
    for day_start in (day1_start, day2_start):
        for offset in range(0, 7200, 60):
            t_s = day_start + offset
            events.append({
                "channel": "l2Book",
                "data": {
                    "coin": "ETH",
                    "time": t_s * 1000,
                    "levels": [[{"px": "1999.5", "sz": "1.0"}], [{"px": "2000.5", "sz": "1.0"}]],
                },
            })
            if offset == 600:
                tid += 1
                events.append({
                    "channel": "trades",
                    "data": [{"coin": "ETH", "side": "A", "px": 1997.0, "sz": 0.05, "time": t_s * 1000 + 1000, "tid": tid}],
                })
            elif offset == 1200:
                tid += 1
                events.append({
                    "channel": "trades",
                    "data": [{"coin": "ETH", "side": "B", "px": 2003.0, "sz": 0.05, "time": t_s * 1000 + 1000, "tid": tid}],
                })
            elif offset == 3600:
                # Extra bid fill on day 1 & day 2 that remains open at end of each day
                tid += 1
                events.append({
                    "channel": "trades",
                    "data": [{"coin": "ETH", "side": "A", "px": 1997.0, "sz": 0.05, "time": t_s * 1000 + 1000, "tid": tid}],
                })

    tape_dir = tmp_path / "tape_2day"
    _write_gz_events(tape_dir / "events.jsonl.gz", events)

    # Loading only day 1 returns ONLY day 1 books/trades (one day in memory at a time)
    d1_tape = load_and_sanitize_tape(tape_dir, "ETH", fills=[], lifecycle=[], utc_day="2023-11-15")
    assert len(d1_tape.replay.books) == 120
    assert all(day1_start <= b.ts < day2_start for b in d1_tape.replay.books)

    cfg_dict = {
        "coin": "ETH",
        "market_id": 0,
        "exchange": "lighter",
        "start_equity": 300.0,
        "leverage": 4,
        "tick_s": 60.0,
        "decision_interval_s": 60.0,
        "quote_refresh_s": 120.0,
        "quote_size": 0.01,
        "price_tick": 0.01,
        "size_step": 0.0001,
        "min_quote_notional": 10.0,
        "max_position_multiple": 5.0,
        "max_creates_per_min": 36,
        "max_cancels_per_min": 36,
        "place_latency_s": 0.0,
        "cancel_latency_s": 0.0,
        "policy": {
            "pricing_model": "fixed",
            "gamma": 0.02,
            "kappa": 0.5,
            "fixed_half_spread_bps": 10.0,
            "maker_fee_bps": 0.0,
            "taker_fee_bps": 0.0,
            "min_edge_bps": 3.0,
            "quote_reprice_bps": 2.0,
            "quote_post_only_buffer_bps": 1.0,
            "max_market_data_age_s": 120.0,
        },
        "risk": {"max_drawdown_pct": 1.0, "toxic_markout_bps": -1.0, "regime_stop": False},
    }

    run_dir = tmp_path / "run_2day"
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "config.json").write_text(json.dumps(cfg_dict, indent=2), encoding="utf-8")
    _write_jsonl(run_dir / "fills.jsonl", [])
    _write_jsonl(run_dir / "lifecycle.jsonl", [])

    replay_calls = []
    orig_replay = soak_compare._run_harness_replay

    def _spy_replay(replay_data, cfg, funding=()):
        replay_calls.append((replay_data.books[0].ts, replay_data.books[-1].ts))
        return orig_replay(replay_data, cfg, funding=funding)

    monkeypatch.setattr(soak_compare, "_run_harness_replay", _spy_replay)
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "out_2day")

    # Must have replayed Day 1 and Day 2 as two separate fresh Backtest runs
    assert len(replay_calls) == 2
    assert replay_calls[0][1] < day2_start
    assert replay_calls[1][0] >= day2_start
    assert len(report["days"]) == 2
    assert [d["utc_day"] for d in report["days"]] == ["2023-11-15", "2023-11-16"]


def test_sanitize_tape_compacts_books_per_tick_and_before_trades_and_trims_far_levels(tmp_path):
    from soak_compare import load_and_sanitize_tape

    def book(ms, bid="1999.0"):
        return {"channel": "l2Book", "data": {"coin": "ETH", "time": ms, "levels": [
            [{"px": bid, "sz": "1"}, {"px": "1998.0", "sz": "1"}, {"px": "1996.0", "sz": "1"}],
            [{"px": "2001.0", "sz": "1"}, {"px": "2002.0", "sz": "1"}, {"px": "2004.0", "sz": "1"}],
        ]}}

    events = [book(1000), book(1100), book(1200), book(1300), book(1400),
              {"channel": "trades", "data": [{"coin": "ETH", "side": "A", "px": 1999.0, "sz": 0.1, "time": 1150, "tid": 1}]}]
    _write_gz_events(tmp_path / "tape" / "events.jsonl.gz", events)

    full = load_and_sanitize_tape(tmp_path / "tape", "ETH", fills=[], lifecycle=[])
    assert len(full.replay.books) == 5 and len(full.replay.books[0].bids) == 3

    thin = load_and_sanitize_tape(tmp_path / "tape", "ETH", fills=[], lifecycle=[], thin_tick_s=0.25, trim_bps=15.0)
    # Ticks follow the replay grid t0 + k*tick (t0 = first book 1.0): first book (1.0), last book
    # at or before the trade (1.1), last of tick (1.0,1.25] (1.2), last of tick (1.25,1.5] (1.4)
    assert [b.ts for b in thin.replay.books] == [1.0, 1.1, 1.2, 1.4]
    assert [b.ts for b in thin.replay.snapshots] == [1.0, 1.1, 1.2, 1.4]
    # mid 2000: 15 bps = 3.0 -> 1996.0 / 2004.0 (20 bps) dropped, 1998.0 / 2002.0 (10 bps) kept
    assert thin.replay.books[0].bids == ((1999.0, 1.0), (1998.0, 1.0))
    assert thin.replay.books[0].asks == ((2001.0, 1.0), (2002.0, 1.0))
    assert len(thin.replay.trades) == 1
    # a book at exactly the trade time is the book the trade sees -> kept
    events.insert(2, book(1150, bid="1999.5"))
    _write_gz_events(tmp_path / "tape2" / "events.jsonl.gz", events)
    thin2 = load_and_sanitize_tape(tmp_path / "tape2", "ETH", fills=[], lifecycle=[], thin_tick_s=0.25, trim_bps=15.0)
    assert [b.ts for b in thin2.replay.books] == [1.0, 1.15, 1.2, 1.4]


_DAY0 = 1700006400  # 2023-11-15T00:00:00Z, start of the synthetic soak


def _append_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(r) + "\n" for r in rows)


def test_days_filter_replays_only_selected_days_and_their_log_lines(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    with gzip.open(tape_dir / "events.jsonl.gz", "rt", encoding="utf-8") as fh:
        day1 = [json.loads(line) for line in fh]
    day2 = json.loads(json.dumps(day1))
    for ev in day2:
        rows = ev["data"] if ev["channel"] == "trades" else [ev["data"]]
        for row in rows:
            row["time"] += 86400_000
            if "tid" in row:
                row["tid"] += 100_000
    _write_gz_events(tape_dir / "events.jsonl.gz", day1 + day2)
    _append_jsonl(run_dir / "lifecycle.jsonl", [{"event": "rate_limit_429", "ts_ms": (_DAY0 + 90000) * 1000}])

    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "out", days=["2023-11-15"])
    assert [d["utc_day"] for d in report["days"]] == ["2023-11-15"]
    assert report["diagnostics"]["rate_limit_429s"] == 0
    with pytest.raises(ValueError, match="2023-11-20"):
        compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "out2", days=["2023-11-20"])


def test_live_exit_fill_is_excluded_from_maker_fills(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    base = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "a")
    _append_jsonl(run_dir / "lifecycle.jsonl", [
        {"event": "flatten_sent", "ts_ms": (_DAY0 + 5000) * 1000, "client_order_index": "777", "side": "sell"},
    ])
    _append_jsonl(run_dir / "fills.jsonl", [{
        "ts_ms": (_DAY0 + 5000) * 1000, "trade_id": 1, "client_order_index": "777",
        "side": "sell", "price": 2000.0, "size": 0.01, "fee": 0.0, "label": "maker",
    }])
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "b")
    assert report["equivalence"]["fill_ratio"]["live_fills"] == base["equivalence"]["fill_ratio"]["live_fills"]


def test_late_live_start_starts_the_replay_there(tmp_path, monkeypatch):
    import soak_compare

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    _append_jsonl(run_dir / "lifecycle.jsonl", [{"event": "account_seeded", "ts_ms": (_DAY0 + 7200) * 1000}])
    starts = []
    orig = soak_compare._run_harness_replay

    def _spy(replay_data, cfg, funding=()):
        starts.append(replay_data.books[0].ts)
        return orig(replay_data, cfg, funding=funding)

    monkeypatch.setattr(soak_compare, "_run_harness_replay", _spy)
    soak_compare.compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "out")
    assert starts == [_DAY0 + 7200]


def test_both_quoting_figure_stops_at_the_earlier_stop_and_leaves_official_unchanged(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    base = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "a")
    stop = _DAY0 + 4 * 3600
    _write_jsonl(run_dir / "decisions.jsonl", [
        {"ts_ms": _DAY0 * 1000, "decision": "quote"},
        {"ts_ms": stop * 1000, "decision": "emergency_exit"},
    ])
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "b")

    assert report["equivalence"] == base["equivalence"]
    bq = report["both_quoting"]
    assert bq["windows"] == [{"utc_day": "2023-11-15", "start_ts": _DAY0, "end_ts": stop}]
    assert 0 < bq["fill_ratio"]["replay_fills"] < base["equivalence"]["fill_ratio"]["replay_fills"]
    assert bq["fill_ratio"]["live_fills"] == bq["fill_ratio"]["replay_fills"]
    assert "Both sides quoting" in (tmp_path / "b" / "report.md").read_text()


def test_duplicate_trade_ids_in_fills_log_count_once(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    base = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "a")
    rows = [json.loads(x) for x in (run_dir / "fills.jsonl").read_text().splitlines() if x.strip()]
    assert rows and all("trade_id" in r for r in rows)
    _append_jsonl(run_dir / "fills.jsonl", rows)
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "b")
    assert report["equivalence"]["fill_ratio"]["live_fills"] == base["equivalence"]["fill_ratio"]["live_fills"]


def test_resent_fill_records_are_counted_once(tmp_path):
    from soak_compare import compare_soak

    tape_dir, run_dir = _build_synthetic_soak(tmp_path)
    base = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "a")
    first = json.loads((run_dir / "fills.jsonl").read_text().splitlines()[0])
    # An account feed resend re-logs an old trade with a later receive time
    _append_jsonl(run_dir / "fills.jsonl", [{**first, "ts_ms": first["ts_ms"] + 3_600_000}])
    report = compare_soak(tape_dir=tape_dir, run_dir=run_dir, out_dir=tmp_path / "b")
    live_by_hour = lambda r: [h["live"]["fills"] for h in r["hourly"]]
    assert report["equivalence"]["fill_ratio"]["live_fills"] == base["equivalence"]["fill_ratio"]["live_fills"]
    assert live_by_hour(report) == live_by_hour(base)  # the first record's time is the real one
