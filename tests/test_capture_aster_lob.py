import asyncio
import gzip
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import capture_aster_lob as cap

SAMPLES = json.loads((Path(__file__).parent / "fixtures" / "aster_ws_samples.json").read_text())
KEYS = {"venue", "channel", "symbol", "venue_ts_ms", "received_at_ms", "received_mono_ns",
        "connection_id", "exchange_seq", "data"}


def parse(key):
    return cap.parse_aster_message(SAMPLES[key], 111, 222, 3)


def test_stream_url_lowercase_four_channels_per_symbol():
    url = cap.stream_url(["XAUUSDT", "XAUUSD1"])
    assert url.startswith("wss://fstream.asterdex.com/stream?streams=")
    parts = url.split("streams=", 1)[1].split("/")
    assert parts == [f"{s}@{c}" for s in ("xauusdt", "xauusd1")
                     for c in ("bookTicker", "depth20@100ms", "aggTrade", "markPrice@1s")]
    assert len(cap.DEFAULT_SYMBOLS) == 12 and "XAUUSD1" in cap.DEFAULT_SYMBOLS


def test_parse_book_ticker_keeps_raw_usd1_symbol():
    rec = parse("bookTicker")
    assert set(rec) >= KEYS and rec["venue"] == "aster" and rec["channel"] == "bookTicker"
    assert rec["symbol"] == "NVDAUSD1"  # quote never stripped
    assert rec["venue_ts_ms"] == 1797893777350  # T
    assert (rec["received_at_ms"], rec["received_mono_ns"], rec["connection_id"]) == (111, 222, 3)
    assert rec["exchange_seq"] == 721701750661
    assert rec["data"]["b"] == 141.63 and rec["data"]["A"] == 3.6 and rec["data"]["a"] == 141.65


def test_parse_depth20_partial_snapshot():
    rec = parse("depth20@100ms")
    assert rec["channel"] == "depth20" and rec["symbol"] == "XAUUSDT"
    d = rec["data"]
    assert len(d["bids"]) <= 20 and d["bids"][0] == [3627.67, 0.551]
    assert all(isinstance(x, float) for x in d["asks"][0])
    assert (d["U"], d["u"], d["pu"]) == (721701726235, 721701726987, 721701721170)
    assert rec["venue_ts_ms"] == 1797893775950 and rec["exchange_seq"] == 721701726987


def test_parse_agg_trade_side_and_ids():
    rec = parse("aggTrade")
    assert rec["channel"] == "aggTrade" and rec["symbol"] == "SOXLUSDT"
    assert rec["data"] == {"price": 43.26, "qty": 46.46, "side": "B",
                           "agg_id": 574703, "first_id": 741789, "last_id": 741789}
    sell = json.loads(json.dumps(SAMPLES["aggTrade"]))
    sell["data"]["m"] = True
    assert cap.parse_aster_message(sell, 1, 2, 1)["data"]["side"] == "A"


def test_parse_mark_price_uses_E_not_next_funding_T():
    rec = parse("markPrice@1s")
    assert rec["channel"] == "markPrice" and rec["symbol"] == "NVDAUSD1"
    assert rec["venue_ts_ms"] == 1797893776001  # E
    assert rec["data"] == {"mark": 141.65, "index": 141.57194627, "est_settle": 141.47183262,
                           "funding_rate": 0.0, "next_funding_ms": 1797897600000}


def test_usdt_and_usd1_books_are_distinct():
    a = json.loads(json.dumps(SAMPLES["bookTicker"]))
    b = json.loads(json.dumps(SAMPLES["bookTicker"]))
    a["data"]["s"], b["data"]["s"] = "NVDAUSDT", "NVDAUSD1"
    ra, rb = (cap.parse_aster_message(m, 1, 2, 1) for m in (a, b))
    assert (ra["symbol"], rb["symbol"]) == ("NVDAUSDT", "NVDAUSD1")


@pytest.mark.parametrize("bad", [
    None, [], "x", {}, {"stream": "x@foo", "data": {"e": "foo", "s": "X"}},
    {"stream": "x@bookTicker", "data": {"e": "bookTicker", "s": "X", "b": "oops"}},
    {"stream": "x@bookTicker", "data": "nope"},
])
def test_garbled_message_returns_none(bad):
    assert cap.parse_aster_message(bad, 1, 2, 1) is None


def _info(symbols, status="TRADING"):
    return {"symbols": [{"symbol": s, "status": status, "filters": [{"filterType": "PRICE_FILTER"}],
                         "tradingMode": "x"} for s in symbols] + [{"symbol": "OTHER", "status": "TRADING"}]}


def test_validate_exchange_info_selects_full_entries():
    out = cap.validate_exchange_info(_info(["XAUUSDT", "XAUUSD1"]), ["XAUUSDT", "XAUUSD1"])
    assert set(out) == {"XAUUSDT", "XAUUSD1"} and out["XAUUSDT"]["filters"]


