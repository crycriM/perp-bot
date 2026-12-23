# Perp capture migration to m5

Plan · 22 December 2026 · Segment times in UTC · m5 prepared 17:30 UTC (step 1 done except unit install and the boundary run)

Run the four collectors on m5. Keep Studio-c as the sole archive writer. Drain the final closed info-gw2 segments directly to Studio-c Data2 with non-destructive rsync (no bounce through m5), then use the existing rsync jobs for ongoing pulls from m5. Leave DLMM swaps, gateway and execution services untouched.

## State after cutover (22 Dec, 21:45 UTC)

- **Lighter, HL, Aster: m5.** Units enabled since 19:27:20 UTC. info-gw2 units stopped and disabled at 19:44:28 UTC; their final segments (`*_20261222T1441xx`, `DONE` present) were pulled to `/mnt/data2` at 20:23–20:33 UTC, and info-gw2's roots are empty. Overlap 19:27:20–19:44:28 UTC: both raw copies are archived, so trim 2026-12-22 before `split_lighter_day.py` / `check_lighter_days.py`. During the 19:30–19:40 overlap, trades matched exactly and Lighter books were +2 % on m5.
- **External leaders: stays on info-gw2.** On m5, Binance USD-M `bookTicker`/`depth5` arrive 5–30 s late and growing (p50 5.6 s vs 0.10 s on info-gw2), with 10 % fewer updates, reconnects and `aggTrade` ID gaps. Socket Recv-Q was 0 and CPU idle, and OKX in the same process ran at about 140 ms, so the cause is the m5 → Binance network path, not the host. The m5 unit is to be disabled; its 2026-12-22 segment is lagged and not archived.
- **Offload (m5 crontab, `perp-offload`):** Lighter/HL/Aster use `PERP_OFFLOAD_HOST=localhost PERP_OFFLOAD_BASE=prod/perp-bot/data`, and external leaders still pulls from info-gw2. Everything lands in `/mnt/data2`.
- Studio-c Data2 history (97 GiB) is being copied to `/mnt/data2`. Verify with `rsync --checksum --dry-run`, then re-seal `lighter_lob_holdout`. At about 86 % full, `/mnt/data2` has roughly 20 days of runway.

## Lighter equity coverage (22 Dec, 23 UTC)

Expand daily capture from 19 to 21 markets with NVDA (110) and TSLA (112), both at standard depth. For hedge comparisons align Lighter with HL xyz:NVDA / xyz:TSLA and Aster NVDAUSDT / TSLAUSDT using overlapping exchange timestamps only. The first Lighter segment after restart is partial. Check coverage on all three venues before using 23 Dec as a full UTC day.

## Interim: m5 is the archive writer (22 Dec, 18:21 UTC)

Studio-c is going offline, so the four offload jobs now run from m5's crontab (block `perp-offload`, same minutes) with `*_MOUNT=/mnt/data2`: info-gw2 → `/mnt/data2/<archive>/` (separate partition, 138 GiB free). Scripts are unchanged; previous crontab saved in `~/prod/crontab.bak.20261222T1821`. Logs: `~/.local/state/*-offload.log`.

