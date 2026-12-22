"""TDD tests for P1/P2-T2 HL & Lighter capture hardening.

Covers:
- HL monotonic timestamps, connection_id, local_seq, connections.jsonl, gap stats
- HL 80% disk circuit breaker (startup & clean shutdown)
- Lighter per-symbol deep book depth (e.g. ETH=100, ENA=20), monotonic timestamps, local_seq
- Lighter 80% disk circuit breaker (startup & clean shutdown)
- lighter-capture.service MemoryHigh/MemoryMax & run_lighter_daily_capture.sh wiring
"""

from __future__ import annotations

import asyncio
import gzip
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import capture_hl_lob
import capture_lighter_lob


def _hl_text_msg(payload: dict) -> MagicMock:
    return MagicMock(type=aiohttp.WSMsgType.TEXT, data=json.dumps(payload))


def _lighter_book_msg(
    market_id: int,
    n_levels: int,
    *,
    kind: str = "subscribed",
    nonce: int = 1,
    begin_nonce: int = 0,
    ts_us: int = 1790608177458063,
) -> dict:
    bids = [{"price": f"{1000.0 - i * 0.1:.2f}", "size": "1.0"} for i in range(n_levels)]
    asks = [{"price": f"{1001.0 + i * 0.1:.2f}", "size": "1.0"} for i in range(n_levels)]
    return {
        "type": f"{kind}/order_book",
        "channel": f"order_book:{market_id}",
        "last_updated_at": ts_us,
        "offset": nonce,
        "order_book": {
            "nonce": nonce,
            "begin_nonce": begin_nonce,
            "bids": bids,
            "asks": asks,
        },
    }


def _lighter_trade_msg(market_id: int, trade_id: int, px: str = "1000.5") -> dict:
    return {
        "type": "update/trade",
        "channel": f"trade:{market_id}",
        "trades": [
            {
                "trade_id": trade_id,
                "market_id": market_id,
                "size": "0.1",
                "price": px,
                "timestamp": 1790608177458,
                "is_maker_ask": True,
            }
        ],
    }


@pytest.mark.asyncio
async def test_hl_capture_records_monotonic_ts_seq_and_reconnect_gap(tmp_path):
    """HL emits monotonic timestamps, connection_id, local_seq and logs reconnect gap."""
    session_batches = [
        [
            _hl_text_msg({"channel": "l2Book", "data": {"coin": "ETH", "time": 1, "levels": [[], []]}}),
            _hl_text_msg({"channel": "bbo", "data": {"coin": "ETH", "time": 2, "bbo": [None, None]}}),
            MagicMock(type=aiohttp.WSMsgType.CLOSE, data=1000, extra="test drop"),
        ],
        [
            _hl_text_msg({"channel": "trades", "data": [{"coin": "ETH", "px": "1500", "sz": "0.1"}]}),
        ],
    ]
    connect_calls = 0

    class _FakeWS:
        def __init__(self, batch):
            self._batch = list(batch)
            self._idx = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send_json(self, payload):
            pass

        async def receive(self, timeout=None):
            if self._idx < len(self._batch):
                msg = self._batch[self._idx]
                self._idx += 1
                return msg
            await asyncio.sleep(0.05)
            raise asyncio.TimeoutError()

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def ws_connect(self, *args, **kwargs):
            nonlocal connect_calls
            idx = min(connect_calls, len(session_batches) - 1)
            connect_calls += 1
            return _FakeWS(session_batches[idx])

    out_dir = tmp_path / "hl_reconnect"
    with (
        patch.object(capture_hl_lob, "_disk_usage_pct", return_value=25.0),
        patch.object(capture_hl_lob.aiohttp, "ClientSession", _FakeSession),
    ):
        summary = await capture_hl_lob.capture(
            ["ETH"], duration=1.4, output_dir=out_dir, max_disk_pct=80.0
        )

    assert connect_calls >= 2
    assert summary["passed"] is True
    assert summary["connections"] >= 2
    assert summary["reconnects"] >= 1
    assert summary["stopped_by_disk_breaker"] is False
    assert summary["disk_usage_pct"] == pytest.approx(25.0)
    assert summary["unrecovered_gaps"] == 0
    assert summary["max_gap_ms"] >= 0
    assert len(summary["gaps"]) >= 1

    events_path = out_dir / "events.jsonl.gz"
    records = [json.loads(line) for line in gzip.open(events_path, "rt").read().splitlines()]
    assert len(records) == 3

    seqs = [r["local_seq"] for r in records]
    assert seqs == [1, 2, 3]
    for rec in records:
        assert isinstance(rec["received_at_ms"], int)
        assert isinstance(rec["received_mono_ns"], int)
        assert isinstance(rec["decode_ready_mono_ns"], int)
        assert rec["decode_ready_mono_ns"] >= rec["received_mono_ns"]
        assert isinstance(rec["connection_id"], int)
    assert [r["connection_id"] for r in records] == [1, 1, 2]

    conn_path = out_dir / "connections.jsonl"
    assert conn_path.exists()
    assert summary["connections_path"] == str(conn_path.resolve())
    conn_events = [json.loads(line) for line in conn_path.read_text().splitlines()]
    event_types = [e["event"] for e in conn_events]
    assert "connect" in event_types
    assert "disconnect" in event_types
    assert "gap" in event_types
    for ev in conn_events:
        assert isinstance(ev["ts_ms"], int)
        assert isinstance(ev["mono_ns"], int)
        assert isinstance(ev["connection_id"], int)
    gap_events = [e for e in conn_events if e["event"] == "gap"]
    assert gap_events[0]["recovered"] is True
    assert gap_events[0]["gap_ms"] >= 0


