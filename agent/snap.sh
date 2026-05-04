#!/bin/bash
# Returns a path to a JPEG of the latest *clean* iPhone screen frame.
# The relay decodes ALL H264 frames at full rate, then videorate throttles
# the JPEG branch to 10 fps before encoding to /tmp/phone-NNNNN.jpg via
# multifilesink (max-files=8 rotation). snap is a synchronous cp of the
# 2nd-newest finalized JPEG (newest may be mid-write).
#
# Usage: snap.sh [output.jpg]
set -u
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$SELF_DIR/config.env"

OUT="${1:-/tmp/phone-snap.jpg}"
JPEG_DIR="$(dirname "$JPEG_LATEST")"
JPEG_PREFIX="$(basename "${JPEG_LATEST%.jpg}")"

# Read the 2nd-newest finalized file. Glob must match digits-only suffix
# (phone-12345.jpg) so we don't accidentally pick up our own output file
# (phone-snap.jpg) when OUT lives in the same directory.
for _ in $(seq 1 50); do
  picked="$(ls -1t "$JPEG_DIR"/${JPEG_PREFIX}-[0-9]*.jpg 2>/dev/null | sed -n '2p')"
  if [ -n "$picked" ] && [ -s "$picked" ]; then
    age=$(( $(date +%s) - $(stat -c %Y "$picked") ))
    if [ "$age" -lt 5 ]; then
      cp "$picked" "$OUT"
      ls -la "$OUT"
      exit 0
    fi
  fi
  sleep 0.1
done

echo "FAILED: no clean frame in ${JPEG_DIR}. Pipeline up + iPhone mirroring?" >&2
exit 1