- **Studio-c's four cron entries must be commented out before it comes back online.** Two pullers using `--remove-source-files` would split segments across archives.
- History stays on Studio-c Data2 and new segments land on m5 `/mnt/data2`. Reconcile with a non-destructive rsync and a SHA-256 manifest once both are up, or keep m5 as the archive. In section 3.5, the drain target becomes `/mnt/data2` if Studio-c is still offline.
- After the collector cutover the source is m5 itself: add `PERP_OFFLOAD_HOST=localhost PERP_OFFLOAD_BASE=prod/perp-bot/data` to the four cron lines (implemented, 7415390+; `ssh localhost` works under cron's environment).

## Verified baseline

Studio-c runs the following hourly jobs from this checkout. Sources are relative to ~/apps/perp-bot/data/ on info-gw2 and ~/prod/perp-bot/data/ on m5; archives go to /media/christian/Data2/.

| systemd service | Source and segment pattern | Script under scripts/ | Minute | Archive |
|---|---|---|---|---|
| lighter-capture | lighter_daily/lighter_lob_* | offload_lighter_captures.sh | 23 | lighter_lob |
| hl-capture | hl_daily/hl_lob_* | offload_hl_captures.sh | 28 | hl_lob |
| external-leaders-capture | external_leaders_daily/ext_leaders_* | offload_external_leaders.sh | 33 | external_leaders |
| aster-capture | aster_daily/aster_lob_* | offload_aster_captures.sh | 33 | aster_lob |

- At 16:20 UTC info-gw2 had four active, enabled units under ubuntu and one open segment per root, about 867 MiB total. No closed backlog was visible. Recount at cutover. Studio-c had 503 GiB available. Leave archived history in place.
- m5 accepts SSH as cricri, has synchronized time, Python 3.14.4 and rsync. m5 deploys under ~/prod (root volume), so the remote root differs from info-gw2 and the offload scripts take it as a setting (section 2). Its filesystem had 141 GiB available at 69% use. Avoid /mnt/data1 at 87%, above the 80% guard enforced by all four collectors (`DEFAULT_MAX_DISK_PCT = 80.0`, computed via `shutil.disk_usage().used / total`, which can read ~3–5% lower than `df` `Use%` on ext4 due to root reserve). Once tripped, all four runners spin out 1-minute stub segments.
- Roughly 45–50 GiB of growth remains before 80% on the 469 GiB root volume. The observed 867 MiB over about 99 minutes suggests 12 GiB/day if sustained. Measure peak growth before switching. Proposed minimum headroom is 72 hours at peak including unrelated writes. Alert at 75% or under 24 hours remaining. If insufficient, provision more space before switching. Keep guards enabled.

## 1. Prepare m5

1. Save effective units, properties, runner arguments, symbols, package versions and Git revisions privately. Recheck for local modifications. Baseline commits on info-gw2 were perp-bot 68cd911bfbf3e78403738ee130f83c428291176c and mm-core 684cb0c7b5656e3252f589626f24d27639ea88c7 (Studio-c `main` is ahead with identical `scripts/`; choose pinned baseline or `main` consistently). Deploy matching sibling checkouts in /home/cricri/prod via authorized Git access or Git bundles through Studio-c. Leave secrets, SSH keys and virtual environments on their original hosts.
   - **Done:** `~/prod/perp-bot` @ `main` d5401c0 (`scripts/` identical to 68cd911) and `~/prod/mm-core` @ 684cb0c (= gw2 baseline), cloned from GitHub.
2. As cricri in perp-bot, create the dedicated environment with `python3 -m venv .venv`. Note that collectors and funding scripts only import stdlib + `aiohttp` (no `polars` or `mm_core` at runtime), and pinning 3.12 constraints on Python 3.14.4—especially `polars` from `.[dev]` or older `aiohttp` wheels—may fail to build. Either install Python 3.12 on m5 for exact pin parity, or install `.venv/bin/python -m pip install -e ../mm-core -e . pytest` using 3.14-compatible wheels. Run `pip check` and capture/funding tests in that environment. Check runner permissions and writable data roots.
   - **Done:** `.venv` on uv-managed Python 3.12.13 (`~/.local/bin/python3.12`, exact parity, no 3.14 wheel risk) with `-e ../mm-core -e .[dev]`; `pip check` clean; capture, funding, offload, hardening, preflight and clock-audit tests 125/125 (one cold-start timing flake in `test_capture_aster_lob`, green on three reruns). Unrelated research tests need undeclared `requests`/`yaml`.
3. Render the four tracked service files with `User=cricri` and `/home/cricri` replacing `/home/ubuntu` in `WorkingDirectory` and `ExecStart`. Keep network ordering, restart delay, memory limits and default `KillMode=control-group` (runners trap `SIGTERM` without forwarding to `$cap_pid`, relying on systemd signaling the whole cgroup). Verify m5 runs cgroup v2 with memory accounting enabled so `MemoryHigh`/`MemoryMax`/`MemorySwapMax=0` enforce. Replicate Lighter's live `MemorySwapMax=0` override (as a drop-in or in `scripts/lighter-capture.service`, keeping `test_p1_capture_hardening.py` green). Size `TimeoutStopSec` (e.g. 180–300s+, or higher to absorb fresh-hour funding retries of up to `attempts=6 × 120s`) using a timed stop test that crosses a `:00` UTC boundary. Verify with `systemd-analyze verify`. An m5 administrator installs units under `/etc/systemd/system` and runs `systemctl daemon-reload`. Leave disabled until accepted.
   - **Done:** rendered to `~/prod/systemd/*.service` (`User=cricri`, `/home/cricri/prod/perp-bot`, `TimeoutStopSec=900` because stop waits for background funding fetches, Lighter `MemorySwapMax=0`); `systemd-analyze verify` clean; cgroup v2 with the memory controller enabled. **Pending (sudo):** `sudo cp ~/prod/systemd/*-capture.service /etc/systemd/system/ && sudo systemctl daemon-reload` — do not enable.
4. Run `scripts/p1_preflight.py` on m5 for read-only venue WS/REST and host clock/disk checks. Test via temporary runtime overrides for `LIGHTER_DAILY_ROOT`, `HL_DAILY_ROOT`, `ASTER_DAILY_ROOT` and `EXTERNAL_LEADERS_DAILY_ROOT` pointing outside production, spanning at least one `:00` UTC boundary (e.g. `:55` → `:02`) because `fetch_lighter_funding.py` and `fetch_hl_funding.py` make zero HTTP calls when `hour_buckets` is empty. Check subscriptions and file growth across all markets including Lighter deep books, Aster RWA and OKX/Binance leaders. Compare clock offsets, latency, throttling, reconnects and memory with gw2. Verify m5 stays awake and networking recovers after restart. Stop cleanly, inspect summaries, `DONE` contents, logs and both funding fetches. Remove only test overrides, reload and verify production paths.
   - **Done:** `p1_preflight.py` `ok=true` (report in `~/prod/preflight/`): clock offset −0.06 ms, disk 68.5 %, OKX REST/WS and Binance UM/spot WS good.
   - **Ready:** `~/prod/preflight/boundary_test.sh start` at ~:55 UTC, `status` to watch, `stop` after ~:02 UTC (timed, blocks until `DONE`). Runs the four runners as transient user units on `~/prod/captest/`, never on production roots; delete `~/prod/captest` after inspection.

## 2. Prepare Studio-c

- Save the user crontab and scripts. Cron executes this working tree directly. Prepare changes in isolation or pause the four entries before editing live scripts.
- Add common `PERP_OFFLOAD_HOST` and `PERP_OFFLOAD_BASE` settings to all four scripts, defaulting to `info-gw2` and `apps/perp-bot/data` (each `remote_root` becomes `$PERP_OFFLOAD_BASE/<src_root>`; m5 uses `prod/perp-bot/data`). Preserve `EXTERNAL_OFFLOAD_HOST` with explicit precedence (`host="${EXTERNAL_OFFLOAD_HOST:-${PERP_OFFLOAD_HOST:-info-gw2}}"`) and confirm `EXTERNAL_OFFLOAD_HOST` is unset in crontab/environment so inline `PERP_OFFLOAD_HOST=m5` is never shadowed. At cutover set `PERP_OFFLOAD_HOST=m5 PERP_OFFLOAD_BASE=prod/perp-bot/data` inline on each of the four cron lines; the two always change together. Keep minutes, logs, locks, mount checks, relative roots and archive names unchanged. After acceptance make `m5` the default for manual runs too.
- Preserve rsync payload first, `DONE` last, source removal after transfer and empty-directory cleanup. Surface SSH and missing-root failures currently hidden by `|| true` and `2>/dev/null`: rewrite remote discovery to `cd "$remote_root" && for d in <pat>_*/; do if [ -f "$d/DONE" ]; then echo "${d%/}"; fi; done` (dropping `|| true` without replacing `[ -f ... ] && echo` with `if` fails under `set -euo pipefail` whenever an open segment is last or no segments exist). Verify non-interactive SSH without `ssh-agent` (`env -i HOME=$HOME PATH=/usr/bin:/bin ssh -o BatchMode=yes m5 true`), host keys and rsync under the cron account.
- For future changes, extend the three tests hardcoding info-gw2 and add external-leaders coverage. Confirm failure and commit tests first. Cover host selection for discovery, transfers and cleanup, missing mount, open segments, failed SSH, interruption and retry. Implement, run pytest and commit. Exercise disposable source and archive fixtures before allowing removal of real files.

## 3. Switch collectors and drain info-gw2 directly to Studio-c

1. Choose a mid-hour window away from UTC midnight (runners skip starts in the last five minutes and both hosts could collide at midnight) and away from `:00`–`:05` UTC (fresh-hour funding publication lag can trigger 120s retries during `systemctl stop`). Pause just the four Studio-c cron entries and wait for locks to clear. Inventory all source and destination trees. Finish any partially moved segments via the old jobs before taking the snapshot.
2. Start all four m5 units on empty production roots. Verify usable events per feed for several minutes. Compare exchange timestamps and sequence continuity with gw2. Record a per-feed handover time and host provenance outside segment directories. Use gw2 before that boundary and m5 from it onward during replay; note that unmodified `scripts/split_lighter_day.py` concatenates all `DONE` segments for a UTC day (and `scripts/check_lighter_days.py` sums overlap hours), so exclude or trim the cutover day before running those scripts. Preserve raw overlap and flag gaps or duplicate events.
3. Enable healthy m5 units at boot. Stop and disable only the four named units on info-gw2. Verify inactive and disabled, no remaining writers, stable sizes and completed funding. Inspect `DONE` text for incomplete or failed captures. Preserve missing-`DONE` files, orphan logs and failed segments separately. Never manufacture markers.
4. Check for symlinks or special files on the stopped info-gw2 roots. Save a manifest on Studio-c of relative paths, byte counts and SHA-256 hashes for all four stopped roots including logs and markers.
5. With cron paused and `Data2` mounted, drain each verified complete (`DONE`) segment **directly from info-gw2 to `/media/christian/Data2/<archive>/`** using non-destructive `rsync` (no `--remove-source-files`, keeping info-gw2 intact through the 2-day soak, and keeping m5's disk and live roots untouched). Check each segment name against `Data2` first: skip identical duplicates, quarantine conflicts or missing-`DONE` directories outside the archive, and copy payload first and `DONE` last:

```bash
set -euo pipefail
mount="/media/christian/Data2"
mountpoint -q "$mount"
pairs=(
    "lighter_daily:lighter_lob:lighter_lob_*"
    "hl_daily:hl_lob:hl_lob_*"
    "external_leaders_daily:external_leaders:ext_leaders_*"
    "aster_daily:aster_lob:aster_lob_*"
)
for pair in "${pairs[@]}"; do
    IFS=: read -r src_root archive pat <<< "$pair"
    segs=$(ssh -o BatchMode=yes info-gw2 \
        "cd apps/perp-bot/data/$src_root && for d in $pat/; do if [ -f \"\$d/DONE\" ]; then echo \"\${d%/}\"; fi; done")
    for seg in $segs; do
        dest="$mount/$archive/$seg"
        [ -e "$dest" ] && { echo "CONFLICT: $dest exists; reconcile manually"; continue; }
        rsync -a --exclude DONE "info-gw2:apps/perp-bot/data/$src_root/$seg/" "$dest/"
        rsync -a "info-gw2:apps/perp-bot/data/$src_root/$seg/DONE" "$dest/"
    done
done
```

6. Compare archived `Data2` copies against the stopped info-gw2 manifest. Require identical paths, sizes and SHA-256 hashes. Retry any interrupted transfer directly against `Data2`. Record counts by venue and retain any exceptions with an inventory.

## 4. Resume and verify

- Run each updated pull manually once from Studio-c with `PERP_OFFLOAD_HOST=m5 PERP_OFFLOAD_BASE=prod/perp-bot/data` and `Data2` mounted. Confirm open m5 segments remain untouched, any closed m5 segments archive cleanly with `DONE` arriving last, and a second run is idle. Restore the four cron entries with both m5 settings and verify the crontab diff.
- Watch the next hourly runs and a full UTC rollover plus subsequent pull. Require four healthy new segments, expected symbol coverage, funding status, no unexplained gaps, matching archived files, no growing backlog and adequate disk runway. Check `~/.local/state/*-offload.log`, unit journals and segment logs. Alert on stale feeds even if services report active.
- Keep gw2 disabled and its files intact through two successful daily cycles. Only after reconciliation and separate cleanup approval remove obsolete source copies and retire the four old units. Update installation comments and operational references to m5 (`scripts/*.service`, `scripts/offload_*.sh`, `scripts/p1_preflight.py`, `scripts/capture_external_leaders.py`).

## Lighter reconnect controls — 23 December

Implemented locally. M5 deployment and live verification remain pending.

- Keep two sockets per market. Each capture process shares rolling 60-second limits of 90 handshake attempts and 180 subscription sends across all sockets. Other processes sharing the IP, heartbeats and previous segment budgets are outside these counters.
- Treat explicit connection rejections as failures even on close code 1000. Retry failures and short sessions with equal jitter and exponential backoff capped at 20 seconds. Reset after 30 seconds of snapshot readiness. Healthy routine closes can reconnect immediately within budget.
- After rollout, check `connections.jsonl` for repeated rejections, HTTP 429s, time to regain both snapshots per market and genuine gaps. Verify trade backfill coverage separately. A saturated budget can delay recovery until slots expire.

## Rollback

Before stopping gw2, stop m5 and restore the saved cron configuration if validation fails. After switching, pause pulls and wait for locks. If only offload failed, keep m5 capturing, fix the pull and retry while monitoring disk. For capture failure, restart and enable gw2, verify fresh events, then stop and disable m5. Record a new handover boundary. Before restoring gw2 pulls with an explicit `info-gw2` host, move already-archived gw2 `DONE` segments aside on info-gw2 (otherwise `offload_*.sh` will re-pull and delete those retained backup copies). Preserve and separately reconcile the m5 tail and partial transfers. Never run both archive sources concurrently.
