import asyncio
import gzip
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import capture_hl_lob
from capture_hl_lob import _count_message, subscription_messages


def test_capture_subscribes_to_books_bbo_and_trades_for_each_coin():
    # l2Book alone is throttled to ~5.5 s by the venue; bbo is the block-cadence touch.
    assert subscription_messages(["VVV", "ENA"]) == [
        {"method": "subscribe", "subscription": {"type": channel, "coin": coin}}
        for coin in ("VVV", "ENA") for channel in ("l2Book", "bbo", "trades")
    ]


def test_capture_counts_bbo_messages_per_coin():
    counts = {"ENA": {"books": 0, "bbos": 0, "trades": 0}}
    _count_message(counts, {"channel": "bbo", "data": {"coin": "ENA", "time": 1, "bbo": [None, None]}})
    _count_message(counts, {"channel": "bbo", "data": {"coin": "XYZ", "time": 1, "bbo": [None, None]}})
    assert counts == {"ENA": {"books": 0, "bbos": 1, "trades": 0}}


def test_capture_duration_respects_planned_end_ts():
    assert capture_hl_lob._capture_duration(3600.0, None, 1000.0) == 3600.0
    assert capture_hl_lob._capture_duration(3600.0, 1200.0, 1000.0) == pytest.approx(200.0)
    assert capture_hl_lob._capture_duration(100.0, 1500.0, 1000.0) == pytest.approx(100.0)
    with pytest.raises(ValueError, match="planned_end_ts"):
        capture_hl_lob._capture_duration(3600.0, 999.0, 1000.0)


@pytest.mark.asyncio
async def test_capture_writes_gzipped_events_and_planned_end_summary(tmp_path):
    messages = [
        MagicMock(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps({"channel": "l2Book", "data": {"coin": "ETH", "time": 1, "levels": [[], []]}}),
        ),
        MagicMock(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps({"channel": "bbo", "data": {"coin": "ETH", "time": 2, "bbo": [None, None]}}),
        ),
        MagicMock(
            type=aiohttp.WSMsgType.TEXT,
            data=json.dumps({"channel": "trades", "data": [{"coin": "ETH", "px": "1500", "sz": "0.1"}]}),
        ),
    ]

    class _FakeWS:
        def __init__(self):
            self.sent = []
            self._idx = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send_json(self, payload):
            self.sent.append(payload)

        async def receive(self, timeout=None):
            if self._idx < len(messages):
                msg = messages[self._idx]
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
            return _FakeWS()

    out_dir = tmp_path / "hl_lob_test"
    with (
        patch.object(capture_hl_lob, "_disk_usage_pct", return_value=25.0),
        patch.object(capture_hl_lob.aiohttp, "ClientSession", _FakeSession),
    ):
        summary = await capture_hl_lob.capture(
            ["ETH"], duration=0.15, output_dir=out_dir, planned_end_ts=None
        )

    gz_path = out_dir / "events.jsonl.gz"
    assert gz_path.exists()
    assert not (out_dir / "events.jsonl").exists()
    lines = [json.loads(line) for line in gzip.open(gz_path, "rt").read().splitlines()]
    assert len(lines) == 3
    assert summary["passed"] is True
    assert summary["events_path"] == str(gz_path.resolve())
    assert summary["symbols"] == ["ETH"]
    assert "planned_end_ts" in summary
    assert json.loads((out_dir / "summary.json").read_text())["passed"] is True


def test_normalize_coin_preserves_lowercase_hip3_dex_prefix():
    assert capture_hl_lob._normalize_coin("eth") == "ETH"
    assert capture_hl_lob._normalize_coin("xyz:gold") == "xyz:GOLD"
    assert capture_hl_lob._normalize_coin("XYZ:Xyz100") == "xyz:XYZ100"
    assert subscription_messages(["ETH", "xyz:GOLD"])[-3:] == [
        {"method": "subscribe", "subscription": {"type": ch, "coin": "xyz:GOLD"}}
        for ch in ("l2Book", "bbo", "trades")
    ]
    counts = {"xyz:GOLD": {"books": 0, "bbos": 0, "trades": 0}}
    _count_message(counts, {"channel": "l2Book", "data": {"coin": "xyz:GOLD"}})
    _count_message(counts, {"channel": "bbo", "data": {"coin": "xyz:GOLD"}})
    _count_message(counts, {"channel": "trades", "data": [{"coin": "xyz:GOLD"}]})
    assert counts == {"xyz:GOLD": {"books": 1, "bbos": 1, "trades": 1}}


