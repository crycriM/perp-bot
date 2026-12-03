# Audit remediation plan (Luna)

## Scope and boundaries

- `perp-bot` stays on the isolated `crycriM/audit-remediation-luna` checkout based at `1b00363`; `mm-core` at `a0b00a7` is read-only.
- `dex_executor` and `hb-enhanced-opms` are edited only in separate worktrees based at `9eff2bf` and `6415a58`; original shared checkouts stay untouched.
- No network installs, live venue calls/intents, credentials, archives, or private files.

## Fix order and acceptance

1. **B1 / M3 / M2, dex_executor:** add regression tests for keeper-shaped base symbols, unknown symbol mapping (must remain unknown), flat vs missing position, real fill identity/side/symbol/fee wire paths, and no-position API capability; run each failing first and commit tests, then fix routing, wire normalization, and explicit margin capability; commit implementation.
2. **B2, hb-enhanced-opms:** reproduce startup adoption followed by a real same-side fill and preserve cash/funding; ensure only a post-fill, unmatched reconcile can be absorbed, with snapshot-ahead inventory retained. Commit failing tests first, then the minimal ledger fix.
3. **M1 / M2 / B3 / #3, perp-bot:** prevent startup adoption from being treated as an absorbable fill; keep funding chronologically applied without a per-fill full history rebuild; use actual wire identity while preserving valid legacy fills; measure book coverage from book events with a 5-second gap gate, respect strict planned cutoffs and connected silence, and make nonpositive startup equity cancel-only while confirmed loss exits remain intact. Add exact examples and negative controls before fixes.
4. Run all available repository suites with the existing repo-specific environments and explicit `PYTHONPATH` overlays. Report unavailable live/archive validation as a limit.

## Commit discipline

Each repository gets a test-only red commit followed by a cohesive green implementation commit. The final review records exact branch refs, paths, commits, reproduction output, suite totals, and unresolved validation limits.

## Resume completion (2026-12-01)

Coordinator narrowed the resumed task to the outstanding perp-bot M1 regression; prior isolated remediation commits and companion branches remain intact. The test-only commit `0e2d3a6` reproduces the failure because `_rebuild_pnl_ledger` iterates the funding cash-flow history on a fill; the implementation now reuses the ledger's cash-flow list and totals while replaying only fill attribution, keeping accrued funding and fee history intact without walking it.

- Red reproduction: targeted test failed at `_rebuild_pnl_ledger` while iterating `cash_flows` (1 failed).
- Green: `tests/test_audit_c10_reconcile.py` — 4 passed.
- Full suite: 243 passed, 1 skipped.
- Isolated perp-bot path/ref: `/home/christian/orca/workspaces/perp-bot/audit-remediation-luna`, `crycriM/audit-remediation-luna`.
- Existing isolated HB path/ref: `/home/christian/orca/workspaces/hb-enhanced-opms/hb-audit-remediation-luna`, `crycriM/hb-audit-remediation-luna` at `b278280`.
- Dex companion branch: `luna/audit-remediation-2026-12-01` at `511aad0`; the prior `/tmp` test worktree was removed during Orca restart and was not recreated for this perp-only follow-up.
- Live testnet and archive validation remain outside this task; no venue traffic or private archive data was used.

## Connected-path follow-up (2026-12-01)

The follow-up review's N1–N5 cases are covered in isolated companion branches. The implementation uses receipt order and explicit startup-adoption provenance for reconciliation: mismatched HB, venue, and wall clocks no longer decide whether a fill overlaps a snapshot. When overlap remains ambiguous, controller risk sizing uses the authoritative venue position; confirmed fill IDs/events and observed cash remain recorded. Legacy Lighter coverage now unions all markets named in connection stats and symbols, assigns zero coverage to unobserved expected markets, caches only against unchanged tape metadata, and permits a book-silence-only integrity issue when that market still has qualifying measured coverage and trade/book counts.

