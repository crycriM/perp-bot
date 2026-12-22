# Perp capture migration to m5

Plan only · 22 December 2026 · Segment times in UTC

Run the four collectors on m5. Keep Studio-c as the sole archive writer. Relay the final info-gw2 data through Studio-c with SCP, then use the existing rsync jobs for ongoing pulls. Leave DLMM swaps, gateway and execution services untouched.

## Verified baseline

Studio-c runs the following hourly jobs from this checkout. Sources are relative to ~/apps/perp-bot/data/ and archives to /media/christian/Data2/.

| systemd service | Source and segment pattern | Script under scripts/ | Minute | Archive |
|---|---|---|---|---|
| lighter-capture | lighter_daily/lighter_lob_* | offload_lighter_captures.sh | 23 | lighter_lob |
| hl-capture | hl_daily/hl_lob_* | offload_hl_captures.sh | 28 | hl_lob |
| external-leaders-capture | external_leaders_daily/ext_leaders_* | offload_external_leaders.sh | 33 | external_leaders |
| aster-capture | aster_daily/aster_lob_* | offload_aster_captures.sh | 33 | aster_lob |

- At 16:20 UTC info-gw2 had four active, enabled units under ubuntu and one open segment per root, about 867 MiB total. No closed backlog was visible. Recount at cutover. Studio-c had 503 GiB available. Leave archived history in place.
- m5 accepts SSH as cricri, has synchronized time, Python 3.14.4 and rsync. No ~/apps/perp-bot existed. Use home to preserve relative paths. Its filesystem had 141 GiB available at 69% use. Avoid /mnt/data1 at 87%, above the 80% guard used by Lighter and external leaders.
- Roughly 45–50 GiB of growth remains before 80% on the 469 GiB root volume. The observed 867 MiB over about 99 minutes suggests 12 GiB/day if sustained. Measure peak growth before switching. Proposed minimum headroom is the import plus 72 hours at peak including unrelated writes. Alert at 75% or under 24 hours remaining. If insufficient, provision more space before switching. Keep guards enabled.

## 1. Prepare m5

1. Save effective units, properties, runner arguments, symbols, package versions and Git revisions privately. Recheck for local modifications. Baseline commits were perp-bot 68cd911bfbf3e78403738ee130f83c428291176c and mm-core 684cb0c7b5656e3252f589626f24d27639ea88c7. Deploy matching sibling checkouts in /home/cricri/apps via authorized Git access or Git bundles through Studio-c. Leave secrets, SSH keys and virtual environments on their original hosts.
2. As cricri in perp-bot, create the dedicated environment with `python3 -m venv .venv`. Install with `.venv/bin/python -m pip install -e ../mm-core -e '.[dev]'` using verified production version constraints. Run pip check and capture and funding tests in that environment. Check runner permissions and writable data roots.
3. Render the four tracked service files with User=cricri and /home/cricri replacing /home/ubuntu in WorkingDirectory and ExecStart. Keep network ordering, restart delay, memory limits and control-group signal handling. Replicate Lighter's live MemorySwapMax=0 override. Size TimeoutStopSec for funding and log finalization using a timed stop test. Verify with systemd-analyze verify. An m5 administrator installs units under /etc/systemd/system and runs systemctl daemon-reload. Leave disabled until accepted.
4. Test via temporary runtime overrides for LIGHTER_DAILY_ROOT, HL_DAILY_ROOT, ASTER_DAILY_ROOT and EXTERNAL_LEADERS_DAILY_ROOT pointing outside production. Check subscriptions and file growth across all markets including Lighter deep books, Aster RWA and OKX/Binance leaders. Compare clock offsets, latency, throttling, reconnects and memory with gw2. Verify m5 stays awake and networking recovers after restart. Stop cleanly, inspect summaries, DONE contents, logs and both funding fetches. Remove only test overrides, reload and verify production paths.

## 2. Prepare Studio-c

