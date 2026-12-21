#!/usr/bin/env bash
# Continuous Aster RWA public LOB capture, cut into segments that end at each UTC
# midnight. A finished segment gets DONE; scripts/offload_aster_captures.sh only
# moves segments that have DONE. Run under systemd (scripts/aster-capture.service).
# On SIGTERM the capture closes its segment cleanly and the runner exits.
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"
if [ -n "${ASTER_CAPTURE_SYMBOLS:-}" ]; then
    read -r -a symbols <<< "$ASTER_CAPTURE_SYMBOLS"
else
    symbols=(
        XAUUSDT XAGUSDT CRCLUSDT COINUSDT QQQUSDT NVDAUSDT TSLAUSDT
        XAUUSD1 XAGUSD1 CRCLUSD1 QQQUSD1 NVDAUSD1
    )
fi
root="${ASTER_DAILY_ROOT:-data/aster_daily}"
mkdir -p "$root"
stop=0
trap 'stop=1' TERM INT

for seg in "$root"/aster_lob_*/; do
    seg="${seg%/}"
    [ -d "$seg" ] && [ ! -f "$seg/DONE" ] || continue
    mv -f "$seg".*.log "$seg"/ 2>/dev/null || true
    if [ -f "$seg/summary.json" ]; then
        echo "recovered at startup" > "$seg/DONE"
    else
        echo "incomplete: runner restarted" > "$seg/DONE"
    fi
done

while (( ! stop )); do
    now=$(date -u +%s)
    planned_end=$(( (now / 86400 + 1) * 86400 ))
    duration=$(( planned_end - now ))
    if (( duration < 300 )); then sleep "$duration" & wait $!; continue; fi  # no stub segments
    out="$root/aster_lob_$(date -u -d "@$now" +%Y%m%dT%H%M%S)"
    "$py" scripts/capture_aster_lob.py "${symbols[@]}" --duration "$duration" \
        --planned-end-ts "$planned_end" --output "$out" > "$out.capture.log" 2>&1 &
    cap_pid=$!
    capture_rc=0
    # A trapped signal ends `wait` early while the capture is still closing its segment.
    while kill -0 "$cap_pid" 2>/dev/null; do wait "$cap_pid"; capture_rc=$?; done
    mv -f "$out".*.log "$out"/ 2>/dev/null || true
    if [ -d "$out" ]; then
        echo "capture_rc=$capture_rc" > "$out/DONE"
        echo "closed $out: capture_rc=$capture_rc"
    fi
    # A capture that dies at once (e.g. exchangeInfo check fails) must not spin.
    if (( ! stop && $(date -u +%s) - now < 60 )); then sleep 60 & wait $!; fi
done
