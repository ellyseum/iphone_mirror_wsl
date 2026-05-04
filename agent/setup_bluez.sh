#!/bin/bash
# Configures bluez to act as a HID combo (mouse + keyboard) peripheral.
# Run AFTER usbipd has attached the BT radio to WSL.
#
# This sets:
#   - adapter alias = "WSL-Mouse" (what iPhone shows in Settings > Bluetooth)
#   - device class = 0x002540 (combo HID keyboard+mouse)
#   - discoverable + pairable
# After this, run hid_emulator.py and pair from the iPhone side.

set -eu

# Make sure bluetooth daemon is running
if ! pgrep -x bluetoothd >/dev/null; then
  echo "starting bluetoothd..."
  sudo systemctl start bluetooth || sudo bluetoothd -d &
  sleep 1
fi

# bluez 5.x doesn't support HID peripheral out of the box. We need the
# input/network plugins disabled to free up the HID PSMs (0x11 / 0x13)
# for our own L2CAP listeners. Otherwise bluez grabs those ports first.
# Edit /etc/bluetooth/main.conf so the input plugin is disabled.
CONF=/etc/bluetooth/main.conf
if ! grep -qE '^DisablePlugins\s*=.*input' "$CONF" 2>/dev/null; then
  echo "disabling bluez input plugin (so we can own HID PSMs)..."
  sudo sed -i.bak '/^\[General\]/a DisablePlugins=input' "$CONF"
  sudo systemctl restart bluetooth || true
  sleep 1
fi

# Power adapter on, set discoverable + pairable
sudo hciconfig hci0 up || true
sudo hciconfig hci0 piscan
sudo hciconfig hci0 class 0x002540
sudo bluetoothctl <<EOF
power on
agent on
default-agent
discoverable on
pairable on
EOF

# Adapter alias (the name iPhone sees)
sudo bluetoothctl -- system-alias 'WSL-Mouse' || true

echo
echo "bluez ready. now:"
echo "  1. Run: sudo python3 $(dirname "$0")/hid_emulator.py"
echo "  2. iPhone -> Settings -> Bluetooth -> tap 'WSL-Mouse' to pair"
echo "  3. After pairing, the script will print 'interrupt channel connected'"
echo "  4. Drive it: curl -XPOST http://127.0.0.1:8765/tap -d '{\"x\":660,\"y\":1400}'"
