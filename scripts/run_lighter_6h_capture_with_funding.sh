#!/usr/bin/env bash
# 6 h 5 m Lighter LOB capture plus an hourly funding sidecar, in one run.
#
# The capture creates its output dir with exist_ok=False, so it must start
# first. The sidecar then writes <COIN>_funding.csv into <out>/rules/, covering
# exactly the hour buckets calibrate_hl_lob.py's funding_coverage gate needs.
# Launch in tmux/nohup: the wrapper waits for both children to finish.
set -uo pipefail

repo_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$repo_root"
py="$repo_root/.venv/bin/python"
duration=21900
stamp="$(date -u +%Y%m%dT%H%M%S)"
out="data/lighter_lob_${stamp}"
start_ts="$(date -u +%s)"
cap_log="data/lighter_lob_${stamp}.capture.log"
fund_log="data/lighter_lob_${stamp}.funding.log"

"$py" scripts/capture_lighter_lob.py ETH BTC SOL NATGAS CRCL \
    --duration "$duration" --output "$out" > "$cap_log" 2>&1 &
capture_pid=$!

for _ in $(seq 1 60); do
    [ -d "$out" ] && break
    sleep 1
done
if [ ! -d "$out" ]; then
    echo "capture did not create $out; see $cap_log" >&2
    wait "$capture_pid" || true
    exit 1
fi

"$py" scripts/capture_lighter_funding.py \
    --output-dir "$out/rules" --start-ts "$start_ts" \
    --duration-s "$duration" > "$fund_log" 2>&1 &
funding_pid=$!

wait "$capture_pid"; capture_rc=$?
wait "$funding_pid"; funding_rc=$?
echo "capture_rc=$capture_rc funding_rc=$funding_rc output=$out"
exit $(( capture_rc != 0 ? capture_rc : funding_rc ))
