#!/bin/bash
# Calibration game runner: read target from /state, tap_css, report distance.
set -u
HID="${HID:-http://127.0.0.1:8765}"
TESTER="${TESTER:-https://localhost:4443}"
STATE="${STATE:-/tmp/tap-state.json}"
ITERATIONS="${ITERATIONS:-10}"
WAIT_AFTER_TAP="${WAIT_AFTER_TAP:-15}"
RESET="${RESET:-1}"

if [ "$RESET" = "1" ]; then
  curl -sk "$TESTER/reset" > /dev/null
  echo "reset: hits + miss counters zeroed"
fi

prev_hits=$(jq -r '.hit_count' "$STATE")
prev_miss=$(jq -r '.miss_count' "$STATE")
echo "starting hits=$prev_hits miss=$prev_miss; firing $ITERATIONS taps"
echo

for i in $(seq 1 "$ITERATIONS"); do
  tx=$(jq -r '.target_x' "$STATE")
  ty=$(jq -r '.target_y' "$STATE")
  sy=$((ty + 62))  # viewport CSS -> screen CSS via status bar inset
  printf "[%2d/%d] target_view=(%s, %s)  -> tap_css=(%s, %s)\n" \
    "$i" "$ITERATIONS" "$tx" "$ty" "$tx" "$sy"

  curl -sk -X POST "$HID/tap_css" \
       -H 'Content-Type: application/json' \
       -d "{\"x\":$tx,\"y\":$sy}" > /dev/null
  sleep "$WAIT_AFTER_TAP"

  hits=$(jq -r '.hit_count' "$STATE")
  miss=$(jq -r '.miss_count' "$STATE")
  cx=$(jq -r '.cursor_x' "$STATE")
  cy=$(jq -r '.cursor_y' "$STATE")
  # Distance from cursor to where target WAS (using last_tap_x/y is more
  # reliable since target moves on hit).
  ltx=$(jq -r '.last_tap_x' "$STATE")
  lty=$(jq -r '.last_tap_y' "$STATE")

  if [ "$hits" -gt "$prev_hits" ]; then
    # Page records err in the tap-reports log; pull last 'err=' value.
    err=$(grep -oE 'err=[0-9]+' /tmp/tap-reports.log | tail -1 | cut -d= -f2)
    echo "    HIT  cursor=($cx, $cy)  last_tap=($ltx, $lty)  err=${err}px  total=$hits/$((hits+miss))"
    prev_hits=$hits
  else
    err=$(grep -oE 'err=[0-9]+' /tmp/tap-reports.log | tail -1 | cut -d= -f2)
    echo "    miss cursor=($cx, $cy)  last_tap=($ltx, $lty)  err=${err}px  total=$hits/$((hits+miss))"
  fi
done
echo
total=$((hits + miss))
ran=$((hits - prev_hits + (miss - prev_miss)))  # not used; just use ITERATIONS
echo "---done. hits=$hits miss=$miss  hit-rate=$(( hits * 100 / (hits + miss) ))%"
