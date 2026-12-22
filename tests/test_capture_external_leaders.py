"""Offline unit tests for scripts/capture_external_leaders.py, runner, systemd unit, and offload."""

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
sys.path.insert(0, str(SCRIPTS_DIR))

import capture_external_leaders as cel


class TestOkxParsing:
    def test_subscription_message_uses_distinct_bbo_tbt_books5_trades(self):
        msg = cel.okx_subscription_message(["ETH", "BTC"])
        assert msg["op"] == "subscribe"
        expected = [
            {"channel": ch, "instId": f"{coin}-USDT-SWAP"}
            for coin in ("ETH", "BTC")
            for ch in ("bbo-tbt", "books5", "trades")
        ]
        assert msg["args"] == expected

    def test_bbo_tbt_and_books5_stay_distinct_channels(self):
        bbo_raw = {
            "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"},
            "data": [
                {
                    "asks": [["2001.5", "10", "0", "2"]],
                    "bids": [["2001.0", "12", "0", "3"]],
                    "ts": "1700000000100",
                    "seqId": 101,
                }
            ],
        }
        books5_raw = {
            "arg": {"channel": "books5", "instId": "ETH-USDT-SWAP"},
            "data": [
                {
                    "asks": [["2001.5", "10", "0", "2"], ["2002.0", "20", "0", "4"]],
                    "bids": [["2001.0", "12", "0", "3"], ["2000.5", "15", "0", "1"]],
                    "ts": "1700000000200",
                    "seqId": 102,
                }
            ],
        }

        bbo_recs = cel.parse_okx_message(bbo_raw, received_at_ms=1700000000115, received_mono_ns=1000, connection_id=1)
        b5_recs = cel.parse_okx_message(books5_raw, received_at_ms=1700000000215, received_mono_ns=2000, connection_id=1)

        assert len(bbo_recs) == 1
        assert len(b5_recs) == 1
        bbo, b5 = bbo_recs[0], b5_recs[0]
        assert bbo["venue"] == "okx"
        assert bbo["channel"] == "bbo-tbt"
        assert bbo["symbol"] == "ETH"
        assert bbo["venue_ts_ms"] == 1700000000100
        assert bbo["exchange_seq"] == 101
        assert bbo["data"]["bids"] == [[2001.0, 12.0]]
        assert bbo["data"]["asks"] == [[2001.5, 10.0]]
        assert bbo["decode_ready_mono_ns"] >= bbo["received_mono_ns"]

        assert b5["venue"] == "okx"
        assert b5["channel"] == "books5"
        assert b5["symbol"] == "ETH"
        assert b5["venue_ts_ms"] == 1700000000200
        assert b5["exchange_seq"] == 102
        assert len(b5["data"]["bids"]) == 2
        assert len(b5["data"]["asks"]) == 2

    def test_trades_parsing_preserves_aggressor_side_and_seq(self):
        raw = {
            "arg": {"channel": "trades", "instId": "SOL-USDT-SWAP"},
            "data": [
                {
                    "instId": "SOL-USDT-SWAP",
                    "tradeId": "98765",
                    "px": "150.25",
                    "sz": "3.5",
                    "side": "sell",
                    "ts": "1700000000300",
                    "count": "2",
                },
                {
                    "instId": "SOL-USDT-SWAP",
                    "tradeId": "98766",
                    "px": "150.30",
                    "sz": "1.0",
                    "side": "buy",
                    "ts": "1700000000310",
                    "count": "1",
                },
            ],
        }
        recs = cel.parse_okx_message(raw, received_at_ms=1700000000320, received_mono_ns=5000, connection_id=2)
        assert len(recs) == 2
        assert recs[0]["channel"] == "trades"
        assert recs[0]["symbol"] == "SOL"
        assert recs[0]["exchange_seq"] == "98765"
        assert recs[0]["data"]["aggressor_side"] == "sell"
        assert recs[0]["data"]["side"] == "A"
        assert recs[0]["data"]["px"] == pytest.approx(150.25)
        assert recs[0]["data"]["sz"] == pytest.approx(3.5)

        assert recs[1]["exchange_seq"] == "98766"
        assert recs[1]["data"]["aggressor_side"] == "buy"
        assert recs[1]["data"]["side"] == "B"

    def test_parse_okx_instruments_extracts_ctval_and_filters_coins(self):
        payload = {
            "code": "0",
            "data": [
                {
                    "instId": "ETH-USDT-SWAP",
                    "ctVal": "0.1",
                    "ctMult": "1",
                    "tickSz": "0.01",
                    "lotSz": "0.01",
                    "minSz": "0.01",
                    "ctValCcy": "ETH",
                    "settleCcy": "USDT",
                },
                {
                    "instId": "DOGE-USDT-SWAP",
                    "ctVal": "1000",
                    "ctMult": "1",
                    "tickSz": "0.00001",
                    "lotSz": "1",
                    "minSz": "1",
                },
            ],
        }
        parsed = cel.parse_okx_instruments(payload, ["ETH"])
        assert list(parsed.keys()) == ["ETH-USDT-SWAP"]
        eth = parsed["ETH-USDT-SWAP"]
        assert eth["ctVal"] == "0.1"
        assert eth["ctMult"] == "1"
        assert eth["tickSz"] == "0.01"
        assert eth["lotSz"] == "0.01"
        assert eth["minSz"] == "0.01"

    def test_ignores_subscribe_ack(self):
        ack = {"event": "subscribe", "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"}}
        assert cel.parse_okx_message(ack, received_at_ms=1000, received_mono_ns=10, connection_id=1) == []


