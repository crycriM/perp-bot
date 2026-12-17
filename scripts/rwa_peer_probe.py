"""Read-only paired Lighter and OKX book probe for XAU and NVDA."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable

import aiohttp

LIGHTER = "https://mainnet.zklighter.elliot.ai"
OKX = "https://www.okx.com"
LIGHTER_MARKETS = {"XAU": 92, "NVDA": 110}
OKX_MARKETS = {"XAU-USDT-SWAP": "0.001", "NVDA-USDT-SWAP": "1"}
SYMBOLS = ("lighter:XAU", "lighter:NVDA", "okx:XAU-USDT-SWAP", "okx:NVDA-USDT-SWAP")


def _now_ns() -> tuple[int, int]:
    return time.time_ns(), time.monotonic_ns()


def _levels(values: list, multiplier: str = "1") -> list[list[str]]:
    scale = Decimal(multiplier)
    return [[str(level[0]), format(Decimal(str(level[1])) * scale, "f")] for level in values]


def normalize_book(symbol: str, payload: dict[str, Any], *, size_multiplier: str = "1",
                   started_ns: int, received_ns: int) -> dict[str, Any]:
    data = payload.get("data")
    book = data[0] if isinstance(data, list) and data else payload
    stamp = book.get("ts") or book.get("timestamp")
    return {
        "symbol": symbol, "channel": "rest",
        "recv_ns": datetime.fromtimestamp(received_ns / 1e9, timezone.utc).isoformat(),
        "mono_ns": time.monotonic_ns(), "exchange_ms": int(stamp) if stamp is not None else None,
        "latency_ns": received_ns - started_ns,
        "bids": _levels(book.get("bids") or [], size_multiplier),
        "asks": _levels(book.get("asks") or [], size_multiplier), "error": None,
    }


def failure_row(symbol: str, error: str, *, started_ns: int, received_ns: int) -> dict[str, Any]:
    return {
        "symbol": symbol, "channel": "rest",
        "recv_ns": datetime.fromtimestamp(received_ns / 1e9, timezone.utc).isoformat(),
        "mono_ns": time.monotonic_ns(), "exchange_ms": None,
        "latency_ns": received_ns - started_ns, "bids": [], "asks": [], "error": error,
    }


async def _json(session: aiohttp.ClientSession, url: str, params: dict | None = None) -> dict:
    async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as response:
        response.raise_for_status()
        return await response.json()


async def validate_metadata(session: aiohttp.ClientSession) -> None:
    lighter = await _json(session, f"{LIGHTER}/api/v1/orderBookDetails")
    entries = lighter.get("order_book_details") or []
    for symbol, market_id in LIGHTER_MARKETS.items():
        match = next((e for e in entries if e.get("symbol") == symbol), None)
        if not match or int(match.get("market_id", -1)) != market_id or match.get("status") != "active":
            raise ValueError(f"Lighter metadata mismatch for {symbol}: expected active market {market_id}")
    okx = await _json(session, f"{OKX}/api/v5/public/instruments", {"instType": "SWAP"})
    if str(okx.get("code")) != "0":
        raise ValueError(f"OKX instruments request failed: {okx.get('msg') or okx.get('code')}")
    instruments = {e.get("instId"): e for e in okx.get("data") or []}
    for inst_id in OKX_MARKETS:
        entry = instruments.get(inst_id)
        if not entry or entry.get("state") != "live":
            raise ValueError(f"OKX metadata mismatch for {inst_id}: expected live SWAP instrument")


async def poll_once(session: aiohttp.ClientSession, symbol: str) -> dict[str, Any]:
    started = time.monotonic_ns()
    try:
        if symbol.startswith("lighter:"):
            asset = symbol.split(":", 1)[1]
            data = await _json(session, f"{LIGHTER}/api/v1/orderBookOrders",
                               {"market_id": LIGHTER_MARKETS[asset], "limit": 100})
            rows = data.get("order_book_orders") or data.get("orders") or []
            bids, asks = [], []
            for row in rows:
                level = [str(row.get("price")), str(row.get("remaining_base_amount", row.get("size", "0")))]
                (bids if str(row.get("is_ask", row.get("side", "bid"))).lower() in ("false", "bid", "buy", "0") else asks).append(level)
            data = {"bids": bids, "asks": asks, "timestamp": data.get("timestamp")}
            multiplier = "1"
        else:
            inst_id = symbol.split(":", 1)[1]
            data = await _json(session, f"{OKX}/api/v5/market/books", {"instId": inst_id, "sz": "100"})
            if str(data.get("code")) != "0":
                raise ValueError(f"OKX books request failed: {data.get('msg') or data.get('code')}")
            multiplier = OKX_MARKETS[inst_id]
        received = time.time_ns()
        row = normalize_book(symbol, data, size_multiplier=multiplier,
                             started_ns=started, received_ns=received)
        row["mono_ns"] = time.monotonic_ns()
        return row
    except Exception as exc:
        return failure_row(symbol, str(exc), started_ns=started, received_ns=time.time_ns())


async def peers(session: aiohttp.ClientSession, emit: Callable[[dict[str, Any]], None],
                interval_s: float = 3.0) -> None:
    while True:
        rows = await asyncio.gather(*(poll_once(session, symbol) for symbol in SYMBOLS))
        for row in rows:
            emit(row)
        await asyncio.sleep(interval_s)


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        await validate_metadata(session)
        await peers(session, lambda row: print(__import__("json").dumps(row, separators=(",", ":"))))


if __name__ == "__main__":
    asyncio.run(main())
