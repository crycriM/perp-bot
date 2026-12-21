"""Offline unit tests for scripts/p1_preflight.py."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import aiohttp
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import p1_preflight


# ---------------------------------------------------------------------------
# Minimal async fakes for aiohttp HTTP / WebSocket sessions
# ---------------------------------------------------------------------------


class _FakeRequestInfo:
    def __init__(self, url: str = "wss://example.com") -> None:
        self.real_url = url


class _FakeHTTPResponse:
    def __init__(self, status: int, payload: Any) -> None:
        self.status = status
        self._payload = payload

    async def __aenter__(self) -> "_FakeHTTPResponse":
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload)


class _FakeWSMessage:
    def __init__(self, msg_type: aiohttp.WSMsgType, data: Any) -> None:
        self.type = msg_type
        self.data = data


class _FakeWS:
    def __init__(self, messages: list[_FakeWSMessage]) -> None:
        self._messages = list(messages)
        self.sent_json: list[Any] = []
        self.closed = False

    async def __aenter__(self) -> "_FakeWS":
        return self

    async def __aexit__(self, *args: Any) -> None:
        self.closed = True

    async def send_json(self, data: Any) -> None:
        self.sent_json.append(data)

    async def receive(self, timeout: float | None = None) -> _FakeWSMessage:
        if not self._messages:
            raise asyncio.TimeoutError("no more fake messages")
        return self._messages.pop(0)

    async def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(
        self,
        *,
        get_response: _FakeHTTPResponse | Exception | None = None,
        ws_response: _FakeWS | Exception | None = None,
        ws_routes: dict[str, _FakeWS | Exception] | None = None,
    ) -> None:
        self._get_response = get_response
        self._ws_response = ws_response
        self._ws_routes = ws_routes
        self.last_url: str | None = None
        self.ws_urls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeHTTPResponse:
        self.last_url = url
        if isinstance(self._get_response, Exception):
            raise self._get_response
        assert self._get_response is not None
        return self._get_response

    def ws_connect(self, url: str, **kwargs: Any) -> _FakeWS:
        self.last_url = url
        self.ws_urls.append(url)
        if self._ws_routes is not None:
            for pattern, resp in self._ws_routes.items():
                if pattern in url:
                    if isinstance(resp, Exception):
                        raise resp
                    return resp
            raise AssertionError(f"No fake ws_route matched {url!r}")
        if isinstance(self._ws_response, Exception):
            raise self._ws_response
        assert self._ws_response is not None
        return self._ws_response


def _text_msg(payload: dict[str, Any]) -> _FakeWSMessage:
    return _FakeWSMessage(aiohttp.WSMsgType.TEXT, json.dumps(payload))


def _handshake_error(status: int, message: str = "Unavailable For Legal Reasons") -> aiohttp.WSServerHandshakeError:
    return aiohttp.WSServerHandshakeError(
        request_info=_FakeRequestInfo(),  # type: ignore[arg-type]
        history=(),
        status=status,
        message=message,
    )


# ---------------------------------------------------------------------------
# OKX REST instruments tests
# ---------------------------------------------------------------------------


SAMPLE_OKX_INSTRUMENTS = {
    "code": "0",
    "msg": "",
    "data": [
        {
            "instId": "BTC-USDT-SWAP",
            "ctVal": "0.01",
            "tickSz": "0.1",
            "lotSz": "1",
            "minSz": "1",
            "ctMult": "1",
            "settleCcy": "USDT",
        },
        {
            "instId": "ETH-USDT-SWAP",
            "ctVal": "0.1",
            "tickSz": "0.01",
            "lotSz": "1",
            "minSz": "1",
            "ctMult": "1",
            "settleCcy": "USDT",
        },
        {
            "instId": "SOL-USDT-SWAP",
            "ctVal": "1",
            "tickSz": "0.01",
            "lotSz": "1",
            "minSz": "1",
            "ctMult": "1",
            "settleCcy": "USDT",
        },
        {
            "instId": "DOGE-USDT-SWAP",
            "ctVal": "1000",
            "tickSz": "0.00001",
            "lotSz": "1",
            "minSz": "1",
            "ctMult": "1",
            "settleCcy": "USDT",
        },
    ],
}


def test_parse_okx_instruments_extracts_target_fields():
    parsed, missing = p1_preflight.parse_okx_instruments(SAMPLE_OKX_INSTRUMENTS)
    assert missing == []
    assert set(parsed.keys()) == {"BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP"}
    assert parsed["BTC-USDT-SWAP"] == {
        "ctVal": "0.01",
        "tickSz": "0.1",
        "lotSz": "1",
        "minSz": "1",
        "ctMult": "1",
        "settleCcy": "USDT",
    }
    assert parsed["ETH-USDT-SWAP"]["ctVal"] == "0.1"
    assert parsed["SOL-USDT-SWAP"]["ctVal"] == "1"


def test_parse_okx_instruments_reports_missing_symbols():
    partial = {"code": "0", "data": [SAMPLE_OKX_INSTRUMENTS["data"][0]]}
    parsed, missing = p1_preflight.parse_okx_instruments(partial)
    assert list(parsed.keys()) == ["BTC-USDT-SWAP"]
    assert missing == ["ETH-USDT-SWAP", "SOL-USDT-SWAP"]


def test_check_okx_instruments_success():
    session = _FakeSession(get_response=_FakeHTTPResponse(200, SAMPLE_OKX_INSTRUMENTS))
    res = asyncio.run(p1_preflight.check_okx_instruments(session))  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["http_status"] == 200
    assert res["missing"] == []
    assert res["instruments"]["ETH-USDT-SWAP"]["ctVal"] == "0.1"
    assert res["error"] is None


def test_check_okx_instruments_nonzero_code_fails():
    session = _FakeSession(
        get_response=_FakeHTTPResponse(200, {"code": "50011", "msg": "rate limit", "data": []})
    )
    res = asyncio.run(p1_preflight.check_okx_instruments(session))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert "50011" in (res["error"] or "")


def test_check_okx_instruments_http_error_fails():
    session = _FakeSession(get_response=_FakeHTTPResponse(403, {"msg": "forbidden"}))
    res = asyncio.run(p1_preflight.check_okx_instruments(session))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["http_status"] == 403


# ---------------------------------------------------------------------------
# OKX Public WS tests
# ---------------------------------------------------------------------------


def test_check_okx_ws_all_channels_received():
    ws = _FakeWS([
        _text_msg({"event": "subscribe", "arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"}}),
        _text_msg({"arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"}, "data": [{"bids": [["3000", "1", "0", "1"]], "asks": [["3000.1", "2", "0", "1"]], "ts": "1700000000000"}]}),
        _text_msg({"arg": {"channel": "books5", "instId": "ETH-USDT-SWAP"}, "data": [{"bids": [["3000", "1", "0", "1"]], "asks": [["3000.1", "2", "0", "1"]], "ts": "1700000000100"}]}),
        _text_msg({"arg": {"channel": "trades", "instId": "ETH-USDT-SWAP"}, "data": [{"instId": "ETH-USDT-SWAP", "tradeId": "123", "px": "3000.05", "sz": "2", "side": "buy", "ts": "1700000000200"}]}),
    ])
    session = _FakeSession(ws_response=ws)
    res = asyncio.run(p1_preflight.check_okx_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["geo_blocked"] is False
    assert res["missing_channels"] == []
    assert res["channel_counts"] == {"bbo-tbt": 1, "books5": 1, "trades": 1}
    assert ws.closed is True
    # Verify exact subscription request sent
    assert len(ws.sent_json) == 1
    sub_channels = {a["channel"] for a in ws.sent_json[0]["args"]}
    assert sub_channels == {"bbo-tbt", "books5", "trades"}
    assert all(a["instId"] == "ETH-USDT-SWAP" for a in ws.sent_json[0]["args"])


def test_check_okx_ws_missing_channel_fails():
    ws = _FakeWS([
        _text_msg({"arg": {"channel": "bbo-tbt", "instId": "ETH-USDT-SWAP"}, "data": [{"bids": [], "asks": [], "ts": "1"}]}),
        _text_msg({"arg": {"channel": "books5", "instId": "ETH-USDT-SWAP"}, "data": [{"bids": [], "asks": [], "ts": "2"}]}),
    ])
    session = _FakeSession(ws_response=ws)
    res = asyncio.run(p1_preflight.check_okx_ws(session, timeout=1.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["missing_channels"] == ["trades"]
    assert res["channel_counts"]["bbo-tbt"] == 1
    assert res["channel_counts"]["books5"] == 1
    assert res["channel_counts"]["trades"] == 0


def test_check_okx_ws_records_subscribe_error():
    ws = _FakeWS([
        _text_msg({"event": "error", "code": "60018", "msg": "Wrong URL or channel"}),
    ])
    session = _FakeSession(ws_response=ws)
    res = asyncio.run(p1_preflight.check_okx_ws(session, timeout=1.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert len(res["events"]) == 1
    assert res["events"][0]["code"] == "60018"


# ---------------------------------------------------------------------------
# Binance USDⓈ-M Futures WS tests
# ---------------------------------------------------------------------------


def test_parse_binance_agg_trade_side():
    assert p1_preflight.parse_binance_agg_trade_side({"m": True}) == "sell"
    assert p1_preflight.parse_binance_agg_trade_side({"m": False}) == "buy"
    with pytest.raises(ValueError):
        p1_preflight.parse_binance_agg_trade_side({})
    with pytest.raises(ValueError):
        p1_preflight.parse_binance_agg_trade_side({"m": "true"})


def test_binance_um_urls_split_public_and_market():
    assert p1_preflight.BINANCE_UM_PUBLIC_WS_URL == (
        "wss://fstream.binance.com/public/stream?streams=ethusdt@bookTicker/ethusdt@depth5@100ms"
    )
    assert p1_preflight.BINANCE_UM_MARKET_WS_URL == (
        "wss://fstream.binance.com/market/stream?streams=ethusdt@aggTrade"
    )


def test_check_binance_um_ws_success():
    pub_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@bookTicker", "data": {"b": "3000.00", "B": "5.0", "a": "3000.10", "A": "4.0"}}),
        _text_msg({"stream": "ethusdt@depth5@100ms", "data": {"b": [["3000.00", "5.0"]], "a": [["3000.10", "4.0"]]}}),
    ])
    mkt_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@aggTrade", "data": {"p": "3000.05", "q": "1.2", "m": True, "T": 1700000000000}}),
    ])
    session = _FakeSession(ws_routes={"/public/stream": pub_ws, "/market/stream": mkt_ws})
    res = asyncio.run(p1_preflight.check_binance_um_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["geo_blocked"] is False
    assert res["missing_streams"] == []
    assert res["stream_counts"] == {
        "ethusdt@bookTicker": 1,
        "ethusdt@depth5@100ms": 1,
        "ethusdt@aggTrade": 1,
    }
    assert res["agg_trade_m_valid"] is True
    assert res["agg_trade_sides"] == {"buy": 0, "sell": 1}
    assert res["endpoints"]["public"]["ok"] is True
    assert res["endpoints"]["market"]["ok"] is True
    assert sorted(session.ws_urls) == sorted([
        p1_preflight.BINANCE_UM_PUBLIC_WS_URL,
        p1_preflight.BINANCE_UM_MARKET_WS_URL,
    ])
    assert pub_ws.closed is True
    assert mkt_ws.closed is True


def test_check_binance_um_ws_http_451_geo_block():
    session = _FakeSession(ws_routes={
        "/public/stream": _handshake_error(451, "Unavailable For Legal Reasons"),
        "/market/stream": _handshake_error(451, "Unavailable For Legal Reasons"),
    })
    res = asyncio.run(p1_preflight.check_binance_um_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["geo_blocked"] is True
    assert res["http_status"] == 451
    assert "451" in (res["error"] or "")


def test_check_binance_um_ws_http_451_on_market_endpoint_only():
    pub_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@bookTicker", "data": {"b": "3000.00", "a": "3000.10"}}),
        _text_msg({"stream": "ethusdt@depth5@100ms", "data": {"b": [], "a": []}}),
    ])
    session = _FakeSession(ws_routes={
        "/public/stream": pub_ws,
        "/market/stream": _handshake_error(451, "Unavailable For Legal Reasons"),
    })
    res = asyncio.run(p1_preflight.check_binance_um_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["geo_blocked"] is True
    assert res["http_status"] == 451
    assert res["endpoints"]["public"]["ok"] is True
    assert res["endpoints"]["market"]["geo_blocked"] is True


def test_check_binance_um_ws_missing_stream_fails():
    pub_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@bookTicker", "data": {"b": "3000.00", "a": "3000.10"}}),
        _text_msg({"stream": "ethusdt@depth5@100ms", "data": {"b": [], "a": []}}),
    ])
    mkt_ws = _FakeWS([])
    session = _FakeSession(ws_routes={"/public/stream": pub_ws, "/market/stream": mkt_ws})
    res = asyncio.run(p1_preflight.check_binance_um_ws(session, timeout=1.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["missing_streams"] == ["ethusdt@aggTrade"]
    assert res["agg_trade_m_valid"] is False


def test_check_binance_um_ws_invalid_agg_trade_m_fails():
    pub_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@bookTicker", "data": {"b": "3000.00", "a": "3000.10"}}),
        _text_msg({"stream": "ethusdt@depth5@100ms", "data": {"b": [], "a": []}}),
    ])
    mkt_ws = _FakeWS([
        _text_msg({"stream": "ethusdt@aggTrade", "data": {"p": "3000.05", "q": "1.2"}}),
    ])
    session = _FakeSession(ws_routes={"/public/stream": pub_ws, "/market/stream": mkt_ws})
    res = asyncio.run(p1_preflight.check_binance_um_ws(session, timeout=1.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["agg_trade_m_valid"] is False
    assert res["stream_counts"]["ethusdt@aggTrade"] == 1


# ---------------------------------------------------------------------------
# Binance Spot FX WS tests
# ---------------------------------------------------------------------------


def test_check_binance_spot_fx_ws_success():
    ws = _FakeWS([
        _text_msg({"u": 12345, "s": "USDCUSDT", "b": "0.99980000", "B": "10000.00", "a": "0.99990000", "A": "12000.00"}),
    ])
    session = _FakeSession(ws_response=ws)
    res = asyncio.run(p1_preflight.check_binance_spot_fx_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is True
    assert res["geo_blocked"] is False
    assert res["frame_count"] == 1
    assert res["last_bid"] == pytest.approx(0.9998)
    assert res["last_ask"] == pytest.approx(0.9999)
    assert res["last_mid"] == pytest.approx(0.99985)
    assert ws.closed is True


def test_check_binance_spot_fx_ws_http_451_geo_block():
    session = _FakeSession(ws_response=_handshake_error(451, "Unavailable For Legal Reasons"))
    res = asyncio.run(p1_preflight.check_binance_spot_fx_ws(session, timeout=2.0))  # type: ignore[arg-type]
    assert res["ok"] is False
    assert res["geo_blocked"] is True
    assert res["http_status"] == 451


# ---------------------------------------------------------------------------
# Host parsers: df, free, systemd, chronyc, timedatectl
# ---------------------------------------------------------------------------


def test_parse_df_root_healthy():
    df_out = (
        "Filesystem     1B-blocks        Used   Available Use% Mounted on\n"
        "/dev/sda1    51539607552 33285996544 18253611008  65% /\n"
    )
    res = p1_preflight.parse_df_root(df_out, max_used_pct=80.0)
    assert res["ok"] is True
    assert res["reported_use_pct"] == 65
    assert res["used_pct"] == pytest.approx(64.58, abs=0.05)
    assert res["free_gb"] == pytest.approx(18253611008 / (1024**3), rel=1e-4)
    assert res["total_gb"] == pytest.approx(51539607552 / (1024**3), rel=1e-4)


def test_parse_df_root_at_or_above_80_pct_fails():
    df_out = (
        "Filesystem     1B-blocks        Used   Available Use% Mounted on\n"
        "/dev/sda1    50000000000 40000000000 10000000000  80% /\n"
    )
    res = p1_preflight.parse_df_root(df_out, max_used_pct=80.0)
    assert res["ok"] is False
    assert res["used_pct"] == pytest.approx(80.0)
    assert res["reported_use_pct"] == 80


def test_parse_df_root_wrapped_line():
    df_out = (
        "Filesystem     1B-blocks        Used   Available Use% Mounted on\n"
        "/dev/mapper/ubuntu--vg-ubuntu--lv\n"
        "             50000000000 30000000000 18000000000  63% /\n"
    )
    res = p1_preflight.parse_df_root(df_out, max_used_pct=80.0)
    assert res["ok"] is True
    assert res["reported_use_pct"] == 63
    assert res["free_gb"] == pytest.approx(18000000000 / (1024**3), rel=1e-4)


def test_parse_free_b():
    free_out = (
        "               total        used        free      shared  buff/cache   available\n"
        "Mem:      8319401984  2123366400  1500000000   100000000  4800000000  6196035584\n"
        "Swap:     4293918720   243269632  4050649088\n"
    )
    res = p1_preflight.parse_free_b(free_out)
    assert res["ok"] is True
    assert res["total_bytes"] == 8319401984
    assert res["used_bytes"] == 2123366400
    assert res["available_bytes"] == 6196035584
    assert res["swap_used_bytes"] == 243269632
    assert res["available_mib"] == pytest.approx(6196035584 / (1024**2), rel=1e-4)


def test_parse_systemd_services():
    svc_out = (
        "lighter-capture.service loaded active   running Lighter LOB capture\n"
        "hl-capture.service      loaded active   running Hyperliquid LOB capture\n"
        "solana-gateway.service  loaded active   running Solana Gateway\n"
        "solana-clmm.service     loaded inactive dead    Solana CLMM\n"
    )
    res = p1_preflight.parse_systemd_services(svc_out)
    assert res["lighter-capture.service"]["active"] == "active"
    assert res["lighter-capture.service"]["sub"] == "running"
    assert res["hl-capture.service"]["active"] == "active"
    assert res["solana-gateway.service"]["active"] == "active"
    assert res["solana-clmm.service"]["active"] == "inactive"


def test_parse_chronyc_tracking_slow():
    chrony_out = (
        "Reference ID    : A9FEA97B (169.254.169.123)\n"
        "Stratum         : 3\n"
        "Ref time (UTC)  : Mon Dec 21 22:45:00 2026\n"
        "System time     : 0.000123456 seconds slow of NTP time\n"
        "Last offset     : -0.000012345 seconds\n"
        "RMS offset      : 0.000045678 seconds\n"
        "Frequency       : 1.234 ppm fast\n"
        "Residual freq   : +0.001 ppm\n"
        "Skew            : 0.050 ppm\n"
        "Root delay      : 0.002000000 seconds\n"
        "Root dispersion : 0.001500000 seconds\n"
        "Update interval : 64.2 seconds\n"
        "Leap status     : Normal\n"
    )
    res = p1_preflight.parse_chronyc_tracking(chrony_out)
    assert res["ok"] is True
    assert res["source"] == "chronyc"
    assert res["synchronized"] is True
    assert res["stratum"] == 3
    assert res["offset_ms"] == pytest.approx(-0.123456, abs=1e-6)
    assert res["root_delay_ms"] == pytest.approx(2.0, abs=1e-6)
    assert res["root_dispersion_ms"] == pytest.approx(1.5, abs=1e-6)
    # bound = |offset| + root_dispersion + 0.5 * root_delay
    assert res["bound_ms"] == pytest.approx(0.123456 + 1.5 + 1.0, abs=1e-6)


def test_parse_chronyc_tracking_fast_unsync():
    chrony_out = (
        "Reference ID    : 00000000 ()\n"
        "Stratum         : 0\n"
        "System time     : 0.005000000 seconds fast of NTP time\n"
        "Root delay      : 0.004000000 seconds\n"
        "Root dispersion : 0.003000000 seconds\n"
        "Leap status     : Not synchronised\n"
    )
    res = p1_preflight.parse_chronyc_tracking(chrony_out)
    assert res["ok"] is False
    assert res["synchronized"] is False
    assert res["offset_ms"] == pytest.approx(5.0, abs=1e-6)


def test_parse_timedatectl_status_and_timesync():
    td_out = (
        "               Local time: Mon 2026-12-21 22:50:00 UTC\n"
        "           Universal time: Mon 2026-12-21 22:50:00 UTC\n"
        "System clock synchronized: yes\n"
        "              NTP service: active\n"
        "          RTC in local TZ: no\n"
    )
    ts_out = (
        "       Server: 169.254.169.123\n"
        "       Offset: -2.450ms\n"
        "        Delay: 1.200ms\n"
        "       Jitter: 0.300ms\n"
    )
    res = p1_preflight.parse_timedatectl_status(td_out, ts_out)
    assert res["ok"] is True
    assert res["source"] == "timedatectl"
    assert res["synchronized"] is True
    assert res["ntp_active"] is True
    assert res["offset_ms"] == pytest.approx(-2.450, abs=1e-4)
    assert res["bound_ms"] == pytest.approx(2.450 + 0.300 + 0.600, abs=1e-4)


def test_parse_timedatectl_status_unsynced():
    td_out = (
        "System clock synchronized: no\n"
        "              NTP service: inactive\n"
    )
    res = p1_preflight.parse_timedatectl_status(td_out)
    assert res["ok"] is False
    assert res["synchronized"] is False
    assert res["ntp_active"] is False


def test_collect_host_health_falls_back_to_timedatectl_and_flags_disk():
    def fake_runner(cmd: list[str]) -> tuple[int, str]:
        if cmd[:2] == ["df", "-B1"]:
            return (0, "Filesystem 1B-blocks Used Available Use% Mounted on\n/dev/sda1 100 85 15 85% /\n")
        if cmd == ["free", "-b"]:
            return (0, "Mem: 8000000000 2000000000 1000000000 0 5000000000 6000000000\n")
        if cmd[0] == "systemctl":
            return (0, "lighter-capture.service loaded active running Lighter\nhl-capture.service loaded active running HL\n")
        if cmd == ["chronyc", "tracking"]:
            return (127, "chronyc: command not found")
        if cmd == ["timedatectl", "status"]:
            return (0, "System clock synchronized: yes\nNTP service: active\n")
        if cmd == ["timedatectl", "timesync-status"]:
            return (0, "Offset: +1.500ms\nDelay: 2.000ms\nJitter: 0.200ms\n")
        if cmd == ["hostname"]:
            return (0, "info-gw2\n")
        return (1, "unexpected")

    health = p1_preflight.collect_host_health(runner=fake_runner, disk_threshold_pct=80.0)
    assert health["ok"] is False
    assert health["disk"]["ok"] is False
    assert health["memory"]["ok"] is True
    assert health["clock"]["source"] == "timedatectl"
    assert health["clock"]["ok"] is True
    assert health["services"]["lighter-capture.service"]["active"] == "active"
    assert health["hostname"] == "info-gw2"


# ---------------------------------------------------------------------------
# CLI exit code & output file tests
# ---------------------------------------------------------------------------


def test_main_writes_report_and_returns_nonzero_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    out = tmp_path / "preflight.json"

    async def fake_run_preflight(**kwargs: Any) -> dict[str, Any]:
        return {"ok": False, "binance_um_ws": {"ok": False, "geo_blocked": True, "http_status": 451}}

    monkeypatch.setattr(p1_preflight, "run_preflight", fake_run_preflight)
    rc = p1_preflight.main(["--timeout", "5", "--output", str(out)])
    assert rc == 1
    assert out.exists()
    written = json.loads(out.read_text())
    assert written["ok"] is False
    assert written["binance_um_ws"]["http_status"] == 451
    stdout_json = json.loads(capsys.readouterr().out)
    assert stdout_json == written


def test_main_returns_zero_when_all_pass(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    async def fake_run_preflight(**kwargs: Any) -> dict[str, Any]:
        return {"ok": True}

    monkeypatch.setattr(p1_preflight, "run_preflight", fake_run_preflight)
    rc = p1_preflight.main(["--timeout", "5"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True}