class TestBinanceParsing:
    def test_usdm_public_and_market_stream_urls_split_agg_trade(self):
        public_url = cel.binance_usdm_public_stream_url(["ETH", "BTC"])
        market_url = cel.binance_usdm_market_stream_url(["ETH", "BTC"])
        assert public_url.startswith("wss://fstream.binance.com/public/stream?streams=")
        assert market_url.startswith("wss://fstream.binance.com/market/stream?streams=")
        for stream in (
            "ethusdt@bookTicker",
            "ethusdt@depth5@100ms",
            "btcusdt@bookTicker",
            "btcusdt@depth5@100ms",
        ):
            assert stream in public_url
            assert stream not in market_url
        for stream in ("ethusdt@aggTrade", "btcusdt@aggTrade"):
            assert stream in market_url
            assert stream not in public_url

    def test_usdm_book_ticker_parsing(self):
        raw = {
            "stream": "ethusdt@bookTicker",
            "data": {
                "e": "bookTicker",
                "u": 400900217,
                "E": 1700000000105,
                "T": 1700000000100,
                "s": "ETHUSDT",
                "b": "2001.10",
                "B": "5.2",
                "a": "2001.20",
                "A": "3.8",
            },
        }
        recs = cel.parse_binance_usdm_message(raw, received_at_ms=1700000000120, received_mono_ns=3000, connection_id=3)
        assert len(recs) == 1
        rec = recs[0]
        assert rec["venue"] == "binance_usdm"
        assert rec["channel"] == "bookTicker"
        assert rec["symbol"] == "ETH"
        assert rec["venue_ts_ms"] == 1700000000100
        assert rec["exchange_seq"] == 400900217
        assert rec["data"]["bids"] == [[2001.10, 5.2]]
        assert rec["data"]["asks"] == [[2001.20, 3.8]]

    def test_usdm_depth5_parsing(self):
        raw = {
            "stream": "ethusdt@depth5@100ms",
            "data": {
                "e": "depthUpdate",
                "E": 1700000000205,
                "T": 1700000000200,
                "s": "ETHUSDT",
                "U": 100,
                "u": 105,
                "b": [["2001.10", "5.0"], ["2001.00", "10.0"]],
                "a": [["2001.20", "4.0"], ["2001.30", "8.0"]],
            },
        }
        recs = cel.parse_binance_usdm_message(raw, received_at_ms=1700000000220, received_mono_ns=4000, connection_id=3)
        assert len(recs) == 1
        rec = recs[0]
        assert rec["venue"] == "binance_usdm"
        assert rec["channel"] == "depth5"
        assert rec["symbol"] == "ETH"
        assert rec["venue_ts_ms"] == 1700000000200
        assert rec["exchange_seq"] == 105
        assert len(rec["data"]["bids"]) == 2
        assert len(rec["data"]["asks"]) == 2

    def test_usdm_agg_trade_normalizes_aggressor_sign(self):
        sell_raw = {
            "stream": "ethusdt@aggTrade",
            "data": {
                "e": "aggTrade",
                "E": 1700000000305,
                "T": 1700000000300,
                "s": "ETHUSDT",
                "a": 5933014,
                "p": "2001.10",
                "q": "2.5",
                "f": 100,
                "l": 105,
                "m": True,  # buyer is maker -> sell aggressor
            },
        }
        buy_raw = {
            "stream": "ethusdt@aggTrade",
            "data": {
                "e": "aggTrade",
                "E": 1700000000315,
                "T": 1700000000310,
                "s": "ETHUSDT",
                "a": 5933015,
                "p": "2001.20",
                "q": "1.2",
                "f": 106,
                "l": 106,
                "m": False,  # seller is maker -> buy aggressor
            },
        }
        sell_rec = cel.parse_binance_usdm_message(sell_raw, 1700000000320, 100, 1)[0]
        buy_rec = cel.parse_binance_usdm_message(buy_raw, 1700000000330, 200, 1)[0]

        assert sell_rec["channel"] == "aggTrade"
        assert sell_rec["exchange_seq"] == 5933014
        assert sell_rec["data"]["m"] is True
        assert sell_rec["data"]["aggressor_side"] == "sell"
        assert sell_rec["data"]["side"] == "A"

        assert buy_rec["channel"] == "aggTrade"
        assert buy_rec["exchange_seq"] == 5933015
        assert buy_rec["data"]["m"] is False
        assert buy_rec["data"]["aggressor_side"] == "buy"
        assert buy_rec["data"]["side"] == "B"

    def test_spot_usdcusdt_book_ticker_parsing(self):
        raw = {
            "u": 777123,
            "s": "USDCUSDT",
            "b": "0.99980000",
            "B": "500000.00000000",
            "a": "0.99990000",
            "A": "400000.00000000",
        }
        recs = cel.parse_binance_spot_message(raw, received_at_ms=1700000000500, received_mono_ns=9000, connection_id=4)
        assert len(recs) == 1
        rec = recs[0]
        assert rec["venue"] == "binance_spot"
        assert rec["channel"] == "bookTicker"
        assert rec["symbol"] == "USDCUSDT"
        assert rec["exchange_seq"] == 777123
        assert rec["venue_ts_ms"] == 1700000000500
        assert rec["data"]["venue_ts_estimated"] is True
        assert rec["data"]["bids"] == [[0.9998, 500000.0]]
        assert rec["data"]["asks"] == [[0.9999, 400000.0]]

    def test_parse_binance_exchange_info(self):
        payload = {
            "symbols": [
                {
                    "symbol": "ETHUSDT",
                    "contractType": "PERPETUAL",
                    "baseAsset": "ETH",
                    "quoteAsset": "USDT",
                    "marginAsset": "USDT",
                    "pricePrecision": 2,
                    "quantityPrecision": 3,
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                        {"filterType": "LOT_SIZE", "stepSize": "0.001", "minQty": "0.001"},
                    ],
                },
                {
                    "symbol": "XRPUSDT",
                    "contractType": "PERPETUAL",
                    "filters": [],
                },
            ]
        }
        parsed = cel.parse_binance_exchange_info(payload, ["ETH"])
        assert list(parsed.keys()) == ["ETHUSDT"]
        assert parsed["ETHUSDT"]["tickSize"] == "0.01"
        assert parsed["ETHUSDT"]["stepSize"] == "0.001"
        assert parsed["ETHUSDT"]["minQty"] == "0.001"


