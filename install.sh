#!/bin/bash
# Installs runtime deps for iphone_mirror_wsl.
# Idempotent. Run with sudo if apt asks.
set -e
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

require_wsl() {
  grep -qi microsoft /proc/version || { echo "Not running under WSL2." >&2; exit 1; }
}

check_mirrored_networking() {
  # Mirrored mode usually means eth1 has a LAN-routable IP (10.x, 192.x, 100.x).
  if ! ip -4 addr show 2>/dev/null | grep -qE "inet (10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[0-1])\.)"; then
    cat >&2 <<EOF
WARNING: WSL doesn't appear to be on a LAN subnet. AirPlay needs
mirrored networking. Add to %USERPROFILE%\.wslconfig:

  [wsl2]
  networkingMode=mirrored

  [experimental]
  hostAddressLoopback=true

Then \`wsl --shutdown\` from PowerShell.
EOF
  fi
}

check_nvidia() {
  if ! command -v nvidia-smi >/dev/null && ! [ -x /usr/lib/wsl/lib/nvidia-smi ]; then
    echo "WARNING: NVIDIA driver not detected. Set DECODER=avdec_h264 in config.env for software fallback." >&2
  fi
}

install_apt_deps() {
  local pkgs=(
    uxplay
    avahi-daemon
    gstreamer1.0-tools
    gstreamer1.0-plugins-base
    gstreamer1.0-plugins-good
    gstreamer1.0-plugins-bad
    gstreamer1.0-libav
    gstreamer1.0-x
    gstreamer1.0-gl
  )
  echo "installing apt deps..."
  sudo apt-get update -qq
  sudo apt-get install -y "${pkgs[@]}"
}

link_to_path() {
  local target="$HOME/.local/bin"
  mkdir -p "$target"
  ln -sf "$SELF_DIR/mirror" "$target/mirror"
  echo "linked: $target/mirror -> $SELF_DIR/mirror"
  case ":$PATH:" in
    *":$target:"*) ;;
    *) echo "NOTE: add $target to PATH in your shell rc (zshrc/bashrc) to use \`mirror\` directly." ;;
  esac
}

chmod_scripts() {
  chmod +x "$SELF_DIR/mirror" "$SELF_DIR/tester/test-stream.sh"
}

main() {
  require_wsl
  check_mirrored_networking
  check_nvidia
  install_apt_deps
  chmod_scripts
  link_to_path
  echo
  echo "done. start with: mirror start"
  echo "test with:        mirror test"
  echo "iPhone: same Wi-Fi -> Control Center -> Screen Mirroring -> $(grep RECEIVER_NAME "$SELF_DIR/config.env" | cut -d'"' -f2)"
}

main "$@"
