#!/usr/bin/env python
"""Snapshot Lighter perp market rules from /api/v1/orderBookDetails."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from capture_lighter_lob import DEFAULT_SYMBOLS, MAINNET_REST

ORDER_BOOK_DETAILS_URL = f"{MAINNET_REST}/api/v1/orderBookDetails"
TARGET_SYMBOLS = tuple(sym for sym in DEFAULT_SYMBOLS if sym != "NATGAS")
REQUIRED_FIELDS = (
    "market_id",
    "status",
    "price_decimals",
    "size_decimals",
    "min_base_amount",
    "min_quote_amount",
    "maker_fee",
    "taker_fee",
    "min_initial_margin_fraction",
)


def _require_int(entry: dict[str, Any], field: str, symbol: str, *, minimum: int = 0) -> int:
    val = entry.get(field)
    if isinstance(val, bool) or not isinstance(val, int) or val < minimum:
        raise ValueError(f"{symbol}: invalid or missing integer field {field!r}: {val!r}")
    return val


def _require_decimal(entry: dict[str, Any], field: str, symbol: str, *, positive: bool = False) -> Decimal:
    val = entry.get(field)
    if val is None or isinstance(val, bool) or str(val).strip() == "":
        raise ValueError(f"{symbol}: missing required field {field!r}")
    try:
        dec = Decimal(str(val))
    except InvalidOperation as exc:
        raise ValueError(f"{symbol}: non-numeric field {field!r}: {val!r}") from exc
    if not dec.is_finite() or (positive and dec <= 0):
        raise ValueError(f"{symbol}: out-of-range field {field!r}: {val!r}")
    return dec


def _parse_market(entry: dict[str, Any], symbol: str) -> dict[str, Any]:
    for field in REQUIRED_FIELDS:
        if field not in entry or entry[field] is None:
            raise ValueError(f"{symbol}: missing required field {field!r}")
    status = entry["status"]
    if status != "active":
        raise ValueError(f"{symbol}: expected status 'active', got {status!r}")

    market_id = _require_int(entry, "market_id", symbol, minimum=0)
    price_decimals = _require_int(entry, "price_decimals", symbol, minimum=0)
    size_decimals = _require_int(entry, "size_decimals", symbol, minimum=0)
    min_base = _require_decimal(entry, "min_base_amount", symbol, positive=True)
    min_quote = _require_decimal(entry, "min_quote_amount", symbol, positive=True)
    maker_fee_pct = _require_decimal(entry, "maker_fee", symbol)
    taker_fee_pct = _require_decimal(entry, "taker_fee", symbol)
    min_imf = _require_int(entry, "min_initial_margin_fraction", symbol, minimum=1)

    max_leverage = 10000.0 / min_imf
    supports_4x = min_imf <= 2500
    if not supports_4x:
        print(
            f"WARNING: {symbol} max_leverage={max_leverage:.4f}x < 4x "
            f"(min_initial_margin_fraction={min_imf})",
            file=sys.stderr,
        )

    return {
        "market_id": market_id,
        "status": status,
        "price_decimals": price_decimals,
        "size_decimals": size_decimals,
        "price_tick": float(Decimal(10) ** (-price_decimals)),
        "size_step": float(Decimal(10) ** (-size_decimals)),
        "min_base_amount": float(min_base),
        "min_notional": float(min_quote),
        "maker_fee": str(entry["maker_fee"]),
        "taker_fee": str(entry["taker_fee"]),
        "maker_fee_bps": float(maker_fee_pct * 100),
        "taker_fee_bps": float(taker_fee_pct * 100),
        "min_initial_margin_fraction": min_imf,
        "max_leverage": max_leverage,
        "supports_4x": supports_4x,
    }


def build_snapshot(
    raw_bytes: bytes,
    *,
    fetched_at: str,
    source: str = ORDER_BOOK_DETAILS_URL,
    symbols: tuple[str, ...] = TARGET_SYMBOLS,
) -> dict[str, Any]:
    datetime.fromisoformat(fetched_at)
    payload = json.loads(raw_bytes.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("orderBookDetails payload must be a JSON object")
    if "code" in payload and str(payload["code"]) != "200":
        raise ValueError(f"orderBookDetails response code is not 200: {payload['code']!r}")
    details = payload.get("order_book_details")
    if not isinstance(details, list):
        raise ValueError("orderBookDetails payload missing 'order_book_details' list")

    target_set = set(symbols)
    perps: dict[str, dict[str, Any]] = {}
    for entry in details:
        if not isinstance(entry, dict) or entry.get("market_type") != "perp":
            continue
        sym = entry.get("symbol")
        if isinstance(sym, str) and sym in target_set:
            if sym in perps:
                raise ValueError(f"duplicate perp market in order_book_details: {sym}")
            perps[sym] = entry

    markets: dict[str, dict[str, Any]] = {}
    for sym in symbols:
        if sym not in perps:
            raise ValueError(f"missing perp market in order_book_details: {sym}")
        markets[sym] = _parse_market(perps[sym], sym)

    return {
        "source": source,
        "fetched_at": fetched_at,
        "input_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "fee_unit_note": "maker_fee/taker_fee raw strings are percent; bps = percent * 100",
        "markets": markets,
    }


def fetch_order_book_details(timeout: float = 10.0) -> bytes:
    request = urllib.request.Request(ORDER_BOOK_DETAILS_URL, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, help="Saved orderBookDetails JSON response")
    parser.add_argument("--fetched-at", help="ISO-8601 UTC timestamp for the snapshot")
    parser.add_argument("--out", type=Path, required=True, help="Output JSON snapshot path")
    args = parser.parse_args(argv)

    if args.input is not None:
        if not args.fetched_at:
            parser.error("--fetched-at is required when --input is provided")
        raw_bytes = args.input.read_bytes()
        fetched_at = args.fetched_at
    else:
        raw_bytes = fetch_order_book_details()
        fetched_at = args.fetched_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    snapshot = build_snapshot(raw_bytes, fetched_at=fetched_at, source=ORDER_BOOK_DETAILS_URL)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(snapshot, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
