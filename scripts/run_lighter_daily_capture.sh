#!/usr/bin/env bash
# Continuous Lighter capture for the 2026-11-12 research universe, cut into
# segments that end at each UTC midnight. A finished segment gets settled funding
# fetched in the background (the next segment starts at once), then DONE;
# scripts/offload_lighter_captures.sh only moves segments that have DONE.
# Run under systemd (scripts/lighter-capture.service). On SIGTERM (restart,
# upgrade, reboot) the capture closes its segment cleanly, funding is fetched,
# and the runner exits. A segment still open at startup is recovered: closed
# with funding if the capture wrote summary.json, else marked incomplete.
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"
symbols=(ETH BTC SOL NEAR AAVE ENA AVAX VVV HYPE CRCL COIN XAU QQQ
         ONDO CRV ETHFI ZRO SUI AERO)
root="${LIGHTER_DAILY_ROOT:-data/lighter_daily}"
deep_symbols_raw="${LIGHTER_DEEP_SYMBOLS:-BTC ETH SOL}"
deep_book_depth="${LIGHTER_DEEP_BOOK_DEPTH:-100}"
max_disk_pct="${LIGHTER_MAX_DISK_PCT:-80}"
deep_args=()
if [ -n "${deep_symbols_raw// }" ]; then
    read -r -a deep_symbols <<< "$deep_symbols_raw"
    deep_args=(--deep-symbols "${deep_symbols[@]}" --deep-book-depth "$deep_book_depth")
fi
mkdir -p "$root"
stop=0
trap 'stop=1' TERM INT

finish_segment() {  # $1 = segment dir, $2 = capture status text; runs in the background
    "$py" scripts/fetch_lighter_funding.py "$1" > "$1.funding.log" 2>&1
    local funding_rc=$?
    mv -f "$1".*.log "$1"/ 2>/dev/null || true
    echo "$2 funding_rc=$funding_rc" > "$1/DONE"
    echo "closed $1: $2 funding_rc=$funding_rc"
}

for seg in "$root"/lighter_lob_*/; do
    seg="${seg%/}"
    [ -d "$seg" ] && [ ! -f "$seg/DONE" ] || continue
    if [ -f "$seg/summary.json" ]; then
        finish_segment "$seg" "recovered at startup" &
    else
        mv -f "$seg".*.log "$seg"/ 2>/dev/null || true
        echo "incomplete: runner restarted" > "$seg/DONE"
    fi
done

while (( ! stop )); do
    now=$(date -u +%s)
    planned_end=$(( (now / 86400 + 1) * 86400 ))
    duration=$(( planned_end - now ))
    if (( duration < 300 )); then sleep "$duration" & wait $!; continue; fi  # no stub segments
    out="$root/lighter_lob_$(date -u -d "@$now" +%Y%m%dT%H%M%S)"
    "$py" scripts/capture_lighter_lob.py "${symbols[@]}" --duration "$duration" \
        --planned-end-ts "$planned_end" --output "$out" \
        "${deep_args[@]}" --max-disk-pct "$max_disk_pct" > "$out.capture.log" 2>&1 &
    cap_pid=$!
    capture_rc=0
    # A trapped signal ends `wait` early while the capture is still closing its segment.
    while kill -0 "$cap_pid" 2>/dev/null; do wait "$cap_pid"; capture_rc=$?; done
    if [ -d "$out" ]; then
        finish_segment "$out" "capture_rc=$capture_rc" &
    fi
    # A capture that dies at once must not spin out empty segments.
    if (( ! stop && $(date -u +%s) - now < 60 )); then sleep 60 & wait $!; fi
done
wait  # background funding fetches
