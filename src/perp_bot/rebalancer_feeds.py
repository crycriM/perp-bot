"""Live Hyperliquid feeds for `BasketRebalancer`.

These providers bind the rebalancer to real account positions and mids.
They take
an already-constructed HL `Info`-like object (duck-typed: `user_state`,
`spot_user_state`, `all_mids`) so the module stays import-light and testable
without the SDK or the network.
"""

from __future__ import annotations

import asyncio


def hl_position_provider(info, addresses: dict[str, str]):
    """Provider `(account_id, coin) -> (signed_base_size, equity_usd)`.

    Equity is the unified-account spot USDC total: on HL unified accounts the
    perp `marginSummary.accountValue` only covers allocated margin (+PnL), so
    the keeper and this rebalancer must both use the marked spot total.
    """

    async def provider(account_id: str, coin: str) -> tuple[float, float]:
        address = addresses[account_id]  # KeyError is the loud failure
        perp = await asyncio.to_thread(info.user_state, address)
        position = 0.0
        for entry in perp.get("assetPositions") or []:
            pos = entry.get("position", {})
            if pos.get("coin") == coin:
                position += float(pos.get("szi", 0.0))
        spot = await asyncio.to_thread(info.spot_user_state, address)
        usdc = next(
            (b for b in spot.get("balances", []) if b.get("coin") == "USDC"), {},
        )
        return position, float(usdc.get("total", 0.0))

    return provider


def hl_price_provider(info):
    """Provider `coin -> mid price`; missing coin raises instead of guessing."""

    async def provider(coin: str) -> float:
        mids = await asyncio.to_thread(info.all_mids)
        if coin not in mids:
            raise ValueError(f"no Hyperliquid mid for {coin} (got {sorted(mids)[:8]}…)")
        return float(mids[coin])

    return provider


def hl_cycle_providers(info, addresses: dict[str, str]):
    """Cycle-cached `(position_provider, price_provider, reset_cycle)` triple.

    Reads `user_state` and `spot_user_state` at most once per account and
    `all_mids` at most once per cycle, off the event loop via `asyncio.to_thread`.
    Call `reset_cycle()` at the start of each rebalancer cycle.
    """
    account_cache: dict[str, tuple[dict[str, float], float]] = {}
    mids_cache: list[dict[str, str] | None] = [None]

    def reset_cycle() -> None:
        account_cache.clear()
        mids_cache[0] = None

    async def position_provider(account_id: str, coin: str) -> tuple[float, float]:
        if account_id not in account_cache:
            address = addresses[account_id]
            perp = await asyncio.to_thread(info.user_state, address)
            spot = await asyncio.to_thread(info.spot_user_state, address)
            positions: dict[str, float] = {}
            for entry in perp.get("assetPositions") or []:
                pos = entry.get("position", {})
                c = pos.get("coin")
                if c:
                    positions[c] = positions.get(c, 0.0) + float(pos.get("szi", 0.0))
            usdc = next(
                (b for b in spot.get("balances", []) if b.get("coin") == "USDC"), {},
            )
            account_cache[account_id] = (positions, float(usdc.get("total", 0.0)))
        positions, equity = account_cache[account_id]
        return positions.get(coin, 0.0), equity

    async def price_provider(coin: str) -> float:
        if mids_cache[0] is None:
            mids_cache[0] = await asyncio.to_thread(info.all_mids)
        mids = mids_cache[0]
        if coin not in mids:
            raise ValueError(f"no Hyperliquid mid for {coin} (got {sorted(mids)[:8]}…)")
        return float(mids[coin])

    return position_provider, price_provider, reset_cycle


__all__ = ["hl_position_provider", "hl_price_provider", "hl_cycle_providers"]
