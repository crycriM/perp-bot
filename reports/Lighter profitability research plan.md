# Test which Lighter markets earn PnL

Research plan, 10 November 2026. **Prioritize medium-liquidity crypto and compare it with RWA during underlying-market hours; keep very thin markets as a controlled challenger.** This is a research priority, not a profitability ranking. The current Lighter bot has demonstrated connectivity and usable data capture, but no profitable strategy. The immediate question is whether its actual submitted quotes can earn positive net dollars at useful turnover after latency, adverse selection, funding and inventory exits. Market selection should therefore rank **market × session × account tier × quote policy**, rather than token names alone. A defensible outcome is that no market clears the required return under the current execution constraints.

## Current evidence supports research, not deployment

The latest dated checkpoint is November 9. The November 6 tape contains six hours and five minutes of data; ETH, BTC, SOL and CRCL pass the strict quality gate and funding coverage now passes. NATGAS fails the maximum book-gap limit at 7.96 seconds and remains screening-only. The funding fix has removed one blocker, but **zero of sixteen ETH/SOL candidates reach the existing 100-validation-fill requirement**: maximum counts are five ETH and three SOL. The selected ETH fixed-6-bps policy earns $0.02147 on four validation fills, followed by −$0.09823 on one holdout fill. These are insufficient observations for an edge estimate. ([Current status](../project-internal/status.md), [calibration artifact](../data/lighter_lob_20261106T140416/calibration_v2.json))

The November 5 tape had more fills, but missing funding. Both November tapes have now informed strategy choices, so neither can serve as the final untouched holdout for this research. September Hyperliquid losses provide useful experimental lessons—execution buffers dominated intended prices, stale quotes accumulated adverse selection, and opposite account targets did not ensure neutral fills—but they do not measure Lighter profitability. ([Earlier findings](../project-internal/perp-pnl-first-findings.md))

Current replay already includes maker/taker fees, delayed order activation and cancellation, visible queue ahead, and terminal crossing/slippage. Its limitations include uncertain queue allocation, incomplete market impact, and no liquidation engine. Research should audit these assumptions rather than treat the old fee-free replay as current. The present calibration also has a latency-derived minimum edge and a one-basis-point post-only buffer: reducing a nominal half-spread can leave the executable quote unchanged. ([Calibration script](../scripts/calibrate_hl_lob.py), [backtester](../src/perp_bot/backtest.py))

## Compare economic conditions before assigning token winners

The first hypothesis is that medium liquidity offers enough two-sided flow to recycle inventory while allowing more spread than majors. The competing hypothesis is that RWA has better flow quality during its underlying session. Thin markets can win only if wider realized spread compensates for fewer fills, directional bursts and expensive exits. None of these claims follows from market capitalization or quoted spread alone.

The public market endpoint confirmed the following discovery seeds on November 10. Their liquidity classifications remain unassigned until a historical depth/flow panel exists. ([Lighter market metadata](https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails))

| Research group | Initial seeds | Purpose |
|---|---|---|
| Liquid crypto controls | BTC, ETH, SOL; HYPE as another active comparator | Measure the cost of competition and retain continuity with existing tapes |
| Crypto candidates | NEAR, AAVE, ENA, AVAX, VVV | Search for better turnover-adjusted edge; expand from the full active universe |
| Equity RWA | CRCL, COIN; QQQ as a more active comparator | Test regular-session liquidity, overnight behavior and reopening separately |
| Commodity RWA | XAU, NATGAS | Compare different reference-market schedules and exit conditions; NATGAS remains diagnostic until its data gate passes |

CRCL is an equity RWA despite its crypto-business exposure. A crypto token associated with an RWA project is still a crypto-token market. Keep equity, commodity, index and FX mechanisms distinct within the RWA analysis; an aggregate “RWA win” can conceal one good instrument and several poor ones.

