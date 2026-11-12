#!/usr/bin/env bash
# Continuous Lighter capture for the 2026-11-12 research universe, cut into
# segments that end at each UTC midnight. After a segment finishes, settled
# funding is fetched and its logs are moved inside it, then DONE is written;
# scripts/offload_lighter_captures.sh only moves segments that have DONE.
# Run under systemd (scripts/lighter-capture.service): after a crash or reboot,
# the killed segment (no summary.json) is closed as incomplete and a new one starts.
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"
symbols=(ETH BTC SOL NEAR AAVE ENA AVAX VVV HYPE CRCL COIN XAU QQQ
         ONDO CRV ETHFI ZRO SUI AERO)
root="data/lighter_daily"
mkdir -p "$root"

close_segment() {  # $1 = segment dir, $2 = status
    mv -f "$1".*.log "$1"/ 2>/dev/null || true
    echo "$2" > "$1/DONE"
}

for seg in "$root"/lighter_lob_*/; do
    seg="${seg%/}"
    [ -d "$seg" ] && [ ! -f "$seg/DONE" ] && close_segment "$seg" "incomplete: runner restarted"
done

while true; do
    now=$(date -u +%s)
    duration=$(( (now / 86400 + 1) * 86400 - now ))
    if (( duration < 300 )); then sleep "$duration"; continue; fi  # no stub segments
    out="$root/lighter_lob_$(date -u -d "@$now" +%Y%m%dT%H%M%S)"
    "$py" scripts/capture_lighter_lob.py "${symbols[@]}" --duration "$duration" \
        --output "$out" > "$out.capture.log" 2>&1
    capture_rc=$?
    "$py" scripts/fetch_lighter_funding.py "$out" > "$out.funding.log" 2>&1
    funding_rc=$?
    echo "capture_rc=$capture_rc funding_rc=$funding_rc $out"
    if [ -d "$out" ]; then
        close_segment "$out" "capture_rc=$capture_rc funding_rc=$funding_rc"
    fi
    # A capture that dies at once must not spin out empty segments.
    (( $(date -u +%s) - now < 60 )) && sleep 60
done
