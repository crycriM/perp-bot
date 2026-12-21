#!/usr/bin/env python3
"""Read-only P1 preflight probe for venue WS/REST access and host health.

Uses pure stdlib + aiohttp so it can run locally or be piped read-only to
``info-gw2`` via ``ssh -o BatchMode=yes info-gw2 '<venv>/python - --timeout 12'``.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import math
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import aiohttp

OKX_INSTRUMENTS_URL = "https://www.okx.com/api/v5/public/instruments?instType=SWAP"
OKX_INST_IDS: tuple[str, ...] = ("BTC-USDT-SWAP", "ETH-USDT-SWAP", "SOL-USDT-SWAP")
OKX_REQUIRED_FIELDS: tuple[str, ...] = ("ctVal", "tickSz", "lotSz", "minSz", "ctMult", "settleCcy")

OKX_PUBLIC_WS_URL = "wss://ws.okx.com:8443/ws/v5/public"
OKX_WS_INST_ID = "ETH-USDT-SWAP"
OKX_WS_CHANNELS: tuple[str, ...] = ("bbo-tbt", "books5", "trades")

BINANCE_UM_PUBLIC_STREAMS: tuple[str, ...] = (
    "ethusdt@bookTicker",
    "ethusdt@depth5@100ms",
)
BINANCE_UM_MARKET_STREAMS: tuple[str, ...] = ("ethusdt@aggTrade",)
BINANCE_UM_STREAMS: tuple[str, ...] = (
    BINANCE_UM_PUBLIC_STREAMS + BINANCE_UM_MARKET_STREAMS
)
BINANCE_UM_PUBLIC_WS_URL = (
    "wss://fstream.binance.com/public/stream?streams="
    + "/".join(BINANCE_UM_PUBLIC_STREAMS)
)
BINANCE_UM_MARKET_WS_URL = (
    "wss://fstream.binance.com/market/stream?streams="
    + "/".join(BINANCE_UM_MARKET_STREAMS)
)
BINANCE_SPOT_FX_WS_URL = "wss://stream.binance.com:9443/ws/usdcusdt@bookTicker"

DEFAULT_DISK_THRESHOLD_PCT = 80.0
DEFAULT_TIMEOUT_S = 12.0


# ---------------------------------------------------------------------------
# OKX REST instruments
# ---------------------------------------------------------------------------


def parse_okx_instruments(
    payload: dict[str, Any],
    inst_ids: tuple[str, ...] = OKX_INST_IDS,
) -> tuple[dict[str, dict[str, str]], list[str]]:
    """Extract required contract specs for target OKX SWAP instruments."""
    rows = payload.get("data") or []
    by_id: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("instId"):
            by_id[str(row["instId"])] = row

    parsed: dict[str, dict[str, str]] = {}
    missing: list[str] = []
    for inst_id in inst_ids:
        row = by_id.get(inst_id)
        if row is None:
            missing.append(inst_id)
            continue
        spec: dict[str, str] = {}
        incomplete = False
        for field in OKX_REQUIRED_FIELDS:
            val = row.get(field)
            if val is None or str(val) == "":
                incomplete = True
                break
            spec[field] = str(val)
        if incomplete:
            missing.append(inst_id)
            continue
        parsed[inst_id] = spec
    return parsed, missing


async def check_okx_instruments(
    session: aiohttp.ClientSession,
    *,
    url: str = OKX_INSTRUMENTS_URL,
    timeout: float = DEFAULT_TIMEOUT_S,
    inst_ids: tuple[str, ...] = OKX_INST_IDS,
) -> dict[str, Any]:
    """Fetch and validate OKX public SWAP instrument metadata."""
    result: dict[str, Any] = {
        "ok": False,
        "url": url,
        "http_status": None,
        "instruments": {},
        "missing": list(inst_ids),
        "error": None,
    }
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            result["http_status"] = resp.status
            if resp.status != 200:
                body = await resp.text()
                result["error"] = f"HTTP {resp.status}: {body[:240]}"
                return result
            payload = await resp.json(content_type=None)
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result

    if not isinstance(payload, dict):
        result["error"] = f"Unexpected JSON root type: {type(payload).__name__}"
        return result

    code = str(payload.get("code", ""))
    if code != "0":
        result["error"] = f"OKX API error code={code}: {payload.get('msg', '')}"
        return result

    parsed, missing = parse_okx_instruments(payload, inst_ids=inst_ids)
    result["instruments"] = parsed
    result["missing"] = missing
    result["ok"] = len(missing) == 0
    if missing:
        result["error"] = f"Missing or incomplete instruments: {', '.join(missing)}"
    return result


# ---------------------------------------------------------------------------
# OKX Public WebSocket
# ---------------------------------------------------------------------------


async def check_okx_ws(
    session: aiohttp.ClientSession,
    *,
    url: str = OKX_PUBLIC_WS_URL,
    inst_id: str = OKX_WS_INST_ID,
    channels: tuple[str, ...] = OKX_WS_CHANNELS,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Subscribe to OKX public channels and verify frames arrive on each."""
    t0 = time.monotonic()
    counts: dict[str, int] = {ch: 0 for ch in channels}
    subscribe_acks: list[str] = []
    events: list[dict[str, Any]] = []
    result: dict[str, Any] = {
        "ok": False,
        "url": url,
        "inst_id": inst_id,
        "http_status": None,
        "geo_blocked": False,
        "channel_counts": counts,
        "missing_channels": list(channels),
        "subscribe_acks": subscribe_acks,
        "events": events,
        "elapsed_s": 0.0,
        "error": None,
    }
    sub_msg = {
        "op": "subscribe",
        "args": [{"channel": ch, "instId": inst_id} for ch in channels],
    }

    try:
        async with session.ws_connect(url, heartbeat=15.0) as ws:
            await ws.send_json(sub_msg)
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    msg = await ws.receive(timeout=remaining)
                except asyncio.TimeoutError:
                    break

                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    event = payload.get("event")
                    if event == "subscribe":
                        ch = (payload.get("arg") or {}).get("channel")
                        if ch:
                            subscribe_acks.append(str(ch))
                        continue
                    if event == "error":
                        events.append(payload)
                        continue
                    ch = (payload.get("arg") or {}).get("channel")
                    data = payload.get("data")
                    if ch in counts and isinstance(data, list) and len(data) > 0:
                        counts[ch] += 1
                        if all(v >= 1 for v in counts.values()):
                            break
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    result["error"] = f"WebSocket closed early: {msg.data}"
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    result["error"] = f"WebSocket error: {msg.data}"
                    break
    except aiohttp.WSServerHandshakeError as exc:
        result["http_status"] = exc.status
        result["geo_blocked"] = exc.status == 451
        result["error"] = f"HTTP {exc.status}: {exc.message}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"

    missing = [ch for ch in channels if counts[ch] < 1]
    result["missing_channels"] = missing
    result["elapsed_s"] = round(time.monotonic() - t0, 3)
    result["ok"] = len(missing) == 0 and result["error"] is None
    if result["error"] is None and missing:
        result["error"] = f"Missing frames for channels: {', '.join(missing)}"
    return result


