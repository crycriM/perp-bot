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
