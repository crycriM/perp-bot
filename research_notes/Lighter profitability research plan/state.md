# Local Lighter evidence

## What is actually proven?

### Takeaway
Latest dated evidence is November 9, despite status.md header saying November 5. Lighter connectivity and usable ETH/BTC/SOL/CRCL capture are proven; profitable strategy operation is not. Aster is deferred; active Lighter routing is native OPMS, not HB.

### Cited Findings
- Sep 28 adapter gates proved passive rest/cancel, crossing post-only rejection, market buy/reduce-only sell with WS fills and flat cleanup. These are connectivity outcomes. [status](../../project-internal/status.md)
- Nov 6 tape, reviewed Nov 9, lasted 21,900 seconds. ETH 428,338 books/63,175 trades; SOL 411,167/27,106; CRCL 653,384/4,518. ETH/BTC/SOL/CRCL pass strict quality; NATGAS max book gap 7.96 seconds fails. Funding sidecar passes with 15:00–20:00 UTC hourly observations. [status](../../project-internal/status.md), [quality](../../data/lighter_lob_20261106T140416/quality_gate.json)
- Current calibration has 0/16 candidates passing 100 validation fills. Maximum 5 ETH/3 SOL; selected ETH fixed 6 bp has four validation fills and $0.02147 net PnL, 2.1347 bp edge; holdout one fill and −$0.09823, −19.47 bp. SOL holdout also one fill and negative edge. No micro-soak approved. [report](../../data/lighter_lob_20261106T140416/calibration_v2.json)
- Previous Nov 5 tape had max 58/34 validation fills but missing funding. Those results do not rescue Nov 6; both tapes have already been inspected and cannot become fresh holdouts for a revised selection. [status](../../project-internal/status.md)
- Public NATGAS and CRCL screen from invalid/incomplete Oct 7 tape: median spreads 5.82 and 1.85 bp, median 10 bp depths $33k/$220k, traded notionals $0.84m/$0.94m over 4.9h versus ETH $89m. These are exploratory only, compromised by book freezes and incomplete duration. [status](../../project-internal/status.md)
- Oct 5 latency probe n=20: p95 submit-to-active 0.716338s and cancel-to-absent 1.025775s; includes polling. These direct-native measurements do not prove HB latency or stable tails. [plan](../../project-internal/aster-lighter-connectivity-data-soak-plan.md)

### Inferences
- Current wide-quote majors test mostly measures a scarcity of executable opportunities. At ~0.56 bp full spread, 6–10 bp half-spreads need unusually deep flow. Reducing the fill requirement to obtain a pass is not evidence of profit.
- CRCL deserves a properly funded/rule-verified research comparison because clean tape exists and recent activity is measurable. NATGAS remains exploratory until sparse updates are distinguished from missing/stale information using independent reference checks.

### Gaps
- No demonstrated Lighter strategy net PnL, no own-order fill intensity, no verified premium-versus-standard comparison, no live strategy safety/equity reconciliation with open inventory established by these documents.

## What tooling and assumptions must the plan recognize?

### Takeaway
September findings about flawed replay are historical: current replay already implements fee, latency, visible-queue and terminal-close costs. Research should audit parity and realism rather than assert those features remain absent.

### Cited Findings
- Current screen uses zero target inventory, 3x leverage, ~$25 quotes, $300 starting equity, 0.25s replay ticks, configurable decision interval, 5s refresh, max inventory five quote lots, 2s maximum MD age, 1bp post-only buffer, 2bp repricing, and latency-derived minimum edge. Regime stop disabled; toxic markout threshold −1bp remains. Four fixed half-spreads 6/10/16/24bp plus 12 GLFT candidates. Selection on validation; one chosen candidate evaluated on holdout and double latency/slippage stress. [script](../../scripts/calibrate_hl_lob.py)
- Script limitations explicitly: public A is penetration proxy rather than own-order fill intensity; visible queue excludes hidden queue/full impact; no liquidation engine. Current backtest reports liquidations=null, maker fees, taker touch crossing/slippage, delayed active/cancel states, terminal flatten. [script](../../scripts/calibrate_hl_lob.py), [backtest](../../src/perp_bot/backtest.py)
- Latest rules use Oct 5 static grid/fees with Nov 6 recomputed price and quote size. Funding is current-rate hourly sampling, not reconstructed settlement history. Reverify actual fee tier, grid and funding settlement definitions. [provenance](../../data/lighter_lob_20261106T140416/rules/PROVENANCE.md)
- Available capture scripts: capture_lighter_lob.py, capture_lighter_funding.py, run_lighter_6h_capture_with_funding.sh. Capture corrected snapshot/deltas, trade dedupe, 30s ping, dual sockets, nonce chain integrity, paginated trade backfill. [plan](../../project-internal/aster-lighter-connectivity-data-soak-plan.md)

### Inferences
- A tighter nominal spread grid alone may have no effect if minimum-edge or post-only floors dominate. Record intended, rounded, buffered and executable quote distances and time active at each distance.
- Funding gate proves row coverage, not economically exact funding cashflows. Reconcile against actual settlement before profitability certification.
- Evaluate depth against chosen order/inventory size, not cap labels; add fill turnover and exit cost, and session-conditioned RWA samples.

### Gaps
- Native intent-to-order parity with this screen and full end-to-end latency distribution need verification. Existing HB source fingerprints in report do not establish native path equivalence.

## How should old HL evidence inform the plan?

### Takeaway
Use HL losses to identify experimental controls; do not attribute them to Lighter.

### Cited Findings
- Sep 25–29 HL ETH/SOL/ENA runs were net negative or inactive; latest ENA −9.66bp gross-turnover edge, negative even before fees. 8bp execution buffer dominated intended ENA prices, stale quotes and below-minimum closing legs distorted comparisons. Mirrored accounts did not enforce neutral net fills. [findings](../../project-internal/perp-pnl-first-findings.md)
- Original recommendation was single market/account, zero inventory target, simple fee-aware baseline against calibrated AS/GLFT, multiple sessions and untouched holdout. [findings](../../project-internal/perp-pnl-first-findings.md)

### Inferences
- Freeze operational policy across token comparisons; otherwise token effects confound quote placement, fee tier, latency and sizing effects. Diagnose spread capture, adverse selection, inventory carry, funding and exit costs separately.

### Gaps
- No local broad crypto universe snapshot exists in the three supplied documents; no evidence ranks medium-liquidity altcoins yet.