Use discovery data to classify eligible markets by a preregistered composite of median two-sided dollar depth within 5/10 bps and traded dollars/hour. Define low liquidity as the bottom quartile and medium as the 25th–75th percentiles; retain the upper quartile as controls. Also report trade-active minutes, spread distribution, volatility, one-sided depth and executable exit slippage at the proposed inventory cap. Compute classifications by session, publish raw values, and match cross-sector comparisons on exit capacity and volatility: equal percentiles do not imply equal capacity. Exclude instruments whose minimum size, reference-price reliability or inventory exit capacity makes the experiment infeasible.

Aim for three candidates per crypto/RWA × medium/low cell, plus controls. If a thin-market cell has no eligible candidates, record that result rather than relax its entry requirements. All discovery and exclusion rules must be fixed before viewing strategy PnL.

RWA trading on Lighter continues outside underlying hours, when external prices can stale and book-derived pricing becomes relevant. Corporate actions can cause affected equity/ETF contracts to be delisted and settled. These mechanics require separate regular-session, overnight, weekend and reopening samples, with independent reference timestamps and event calendars. Initially rank regular-session RWA opportunities; treat closed-reference sessions as a distinct strategy. ([RWA mechanics](https://docs.lighter.xyz/trading/real-world-assets-rwas.md))

## Run a staged experiment over two to four weeks

The schedule below is a planning estimate, conditional on usable data and sufficient independent observations. It is not a deadline for declaring profitability.

| Stage | Research work | Deliverable and exit criterion |
|---|---|---|
| Days 1–2: reproduce economics | Reconcile current replay policy with native OPMS quote placement; check intended, rounded, buffered and active quote distances; verify account tier, grid, funding units and terminal exits | Assumption ledger and submitted-price attribution; every material mismatch explained |
| Days 2–7: discover cohorts | Collect synchronized public books/trades and references across candidate universe; retain funding, rules and session metadata | Quality-qualified liquidity panel, fixed cohort membership and exclusions |
| Following 5–10 days: develop policies | Compare a small fixed-spread/inventory baseline with current GLFT across matched markets and sessions; use chronological training and validation | At most two or three finalists with frozen policy, capital limits and decision thresholds |
| Final ≥7 fresh calendar days | Evaluate frozen finalists once; include at least five underlying trading sessions for RWA and a weekend for crypto | Independent economic scorecard; extend the observation period if uncertainty remains |
| Subsequent separate gate | Compare shadow behavior and, only after existing execution/safety gates, bounded real fills with replay predictions | Evidence for execution realism; this research plan does not approve a live strategy soak |

Capture exchange event time and local receipt time, sequenced depth updates, trades with aggressor side where supported, mark/index/reference prices and their age, funding rates and settlement boundaries, tick/lot/minimum rules, fees, and connection integrity. Record session labels, holidays, corporate actions and major scheduled releases. For eventual own-order observations retain submit/ack/active/cancel/absent timestamps, partial fills, rejects, queue estimates and inventory. Analyze data gaps and inactive books separately; a sparse stream does not automatically prove feed failure or safety. NATGAS needs independent reference checks and heartbeat/sequence evidence before reconsidering its gate. Preserve current quality requirements while investigating.

There is a material documentation correction: the local plan says no funding-history endpoint exists, but Lighter now documents `/fundings`, and the research probe obtained historical hourly rows. Validate timestamp boundaries, units, direction and coverage before reconstructing cash flows. Historical market rates and account-specific funding payments are different datasets; an hourly snapshot coverage pass alone does not certify correct PnL accounting. ([Historical funding](https://docs.lighter.xyz/api/funding/fundings.md), [account funding payments](https://docs.lighter.xyz/api/account/positionfunding.md), [funding mechanics](https://docs.lighter.xyz/trading/funding.md))

## Measure executable edge and preserve accounting identities

Start with one account, zero target inventory and the existing approximately $25 quote/$300 equity baseline for comparability; specify a maximum inventory and a hard loss budget before promotion. These are experimental settings, not capital recommendations. Compare the no-trade baseline, a fixed-spread policy with inventory skew, and current GLFT. Explore a small tick-aware grid around executable half-spreads of 0.5, 1, 2, 4, 6 and 10 bps where venue rules permit. Keep actual decision/refresh cadence, sizing and inventory constraints matched. Report which nominal distances collapse to the same submitted prices because buffers or minimum-edge rules bind. Avoid expanding the parameter grid until this diagnostic is resolved.

Evaluate Standard versus Premium on identical tapes with verified account-specific terms. Published Standard terms currently show zero fees, zero added maker delay and 300 ms added cancel/modify delay; unstaked Premium shows 0.4 bps maker and 2.8 bps taker with zero added maker/cancel delay. These are venue-added delays, not end-to-end latency. The local twenty-cycle probe measured p95 activation/cancel confirmation of approximately 0.716/1.026 seconds, including polling; it is an initial estimate, not stable tail evidence. Never add the same venue delay twice when replay already uses measured total latency. ([Account types](https://docs.lighter.xyz/developers/reference/account-types.md), [local latency evidence](../project-internal/aster-lighter-connectivity-data-soak-plan.md))

For a linear contract, let signed base fill size be positive for buys. Reconcile trading equity over a window as

\[
\Pi=-\sum_i \Delta q_i p_i+q_Tm_T-q_0m_0-\mathrm{fees}+\mathrm{funding}_{received}-\mathrm{funding}_{paid}.
\]

Include every hedge and forced-close fill in the same cash ledger. Evaluate a final liquidation at executable depth, leaving terminal inventory zero; then subtract allocated operating costs for business profitability. Slippage is already embedded in execution prices. Markouts at 0.5/1/5/10/30/60 seconds diagnose adverse selection and should not be deducted again from a ledger that already includes inventory price movements. Reconcile this identity against account equity after removing deposits and withdrawals before any live profitability claim.

Use conservative/base/optimistic queue assumptions; touching a price is insufficient to claim a fill. Replay partial fills, cancellation races and adverse fills during pending cancellation. Stress measured latency tails, reduced displayed exit depth, worse queue allocation and correlated market jumps. Halving fills alone is inadequate: stress losing fills remaining while favorable fills disappear. Examine doubled latency/slippage and an adverse-selection scenario alongside the base case. Since there is no liquidation engine, do not interpret a missing liquidation count as evidence of safety; restrict inventory/margin exposure and report the model limitation.

## Select by net dollars, capacity and independent evidence

Each scorecard should report net dollars per wall-clock day and active quoting hour, bps per gross traded dollar, actual fill rate, turnover, inventory-hours, capital tied up, maximum drawdown, tail exit loss and revenue concentration. Separate spread capture, inventory carry, fees, funding and exits without double counting. A policy with attractive bps but negligible turnover can be commercially irrelevant. Set the minimum acceptable dollars/day, operating-cost allocation and maximum drawdown before seeing finalist results; those business thresholds depend on the owner's capital and return requirements.

**Preserve the existing 100-validation-fill gate.** More fills do not by themselves establish significance: one burst can produce many dependent observations. Use day/session block bootstrap intervals for net dollars, inspect effective independent blocks, exclude the best day as a concentration diagnostic, and report regime-specific outcomes. If the lower confidence bound remains inconclusive, collect fresh data rather than lower the standard. A proposed promotion criterion is positive conservative 95% lower confidence bound on held-out mean net daily PnL, sufficient independent sessions, acceptable capital/drawdown, and positive economics under a preregistered adverse execution scenario.

Limit market/policy searches, log every attempted candidate, choose finalists only on development data, and apply a multiple-comparison correction or simultaneous confidence bounds when assessing several finalists. Keep the final holdout sealed until policies and thresholds are frozen. Once inspected, a failed holdout becomes development data; a revised strategy needs new observations. Weekly samples can still miss rare jumps, so passing this economic screen supports a bounded next experiment rather than scaling.

The first decision is therefore whether current execution constraints leave any usable opportunity near the touch. If they do, medium crypto and cash-session CRCL/COIN are useful opposing hypotheses. If they do not, moving to thinner tokens can merely exchange low turnover for difficult inventory exits. The requested output of this research is a short ranked list with explicit session, size, capital and execution conditions—or a documented no-go—and a clear explanation of what drives each result. **The next research task is the executable-quote diagnostic on existing tapes, alongside full-universe discovery; no strategy implementation is needed to select that investigation.**