def test_validate_exchange_info_fails_on_missing_or_not_trading():
    with pytest.raises(ValueError, match="XAGUSDT"):
        cap.validate_exchange_info(_info(["XAUUSDT"]), ["XAUUSDT", "XAGUSDT"])
    with pytest.raises(ValueError, match="XAUUSDT"):
        cap.validate_exchange_info(_info(["XAUUSDT"], status="BREAK"), ["XAUUSDT"])


class _FakeWS:
    def __init__(self, msgs):
        self.msgs, self.i = msgs, 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def send_json(self, p):
        pass

    async def receive(self, timeout=None):
        if self.i < len(self.msgs):
            m = self.msgs[self.i]
            self.i += 1
            return m
        await asyncio.sleep(0.05)
        raise asyncio.TimeoutError()


@pytest.mark.asyncio
async def test_capture_writes_records_instruments_and_summary(tmp_path):
    texts = [json.dumps(SAMPLES[k]) for k in ("bookTicker", "depth20@100ms", "aggTrade", "markPrice@1s")]
    texts.insert(2, "not json{")
    texts.insert(3, json.dumps({"stream": "z@foo", "data": {"e": "foo"}}))
    msgs = [MagicMock(type=aiohttp.WSMsgType.TEXT, data=t) for t in texts]
    syms = ["XAUUSDT", "NVDAUSD1", "SOXLUSDT"]

    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, url, **k):
            assert url == cap.stream_url(syms)
            return _FakeWS(msgs)

    async def fake_info(session):
        return _info(syms)

    out = tmp_path / "aster_lob_test"
    with (
        patch.object(cap, "_disk_usage_pct", return_value=25.0),
        patch.object(cap, "_fetch_exchange_info", fake_info),
        patch.object(cap.aiohttp, "ClientSession", _Session),
    ):
        s = await cap.capture(syms, duration=0.2, output_dir=out, planned_end_ts=None)

    recs = [json.loads(l) for l in gzip.open(out / "events.jsonl.gz", "rt").read().splitlines()]
    assert len(recs) == 4 and all(set(r) >= KEYS for r in recs)
    inst = json.loads((out / "instruments.json").read_text())
    assert set(inst) == set(syms) and inst["XAUUSDT"]["status"] == "TRADING"
    on_disk = json.loads((out / "summary.json").read_text())
    assert on_disk["counts"]["bookTicker"] == {"NVDAUSD1": 1}
    assert on_disk["counts"]["depth20"] == {"XAUUSDT": 1}
    assert on_disk["counts"]["aggTrade"] == {"SOXLUSDT": 1}
    assert on_disk["counts"]["markPrice"] == {"NVDAUSD1": 1}
    assert on_disk["skipped"] == 2
    assert on_disk["reconnects"] == 0 and "planned_end_ts" in on_disk
    assert set(on_disk["max_gap_ms"]["bookTicker"]) == {"NVDAUSD1"}
    assert "clock_bounds" in on_disk and on_disk["started_at_ms"] <= on_disk["finished_at_ms"]
    assert s["symbols"] == syms


@pytest.mark.asyncio
async def test_capture_fails_fast_when_symbol_not_trading(tmp_path):
    async def fake_info(session):
        return _info(["XAUUSDT"], status="HALT")

    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    with (
        patch.object(cap, "_fetch_exchange_info", fake_info),
        patch.object(cap.aiohttp, "ClientSession", _Session),
        pytest.raises(ValueError, match="XAUUSDT"),
    ):
        await cap.capture(["XAUUSDT"], duration=0.1, output_dir=tmp_path / "x")


@pytest.mark.asyncio
async def test_silent_connection_is_reconnected_and_heartbeat_set(tmp_path):
    """An open but silent socket (markPrice is 1/s, so silence = stall) must be dropped."""
    syms = ["XAUUSDT"]
    connect_kwargs = []

    class _Session:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def ws_connect(self, url, **k):
            connect_kwargs.append(k)
            return _FakeWS([])  # never sends anything

    async def fake_info(session):
        return _info(syms)

    out = tmp_path / "aster_lob_stall"
    with (
        patch.object(cap, "STALL_S", 0.15),
        patch.object(cap, "_disk_usage_pct", return_value=25.0),
        patch.object(cap, "_fetch_exchange_info", fake_info),
        patch.object(cap.aiohttp, "ClientSession", _Session),
    ):
        s = await cap.capture(syms, duration=1.6, output_dir=out, planned_end_ts=None)

    assert s["reconnects"] >= 1  # stall at 0.15 s, 1 s backoff, second connect
    assert all(k.get("heartbeat") for k in connect_kwargs)
    reasons = [json.loads(l).get("reason") for l in (out / "connections.jsonl").read_text().splitlines()]
    assert "stall" in reasons