- Save the user crontab and scripts. Cron executes this working tree directly. Prepare changes in isolation or pause the four entries before editing live scripts.
- Add a common PERP_OFFLOAD_HOST setting to all four scripts with info-gw2 as the transition default. Preserve the existing EXTERNAL_OFFLOAD_HOST override and check for stale values. At cutover set PERP_OFFLOAD_HOST=m5 inline on each of the four cron lines. Keep minutes, logs, locks, mount checks, relative roots and archive names unchanged. After acceptance make m5 the default for manual runs too.
- Preserve rsync payload first, DONE last, source removal after transfer and empty-directory cleanup. Surface SSH and missing-root failures currently hidden by the discovery command. An accessible root without completed segments is normal. Verify batch SSH, host keys and rsync under the cron account.
- For future changes, extend the three tests hardcoding info-gw2 and add external-leaders coverage. Confirm failure and commit tests first. Cover host selection for discovery, transfers and cleanup, missing mount, open segments, failed SSH, interruption and retry. Implement, run pytest and commit. Exercise disposable source and archive fixtures before allowing removal of real files.

## 3. Switch collectors and copy data

1. Choose a window away from UTC midnight. Runners skip starts in the last five minutes and both hosts could generate identical names at midnight. Pause just the four Studio-c entries and wait for locks to clear. Inventory all source and destination trees. Finish any partially moved segments via the old jobs before taking the snapshot.
2. Start all four m5 units on empty production roots. Verify usable events per feed for several minutes. Compare exchange timestamps and sequence continuity with gw2. Record a per-feed handover time and host provenance outside segment directories. Use gw2 before that boundary and m5 from it onward during replay. Preserve raw overlap and flag gaps or duplicate events.
3. Enable healthy m5 units at boot. Stop and disable only the four named units on info-gw2. Verify inactive and disabled, no remaining writers, stable sizes and completed funding. Inspect DONE text for incomplete or failed captures. Preserve missing-DONE files, orphan logs and failed segments separately. Never manufacture markers or expose unfinished imports to startup recovery.
4. Check for symlinks or special files and isolate any before recursive SCP. Save a manifest on Studio-c of relative paths, byte counts and SHA-256 hashes for all four stopped roots including logs and markers. Run from Studio-c with verified SSH aliases. The private staging directory is outside m5's live roots.

```bash
set -eu
stage="apps/perp-bot/import-gw2-$(date -u +%Y%m%dT%H%M%SZ)"
ssh -o BatchMode=yes m5 "umask 077 && mkdir '$stage'"
for root in lighter_daily hl_daily external_leaders_daily aster_daily; do
    scp -3 -B -pr "info-gw2:apps/perp-bot/data/$root" "m5:$stage/"
done
```

5. Compare a fresh staging manifest against the stopped source. Require identical paths, sizes and hashes. Retry interrupted copies in fresh staging. Keep gw2 intact. SCP -3 uses Studio-c as relay without host-to-host credentials.
6. With cron paused, check each verified closed segment name against m5 production and Data2. Skip identical duplicates, quarantine conflicts and reconcile partial destinations. Move complete nonconflicting directories atomically on the same filesystem into matching m5 roots. Retain exceptions in staging with an inventory. Record counts by venue.

## 4. Resume and verify

- Run each updated pull manually once from Studio-c with m5 selected and Data2 mounted. Compare archived imports against source manifests. Confirm open m5 segments remain untouched, DONE arrives last and a second run is idle. Restore the four cron entries with m5 selected and verify the crontab diff.
- Watch the next hourly runs and a full UTC rollover plus subsequent pull. Require four healthy new segments, expected symbol coverage, funding status, no unexplained gaps, matching archived files, no growing backlog and adequate disk runway. Check ~/.local/state/*-offload.log, unit journals and segment logs. Alert on stale feeds even if services report active.
- Keep gw2 disabled and its files intact through two successful daily cycles. Only after reconciliation and separate cleanup approval remove obsolete source copies and retire the four old units. Update installation comments and operational references to m5.

## Rollback

Before stopping gw2, stop m5 and restore the saved cron configuration if validation fails. After switching, pause pulls and wait for locks. If only offload failed, keep m5 capturing, fix the pull and retry while monitoring disk. For capture failure, restart and enable gw2, verify fresh events, then stop and disable m5. Record a new handover boundary. Reconcile retained gw2 copies against Data2 before restoring gw2 pulls with an explicit info-gw2 host. Preserve and separately reconcile the m5 tail and partial transfers. Never run both archive sources concurrently.