- **Red evidence:** the first connected TWAP start failed because `StrategyManager.start_strategy` called a missing `_on_websocket_fill`; connected fill tests also exposed missing trade/fee/quantity metadata. HB delayed-fill and startup-adoption tests failed against the earlier timestamp and provenance logic. The legacy symbols-only market test failed by returning ETH's positive book span instead of zero for the unobserved SOL market. The original full perp suite also found one stale startup test expecting `reconcile`; the test now expects `adoption`. Existing test-only commits retain those regressions before the implementation commits.
- **Green targeted evidence:** perp reconciliation and Lighter coverage tests: 15 passed before the additional symbols-only test, then 9 coverage tests passed; HB reconciliation and observer tests: 25 passed; dex connected TWAP/fill tests: 8 passed, followed by 1 TWAP regression pass after tightening the async wakeup.
- **Full suites:** perp-bot 251 passed, 1 skipped; dex_executor 282 passed, 8 skipped; hb-enhanced-opms 237 passed.
- **Perp-bot:** `/home/christian/orca/workspaces/perp-bot/audit-remediation-luna`, `crycriM/audit-remediation-luna`, tests `1f635ca` and `7dca787`, startup expectation `c266401`, implementation `c85067f`.
- **dex_executor:** `/home/christian/orca/workspaces/dex-executor-audit-remediation-luna-followup`, `luna/audit-remediation-followup-2026-12-01`, based on recovered `511aad0`, tests `acb66f3` and `37934cf`, implementation `6b76cc3`.
- **hb-enhanced-opms:** `/home/christian/orca/workspaces/hb-enhanced-opms/hb-audit-remediation-luna-followup`, `crycriM/hb-audit-remediation-followup`, based on `b278280`, tests `c327207`, `46348a9`, and `cfd6106`, implementation `cbf74e8`.
- All three companion branches are clean after commits. `mm-core` remained read-only at `a0b00a7`. Live venue/testnet calls, archive data validation, and deployment remain out of scope.

## Re-review findings remediation (F1, F2, F3, F4, F6) (2026-12-01)

Addressed the follow-up re-review findings F1, F2, F3, F4, and F6 under TDD (red test commit -> green implementation commit) in the isolated worktrees. Day-validity rules (F5) and protocol/pre-existing limits (F7, F8) were intentionally left untouched.

- **F1 (dex `src/opms/algorithms/twap.py`):** `TWAPAlgorithm` now computes each child's target from the adapter-rounded `order.quantity` after `submit_order`, preserves terminal statuses set during `submit_order`, sizes the final child from `total_quantity - cumulative_filled`, finishes children on terminal venue states (`filled`/`cancelled`/`canceled`/`rejected`/`failed`) under a bounded child wait (`child_fill_timeout`), and raises when an unflattened remainder exceeds one size step so `StrategyManager` ends the strategy in terminal `FAILED` (allowing `keeper.py` to rotate `client_id`) rather than hanging `RUNNING` or reporting `COMPLETED`.
- **F2 (dex `src/opms/algorithms/avellaneda_stoikov_mm.py`):** moved `@register_algorithm("avellaneda_stoikov_mm")` from `_fill_increment` onto `AvellanedaStoikovMMAlgorithm`.
- **F3 (HB `src/opms/analytics/fill_observer.py`):** expired runtime reconcile watermarks after `RECONCILE_WATERMARK_TTL_S = 45.0` (venue poll interval + fill-lag bound) by receipt age, and kept `FillObserver` provisional (`_provisional_after_absorb`) after any absorption so `position_for_decision` returns `venue_position` until a venue read reconciles ledger position equal to venue position.
- **F4 (perp `src/perp_bot/keeper.py`):** expired non-baseline runtime reconcile watermarks after `RECONCILE_WATERMARK_TTL_S = 45.0` by receipt age while retaining expired reconciles in `_reconcile_offsets` so `_rebuild_pnl_ledger` preserves full attribution history.
- **F6 (perp `scripts/check_lighter_days.py`):** removed `.book_coverage.json` cache reads and writes from `_event_book_coverage` so scoring never writes into archive segment directories.
- **Full suites (isolated overlays):**
  - `perp-bot`: **254 passed, 1 skipped**
  - `dex_executor`: **288 passed, 8 skipped**
  - `hb-enhanced-opms`: **239 passed**
  - `mm-core` (read-only `a0b00a7`): **272 passed**
- **Refs:**
  - `perp-bot` (`crycriM/audit-remediation-luna`): F4 tests `823ce0d`, F4 fix `d6baea4`; F6 test `f7947ee`, F6 fix `47a46c4` (plus this plan update)
  - `dex_executor` (`luna/audit-remediation-followup-2026-12-01`): F2 test `66ac900`, F2 fix `6ae68c1`; F1 tests `ec678e0`, F1 fix `40ee3ce`
  - `hb-enhanced-opms` (`crycriM/hb-audit-remediation-followup`): F3 tests `a7a4783`, F3 fix `cc85866`
  - `mm-core`: `a0b00a7` (read-only)

## Resume verification and F5 completion (2026-12-02)

