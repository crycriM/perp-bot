#!/usr/bin/env bash
# Move finished Aster capture segments (those with DONE) from info-gw2 to
# the local archive. Run hourly from cron; idempotent, and a no-op while the
# laptop is off or the archive disk is unmounted, so missed runs simply catch up.
# rsync verifies each file's checksum after transfer, and --remove-source-files
# deletes the remote copy only once it has landed.
set -euo pipefail

host="${PERP_OFFLOAD_HOST:-info-gw2}"
remote_root="${PERP_OFFLOAD_BASE:-apps/perp-bot/data}/aster_daily"
mount="${ASTER_MOUNT:-/media/christian/Data2}"
archive="$mount/aster_lob"

exec 9>"${ASTER_OFFLOAD_LOCK:-/tmp/aster-offload.lock}"
flock -n 9 || exit 0
mountpoint -q "$mount" || { echo "$(date -Is) $mount not mounted; skipped"; exit 0; }
mkdir -p "$archive"

segments=$(ssh -o BatchMode=yes -o ConnectTimeout=20 "$host" \
    "cd $remote_root 2>/dev/null && for d in aster_lob_*/; do [ -f \"\$d/DONE\" ] && echo \"\${d%/}\"; done" || true)
for seg in $segments; do
    dest="$archive"
    # DONE moves last, so an interrupted transfer is retried on the next run.
    rsync -a --remove-source-files --exclude DONE "$host:$remote_root/$seg/" "$dest/$seg/"
    rsync -a --remove-source-files "$host:$remote_root/$seg/DONE" "$dest/$seg/"
    # Only empty dirs are removed; anything left behind keeps the segment on the box.
    ssh -o BatchMode=yes "$host" "find $remote_root/$seg -depth -type d -empty -delete"
    echo "$(date -Is) offloaded $seg ($(du -sh "$dest/$seg" | cut -f1))"
done