@pytest.mark.asyncio
async def test_hl_capture_halts_cleanly_on_disk_breaker(tmp_path):
    """HL halts before connecting when disk usage >= max_disk_pct."""
    ws_called = False

    class _ExplodingSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def ws_connect(self, *args, **kwargs):
            nonlocal ws_called
            ws_called = True
            raise AssertionError("ws_connect must not be called when disk breaker trips")

    out_dir = tmp_path / "hl_disk_full"
    with (
        patch.object(capture_hl_lob, "_disk_usage_pct", return_value=82.5),
        patch.object(capture_hl_lob.aiohttp, "ClientSession", _ExplodingSession),
    ):
        summary = await capture_hl_lob.capture(
            ["ETH"], duration=10.0, output_dir=out_dir, max_disk_pct=80.0
        )

    assert ws_called is False
    assert summary["stopped_by_disk_breaker"] is True
    assert summary["disk_usage_pct"] == pytest.approx(82.5)
    assert summary["passed"] is False

    # Valid closed gzip stream and summary.json on disk.
    with gzip.open(out_dir / "events.jsonl.gz", "rt") as stream:
        assert stream.read() == ""
    saved = json.loads((out_dir / "summary.json").read_text())
    assert saved["stopped_by_disk_breaker"] is True
    assert saved["passed"] is False

    conn_events = [json.loads(line) for line in (out_dir / "connections.jsonl").read_text().splitlines()]
    breaker_events = [e for e in conn_events if e["event"] == "disk_breaker"]
    assert len(breaker_events) == 1
    assert breaker_events[0]["disk_usage_pct"] == pytest.approx(82.5)
    assert breaker_events[0]["max_disk_pct"] == pytest.approx(80.0)
    assert isinstance(breaker_events[0]["ts_ms"], int)
    assert isinstance(breaker_events[0]["mono_ns"], int)


def test_hl_disk_usage_pct_range_validation(tmp_path):
    with pytest.raises(ValueError, match="max_disk_pct"):
        asyncio.run(capture_hl_lob.capture(["ETH"], 1.0, tmp_path / "bad0", max_disk_pct=0.0))
    with pytest.raises(ValueError, match="max_disk_pct"):
        asyncio.run(capture_hl_lob.capture(["ETH"], 1.0, tmp_path / "bad101", max_disk_pct=101.0))