Verified the specified F1-F4/F6 cases at the current isolated heads and completed F5 without changing the 20-hour or market research calibration thresholds. Legacy tape coverage now mirrors capture's five-second cap for each positive inter-book interval (no synthetic tail after the last event); daily coverage sums each market across segments before taking the minimum, expected markets without evidence contribute zero, and missing tape/coverage no longer falls back to process wall time. Summary-provided `observed_book_hours` remains authoritative and already uses that cap in the capture path. The existing silence-only integrity exception still requires the expected-market coverage and existing feed-count checks; other integrity/gap/funding failures still invalidate a segment. F6's no-archive-write regression remains green.

- **F5 red:** test commit `932dc1e`; the new split-day, missing-evidence, and six-second-cadence tests failed (3 failed, 9 passed) against the original implementation. Synthetic no-tape fixtures that intend measured coverage now use the summary coverage field; legacy tests explicitly remove it and exercise event tapes.
- **F5 green:** commit `bb6c193`; ledger, protocol, and scorer tests: **22 passed**. The split-day example yields 20.0 h from A=(12+8) and B=(8+12); a 24-hour six-second book cadence yields 20.0 capped hours; absent tape and summary evidence yields 0.0 h.
- **F1 follow-up red:** dex test commit `9b27074` reproduced a terminal IOC partial with a tradable one-lot remainder incorrectly completing, and a stalled async status poll outliving the child deadline (2 failed).
- **F1 follow-up green:** dex commit `dd2a26d` fails a remainder of one full size step while still accepting sub-step dust, and bounds adapter status polling to the remaining child deadline. Connected TWAP tests: 10 passed; connected TWAP, AS-MM registration, and strategy-kind tests: **48 passed**.
- **F3 wired sizing check:** using the real `PerpMMController._position_for_decision` and bridge request sizing with synthetic confirmed fill events, successive venue positions of 0.5 and 0.6 produced flatten requests of 0.5 and 0.6 while the observer remained provisional after reconcile absorption.
- **F4 check:** native reconcile regression tests: **11 passed**. The ambiguous adjustment does not suppress the confirmed fill ID/record, and controller inventory remains venue-authoritative. The fill has no trustworthy sequence link to the external adjustment, so its PnL attribution remains provisional; absent fee metadata is unknown. The current numeric-only ledger stores missing fees as zero for calculations, so fee PnL is not evidence of actual venue fees.
- **Full suites with isolated source overlays:** perp-bot dedicated venv **257 passed, 1 skipped**; dex_executor dedicated venv **292 passed, 8 skipped**; HB dedicated `hummingbot` conda environment **239 passed**; mm-core dedicated venv, read-only at `a0b00a7`, **272 passed**.
- **Final refs:** perp-bot `crycriM/audit-remediation-luna` at `bb6c193`; dex_executor `luna/audit-remediation-followup-2026-12-01` at `dd2a26d`; HB `crycriM/hb-audit-remediation-followup` at `cc85866`; mm-core remains `a0b00a7`. All are isolated paths; mm-core was not modified.
- All tests used synthetic fixtures. No live venue, testnet, archive, credential, network install, or deployment validation was performed. Exchange-specific fee amounts and trustworthy event-to-reconcile sequencing remain unavailable from the tested payloads.

## Final verification follow-up (2026-12-02)

Addressed the final independent review findings on the specified isolated branches, with red regression commits preceding implementation. `mm-core` stayed read-only at `a0b00a7`.

