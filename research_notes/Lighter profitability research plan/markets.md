# Lighter market selection and economic experiment

## What venue mechanics must the profitability experiment reproduce?

### Takeaway
Zero Standard fees are real but do not establish an edge. Account-tier cancel delay and actual bot reaction time must enter replay; RWA sessions need distinct evaluation.

### Cited Findings
- Official Lighter account-types documentation, fetched 2026-11-10 via public HTTP: Standard maker/taker 0%, maker delay 0 ms, cancel/modify and taker delay 300 ms. Plus maker/taker 0.005% (=0.5 bps), same delays. Premium unstaked maker 0.0040% (=0.4 bps), taker 0.0280% (=2.8 bps), maker/cancel 0 ms and taker 140 ms. These are venue-added delays, not total round-trip latency. The page separately describes Robinhood Chain with different terms; do not mix deployments. [Account types](https://docs.lighter.xyz/developers/reference/account-types.md)
- RWAs trade 24/7; outside underlying hours, external prices can stale and pricing switches to book-derived pricing, with caps where enabled. Corporate actions lead to affected equity/ETF perps being delisted and settled rather than position adjustment. [RWA mechanics](https://docs.lighter.xyz/trading/real-world-assets-rwas.md)
- Funding settles on each hour mark, peer-to-peer. Funding premium multipliers and clamps are market-dependent; fetch actual market configuration and realized settlements rather than treating all RWA and crypto funding alike. [Funding](https://docs.lighter.xyz/trading/funding.md)

### Inferences
- Run account-tier counterfactuals on identical tapes: fee savings versus losses while cancellations remain pending. Zero maker delay does not mean immediate observed placement.
- Prioritize medium-liquidity crypto as a hypothesis: potentially enough flow to recycle inventory with wider spreads than majors, but fewer session/oracle discontinuities than RWA. Test rather than assume less competition.
- RWA should remain a serious challenger, initially while underlying markets and independent price feeds are active. Distinguish equities, commodities, FX, indices. An equity such as CRCL is RWA despite crypto-sector exposure; ONDO is a crypto token despite its RWA narrative; PAXG needs a separate gold-backed-token label.

### Gaps
- No account-specific tier, measured latency, queue position or profitable executions were obtained. No account calls/orders performed. Published delay values must be rechecked when the experiment starts.

## Which candidates and liquidity cohorts should be compared?

### Takeaway
The public market universe supports a balanced comparison. Candidate names below are discovery seeds, not winners or finalized liquidity assignments.

### Cited Findings
- Public orderBookDetails fetched 2026-11-10 confirmed active perp markets BTC, ETH, SOL, HYPE, XRP, NEAR, AAVE, ENA, AVAX, VVV, LINK, SUI, XAU, XAG, WTI, QQQ, NVDA, CRCL, COIN, NATGAS and EURUSD. Snapshot rolling quote volumes included NEAR ~$4.83m, AAVE ~$4.65m, ENA ~$2.22m, AVAX ~$2.20m, VVV ~$1.99m, CRCL ~$3.99m, COIN ~$3.30m, NATGAS ~$2.31m, XAU ~$62.87m, ETH ~$635.53m. Values fluctuate; snapshot is discovery evidence only. [Public market endpoint](https://mainnet.zklighter.elliot.ai/api/v1/orderBookDetails)

### Inferences
- Seed controls: BTC/ETH/SOL; candidate crypto: NEAR/AAVE/ENA/AVAX/VVV plus HYPE as a more active comparator; candidate RWA: CRCL/COIN/NATGAS plus XAU/QQQ as active comparators. Expand from the complete universe before selecting to avoid familiarity bias.
- Preregister liquidity classification using discovery data only: within crypto and each RWA session, calculate median two-sided dollar depth within 5 and 10 bps, trade-dollar flow/hour, fraction of minutes with trades, and executable exit slippage at proposed maximum inventory. Define lower liquidity as bottom quartile and medium as 25th–75th percentile of eligible markets ranked by a declared depth/flow composite. Keep high-liquidity controls. Report raw metrics too; cross-sector percentiles do not imply equal capacity.
- Exclude markets failing data quality, minimum-order sizing or proposed maximum-inventory liquidation capacity before ranking profitability. Avoid using market cap or one daily-volume print as liquidity classification.
- Select 3–5 markets per crypto/RWA × medium/low cell where feasible, matched on volatility and exit capacity, and preserve majors as controls. Thin tail may correctly produce no eligible markets.

### Gaps
- No historical depth panel was gathered here, so medium/low cohort assignment remains pending. Current volume ranking cannot identify adverse selection, fill probability or inventory exit capacity.

## How should the plan establish a credible economic edge?

### Takeaway
The decision unit should be market × session × account tier × quote policy. Net PnL and its uncertainty must survive realistic fills, adverse selection, inventory liquidation and independent holdout days.

### Cited Findings
- Fee and funding dependencies above require both execution and carry costs in attribution. [Account types](https://docs.lighter.xyz/developers/reference/account-types.md), [Funding](https://docs.lighter.xyz/trading/funding.md)

### Inferences
- Collect 2–4 weeks of synchronized books/trades, independent reference price, mark/index, funding, session/calendar and rule snapshots; extend if fills or regimes insufficient. Include weekdays/weekends, underlying opens/closes, active and quiet periods. Reserve final week untouched; select parameters only before holdout.
- Compare matched fixed half-spread grids in ticks and bps, inventory-aware baseline, current strategy and no-trade. Fix USD quote sizes, inventory caps, cadence and tier within comparisons. Quote distance must be measured after all execution buffers/rounding.
- Model queue uncertainty with pessimistic/base/optimistic fills, no fills merely from touched quotes, and actual message/decision/cancel latency distributions. Report sensitivity to halved fills, doubled adverse selection and stressed exit depth. Do not manufacture a low-liquidity edge from optimistic queue assumptions.
- Attribute PnL to execution spread, subsequent inventory price move, fees, actual hourly funding, hedge/exit slippage and operational cost. Markout is a diagnostic, not an additional deduction if inventory mark-to-market already includes it. Force terminal inventory flat at executable prices.
- Report net USD/day, bps/gross turnover, capital utilization, inventory-hours, drawdown and tail liquidation cost, with day/session block-bootstrap intervals. Fills from one burst are not independent samples. Require a positive conservative confidence bound on held-out daily net PnL and adequate independent days, not merely positive mean or 100 fills; apply multiple-testing discipline across markets/policies.
- Track revenue concentration, PnL excluding best day, and outcomes by session/regime. Promote only candidates whose edge persists after actual bot constraints and remains positive under a declared adverse fill/cost scenario. A valid research conclusion is no viable market under current execution.

### Gaps
- No profitability simulation or trading was performed. Capital budget, daily loss budget and required USD/day floor must be fixed before promotion; do not choose thresholds after seeing candidate returns.

### Funding-history correction for the local plan
- The current official API explicitly documents market funding history under [fundings](https://docs.lighter.xyz/api/funding/fundings.md), separately from [current cross-venue funding rates](https://docs.lighter.xyz/api/funding/funding-rates.md) and [account position funding](https://docs.lighter.xyz/api/account/positionfunding.md). Public GET `/api/v1/fundings?market_id=0&resolution=1h&start_timestamp=1794268800&end_timestamp=1794355200&count_back=24` returned code 200 and historical hourly rows with timestamp/value/rate/direction in this session. Thus a blanket claim that no historical endpoint exists is outdated. Before using historical rows as settlement cash flows, validate rate units, direction, boundary timestamp semantics and market coverage against account settlement records or documented schema. Historical market rates are distinct from account-specific realized payments, and a snapshot funding-rate feed cannot replace either.
