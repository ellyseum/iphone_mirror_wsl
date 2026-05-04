#!/bin/bash
# Calibration sweep: tap at N known screen-CSS targets, record where cursor
# actually lands after each. Output a CSV-ish log we can fit to.
set -u
HID="${HID:-http://127.0.0.1:8765}"
STATE="${STATE:-/tmp/tap-state.json}"
LOG="${LOG:-/tmp/sweep.log}"
WAIT_AFTER_TAP="${WAIT_AFTER_TAP:-12}"

# 3x3 grid in screen-CSS, avoiding bevel zone
TARGETS=(
  "100 150" "220 150" "340 150"
  "100 478" "220 478" "340 478"
  "100 800" "220 800" "340 800"
)

: > "$LOG"
echo "target_x target_y actual_screen_x actual_screen_y err_x err_y" | tee -a "$LOG"
for t in "${TARGETS[@]}"; do
  read -r tx ty <<<"$t"
  curl -sk -X POST "$HID/tap_css" \
       -H 'Content-Type: application/json' \
       -d "{\"x\":$tx,\"y\":$ty}" > /dev/null
  sleep "$WAIT_AFTER_TAP"
  ax=$(jq -r '.cursor_x // "NA"' "$STATE")
  ay=$(jq -r '.cursor_y // "NA"' "$STATE")
  # cursor is in viewport CSS; convert to screen CSS by adding 62 inset
  if [ "$ay" != "NA" ]; then
    sx=$ax
    sy=$((ay + 62))
    ex=$((sx - tx))
    ey=$((sy - ty))
    echo "$tx $ty $sx $sy $ex $ey" | tee -a "$LOG"
  else
    echo "$tx $ty NA NA NA NA" | tee -a "$LOG"
  fi
done
echo "---summary mean errors---" | tee -a "$LOG"
awk 'NR>1 && $5 != "NA" { sx+=$5; sy+=$6; n++ } END { print "mean err: x="sx/n, "y="sy/n }' "$LOG" | tee -a "$LOG"