# ---------------------------------------------------------------------------
# Binance USDⓈ-M Futures WebSocket
# ---------------------------------------------------------------------------


def parse_binance_agg_trade_side(data: dict[str, Any]) -> str:
    """Map Binance aggTrade buyer-is-maker flag ``m`` to aggressor side."""
    if "m" not in data or not isinstance(data["m"], bool):
        raise ValueError(f"aggTrade missing boolean 'm' field: {data!r}")
    return "sell" if data["m"] else "buy"


async def _probe_binance_um_endpoint(
    session: aiohttp.ClientSession,
    *,
    url: str,
    streams: tuple[str, ...],
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Connect to a single Binance USDⓈ-M combined stream endpoint."""
    t0 = time.monotonic()
    counts: dict[str, int] = {s: 0 for s in streams}
    agg_trade_sides: dict[str, int] = {"buy": 0, "sell": 0}
    agg_trade_m_valid = False
    agg_trade_m_errors = 0
    requires_agg = any(s.endswith("@aggTrade") for s in streams)
    result: dict[str, Any] = {
        "ok": False,
        "url": url,
        "http_status": None,
        "geo_blocked": False,
        "stream_counts": counts,
        "missing_streams": list(streams),
        "agg_trade_m_valid": False,
        "agg_trade_m_errors": 0,
        "agg_trade_sides": agg_trade_sides,
        "elapsed_s": 0.0,
        "error": None,
    }

    try:
        async with session.ws_connect(url, heartbeat=15.0) as ws:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    msg = await ws.receive(timeout=remaining)
                except asyncio.TimeoutError:
                    break

                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    stream = payload.get("stream")
                    data = payload.get("data")
                    if stream in counts and isinstance(data, dict):
                        counts[stream] += 1
                        if stream.endswith("@aggTrade"):
                            try:
                                side = parse_binance_agg_trade_side(data)
                                agg_trade_sides[side] += 1
                                agg_trade_m_valid = True
                            except ValueError:
                                agg_trade_m_errors += 1
                        if all(v >= 1 for v in counts.values()) and (
                            agg_trade_m_valid or not requires_agg
                        ):
                            break
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    result["error"] = f"WebSocket closed early: {msg.data}"
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    result["error"] = f"WebSocket error: {msg.data}"
                    break
    except aiohttp.WSServerHandshakeError as exc:
        result["http_status"] = exc.status
        result["geo_blocked"] = exc.status == 451
        result["error"] = f"HTTP {exc.status}: {exc.message}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"

    missing = [s for s in streams if counts[s] < 1]
    result["missing_streams"] = missing
    result["agg_trade_m_valid"] = agg_trade_m_valid
    result["agg_trade_m_errors"] = agg_trade_m_errors
    result["elapsed_s"] = round(time.monotonic() - t0, 3)

    result["ok"] = (
        len(missing) == 0
        and result["error"] is None
        and (agg_trade_m_valid or not requires_agg)
    )
    if result["error"] is None:
        if missing:
            result["error"] = f"Missing frames for streams: {', '.join(missing)}"
        elif requires_agg and not agg_trade_m_valid:
            result["error"] = "aggTrade frames received without valid boolean 'm' flag"
    return result


async def check_binance_um_ws(
    session: aiohttp.ClientSession,
    *,
    public_url: str = BINANCE_UM_PUBLIC_WS_URL,
    market_url: str = BINANCE_UM_MARKET_WS_URL,
    public_streams: tuple[str, ...] = BINANCE_UM_PUBLIC_STREAMS,
    market_streams: tuple[str, ...] = BINANCE_UM_MARKET_STREAMS,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Connect to Binance USDⓈ-M split public/market streams and verify frames + aggTrade ``m``."""
    t0 = time.monotonic()
    public_res, market_res = await asyncio.gather(
        _probe_binance_um_endpoint(
            session, url=public_url, streams=public_streams, timeout=timeout
        ),
        _probe_binance_um_endpoint(
            session, url=market_url, streams=market_streams, timeout=timeout
        ),
    )

    stream_counts = {**public_res["stream_counts"], **market_res["stream_counts"]}
    missing_streams = public_res["missing_streams"] + market_res["missing_streams"]
    statuses = [s for s in (public_res["http_status"], market_res["http_status"]) if s is not None]
    http_status = 451 if 451 in statuses else (statuses[0] if statuses else None)
    errors = [
        f"{label}: {res['error']}"
        for label, res in (("public", public_res), ("market", market_res))
        if res["error"]
    ]
    return {
        "ok": bool(public_res["ok"] and market_res["ok"]),
        "public_url": public_url,
        "market_url": market_url,
        "http_status": http_status,
        "geo_blocked": bool(public_res["geo_blocked"] or market_res["geo_blocked"]),
        "stream_counts": stream_counts,
        "missing_streams": missing_streams,
        "agg_trade_m_valid": market_res["agg_trade_m_valid"],
        "agg_trade_m_errors": market_res["agg_trade_m_errors"],
        "agg_trade_sides": market_res["agg_trade_sides"],
        "elapsed_s": round(time.monotonic() - t0, 3),
        "endpoints": {
            "public": public_res,
            "market": market_res,
        },
        "error": "; ".join(errors) if errors else None,
    }


# ---------------------------------------------------------------------------
# Binance Spot FX WebSocket (USDCUSDT)
# ---------------------------------------------------------------------------


async def check_binance_spot_fx_ws(
    session: aiohttp.ClientSession,
    *,
    url: str = BINANCE_SPOT_FX_WS_URL,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Connect to Binance Spot ``USDCUSDT`` bookTicker and verify BBO frames."""
    t0 = time.monotonic()
    frame_count = 0
    last_bid: float | None = None
    last_ask: float | None = None
    last_mid: float | None = None
    result: dict[str, Any] = {
        "ok": False,
        "url": url,
        "http_status": None,
        "geo_blocked": False,
        "frame_count": 0,
        "last_bid": None,
        "last_ask": None,
        "last_mid": None,
        "elapsed_s": 0.0,
        "error": None,
    }

    try:
        async with session.ws_connect(url, heartbeat=15.0) as ws:
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    msg = await ws.receive(timeout=remaining)
                except asyncio.TimeoutError:
                    break

                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    data = payload.get("data", payload) if isinstance(payload, dict) else {}
                    if not isinstance(data, dict):
                        continue
                    try:
                        bid = float(data["b"])
                        ask = float(data["a"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0:
                        frame_count += 1
                        last_bid = bid
                        last_ask = ask
                        last_mid = (bid + ask) / 2.0
                        if frame_count >= 3:
                            break
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    result["error"] = f"WebSocket closed early: {msg.data}"
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    result["error"] = f"WebSocket error: {msg.data}"
                    break
    except aiohttp.WSServerHandshakeError as exc:
        result["http_status"] = exc.status
        result["geo_blocked"] = exc.status == 451
        result["error"] = f"HTTP {exc.status}: {exc.message}"
    except Exception as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"

    result["frame_count"] = frame_count
    result["last_bid"] = last_bid
    result["last_ask"] = last_ask
    result["last_mid"] = last_mid
    result["elapsed_s"] = round(time.monotonic() - t0, 3)
    result["ok"] = frame_count >= 1 and last_mid is not None and result["error"] is None
    if result["error"] is None and frame_count < 1:
        result["error"] = "No valid USDCUSDT bookTicker frames received"
    return result


# ---------------------------------------------------------------------------
# Host health / clock parsers
# ---------------------------------------------------------------------------


def parse_df_root(text: str, *, max_used_pct: float = DEFAULT_DISK_THRESHOLD_PCT) -> dict[str, Any]:
    """Parse ``df -B1 /`` output and evaluate against disk threshold."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 2:
        return {"ok": False, "error": "Unexpected df output", "threshold_pct": max_used_pct}
    # Drop header line; join tokens so wrapped device names parse cleanly.
    tokens = " ".join(lines[1:]).split()
    if len(tokens) < 6:
        return {"ok": False, "error": f"Insufficient df columns: {tokens!r}", "threshold_pct": max_used_pct}
    filesystem, total_s, used_s, avail_s, pct_s, mount = tokens[:6]
    try:
        total_bytes = int(total_s)
        used_bytes = int(used_s)
        avail_bytes = int(avail_s)
        reported_use_pct = int(pct_s.rstrip("%"))
    except ValueError as exc:
        return {"ok": False, "error": f"Failed parsing df numbers: {exc}", "threshold_pct": max_used_pct}

    used_pct = (
        round((used_bytes / (used_bytes + avail_bytes)) * 100.0, 2)
        if (used_bytes + avail_bytes) > 0
        else float(reported_use_pct)
    )
    ok = used_pct < max_used_pct and reported_use_pct < max_used_pct
    return {
        "ok": ok,
        "filesystem": filesystem,
        "mount": mount,
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "avail_bytes": avail_bytes,
        "total_gb": round(total_bytes / (1024**3), 4),
        "used_gb": round(used_bytes / (1024**3), 4),
        "free_gb": round(avail_bytes / (1024**3), 4),
        "used_pct": used_pct,
        "reported_use_pct": reported_use_pct,
        "threshold_pct": max_used_pct,
        "error": None if ok else f"Root disk usage {max(used_pct, reported_use_pct):.2f}% >= {max_used_pct:.1f}%",
    }


def parse_free_b(text: str) -> dict[str, Any]:
    """Parse ``free -b`` output."""
    result: dict[str, Any] = {"ok": False, "error": None}
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("Mem:"):
            parts = line.split()
            if len(parts) < 4:
                continue
            total_b = int(parts[1])
            used_b = int(parts[2])
            free_b = int(parts[3])
            avail_b = int(parts[6]) if len(parts) >= 7 else free_b
            result.update({
                "ok": True,
                "total_bytes": total_b,
                "used_bytes": used_b,
                "free_bytes": free_b,
                "available_bytes": avail_b,
                "total_mib": round(total_b / (1024**2), 1),
                "used_mib": round(used_b / (1024**2), 1),
                "free_mib": round(free_b / (1024**2), 1),
                "available_mib": round(avail_b / (1024**2), 1),
            })
        elif line.startswith("Swap:"):
            parts = line.split()
            if len(parts) >= 4:
                result["swap_total_bytes"] = int(parts[1])
                result["swap_used_bytes"] = int(parts[2])
                result["swap_free_bytes"] = int(parts[3])
    if not result["ok"]:
        result["error"] = "Mem: line not found in free -b output"
    return result


def parse_systemd_services(text: str) -> dict[str, dict[str, str]]:
    """Parse ``systemctl list-units --type=service --all --no-pager --no-legend``."""
    services: dict[str, dict[str, str]] = {}
    for raw in text.splitlines():
        line = raw.strip().lstrip("●*").strip()
        if not line:
            continue
        parts = line.split(None, 4)
        if len(parts) < 4:
            continue
        unit, load, active, sub = parts[:4]
        desc = parts[4] if len(parts) >= 5 else ""
        if not unit.endswith(".service"):
            continue
        services[unit] = {
            "load": load,
            "active": active,
            "sub": sub,
            "description": desc,
        }
    return services


def _parse_seconds_field_ms(raw: str) -> float | None:
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*seconds?", raw)
    if not m:
        return None
    return float(m.group(1)) * 1000.0


def parse_chronyc_tracking(text: str) -> dict[str, Any]:
    """Parse ``chronyc tracking`` output into clock offset and error bound (ms)."""
    fields: dict[str, str] = {}
    for raw in text.splitlines():
        if ":" not in raw:
            continue
        key, val = raw.split(":", 1)
        fields[key.strip().lower()] = val.strip()

    if not fields:
        return {"ok": False, "source": "chronyc", "synchronized": False, "error": "Empty chronyc output"}

    offset_ms: float | None = None
    sys_time = fields.get("system time", "")
    m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*seconds?\s+(fast|slow)", sys_time, re.IGNORECASE)
    if m:
        mag_ms = float(m.group(1)) * 1000.0
        offset_ms = mag_ms if m.group(2).lower() == "fast" else -mag_ms

    root_delay_ms = _parse_seconds_field_ms(fields.get("root delay", ""))
    root_disp_ms = _parse_seconds_field_ms(fields.get("root dispersion", ""))
    last_offset_ms = _parse_seconds_field_ms(fields.get("last offset", ""))
    rms_offset_ms = _parse_seconds_field_ms(fields.get("rms offset", ""))

    stratum: int | None = None
    if "stratum" in fields:
        try:
            stratum = int(fields["stratum"].split()[0])
        except ValueError:
            stratum = None

    leap_status = fields.get("leap status", "")
    synchronized = leap_status.lower() == "normal" and (stratum is None or stratum > 0)

    bound_ms: float | None = None
    if offset_ms is not None:
        bound_ms = (
            abs(offset_ms)
            + (root_disp_ms if root_disp_ms is not None else 0.0)
            + 0.5 * (root_delay_ms if root_delay_ms is not None else 0.0)
        )

    ok = synchronized and offset_ms is not None
    return {
        "ok": ok,
        "source": "chronyc",
        "synchronized": synchronized,
        "stratum": stratum,
        "leap_status": leap_status,
        "reference_id": fields.get("reference id"),
        "offset_ms": round(offset_ms, 6) if offset_ms is not None else None,
        "last_offset_ms": round(last_offset_ms, 6) if last_offset_ms is not None else None,
        "rms_offset_ms": round(rms_offset_ms, 6) if rms_offset_ms is not None else None,
        "root_delay_ms": round(root_delay_ms, 6) if root_delay_ms is not None else None,
        "root_dispersion_ms": round(root_disp_ms, 6) if root_disp_ms is not None else None,
        "bound_ms": round(bound_ms, 6) if bound_ms is not None else None,
        "error": None if ok else f"chronyc not synchronized (leap={leap_status!r}, stratum={stratum!r})",
    }


def _parse_duration_ms(raw: str) -> float | None:
    m = re.match(r"^\s*([+-]?\d+(?:\.\d+)?)\s*(us|µs|ms|s|min)\b", raw, re.IGNORECASE)
    if not m:
        return None
    val = float(m.group(1))
    unit = m.group(2).lower()
    if unit in ("us", "µs"):
        return val / 1000.0
    if unit == "ms":
        return val
    if unit == "s":
        return val * 1000.0
    if unit == "min":
        return val * 60_000.0
    return None


def parse_timedatectl_status(status_text: str, timesync_text: str = "") -> dict[str, Any]:
    """Parse ``timedatectl status`` (and optional ``timesync-status``)."""
    fields: dict[str, str] = {}
    for raw in status_text.splitlines():
        if ":" not in raw:
            continue
        k, v = raw.split(":", 1)
        fields[k.strip().lower()] = v.strip()

    sync_val = fields.get("system clock synchronized", "").lower()
    ntp_val = fields.get("ntp service", "").lower()
    synchronized = sync_val == "yes"
    ntp_active = ntp_val == "active"

    ts_fields: dict[str, str] = {}
    for raw in timesync_text.splitlines():
        if ":" not in raw:
            continue
        k, v = raw.split(":", 1)
        ts_fields[k.strip().lower()] = v.strip()

    offset_ms = _parse_duration_ms(ts_fields["offset"]) if "offset" in ts_fields else None
    delay_ms = _parse_duration_ms(ts_fields["delay"]) if "delay" in ts_fields else None
    jitter_ms = _parse_duration_ms(ts_fields["jitter"]) if "jitter" in ts_fields else None
    bound_ms: float | None = None
    if offset_ms is not None:
        bound_ms = (
            abs(offset_ms)
            + (jitter_ms if jitter_ms is not None else 0.0)
            + 0.5 * (delay_ms if delay_ms is not None else 0.0)
        )

    return {
        "ok": synchronized,
        "source": "timedatectl",
        "synchronized": synchronized,
        "ntp_active": ntp_active,
        "offset_ms": round(offset_ms, 6) if offset_ms is not None else None,
        "root_delay_ms": round(delay_ms, 6) if delay_ms is not None else None,
        "root_dispersion_ms": round(jitter_ms, 6) if jitter_ms is not None else None,
        "bound_ms": round(bound_ms, 6) if bound_ms is not None else None,
        "server": ts_fields.get("server"),
        "error": None if synchronized else f"timedatectl not synchronized (sync={sync_val!r}, ntp={ntp_val!r})",
    }


def _default_runner(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr if proc.returncode != 0 else "")
    except FileNotFoundError:
        return 127, f"{cmd[0]}: command not found"
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def collect_host_health(
    *,
    runner: Callable[[list[str]], tuple[int, str]] | None = None,
    disk_threshold_pct: float = DEFAULT_DISK_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Collect read-only disk, RAM, systemd service, and clock-sync diagnostics."""
    run = runner or _default_runner

    rc_host, out_host = run(["hostname"])
    hostname = out_host.strip().splitlines()[0] if rc_host == 0 and out_host.strip() else None

    rc_df, out_df = run(["df", "-B1", "/"])
    disk = (
        parse_df_root(out_df, max_used_pct=disk_threshold_pct)
        if rc_df == 0
        else {"ok": False, "error": f"df failed ({rc_df}): {out_df.strip()}", "threshold_pct": disk_threshold_pct}
    )

    rc_free, out_free = run(["free", "-b"])
    memory = (
        parse_free_b(out_free)
        if rc_free == 0
        else {"ok": False, "error": f"free failed ({rc_free}): {out_free.strip()}"}
    )

    rc_svc, out_svc = run([
        "systemctl",
        "list-units",
        "--type=service",
        "--all",
        "--no-pager",
        "--no-legend",
        "lighter-capture*",
        "hl-capture*",
        "solana-*",
    ])
    services = parse_systemd_services(out_svc) if rc_svc == 0 else {}
    services_error = None if rc_svc == 0 else f"systemctl failed ({rc_svc}): {out_svc.strip()}"

    rc_chrony, out_chrony = run(["chronyc", "tracking"])
    if rc_chrony == 0:
        clock = parse_chronyc_tracking(out_chrony)
    else:
        rc_td, out_td = run(["timedatectl", "status"])
        if rc_td == 0:
            rc_ts, out_ts = run(["timedatectl", "timesync-status"])
            clock = parse_timedatectl_status(out_td, out_ts if rc_ts == 0 else "")
        else:
            clock = {
                "ok": False,
                "source": "unavailable",
                "synchronized": False,
                "offset_ms": None,
                "bound_ms": None,
                "error": f"chronyc ({rc_chrony}): {out_chrony.strip()}; timedatectl ({rc_td}): {out_td.strip()}",
            }

    return {
        "ok": bool(disk.get("ok") and memory.get("ok") and clock.get("ok")),
        "hostname": hostname,
        "disk": disk,
        "memory": memory,
        "services": services,
        "services_error": services_error,
        "clock": clock,
    }


# ---------------------------------------------------------------------------
# Orchestration & CLI
# ---------------------------------------------------------------------------


async def run_preflight(
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
    disk_threshold_pct: float = DEFAULT_DISK_THRESHOLD_PCT,
) -> dict[str, Any]:
    """Run all network and host preflight checks and return a structured report."""
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    conn_timeout = aiohttp.ClientTimeout(total=timeout + 5.0)
    headers = {"User-Agent": "perp-bot-p1-preflight/1.0"}

    async with aiohttp.ClientSession(timeout=conn_timeout, headers=headers) as session:
        okx_rest, okx_ws, binance_um_ws, binance_spot_ws = await asyncio.gather(
            check_okx_instruments(session, timeout=timeout),
            check_okx_ws(session, timeout=timeout),
            check_binance_um_ws(session, timeout=timeout),
            check_binance_spot_fx_ws(session, timeout=timeout),
        )

    host = collect_host_health(disk_threshold_pct=disk_threshold_pct)
    finished_at = dt.datetime.now(dt.timezone.utc).isoformat()

    overall_ok = all([
        okx_rest["ok"],
        okx_ws["ok"],
        binance_um_ws["ok"],
        binance_spot_ws["ok"],
        host["ok"],
    ])

    return {
        "ok": overall_ok,
        "started_at_utc": started_at,
        "finished_at_utc": finished_at,
        "timeout_s": timeout,
        "okx_rest": okx_rest,
        "okx_ws": okx_ws,
        "binance_um_ws": binance_um_ws,
        "binance_spot_ws": binance_spot_ws,
        "host": host,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only P1 preflight probe for OKX/Binance WS+REST and host health."
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"Per-check network timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--disk-threshold-pct",
        type=float,
        default=DEFAULT_DISK_THRESHOLD_PCT,
        help=f"Root disk used%% circuit-breaker threshold (default: {DEFAULT_DISK_THRESHOLD_PCT}).",
    )
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help="Optional path to write the structured JSON report.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(
        run_preflight(
            timeout=args.timeout,
            disk_threshold_pct=args.disk_threshold_pct,
        )
    )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
