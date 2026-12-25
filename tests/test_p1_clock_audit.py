"""Offline unit tests for scripts/p1_clock_audit.py."""

from __future__ import annotations

import gzip
import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import p1_clock_audit as audit


def _write_gz(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", compresslevel=1) as fh:
        for rec in records:
            fh.write(json.dumps(rec, separators=(",", ":")) + "\n")


def _write_multi_venue_fixture(
    tmp_path: Path,
    *,
    duration_s: int = 100,
    stale_channel_gap: tuple[int, int] | None = None,
    leader_rx_lag_ms: int = 40,
    lighter_rx_lag_ms: int = 120,
    hl_rx_lag_ms: int = 180,
) -> tuple[Path, Path, Path]:
    base_ms = 1_700_000_000_000
    ext_dir = tmp_path / "ext"
    lighter_dir = tmp_path / "lighter"
    hl_dir = tmp_path / "hl"

    ext_events = []
    lighter_events = []
    hl_events = []
    seq = 1
    for s in range(duration_s):
        t_ms = base_ms + s * 1000
        # External leaders (OKX bbo-tbt + Binance USDM bookTicker + Spot USDCUSDT)
        ext_events.append({
            "venue": "okx",
            "channel": "bbo-tbt",
            "symbol": "ETH",
            "venue_ts_ms": t_ms,
            "received_at_ms": t_ms + leader_rx_lag_ms,
            "received_mono_ns": s * 1_000_000_000,
            "decode_ready_mono_ns": s * 1_000_000_000 + 2_000_000,  # 2.0 ms
            "connection_id": 1,
            "exchange_seq": s,
            "local_seq": seq,
            "data": {"bids": [[2000.0, 5.0]], "asks": [[2000.5, 4.0]]},
        })
        seq += 1
        ext_events.append({
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": "ETH",
            "venue_ts_ms": t_ms,
            "received_at_ms": t_ms + leader_rx_lag_ms + 10,
            "received_mono_ns": s * 1_000_000_000 + 100_000,
            "decode_ready_mono_ns": s * 1_000_000_000 + 1_100_000,  # 1.0 ms
            "connection_id": 2,
            "exchange_seq": s,
            "local_seq": seq,
            "data": {"bids": [[2000.1, 3.0]], "asks": [[2000.4, 3.0]]},
        })
        seq += 1
        # Estimated venue_ts record must not corrupt rx_lag stats
        ext_events.append({
            "venue": "binance_spot",
            "channel": "bookTicker",
            "symbol": "USDCUSDT",
            "venue_ts_ms": t_ms + 50,
            "received_at_ms": t_ms + 50,
            "received_mono_ns": s * 1_000_000_000 + 200_000,
            "decode_ready_mono_ns": s * 1_000_000_000 + 700_000,  # 0.5 ms
            "connection_id": 3,
            "exchange_seq": s,
            "local_seq": seq,
            "data": {"bids": [[0.9999, 1e5]], "asks": [[1.0, 1e5]], "venue_ts_estimated": True},
        })
        seq += 1

        # Lighter l2Book
        lighter_events.append({
            "received_at_ms": t_ms + lighter_rx_lag_ms,
            "channel": "l2Book",
            "data": {
                "coin": "ETH",
                "time": t_ms,
                "levels": [[{"px": "2000.0", "sz": "2.0"}], [{"px": "2000.6", "sz": "2.0"}]],
            },
        })

        # HL bbo (1 s cadence) and l2Book (5 s cadence, within 10 s freshness)
        hl_skip = stale_channel_gap is not None and stale_channel_gap[0] <= s < stale_channel_gap[1]
        if not hl_skip:
            hl_events.append({
                "received_at_ms": t_ms + hl_rx_lag_ms,
                "channel": "bbo",
                "data": {
                    "coin": "ETH",
                    "time": t_ms,
                    "bbo": [{"px": "2000.0", "sz": "1.0"}, {"px": "2000.5", "sz": "1.0"}],
                },
            })
        if s % 5 == 0 and not hl_skip:
            hl_events.append({
                "received_at_ms": t_ms + hl_rx_lag_ms + 20,
                "channel": "l2Book",
                "data": {
                    "coin": "ETH",
                    "time": t_ms,
                    "levels": [[{"px": "2000.0", "sz": "1.0"}], [{"px": "2000.5", "sz": "1.0"}]],
                },
            })

    _write_gz(ext_dir / "events.jsonl.gz", ext_events)
    (ext_dir / "connections.jsonl").write_text(
        json.dumps({"event": "connect", "venue": "okx", "received_at_ms": base_ms}) + "\n"
        + json.dumps({"event": "disconnect", "venue": "okx", "received_at_ms": base_ms + 5000}) + "\n"
        + json.dumps({"event": "connect", "venue": "okx", "received_at_ms": base_ms + 5500}) + "\n"
        + json.dumps({"event": "gap", "venue": "binance_usdm", "received_at_ms": base_ms + 9000}) + "\n"
    )
    (ext_dir / "summary.json").write_text(json.dumps({
        "coins": ["ETH"],
        "duration_s": duration_s,
        "dropped_records": 2,
        "compressed_bytes": (ext_dir / "events.jsonl.gz").stat().st_size,
    }))

    _write_gz(lighter_dir / "events.jsonl.gz", lighter_events)
    (lighter_dir / "summary.json").write_text(json.dumps({
        "coins": ["ETH"],
        "duration_s": duration_s,
        "compressed_bytes": (lighter_dir / "events.jsonl.gz").stat().st_size,
    }))

    _write_gz(hl_dir / "events.jsonl.gz", hl_events)
    (hl_dir / "summary.json").write_text(json.dumps({
        "coins": ["ETH"],
        "duration_s": duration_s,
        "compressed_bytes": (hl_dir / "events.jsonl.gz").stat().st_size,
    }))
    return ext_dir, lighter_dir, hl_dir


def test_clock_audit_computes_latencies_differential_lag_and_passes_gate(tmp_path):
    ext_dir, lighter_dir, hl_dir = _write_multi_venue_fixture(
        tmp_path,
        duration_s=100,
        leader_rx_lag_ms=40,
        lighter_rx_lag_ms=120,
        hl_rx_lag_ms=180,
    )
    report = audit.analyze_segments(
        external_dir=ext_dir,
        lighter_dir=lighter_dir,
        hl_dir=hl_dir,
        coin="ETH",
    )

    ch = report["channels"]
    assert ch["okx:bbo-tbt"]["count"] == 100
    assert ch["okx:bbo-tbt"]["decode_latency_ms"]["p50"] == pytest.approx(2.0)
    assert ch["okx:bbo-tbt"]["rx_lag_ms"]["p50"] == pytest.approx(40.0)
    assert ch["okx:bbo-tbt"]["inter_arrival_ms"]["p50"] == pytest.approx(1000.0)

    assert ch["binance_usdm:bookTicker"]["decode_latency_ms"]["p50"] == pytest.approx(1.0)
    assert ch["binance_usdm:bookTicker"]["rx_lag_ms"]["p50"] == pytest.approx(50.0)

    # Estimated timestamps should be excluded from rx_lag_ms
    assert ch["binance_spot:bookTicker"]["rx_lag_ms"] is None
    assert ch["binance_spot:bookTicker"]["decode_latency_ms"]["p50"] == pytest.approx(0.5)

    assert ch["lighter:l2Book"]["count"] == 100
    assert ch["lighter:l2Book"]["rx_lag_ms"]["p50"] == pytest.approx(120.0)

    assert ch["hl:bbo"]["count"] == 100
    assert ch["hl:l2Book"]["count"] == 20
    assert ch["hl:bbo"]["rx_lag_ms"]["p50"] == pytest.approx(180.0)

    # Differential receipt lag: rx_leader - rx_target
    diff = report["differential_rx_lag_ms"]
    assert diff["okx->lighter"]["delta_rx_lag_ms"]["p50"] == pytest.approx(-80.0)
    assert diff["okx->lighter"]["raw_rx_diff_ms"]["p50"] == pytest.approx(-80.0)
    assert diff["binance_usdm->lighter"]["delta_rx_lag_ms"]["p50"] == pytest.approx(-70.0)
    assert diff["okx->hl"]["delta_rx_lag_ms"]["p50"] == pytest.approx(-140.0)
    assert diff["binance_usdm->hl"]["delta_rx_lag_ms"]["p50"] == pytest.approx(-130.0)

    # Jointly usable seconds gate (>= 99%)
    gate = report["data_gate"]
    assert gate["passes_data_gate"] is True
    assert gate["usable_pct"] >= 99.0

    # Operational telemetry and 3-coin budget projection
    ops = report["operations"]
    assert ops["reconnects"] == 1
    assert ops["gaps"] == 1
    assert ops["dropped_records"] == 2
    assert ops["compressed_bytes_per_day"] > 0
    assert ops["projected_3coin_bytes_per_day"] == pytest.approx(ops["compressed_bytes_per_day"] * 3.0)


def test_clock_audit_fails_data_gate_on_stale_channel(tmp_path):
    ext_dir, lighter_dir, hl_dir = _write_multi_venue_fixture(
        tmp_path,
        duration_s=100,
        stale_channel_gap=(20, 40),  # 20 s outage in HL bbo & l2Book -> well below 99%
    )
    report = audit.analyze_segments(
        external_dir=ext_dir,
        lighter_dir=lighter_dir,
        hl_dir=hl_dir,
        coin="ETH",
    )

    gate = report["data_gate"]
    assert gate["passes_data_gate"] is False
    assert gate["usable_pct"] < 90.0
    assert gate["per_channel_usable_pct"]["hl:bbo"] < 90.0
    assert gate["per_channel_usable_pct"]["okx:bbo-tbt"] >= 99.0


def test_clock_audit_cli_writes_json_report(tmp_path):
    ext_dir, lighter_dir, hl_dir = _write_multi_venue_fixture(tmp_path, duration_s=20)
    out_json = tmp_path / "report.json"
    rc = audit.main([
        "--external-dir", str(ext_dir),
        "--lighter-dir", str(lighter_dir),
        "--hl-dir", str(hl_dir),
        "--coin", "ETH",
        "--output", str(out_json),
    ])
    assert rc == 0
    loaded = json.loads(out_json.read_text())
    assert loaded["coin"] == "ETH"
    assert "channels" in loaded
    assert "differential_rx_lag_ms" in loaded
    assert "data_gate" in loaded
    assert "operations" in loaded


def test_clock_audit_distinct_urls_same_venue_not_counted_as_reconnect(tmp_path):
    ext_dir, _, _ = _write_multi_venue_fixture(tmp_path, duration_s=20)
    base_ms = 1_700_000_000_000
    (ext_dir / "connections.jsonl").write_text(
        json.dumps({"event": "connect", "venue": "binance_usdm", "url": "wss://fstream.binance.com/public/stream", "received_at_ms": base_ms}) + "\n"
        + json.dumps({"event": "connect", "venue": "binance_usdm", "url": "wss://fstream.binance.com/market/stream", "received_at_ms": base_ms + 5}) + "\n"
        + json.dumps({"event": "disconnect", "venue": "binance_usdm", "url": "wss://fstream.binance.com/public/stream", "received_at_ms": base_ms + 5000}) + "\n"
        + json.dumps({"event": "connect", "venue": "binance_usdm", "url": "wss://fstream.binance.com/public/stream", "received_at_ms": base_ms + 5500}) + "\n"
    )
    report = audit.analyze_segments(external_dir=ext_dir, coin="ETH")
    # Two initial connects on different URLs = 0 reconnects; 1 subsequent connect on /public/stream = 1 reconnect
    assert report["operations"]["reconnects"] == 1


def test_clock_audit_uses_actual_elapsed_for_early_stopped_segment(tmp_path):
    _, lighter_dir, _ = _write_multi_venue_fixture(tmp_path, duration_s=20)
    comp_bytes = (lighter_dir / "events.jsonl.gz").stat().st_size
    # Planned duration_s = 36000, actual elapsed = 18000 (stopped early at half)
    (lighter_dir / "summary.json").write_text(json.dumps({
        "symbols": ["ETH"],
        "duration_s": 36000.0,
        "started_at_ms": 1_700_000_000_000,
        "finished_at_ms": 1_700_018_000_000,
        "compressed_bytes": comp_bytes,
    }))
    report = audit.analyze_segments(lighter_dir=lighter_dir, coin="ETH")
    src = report["operations"]["sources"][0]
    assert src["duration_s"] == pytest.approx(18000.0)
    assert src["compressed_bytes_per_day"] == pytest.approx(comp_bytes * (86400.0 / 18000.0))


def test_clock_audit_overlap_only_restricts_window_to_shared_span(tmp_path):
    ext_dir, lighter_dir, _ = _write_multi_venue_fixture(tmp_path, duration_s=100)
    # Trim lighter events to [20s, 70s) only, while external spans [0s, 100s)
    base_ms = 1_700_000_000_000
    trimmed = []
    with gzip.open(lighter_dir / "events.jsonl.gz", "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            if base_ms + 20_000 <= rec["received_at_ms"] < base_ms + 70_000:
                trimmed.append(rec)
    _write_gz(lighter_dir / "events.jsonl.gz", trimmed)

    # Without overlap_only: union is ~100 s -> lighter usable ~50% -> fails gate
    full_report = audit.analyze_segments(external_dir=ext_dir, lighter_dir=lighter_dir, coin="ETH")
    assert full_report["data_gate"]["passes_data_gate"] is False

    # With overlap_only: intersection is ~50 s -> both channels ~100% -> passes gate
    ov_report = audit.analyze_segments(
        external_dir=ext_dir,
        lighter_dir=lighter_dir,
        hl_dir=None,
        coin="ETH",
        overlap_only=True,
    )
    assert ov_report["data_gate"]["passes_data_gate"] is True
    assert 45 <= ov_report["data_gate"]["total_seconds"] <= 55


def test_clock_audit_fast_l2book_passes_and_legacy_fails_10s_gate(tmp_path):
    base_ms = 1_700_000_000_000
    duration_ms = 100_000

    def _make_hl_dir(name: str, l2_interval_ms: int) -> Path:
        d = tmp_path / name
        events = []
        for t in range(0, duration_ms, 200):
            events.append({
                "received_at_ms": base_ms + t + 50,
                "channel": "bbo",
                "data": {
                    "coin": "ETH",
                    "time": base_ms + t,
                    "bbo": [{"px": "2000.0", "sz": "1.0"}, {"px": "2000.5", "sz": "1.0"}],
                },
            })
        for t in range(0, duration_ms, l2_interval_ms):
            events.append({
                "received_at_ms": base_ms + t + 60,
                "channel": "l2Book",
                "data": {
                    "coin": "ETH",
                    "time": base_ms + t,
                    "levels": [[{"px": "2000.0", "sz": "1.0"}], [{"px": "2000.5", "sz": "1.0"}]],
                },
            })
        events.sort(key=lambda r: r["received_at_ms"])
        _write_gz(d / "events.jsonl.gz", events)
        (d / "summary.json").write_text(json.dumps({
            "coins": ["ETH"],
            "duration_s": duration_ms / 1000.0,
            "compressed_bytes": (d / "events.jsonl.gz").stat().st_size,
        }))
        return d

    fast_dir = _make_hl_dir("hl_fast", 540)
    legacy_dir = _make_hl_dir("hl_legacy", 18_300)

    fast_report = audit.analyze_segments(hl_dir=fast_dir, coin="ETH")
    assert fast_report["data_gate"]["passes_data_gate"] is True
    assert fast_report["data_gate"]["per_channel_usable_pct"]["hl:l2Book"] == pytest.approx(100.0)

    legacy_report = audit.analyze_segments(hl_dir=legacy_dir, coin="ETH")
    assert legacy_report["data_gate"]["passes_data_gate"] is False
    assert legacy_report["data_gate"]["per_channel_usable_pct"]["hl:l2Book"] < 70.0

    # Raising --hl-book-fresh-s above ~18.3 s allows legacy captures to pass via CLI
    out_json = tmp_path / "legacy_relaxed.json"
    rc = audit.main([
        "--hl-dir", str(legacy_dir),
        "--coin", "ETH",
        "--hl-book-fresh-s", "20.0",
        "--output", str(out_json),
    ])
    assert rc == 0
    relaxed = json.loads(out_json.read_text())
    assert relaxed["data_gate"]["required_freshness_s"]["hl:l2Book"] == pytest.approx(20.0)
    assert relaxed["data_gate"]["passes_data_gate"] is True


def test_clock_audit_stitches_multiple_external_segments_and_day_discovery(tmp_path):
    ext_dir, lighter_dir, hl_dir = _write_multi_venue_fixture(tmp_path, duration_s=100)
    base_ms = 1_700_000_000_000

    # Split the single external segment into two consecutive 50 s segments inside archive layout.
    archive = tmp_path / "archive"
    ext_seg1 = archive / "external_leaders" / "ext_leaders_20261224T000000"
    ext_seg2 = archive / "external_leaders" / "ext_leaders_20261224T120000"
    l_seg = archive / "lighter_lob" / "lighter_lob_20261224T000000"
    h_seg = archive / "hl_lob" / "hl_lob_20261224T000000"

    seg1_recs, seg2_recs = [], []
    with gzip.open(ext_dir / "events.jsonl.gz", "rt") as fh:
        for line in fh:
            rec = json.loads(line)
            if rec["received_at_ms"] < base_ms + 50_000:
                seg1_recs.append(rec)
            else:
                seg2_recs.append(rec)
    _write_gz(ext_seg1 / "events.jsonl.gz", seg1_recs)
    _write_gz(ext_seg2 / "events.jsonl.gz", seg2_recs)
    (ext_seg1 / "summary.json").write_text(json.dumps({
        "coins": ["ETH", "ENA", "SUI", "AAVE"],
        "duration_s": 50.0,
        "compressed_bytes": (ext_seg1 / "events.jsonl.gz").stat().st_size,
    }))
    (ext_seg2 / "summary.json").write_text(json.dumps({
        "coins": ["ETH", "ENA", "SUI", "AAVE"],
        "duration_s": 50.0,
        "compressed_bytes": (ext_seg2 / "events.jsonl.gz").stat().st_size,
    }))

    l_seg.mkdir(parents=True)
    h_seg.mkdir(parents=True)
    (l_seg / "events.jsonl.gz").write_bytes((lighter_dir / "events.jsonl.gz").read_bytes())
    (l_seg / "summary.json").write_text((lighter_dir / "summary.json").read_text())
    (h_seg / "events.jsonl.gz").write_bytes((hl_dir / "events.jsonl.gz").read_bytes())
    (h_seg / "summary.json").write_text((hl_dir / "summary.json").read_text())

    # 1. Explicit multi-dir call via analyze_segments(external_dirs=[...])
    report = audit.analyze_segments(
        external_dirs=[ext_seg1, ext_seg2],
        lighter_dirs=[l_seg],
        hl_dirs=[h_seg],
        coin="ETH",
        panel_coins=4,
    )
    assert report["channels"]["okx:bbo-tbt"]["count"] == 100
    assert report["data_gate"]["passes_data_gate"] is True
    assert report["data_gate"]["usable_pct"] >= 99.0
    # Combined external daily bytes rate must pool (bytes1+bytes2) / (50+50), not double-count!
    ext_bytes = (ext_seg1 / "events.jsonl.gz").stat().st_size + (ext_seg2 / "events.jsonl.gz").stat().st_size
    ext_sources = [s for s in report["operations"]["sources"] if s["label"] == "external"]
    assert len(ext_sources) == 1
    assert ext_sources[0]["duration_s"] == pytest.approx(100.0)
    assert ext_sources[0]["compressed_bytes_per_day"] == pytest.approx(ext_bytes * (86400.0 / 100.0))

    # 2. CLI auto-discovery with --archive-root and --day
    out_json = tmp_path / "day_audit.json"
    rc = audit.main([
        "--archive-root", str(archive),
        "--day", "2026-12-24",
        "--coin", "ETH",
        "--panel-coins", "4",
        "--output", str(out_json),
    ])
    assert rc == 0
    cli_report = json.loads(out_json.read_text())
    assert cli_report["channels"]["okx:bbo-tbt"]["count"] == 100
    assert cli_report["data_gate"]["passes_data_gate"] is True


def test_clock_audit_change_only_midcap_liveness_passes_when_book_heartbeat_fresh(tmp_path):
    """Quiet change-only hl:bbo (>2s) and okx:bbo-tbt (>2s, <=5s) pass when hl:l2Book/okx:books5 stay live,
    while a genuine joint outage still fails the data gate."""
    base_ms = 1_700_000_000_000
    ext_dir = tmp_path / "ext"
    hl_dir = tmp_path / "hl"
    ext_events = []
    hl_events = []
    for s in range(100):
        t_ms = base_ms + s * 1000
        # Binance always 1s
        ext_events.append({
            "venue": "binance_usdm",
            "channel": "bookTicker",
            "symbol": "AAVE",
            "venue_ts_ms": t_ms,
            "received_at_ms": t_ms + 30,
            "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
        })
        # OKX bbo-tbt changes every 4s (quiet mid-cap), okx:books5 ticks every 1s
        if s % 4 == 0:
            ext_events.append({
                "venue": "okx",
                "channel": "bbo-tbt",
                "symbol": "AAVE",
                "venue_ts_ms": t_ms,
                "received_at_ms": t_ms + 30,
                "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
            })
        ext_events.append({
            "venue": "okx",
            "channel": "books5",
            "symbol": "AAVE",
            "venue_ts_ms": t_ms,
            "received_at_ms": t_ms + 35,
            "data": {"bids": [[100.0, 5.0]], "asks": [[100.1, 5.0]]},
        })
        # HL bbo changes only every 5s (quiet mid-cap), while hl:l2Book heartbeats every 1s
        if s % 5 == 0:
            hl_events.append({
                "received_at_ms": t_ms + 150,
                "channel": "bbo",
                "data": {
                    "coin": "AAVE",
                    "time": t_ms,
                    "bbo": [{"px": "100.0", "sz": "2.0"}, {"px": "100.1", "sz": "2.0"}],
                },
            })
        hl_events.append({
            "received_at_ms": t_ms + 160,
            "channel": "l2Book",
            "data": {
                "coin": "AAVE",
                "time": t_ms,
                "levels": [[{"px": "100.0", "sz": "2.0"}], [{"px": "100.1", "sz": "2.0"}]],
            },
        })

    _write_gz(ext_dir / "events.jsonl.gz", ext_events)
    (ext_dir / "summary.json").write_text(json.dumps({"coins": ["AAVE"], "duration_s": 100}))
    _write_gz(hl_dir / "events.jsonl.gz", hl_events)
    (hl_dir / "summary.json").write_text(json.dumps({"coins": ["AAVE"], "duration_s": 100}))

    report = audit.analyze_segments(
        external_dir=ext_dir,
        hl_dir=hl_dir,
        coin="AAVE",
        l1_fresh_s=2.0,
        target_book_fresh_s=5.0,
        hl_book_fresh_s=25.0,
    )
    gate = report["data_gate"]
    assert gate["passes_data_gate"] is True
    assert gate["usable_pct"] >= 99.0
    # Raw change-only hl:bbo cadence is still transparently reported (< 70%)
    assert gate["per_channel_usable_pct"]["hl:bbo"] < 70.0
    assert gate["per_channel_usable_pct"]["hl:bbo_liveness"] >= 99.0
    assert gate["per_channel_usable_pct"]["okx:liveness"] >= 99.0