def _make_fake_session(messages_by_url_prefix: dict[str, list[dict]], rest_responses: dict[str, dict] | None = None):
    rest_responses = rest_responses or {}

    class _FakeResponse:
        def __init__(self, payload: dict):
            self._payload = payload

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        async def json(self):
            return self._payload

    class _FakeWS:
        def __init__(self, payloads: list[dict]):
            self.sent = []
            self._msgs = [
                MagicMock(type=aiohttp.WSMsgType.TEXT, data=json.dumps(p)) for p in payloads
            ]
            self._idx = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send_json(self, payload):
            self.sent.append(payload)

        async def receive(self, timeout=None):
            if self._idx < len(self._msgs):
                msg = self._msgs[self._idx]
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

        def get(self, url, *args, **kwargs):
            for prefix, payload in rest_responses.items():
                if prefix in url:
                    return _FakeResponse(payload)
            raise aiohttp.ClientError(f"mocked offline GET {url}")

        def ws_connect(self, url, *args, **kwargs):
            for prefix, payloads in messages_by_url_prefix.items():
                if prefix in url:
                    return _FakeWS(payloads)
            return _FakeWS([])

    return _FakeSession


@pytest.mark.asyncio
async def test_end_to_end_mocked_capture_writes_schema_telemetry_and_summary(tmp_path):
    okx_msgs = [
        {"event": "subscribe", "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"}},
        {
            "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"},
            "data": [{"bids": [["2000.0", "5"]], "asks": [["2000.5", "4"]], "ts": "1700000001000", "seqId": 1}],
        },
        {
            "arg": {"channel": "books5", "instId": "ETH-USDT-SWAP"},
            "data": [{"bids": [["2000.0", "5"], ["1999.5", "10"]], "asks": [["2000.5", "4"], ["2001.0", "8"]], "ts": "1700000001100", "seqId": 2}],
        },
        {
            "arg": {"channel": "trades", "instId": "ETH-USDT-SWAP"},
            "data": [{"instId": "ETH-USDT-SWAP", "tradeId": "11", "px": "2000.5", "sz": "1.0", "side": "buy", "ts": "1700000001150"}],
        },
    ]
    usdm_public_msgs = [
        {
            "stream": "ethusdt@bookTicker",
            "data": {"e": "bookTicker", "u": 10, "E": 1700000001005, "T": 1700000001000, "s": "ETHUSDT", "b": "2000.1", "B": "3", "a": "2000.2", "A": "4"},
        },
        {
            "stream": "ethusdt@depth5@100ms",
            "data": {"e": "depthUpdate", "u": 11, "E": 1700000001105, "T": 1700000001100, "s": "ETHUSDT", "b": [["2000.1", "3"]], "a": [["2000.2", "4"]]},
        },
    ]
    usdm_market_msgs = [
        {
            "stream": "ethusdt@aggTrade",
            "data": {"e": "aggTrade", "a": 20, "E": 1700000001155, "T": 1700000001150, "s": "ETHUSDT", "p": "2000.1", "q": "0.5", "m": True},
        },
    ]
    spot_msgs = [
        {"u": 30, "s": "USDCUSDT", "b": "0.9999", "B": "100000", "a": "1.0000", "A": "100000"},
    ]
    rest = {
        "okx.com/api/v5/public/instruments": {
            "data": [{"instId": "ETH-USDT-SWAP", "ctVal": "0.1", "ctMult": "1", "tickSz": "0.01", "lotSz": "0.01", "minSz": "0.01"}]
        },
        "fapi.binance.com/fapi/v1/exchangeInfo": {
            "symbols": [{"symbol": "ETHUSDT", "contractType": "PERPETUAL", "filters": [{"filterType": "PRICE_FILTER", "tickSize": "0.01"}]}]
        },
    }
    fake_session = _make_fake_session(
        {
            "ws.okx.com": okx_msgs,
            "fstream.binance.com/public/stream": usdm_public_msgs,
            "fstream.binance.com/market/stream": usdm_market_msgs,
            "stream.binance.com": spot_msgs,
        },
        rest,
    )
    out_dir = tmp_path / "ext_leaders_test"
    with patch.object(cel.aiohttp, "ClientSession", fake_session), \
            patch.object(cel, "_disk_usage_pct", return_value=42.5), \
            patch.object(cel, "_sample_clock_bounds", return_value={"available": False, "source": "chronyc"}):
        summary = await cel.capture(["ETH"], duration=0.25, output_dir=out_dir)

    assert summary["passed"] is True
    assert summary["stopped_by_disk_breaker"] is False
    assert summary["dropped_records"] == 0
    assert summary["total_records"] == 7
    assert summary["connections"] == 4
    assert summary["compressed_bytes"] > 0
    assert summary["compressed_bytes_per_day"] > 0
    assert summary["max_queue_depth"] >= 0
    assert "cpu_user_s" in summary and "cpu_sys_s" in summary

    events = [json.loads(line) for line in gzip.open(out_dir / "events.jsonl.gz", "rt")]
    assert len(events) == 7
    local_seqs = [e["local_seq"] for e in events]
    assert local_seqs == list(range(1, 8))
    required_keys = {
        "venue", "channel", "symbol", "venue_ts_ms", "received_at_ms",
        "received_mono_ns", "decode_ready_mono_ns", "connection_id",
        "exchange_seq", "local_seq", "data",
    }
    for ev in events:
        assert required_keys.issubset(ev.keys())
        assert ev["decode_ready_mono_ns"] >= ev["received_mono_ns"]
        assert isinstance(ev["connection_id"], int) and ev["connection_id"] >= 1

    conn_events = [json.loads(line) for line in (out_dir / "connections.jsonl").read_text().splitlines()]
    connects = [e for e in conn_events if e["event"] == "connect"]
    assert len(connects) == 4
    connect_urls = [e.get("url", "") for e in connects]
    assert any("fstream.binance.com/public/stream" in u for u in connect_urls)
    assert any("fstream.binance.com/market/stream" in u for u in connect_urls)
    assert len({e["connection_id"] for e in connects}) == 4
    assert all("monotonic_ns" in e and "received_at_ms" in e for e in conn_events)

    clock_rows = [json.loads(line) for line in (out_dir / "clock_bounds.jsonl").read_text().splitlines()]
    assert len(clock_rows) >= 1

    instruments = json.loads((out_dir / "instruments.json").read_text())
    assert "ETH-USDT-SWAP" in instruments["okx"]
    assert "ETHUSDT" in instruments["binance_usdm"]

    disk_summary = json.loads((out_dir / "summary.json").read_text())
    assert disk_summary["passed"] is True