- **H1, HB provisional sizing:** an absorbed fill now keeps the observer provisional across equal account-position reads for 45 seconds after the last fill (the configured poll-plus-lag window). A forward account-position change restores usable sizing after reconciliation. While provenance remains ambiguous, `PerpMMController` suspends quote executors; existing non-quoting recovery intents remain available. No account snapshot sequence/timestamp is exposed at this boundary, so equal values after the 45-second bound remain a best-available freshness assumption; if the cache stays stale beyond that bound, the source cannot prove it.
- **M1, emergency whole-close sizing:** target-zero emergency closes now use one reduce-only TWAP child, preserving adapter and venue size/notional minimum checks. Explicit base/lot-size rejection errors hold the unchanged-position request until inventory changes. Price-dependent notional failures and other errors use exponential backoff from 30 seconds, capped at 300 seconds, and retry after the cooldown; a successful retry resets the block.
- **M2, Lighter:** submitted quantity is set to the exact truncated base amount on the wire and checked against the loaded `min_base_amount`; no reduce-only exemption is assumed. Status polling consults authenticated inactive-order data before recognizing terminal fill/cancel/reject/expiry; a partial WS fill without an inactive-order confirmation stays non-terminal and is bounded by the TWAP child deadline. If the API omits the order or returns an unknown status, the adapter preserves non-terminal state and exposes the bounded timeout rather than inventing terminal behavior.
- **M3, Lighter coverage:** new capture summaries declare `book_coverage_schema` version 1 and a 5-second gap cap. The consumer trusts `observed_book_hours` only with matching metadata; absent, unversioned, or incompatible summary coverage is re-derived from the event tape using the 5-second rule. A missing summary can still report measurable tape coverage but remains invalid under the existing per-market day gate; missing tape contributes zero. No archive segment or score output was read or written.
- **Low note, TWAP fill events:** fills discovered only by `_poll_order_status` still call `on_fill` directly and do not pass through `fill_callback_with_events`/`create_fill`; this PnL/event gap was not changed because this remediation did not establish a safe event identity/provenance path for polled cumulative fills.
- **Initial red tests:** perp M3 `a34db38`, missing-summary M3 `a9dc944`, and M1 retry/size cases `71a5cd1`, `4587994`, `fa615c1`, `a05d293`; HB H1 `7cc44eb` and quote suspension `1b14ffc`; dex M1/M2 `ff7badb`.
- **Final isolated full-suite evidence:** perp-bot source overlay **263 passed, 1 skipped**; dex_executor source overlay **296 passed, 8 skipped**; HB source overlay **241 passed**; mm-core at read-only `a0b00a7` **272 passed**. Imports resolved to the specified isolated sources; only the existing project-specific venvs and HB `hummingbot` conda environment were used.
- **H1 reproduction:** the supplied `r_hb_multicycle.py` still shows the decision inventory lagging by 0.25 at the first equal stale read and by 0.10 after later fills until the 15-second cache update. The observer remains provisional while those values are ambiguous; the quote-suspension gate test verifies quoting stops while non-quoting close recovery remains allowed. Once venue and ledger reconcile, sizing becomes accurate and provisional mode clears. Snapshot-ahead fill handling remains covered by the existing no-double-position control. The stale numeric value is unavoidable without snapshot sequence/timestamp provenance, so it is held away from quote executors during the configured 45-second bound.
- **Fix refs:** perp-bot `71f7bfd` (M1/M3) plus final test-shape correction `25e5132`; dex_executor `8865ec5`; HB `1b64d0d`; mm-core remains read-only `a0b00a7`.
- No live/testnet venue access, orders, archive reads, credential access, installs, pushes, merges, or deployment were performed.

## Post-review follow-ups: same-cycle quote gate and Lighter cancel reasons (2026-12-03)

Scope: re-review of `5367705` / `8865ec5` / `1b64d0d`, items H1-R1 and M2 terminal recognition only. Red test commits precede the fixes.

- **H1-R1, HB:** `PerpMMController.update_processed_data` now samples `position_is_provisional` again after `keeper._tick()` (or the unknown-equity position apply), so a reconcile created inside a cycle suspends quote executors in that same cycle. The pre-tick sample is still honoured. Reduce-only recovery routing is unchanged. When equity is also unknown the suspension reason now reads `position_reconcile_provisional`; quotes were already suspended there.
- **H1-R1 red:** test `6672ecc`, a connected `update_processed_data` -> `determine_executor_actions` regression (known and unknown equity), 2 failed / 241 passed. It adds the Hummingbot stubs needed to import the real controller to `tests/conftest.py`. **Green:** fix `79d7312`.
- **H1-R1 repro:** `r_hb_controller_cycles.py` scenario D now stops both quotes at t=15 (was t=20), so the t=17/19 fills are impossible; quoting resumes at t=65. Control scenario C (ordinary fills) is never suspended.
- **M2, Lighter:** any `canceled-<reason>` inactive-order status is terminal `cancelled`; `in-progress`, `pending`, `open`, unrecognized values and absent orders stay non-terminal. Rounding, the child deadline, whole-close routing and reduce-only are unchanged.
- **M2 red:** test `e6f3d30`, the lighter-sdk 1.1.4 `Order.status` vocabulary on a terminal IOC partial, 12 failed / 6 passed. **Green:** fix `b7bbff9`.
- **M2 repro:** `r_m1_m2_twap.py` `canceled-*` partials now end after 1 inactive-orders call (0.3 s, was 46 calls / 10 s); `open` and absent still hit the bounded 10 s timeout.
- **Full suites, isolated source overlays:** perp-bot **263 passed, 1 skipped**; dex_executor **314 passed, 8 skipped**; HB **243 passed**; mm-core read-only `a0b00a7` **272 passed**.
- Synthetic only; no testnet evidence for the status payloads Lighter actually returns. M1-a, M1-b, H1-R2 to R4 and other listed limitations remain open. No venue calls, credential or archive access, installs, pushes, merges or deployment.
