#!/usr/bin/env bash
# Continuous Hyperliquid LOB capture for the 15-coin crypto research universe,
# cut into segments that end at each UTC midnight. A finished segment gets
# settled funding fetched in the background (the next segment starts at once),
# then DONE; scripts/offload_hl_captures.sh only moves segments that have DONE.
# Run under systemd (scripts/hl-capture.service). On SIGTERM (restart, upgrade,
# reboot) the capture closes its segment cleanly, funding is fetched, and the
# runner exits.
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"
if [ -n "${HL_CAPTURE_SYMBOLS:-}" ]; then
    read -r -a symbols <<< "$HL_CAPTURE_SYMBOLS"
else
    # 15 HL crypto perps + 7 HIP-3 (xyz dex) RWAs matching Lighter universe
    # (XAU->xyz:GOLD, XAG->xyz:SILVER, CRCL->xyz:CRCL, COIN->xyz:COIN,
    #  QQQ->xyz:XYZ100, NVDA->xyz:NVDA, TSLA->xyz:TSLA)
    symbols=(
        ETH BTC SOL NEAR AAVE ENA AVAX VVV HYPE ONDO CRV ETHFI ZRO SUI AERO
        xyz:GOLD xyz:SILVER xyz:CRCL xyz:COIN xyz:XYZ100 xyz:NVDA xyz:TSLA
    )
fi
root="${HL_DAILY_ROOT:-data/hl_daily}"
mkdir -p "$root"
stop=0
trap 'stop=1' TERM INT

finish_segment() {  # $1 = segment dir, $2 = capture status text; runs in the background
    "$py" scripts/fetch_hl_funding.py "$1" > "$1.funding.log" 2>&1
    local funding_rc=$?
    mv -f "$1".*.log "$1"/ 2>/dev/null || true
    echo "$2 funding_rc=$funding_rc" > "$1/DONE"
    echo "closed $1: $2 funding_rc=$funding_rc"
}

for seg in "$root"/hl_lob_*/; do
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
    out="$root/hl_lob_$(date -u -d "@$now" +%Y%m%dT%H%M%S)"
    "$py" scripts/capture_hl_lob.py "${symbols[@]}" --duration "$duration" \
        --planned-end-ts "$planned_end" --output "$out" > "$out.capture.log" 2>&1 &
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