@pytest.mark.asyncio
async def test_disk_circuit_breaker_halts_cleanly_at_80_pct(tmp_path):
    fake_session = _make_fake_session({})
    out_dir = tmp_path / "ext_leaders_disk_breaker"
    with patch.object(cel.aiohttp, "ClientSession", fake_session), \
            patch.object(cel, "_disk_usage_pct", return_value=82.3), \
            patch.object(cel, "_sample_clock_bounds", return_value={"available": False, "source": "chronyc"}):
        summary = await cel.capture(["ETH"], duration=5.0, output_dir=out_dir, max_disk_pct=80.0)

    assert summary["stopped_by_disk_breaker"] is True
    assert summary["passed"] is False
    assert summary["disk_usage_pct"] == pytest.approx(82.3)
    conn_events = [json.loads(line) for line in (out_dir / "connections.jsonl").read_text().splitlines()]
    assert any(e["event"] == "disk_breaker" for e in conn_events)
    assert (out_dir / "summary.json").exists()


@pytest.mark.asyncio
async def test_skip_binance_and_skip_okx_flags(tmp_path):
    okx_msgs = [
        {
            "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"},
            "data": [{"bids": [["2000.0", "5"]], "asks": [["2000.5", "4"]], "ts": "1700000001000", "seqId": 1}],
        },
        {
            "arg": {"channel": "books5", "instId": "ETH-USDT-SWAP"},
            "data": [{"bids": [["2000.0", "5"]], "asks": [["2000.5", "4"]], "ts": "1700000001100", "seqId": 2}],
        },
        {
            "arg": {"channel": "trades", "instId": "ETH-USDT-SWAP"},
            "data": [{"instId": "ETH-USDT-SWAP", "tradeId": "11", "px": "2000.5", "sz": "1.0", "side": "buy", "ts": "1700000001150"}],
        },
    ]
    fake_session = _make_fake_session({"ws.okx.com": okx_msgs})
    out_dir = tmp_path / "ext_leaders_okx_only"
    with patch.object(cel.aiohttp, "ClientSession", fake_session), \
            patch.object(cel, "_disk_usage_pct", return_value=30.0), \
            patch.object(cel, "_sample_clock_bounds", return_value={"available": False, "source": "chronyc"}):
        summary = await cel.capture(["ETH"], duration=0.2, output_dir=out_dir, skip_binance=True)

    assert summary["skip_binance"] is True
    assert summary["passed"] is True
    events = [json.loads(line) for line in gzip.open(out_dir / "events.jsonl.gz", "rt")]
    assert all(e["venue"] == "okx" for e in events)
    assert len(events) == 3


