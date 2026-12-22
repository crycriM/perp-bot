#!/usr/bin/env bash
# Continuous external leaders capture (OKX + Binance USD-M + Spot USDCUSDT),
# cut into segments ending at each UTC midnight. Finished segments receive DONE;
# scripts/offload_external_leaders.sh only moves segments that have DONE.
# Run under systemd (scripts/external-leaders-capture.service).
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"

if [ -n "${EXTERNAL_CAPTURE_COINS:-}" ]; then
    read -r -a coins <<< "$EXTERNAL_CAPTURE_COINS"
else
    coins=(ETH)
fi
root="${EXTERNAL_LEADERS_DAILY_ROOT:-data/external_leaders_daily}"
max_disk_pct="${EXTERNAL_MAX_DISK_PCT:-80}"
segment_seconds="${EXTERNAL_SEGMENT_SECONDS:-86400}"
if ! [[ "$segment_seconds" =~ ^[0-9]+$ ]] || (( segment_seconds < 600 || segment_seconds > 86400 )); then
    echo "EXTERNAL_SEGMENT_SECONDS must be an integer in [600, 86400], got: $segment_seconds" >&2
    exit 2
fi
extra_args=()
if [ -n "${EXTERNAL_EXTRA_ARGS:-}" ]; then
    read -r -a extra_args <<< "$EXTERNAL_EXTRA_ARGS"
fi

mkdir -p "$root"
stop=0
trap 'stop=1' TERM INT

finish_segment() {  # $1 = segment dir, $2 = status text
    mv -f "$1".*.log "$1"/ 2>/dev/null || true
    echo "$2" > "$1/DONE"
    echo "closed $1: $2"
}

# Recover open segments from prior interrupted runs.
for seg in "$root"/ext_leaders_*/; do
    seg="${seg%/}"
    [ -d "$seg" ] && [ ! -f "$seg/DONE" ] || continue
    if [ -f "$seg/summary.json" ]; then
        finish_segment "$seg" "recovered at startup"
    else
        finish_segment "$seg" "incomplete: runner restarted"
    fi
done

while (( ! stop )); do
    now=$(date -u +%s)
    day_end=$(( (now / 86400 + 1) * 86400 ))
    seg_end=$(( (now / segment_seconds + 1) * segment_seconds ))
    planned_end=$(( seg_end < day_end ? seg_end : day_end ))
    duration=$(( planned_end - now ))
    if (( duration < 300 )); then sleep "$duration" & wait $!; continue; fi
    out="$root/ext_leaders_$(date -u -d "@$now" +%Y%m%dT%H%M%S)"
    "$py" scripts/capture_external_leaders.py "${coins[@]}" \
        --duration "$duration" \
        --planned-end-ts "$planned_end" \
        --max-disk-pct "$max_disk_pct" \
        --output "$out" \
        "${extra_args[@]}" > "$out.capture.log" 2>&1 &
    cap_pid=$!
    capture_rc=0
    while kill -0 "$cap_pid" 2>/dev/null; do wait "$cap_pid"; capture_rc=$?; done
    if [ -d "$out" ]; then
        finish_segment "$out" "capture_rc=$capture_rc"
    fi
    # Avoid spinning empty segments if capture exits immediately.
    if (( ! stop && $(date -u +%s) - now < 60 )); then sleep 60 & wait $!; fi
done
