#!/usr/bin/env bash
# Move finished external leaders capture segments (those with DONE) from info-gw2
# to the local archive. Run hourly from cron; idempotent, and a no-op while the
# laptop is off or the archive disk is unmounted, so missed runs simply catch up.
set -euo pipefail

host="${EXTERNAL_OFFLOAD_HOST:-${PERP_OFFLOAD_HOST:-info-gw2}}"
remote_root="${PERP_OFFLOAD_BASE:-apps/perp-bot/data}/external_leaders_daily"
mount="${EXTERNAL_MOUNT:-/media/christian/Data2}"
archive="$mount/external_leaders"

exec 9>"${EXTERNAL_OFFLOAD_LOCK:-/tmp/external-leaders-offload.lock}"
flock -n 9 || exit 0
mountpoint -q "$mount" || { echo "$(date -Is) $mount not mounted; skipped"; exit 0; }
mkdir -p "$archive"

segments=$(ssh -o BatchMode=yes -o ConnectTimeout=20 "$host" \
    "cd $remote_root 2>/dev/null && for d in ext_leaders_*/; do [ -f \"\$d/DONE\" ] && echo \"\${d%/}\"; done" || true)
for seg in $segments; do
    dest="$archive"
    # DONE moves last, so an interrupted transfer is retried on the next run.
    rsync -a --remove-source-files --exclude DONE "$host:$remote_root/$seg/" "$dest/$seg/"
    rsync -a --remove-source-files "$host:$remote_root/$seg/DONE" "$dest/$seg/"
    ssh -o BatchMode=yes "$host" "find $remote_root/$seg -depth -type d -empty -delete"
    echo "$(date -Is) offloaded $seg ($(du -sh "$dest/$seg" | cut -f1))"
done