@pytest.mark.asyncio
async def test_lighter_capture_per_symbol_deep_depth_and_monotonic_ts(tmp_path):
    """Lighter emits 100 levels for ETH, 20 levels for ENA, plus monotonic ts & local_seq."""
    # ETH market_id=0 (120 levels available -> capped to 100), ENA market_id=29 (120 -> capped to 20).
    batches_by_market = {
        0: [
            _lighter_book_msg(0, 120, nonce=10),
            _lighter_trade_msg(0, 5001, px="2000.1"),
        ],
        29: [
            _lighter_book_msg(29, 120, nonce=20),
            _lighter_trade_msg(29, 6001, px="0.50"),
        ],
    }

    class _FakeWS:
        def __init__(self):
            self._queue: list[MagicMock] = []
            self.close_code = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send_str(self, raw: str):
            sub = json.loads(raw)
            if sub.get("type") == "subscribe":
                kind, mid_str = sub["channel"].split("/", 1)
                mid = int(mid_str)
                for msg in batches_by_market.get(mid, []):
                    if msg["channel"].startswith(f"{kind}:"):
                        self._queue.append(
                            MagicMock(type=aiohttp.WSMsgType.TEXT, data=json.dumps(msg))
                        )

        async def pong(self, data=b""):
            pass

        async def ping(self, data=b""):
            pass

        async def receive(self, timeout=None):
            if self._queue:
                return self._queue.pop(0)
            await asyncio.sleep(0.05)
            raise asyncio.TimeoutError()

        def exception(self):
            return None

    class _FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def ws_connect(self, *args, **kwargs):
            return _FakeWS()

    out_dir = tmp_path / "lighter_depth"
    with (
        patch.object(capture_lighter_lob, "_disk_usage_pct", return_value=30.0),
        patch.object(capture_lighter_lob.aiohttp, "ClientSession", _FakeSession),
    ):
        summary = await capture_lighter_lob.capture(
            {"ETH": 0, "ENA": 29},
            duration=0.4,
            output_dir=out_dir,
            sockets_per_market=1,
            book_depth=20,
            symbol_book_depths={"ETH": 100},
            max_disk_pct=80.0,
        )

    assert summary["passed"] is True
    assert summary["stopped_by_disk_breaker"] is False
    assert summary["disk_usage_pct"] == pytest.approx(30.0)
    assert summary["symbol_book_depths"] == {"ETH": 100, "ENA": 20}

    records = [
        json.loads(line)
        for line in gzip.open(out_dir / "events.jsonl.gz", "rt").read().splitlines()
    ]
    eth_books = [r for r in records if r["channel"] == "l2Book" and r["data"]["coin"] == "ETH"]
    ena_books = [r for r in records if r["channel"] == "l2Book" and r["data"]["coin"] == "ENA"]
    assert len(eth_books) == 1
    assert len(ena_books) == 1
    assert len(eth_books[0]["data"]["levels"][0]) == 100
    assert len(eth_books[0]["data"]["levels"][1]) == 100
    assert len(ena_books[0]["data"]["levels"][0]) == 20
    assert len(ena_books[0]["data"]["levels"][1]) == 20

    seqs = [r["local_seq"] for r in records]
    assert seqs == list(range(1, len(records) + 1))
    for rec in records:
        assert isinstance(rec["received_at_ms"], int)
        assert isinstance(rec["received_mono_ns"], int)
        assert isinstance(rec["decode_ready_mono_ns"], int)
        assert rec["decode_ready_mono_ns"] >= rec["received_mono_ns"]
        assert isinstance(rec["connection_id"], int)


@pytest.mark.asyncio
async def test_lighter_capture_halts_cleanly_on_disk_breaker(tmp_path):
    """Lighter halts before connecting when disk usage >= max_disk_pct."""
    ws_called = False

    class _ExplodingSession:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def ws_connect(self, *args, **kwargs):
            nonlocal ws_called
            ws_called = True
            raise AssertionError("ws_connect must not be called when disk breaker trips")

    out_dir = tmp_path / "lighter_disk_full"
    with (
        patch.object(capture_lighter_lob, "_disk_usage_pct", return_value=81.0),
        patch.object(capture_lighter_lob.aiohttp, "ClientSession", _ExplodingSession),
    ):
        summary = await capture_lighter_lob.capture(
            {"ETH": 0},
            duration=10.0,
            output_dir=out_dir,
            max_disk_pct=80.0,
        )

    assert ws_called is False
    assert summary["stopped_by_disk_breaker"] is True
    assert summary["disk_usage_pct"] == pytest.approx(81.0)
    assert summary["passed"] is False

    with gzip.open(out_dir / "events.jsonl.gz", "rt") as stream:
        assert stream.read() == ""
    saved = json.loads((out_dir / "summary.json").read_text())
    assert saved["stopped_by_disk_breaker"] is True
    assert saved["passed"] is False

    conn_events = [json.loads(line) for line in (out_dir / "connections.jsonl").read_text().splitlines()]
    breaker_events = [e for e in conn_events if e["event"] == "disk_breaker"]
    assert len(breaker_events) == 1
    assert breaker_events[0]["disk_usage_pct"] == pytest.approx(81.0)
    assert breaker_events[0]["max_disk_pct"] == pytest.approx(80.0)


def test_lighter_systemd_service_memory_limits_and_runner_script():
    service_text = (REPO_ROOT / "scripts" / "lighter-capture.service").read_text()
    assert "MemoryHigh=512M" in service_text
    assert "MemoryMax=768M" in service_text

    runner_path = REPO_ROOT / "scripts" / "run_lighter_daily_capture.sh"
    res = subprocess.run(["bash", "-n", str(runner_path)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr

    runner_text = runner_path.read_text()
    assert "LIGHTER_DEEP_SYMBOLS" in runner_text
    assert "LIGHTER_DEEP_BOOK_DEPTH" in runner_text
    assert "LIGHTER_MAX_DISK_PCT" in runner_text
    assert "--deep-symbols" in runner_text
    assert "--deep-book-depth" in runner_text
    assert "--max-disk-pct" in runner_text
    assert 'LIGHTER_DEEP_SYMBOLS:-ETH' in runner_text