def test_systemd_unit_and_shell_scripts():
    service_path = SCRIPTS_DIR / "external-leaders-capture.service"
    runner_path = SCRIPTS_DIR / "run_external_leaders_capture.sh"
    offload_path = SCRIPTS_DIR / "offload_external_leaders.sh"

    assert service_path.exists()
    service_text = service_path.read_text()
    assert "MemoryHigh=256M" in service_text
    assert "MemoryMax=512M" in service_text
    assert "Restart=always" in service_text
    assert "RestartSec=30" in service_text
    assert "User=ubuntu" in service_text
    assert "/home/ubuntu/apps/perp-bot" in service_text
    assert "run_external_leaders_capture.sh" in service_text

    assert runner_path.exists()
    assert offload_path.exists()
    for script in (runner_path, offload_path):
        res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
        assert res.returncode == 0, f"bash -n failed for {script}: {res.stderr}"

    runner_text = runner_path.read_text()
    assert "EXTERNAL_LEADERS_DAILY_ROOT" in runner_text
    assert "EXTERNAL_CAPTURE_COINS" in runner_text
    assert "EXTERNAL_MAX_DISK_PCT" in runner_text
    assert "EXTERNAL_SEGMENT_SECONDS" in runner_text
    assert "DONE" in runner_text

    offload_text = offload_path.read_text()
    assert "flock" in offload_text
    assert "/tmp/external-leaders-offload.lock" in offload_text
    assert "mountpoint -q" in offload_text
    assert "/media/christian/Data2" in offload_text
    assert "external_leaders" in offload_text
    assert "rsync -a --remove-source-files" in offload_text
    assert "DONE" in offload_text


