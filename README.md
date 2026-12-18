# perp-bot

Perpetual CLOB market-making keeper and event-replay backtester for
`amm-solution`. The keeper consumes normalized market data, fills, and
position snapshots. It emits `ExecIntent`s for quote prices and sizes, target
inventory, and de-risk urgency. OPMS owns venue routing, credentials, and order
execution. `mm-core` supplies the shared contracts, pricing, regime detection,
risk policy, PnL accounting, and markout tracking.

## Execution paths

| Path | Integration |
|---|---|
| Native OPMS (`dex_executor`) | `OpmsClient` consumes REST/WS position, market-data, and fill streams and sends intents to the service. This is the Hyperliquid integration baseline. Lighter has adapter-level live gate evidence and separate keeper-level integration work. |
| Hummingbot (`hb-enhanced-opms`) | `PerpMMController` hosts the same `Keeper` through `InProcessClient` and translates intents into Hummingbot executor actions. The Hyperliquid path has live gate evidence. Replacement parity remains a rollout gate. |

The keeper reconciles inventory against the current OPMS position on each
tick. It applies staleness, regime, inventory, markout, drawdown, and margin
checks before emitting an intent. Missing, malformed, or non-finite margin
availability is treated as zero and triggers an emergency exit. Shadow mode
logs decisions and suppresses intent submission. The PnL ledger starts fresh
on process restart, so retain the JSONL decision log for analysis.

The keeper supports legacy Guéant–Avellaneda–Stoikov pricing, GLFT asymptotic
pricing, and fixed half-spread pricing. Calibrate parameters, size, venue
increments, fees, and latency on the target market. On netted venues such as
Hyperliquid and Lighter, validate account topology and run one keeper per
`(exchange, coin, account_id)`. `BasketRebalancer` handles slower
portfolio-level netting and checks gross-notional capacity.

## Install

Use Python 3.11 or later and a dedicated environment. The commands assume
`mm-core` is checked out beside this repository. `requests` is used by the
Hyperliquid historical fetcher and `PyYAML` by the decision-log replay CLI.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ../mm-core -e '.[dev]' requests PyYAML
```

## Quick start

### Hyperliquid backtest

The historical fetcher and CSV backtest run without OPMS. The numerical
arguments below are example inputs.

```bash
python scripts/fetch_hl_data.py ETH --days 30 --interval 15m
python scripts/run_backtest.py ETH --gamma 1.0 --kappa 0.5 --max-position 0.05
```

The generic replay gate requires net edge > 2 bps, markout ratio < 0.5, max
drawdown < 5%, and peak initial-margin fraction < 50%. Replay uses an
initial-margin proxy and reports liquidations as unknown.

### Historical Hyperliquid L2 books

`load_lob_capture` accepts daily Parquet files from
`hl-dangling-orders-research` alongside JSONL and gzipped JSONL captures.
The `dev` extra includes Polars. For a runtime install, use
`python -m pip install -e '.[parquet]'`.

Run this from the perp-bot checkout with the local project layout.

```python
from pathlib import Path
from perp_bot.hl_lob import load_lob_capture

root = Path("../../hl-dangling-orders-research/data/hist/l2")
data = load_lob_capture(root / "SOL" / "20261029.parquet", "SOL")
print(len(data.books), data.snapshots[0].mid)  # 16032 102.375
```

Keep the `<COIN>/YYYYMMDD.parquet` layout because the directory identifies
the coin. Process one file at a time for long ranges. The loader preserves
up to five levels per side, removes exact repeats within each file, and
orders books by exchange time in seconds. To replay depth, pass each book
to `Backtest.add_book`, which also adds its mid snapshot.

These files contain no local receipt timestamps or trades. The loader leaves
`book.exchange_ts` unset and returns `data.trades == ()`. Supply a separate
trade stream for fill simulation.

### OPMS shadow and rollout

Start the native OPMS service with the intended account configured. A bounded
shadow session against the default local endpoint writes a JSONL decision log.
The arguments below are example inputs.

```bash
python scripts/run_shadow.py ETH --exchange hyperliquid --account-id test \
  --gamma 0.25 --kappa 0.5 --max-position 0.05 --duration-s 900 \
  --decision-log-path shadow-decisions.jsonl
```

Use `replay_decision_log.py` to replay a Hummingbot decision log with its
controller config and `diff_decision_logs.py` to compare two JSONL logs.
The rollout sequence is backtest, shadow, a bounded live gate, then micro
mainnet. `scripts/run_live_testnet_gate.py` is the manual native Hyperliquid
testnet harness. Use the `hb-enhanced-opms` deployment docs for the in-process
path. For applications hosting `Keeper` directly, pair `start()` with
`stop()` in teardown and call `validate_account_topology()` before starting
multiple keepers.

## Lighter market-data research

| Step | Entry point |
|---|---|
| Capture public L2 books and trades | [capture_lighter_lob.py](scripts/capture_lighter_lob.py) |
| Fetch settled funding for a completed capture | [fetch_lighter_funding.py](scripts/fetch_lighter_funding.py) |
| Run daily segments and offload completed data | [run_lighter_daily_capture.sh](scripts/run_lighter_daily_capture.sh) and [offload_lighter_captures.sh](scripts/offload_lighter_captures.sh) |
| Validate discovery days and create missing profiles | [check_lighter_days.py](scripts/check_lighter_days.py) and [lighter_liquidity_profile.py](scripts/lighter_liquidity_profile.py) |
| Score discovery liquidity, assign cohorts, and identify candidates | [score_lighter_markets.py](scripts/score_lighter_markets.py) |
| Derive per-hour session shape and the active-hours window (tape or venue candles) | [lighter_session_profile.py](scripts/lighter_session_profile.py) |
| Screen GLFT and fixed-spread candidates on a single capture, for Hyperliquid or Lighter | [calibrate_hl_lob.py](scripts/calibrate_hl_lob.py) |

```bash
python scripts/score_lighter_markets.py --archive /path/to/discovery-archive --out scores.json
```

The scorer reads discovery metadata and profiles. Its output is a liquidity
screen. The single-capture calibrator uses a 60/20/20 chronological split and
accounts for fees, visible queue, placement and cancellation latency, and
terminal exit cost. The Lighter research protocol requires separate whole-day
selection, a committed parameter freeze, and holdout evaluation. The
multi-day selection and evaluation tools are still planned. The private
`project-internal` repository carries the protocol, checkpoints, and rollout
decisions.

## Code and tests

- `keeper.py`, `config.py`, `margin_health.py` — decisions, configuration, and margin handling
- `backtest.py`, `hl_lob.py`, `calibration.py`, `lob_calibration.py` — event replay, capture loading, and calibration
- `opms_client.py`, `topology.py`, `venue_capabilities.py` — native integration and account validation
- `rebalancer.py`, `rebalancer_feeds.py` — basket netting and OPMS-backed providers

```bash
python -m pytest
```
