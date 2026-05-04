#!/bin/bash
# Consume the same stream OBS would, render in a WSLg window for sanity checks.
set -u
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# shellcheck disable=SC1091
source "$SELF_DIR/config.env"

case "$TRANSPORT" in
  tcp)
    exec gst-launch-1.0 -v \
      tcpclientsrc host=127.0.0.1 port="$RELAY_PORT" \
      ! tsdemux ! h264parse ! "$DECODER" \
      ! videoconvert ! ximagesink sync=false
    ;;
  udp)
    # Bind 0.0.0.0:RELAY_PORT. WSL2's eth0 has the multicast MAC filter set
    # for the group RELAY_MCAST so kernel delivers multicast frames to any
    # 0.0.0.0 socket on that port without explicit IGMP join. auto-multicast
    # via udpsrc was failing silently in WSL2 for unclear reasons.
    exec gst-launch-1.0 -v \
      udpsrc port="$RELAY_PORT" \
        caps="application/x-rtp,media=video,clock-rate=90000,encoding-name=H264,packetization-mode=(string)1,payload=96" \
      ! rtpjitterbuffer latency=50 do-lost=true \
      ! rtph264depay ! h264parse ! "$DECODER" \
      ! videoconvert ! ximagesink sync=false
    ;;
  *) echo "unknown TRANSPORT=$TRANSPORT" >&2; exit 1 ;;
esac