@pytest.mark.asyncio
async def test_usdm_agg_trade_gap_tracks_agg_trade_id_not_raw_trade_id(tmp_path):
    """Binance USD-M raw trade IDs (f/l) skip 1 on internal/RPI/ADL fills while
    agg_trade_id (a) stays consecutive. Only skipped agg_trade_id is a stream gap."""
    usdm_market_msgs = [
        {
            "stream": "ethusdt@aggTrade",
            "data": {
                "e": "aggTrade", "a": 100, "E": 1700000001005, "T": 1700000001000,
                "s": "ETHUSDT", "p": "2000.0", "q": "1.0", "f": 500, "l": 500, "m": False,
            },
        },
        # Consecutive agg_trade_id=101, but raw trade id 501 skipped -> NOT a stream gap
        {
            "stream": "ethusdt@aggTrade",
            "data": {
                "e": "aggTrade", "a": 101, "E": 1700000001105, "T": 1700000001100,
                "s": "ETHUSDT", "p": "2000.1", "q": "2.0", "f": 502, "l": 505, "m": True,
            },
        },
        # Skipped agg_trade_id=102 -> TRUE stream gap
        {
            "stream": "ethusdt@aggTrade",
            "data": {
                "e": "aggTrade", "a": 103, "E": 1700000001205, "T": 1700000001200,
                "s": "ETHUSDT", "p": "2000.2", "q": "0.5", "f": 506, "l": 506, "m": False,
            },
        },
    ]
    usdm_public_msgs = [
        {
            "stream": "ethusdt@bookTicker",
            "data": {
                "e": "bookTicker", "u": 1, "E": 1700000001005, "T": 1700000001000,
                "s": "ETHUSDT", "b": "2000.0", "B": "1", "a": "2000.1", "A": "1",
            },
        },
        {
            "stream": "ethusdt@depth5@100ms",
            "data": {
                "e": "depthUpdate", "u": 2, "E": 1700000001005, "T": 1700000001000,
                "s": "ETHUSDT", "b": [["2000.0", "1"]], "a": [["2000.1", "1"]],
            },
        },
    ]
    spot_msgs = [
        {"u": 3, "s": "USDCUSDT", "b": "0.9999", "B": "1000", "a": "1.0000", "A": "1000"},
    ]
    fake_session = _make_fake_session(
        {
            "fstream.binance.com/public/stream": usdm_public_msgs,
            "fstream.binance.com/market/stream": usdm_market_msgs,
            "stream.binance.com": spot_msgs,
        }
    )
    out_dir = tmp_path / "ext_leaders_agg_gap"
    with patch.object(cel.aiohttp, "ClientSession", fake_session), \
            patch.object(cel, "_disk_usage_pct", return_value=30.0), \
            patch.object(cel, "_sample_clock_bounds", return_value={"available": False, "source": "chronyc"}):
        summary = await cel.capture(["ETH"], duration=0.25, output_dir=out_dir, skip_okx=True)

    assert summary["gaps"] == 1
    conn_events = [json.loads(line) for line in (out_dir / "connections.jsonl").read_text().splitlines()]
    gap_events = [e for e in conn_events if e["event"] == "gap"]
    assert len(gap_events) == 1
    assert gap_events[0]["channel"] == "aggTrade"
    assert gap_events[0]["expected_agg_trade_id"] == 102
    assert gap_events[0]["actual_agg_trade_id"] == 103
