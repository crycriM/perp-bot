"""
Configuration helpers for ETH/SOL perp MM on Hyperliquid.

Preferred layout (2026-12-14): ``get_single_account_configs()`` — one net
cross-margin subaccount (default ``e2_mm1``) quoting both ETH and SOL around
``target_inventory = 0.0``. Resting bids and asks coexist at zero inventory
backed by USDC IM, and opposing fills auto-net.

Legacy layout (deprecated for neutral MM): ``get_basket_configs()`` — retained
only for existing ``run_rebalancer_shadow.py`` references.
"""

from mm_core.inventory import Caps
from perp_bot.config import PerpPairConfig


def get_single_account_configs(account_id: str = "e2_mm1") -> list[PerpPairConfig]:
    """Return flat-target ETH/SOL configs on one net cross-margin subaccount.

    Uses fixed-spread pricing with Hyperliquid venue ticks and fee+edge floor
    so quotes sit cleanly inside Hyperliquid's oracle band rather than using
    legacy 15m-candle Guéant parameters.
    """
    return [
        PerpPairConfig(
            coin="ETH",
            exchange="hyperliquid",
            account_id=account_id,
            pricing_model="fixed",
            fixed_half_spread_bps=8.0,
            maker_fee_bps=1.5,
            min_edge_bps=2.0,
            quote_post_only_buffer_bps=1.0,
            quote_size=0.015,
            price_tick=0.1,
            size_step=0.0001,
            min_quote_notional=10.0,
            target_inventory=0.0,
            leverage=6,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=0.1, critical_position=0.15),
        ),
        PerpPairConfig(
            coin="SOL",
            exchange="hyperliquid",
            account_id=account_id,
            pricing_model="fixed",
            fixed_half_spread_bps=8.0,
            maker_fee_bps=1.5,
            min_edge_bps=2.0,
            quote_post_only_buffer_bps=1.0,
            quote_size=0.3,
            price_tick=0.001,
            size_step=0.01,
            min_quote_notional=10.0,
            target_inventory=0.0,
            leverage=6,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=1.5, critical_position=3.0),
        ),
    ]


def get_basket_configs() -> list[PerpPairConfig]:
    """DEPRECATED for neutral MM. Return the legacy four-instance tilted basket."""
    
    # ETH parameters (calibrated)
    eth_gamma = 4.0
    eth_kappa = 0.5
    eth_max_pos = 1.0
    eth_critical = 2.0
    eth_q_star = 0.4  # 40% of max_position
    
    # SOL parameters (calibrated)
    sol_gamma = 3.0
    sol_kappa = 0.7
    sol_max_pos = 10.0
    sol_critical = 20.0
    sol_q_star = 4.0  # 40% of max_position
    basket_leverage = 6  # target margin fits the current ~$300 per account with buffer
    
    configs = [
        # Sub A: ETH long tilt, SOL short tilt
        PerpPairConfig(
            coin="ETH",
            exchange="hyperliquid",
            account_id="basket_a",
            gamma=eth_gamma,
            kappa=eth_kappa,
            target_inventory=eth_q_star,
            leverage=basket_leverage,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=eth_max_pos, critical_position=eth_critical),
        ),
        PerpPairConfig(
            coin="SOL",
            exchange="hyperliquid",
            account_id="basket_a",
            gamma=sol_gamma,
            kappa=sol_kappa,
            target_inventory=-sol_q_star,
            leverage=basket_leverage,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=sol_max_pos, critical_position=sol_critical),
        ),
        # Sub B: ETH short tilt, SOL long tilt (mirror)
        PerpPairConfig(
            coin="ETH",
            exchange="hyperliquid",
            account_id="basket_b",
            gamma=eth_gamma,
            kappa=eth_kappa,
            target_inventory=-eth_q_star,
            leverage=basket_leverage,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=eth_max_pos, critical_position=eth_critical),
        ),
        PerpPairConfig(
            coin="SOL",
            exchange="hyperliquid",
            account_id="basket_b",
            gamma=sol_gamma,
            kappa=sol_kappa,
            target_inventory=sol_q_star,
            leverage=basket_leverage,
            max_market_data_age_s=15.0,
            caps=Caps(max_position=sol_max_pos, critical_position=sol_critical),
        ),
    ]
    
    return configs


def print_basket_summary():
    """Print a summary of the basket configuration."""
    configs = get_basket_configs()
    
    print("=== Market-Neutral ETH/SOL Basket Configuration ===\n")
    print("Subaccount topology:")
    print("  basket_a: ETH tilt LONG (+0.4), SOL tilt SHORT (-4.0)")
    print("  basket_b: ETH tilt SHORT (-0.4), SOL tilt LONG (+4.0)")
    print()
    print("Per-pair parameters:")
    for cfg in configs:
        print(f"  {cfg.account_id}/{cfg.coin}:")
        print(f"    gamma={cfg.gamma}, kappa={cfg.kappa}")
        print(f"    target_inventory={cfg.target_inventory:+.1f}")
        print(f"    max_position={cfg.caps.max_position}, critical_position={cfg.caps.critical_position}")
    print()
    print("Collateral sizing (per subaccount, cross margin @ 6x leverage):")
    print("  Current target gross notional: ~$1350")
    print("  Target initial margin: ~$225")
    print("  Current funding: ~$300 USDC per subaccount")
    print("  Target margin utilization: ~75%")
    print()
    print("Rebalancing controller:")
    print("  imbalance_pct_threshold: 18%")
    print("  portfolio_net_threshold: 5% of max_position")
    print("  cycle_interval_s: 600 (10 minutes)")


if __name__ == "__main__":
    print_basket_summary()
