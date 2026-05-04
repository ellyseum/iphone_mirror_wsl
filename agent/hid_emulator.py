#!/usr/bin/env python3
"""
Bluetooth HID peripheral emulator.

Advertises this machine as a combo BT mouse + keyboard via BlueZ. iPhone pairs
with it once (Settings -> Bluetooth -> "WSL-Mouse"); thereafter, this script
exposes a tiny local HTTP API so the agent loop can drive the phone:

  POST /tap   {"x": 438, "y": 1024}            single tap (= move cursor + click)
  POST /swipe {"x1":..,"y1":..,"x2":..,"y2":..} drag from (x1,y1) to (x2,y2)
  POST /type  {"text": "hello world"}           keystrokes
  POST /key   {"key": "return" | "home" | ...}  named key

Coordinate space: phone-screen pixels (same as snap.sh JPEG output). The
emulator scales these to HID relative-mouse deltas internally.

Requires:
  - bluez running, /dev/hci0 visible (verify with `hciconfig`)
  - python3-dbus, python3-gi (apt install)
  - root for L2CAP socket binds (or set CAP_NET_BIND_SERVICE)

This is the "hands" half of the eyes+hands agent loop. The eyes half is
agent/snap.sh which dumps the latest iPhone screen to a JPEG.
"""

from __future__ import annotations

import argparse
import json
import logging
import socket
import struct
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

# Bluez constants — these aren't always exported by Python sockets.
AF_BLUETOOTH = 31
BTPROTO_L2CAP = 0
HID_CONTROL_PSM = 0x11
HID_INTERRUPT_PSM = 0x13

# Combo mouse + keyboard report descriptor.
# Report ID 1 = mouse (3 button bits + dx + dy + wheel)
# Report ID 2 = keyboard (modifier byte + 6 key codes)
HID_REPORT_DESCRIPTOR = bytes([
    # Mouse, Report ID 1
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x02,  # Usage (Mouse)
    0xA1, 0x01,  # Collection (Application)
    0x85, 0x01,  #   Report ID (1)
    0x09, 0x01,  #   Usage (Pointer)
    0xA1, 0x00,  #   Collection (Physical)
    0x05, 0x09,  #     Usage Page (Button)
    0x19, 0x01,  #     Usage Minimum (1)
    0x29, 0x03,  #     Usage Maximum (3)
    0x15, 0x00,  #     Logical Minimum (0)
    0x25, 0x01,  #     Logical Maximum (1)
    0x95, 0x03,  #     Report Count (3)
    0x75, 0x01,  #     Report Size (1)
    0x81, 0x02,  #     Input (Data, Var, Abs)
    0x95, 0x01,  #     Report Count (1)
    0x75, 0x05,  #     Report Size (5)
    0x81, 0x03,  #     Input (Const, padding)
    0x05, 0x01,  #     Usage Page (Generic Desktop)
    0x09, 0x30,  #     Usage (X)
    0x09, 0x31,  #     Usage (Y)
    0x09, 0x38,  #     Usage (Wheel)
    0x15, 0x81,  #     Logical Minimum (-127)
    0x25, 0x7F,  #     Logical Maximum (127)
    0x75, 0x08,  #     Report Size (8)
    0x95, 0x03,  #     Report Count (3)
    0x81, 0x06,  #     Input (Data, Var, Rel)
    0xC0,        #   End Collection
    0xC0,        # End Collection
    # Keyboard, Report ID 2
    0x05, 0x01,  # Usage Page (Generic Desktop)
    0x09, 0x06,  # Usage (Keyboard)
    0xA1, 0x01,  # Collection (Application)
    0x85, 0x02,  #   Report ID (2)
    0x05, 0x07,  #   Usage Page (Keyboard)
    0x19, 0xE0, 0x29, 0xE7,  # Usage Min/Max (modifier keys)
    0x15, 0x00, 0x25, 0x01,  # Logical Min/Max (0..1)
    0x75, 0x01, 0x95, 0x08, 0x81, 0x02,  # 8 modifier bits
    0x95, 0x06, 0x75, 0x08,
    0x15, 0x00, 0x25, 0x65,
    0x05, 0x07, 0x19, 0x00, 0x29, 0x65,
    0x81, 0x00,  # 6 keycodes
    0xC0,
])

# Minimal HID -> ASCII map for the typing API. Extend as needed.
KEYMAP = {
    'a': (0x04, 0), 'b': (0x05, 0), 'c': (0x06, 0), 'd': (0x07, 0),
    'e': (0x08, 0), 'f': (0x09, 0), 'g': (0x0A, 0), 'h': (0x0B, 0),
    'i': (0x0C, 0), 'j': (0x0D, 0), 'k': (0x0E, 0), 'l': (0x0F, 0),
    'm': (0x10, 0), 'n': (0x11, 0), 'o': (0x12, 0), 'p': (0x13, 0),
    'q': (0x14, 0), 'r': (0x15, 0), 's': (0x16, 0), 't': (0x17, 0),
    'u': (0x18, 0), 'v': (0x19, 0), 'w': (0x1A, 0), 'x': (0x1B, 0),
    'y': (0x1C, 0), 'z': (0x1D, 0),
    '1': (0x1E, 0), '2': (0x1F, 0), '3': (0x20, 0), '4': (0x21, 0),
    '5': (0x22, 0), '6': (0x23, 0), '7': (0x24, 0), '8': (0x25, 0),
    '9': (0x26, 0), '0': (0x27, 0),
    ' ': (0x2C, 0), '\n': (0x28, 0), '\t': (0x2B, 0),
    '-': (0x2D, 0), '=': (0x2E, 0), '[': (0x2F, 0), ']': (0x30, 0),
    '\\': (0x31, 0), ';': (0x33, 0), '\'': (0x34, 0), ',': (0x36, 0),
    '.': (0x37, 0), '/': (0x38, 0),
}
# Shifted versions
SHIFTED = {
    'A': (0x04, 0x02), 'B': (0x05, 0x02), 'C': (0x06, 0x02),
    '!': (0x1E, 0x02), '@': (0x1F, 0x02), '#': (0x20, 0x02),
    '$': (0x21, 0x02), '%': (0x22, 0x02), '^': (0x23, 0x02),
    '&': (0x24, 0x02), '*': (0x25, 0x02), '(': (0x26, 0x02),
    ')': (0x27, 0x02), '_': (0x2D, 0x02), '+': (0x2E, 0x02),
    '?': (0x38, 0x02), ':': (0x33, 0x02), '"': (0x34, 0x02),
}
KEYMAP.update(SHIFTED)
KEYMAP.update({chr(c).upper(): (KEYMAP[chr(c)][0], 0x02) for c in range(ord('a'), ord('z')+1)})

NAMED_KEYS = {
    'return': 0x28, 'enter': 0x28, 'escape': 0x29, 'esc': 0x29,
    'backspace': 0x2A, 'tab': 0x2B, 'space': 0x2C,
    'home': 0x4A, 'end': 0x4D, 'pageup': 0x4B, 'pagedown': 0x4E,
    'right': 0x4F, 'left': 0x50, 'down': 0x51, 'up': 0x52,
}


class _Transport:
    """Abstract write target for HID reports. Subclassed by L2CAP and Mock."""
    def send(self, data: bytes) -> None: raise NotImplementedError
    def setup(self) -> None: pass


class _L2CAPTransport(_Transport):
    def __init__(self):
        self.intr_sock: Optional[socket.socket] = None
        self.ctrl_sock: Optional[socket.socket] = None

    def setup(self) -> None:
        ctrl = self._listen(HID_CONTROL_PSM)
        intr = self._listen(HID_INTERRUPT_PSM)
        logging.info("HID L2CAP listening on PSM 0x%02x (control), 0x%02x (interrupt)",
                     HID_CONTROL_PSM, HID_INTERRUPT_PSM)
        self.ctrl_sock, ctrl_addr = ctrl.accept()
        logging.info("control channel connected from %s", ctrl_addr)
        self.intr_sock, intr_addr = intr.accept()
        logging.info("interrupt channel connected from %s", intr_addr)

    def send(self, data: bytes) -> None:
        if self.intr_sock is None:
            raise RuntimeError("no interrupt channel — pair the iPhone first")
        self.intr_sock.send(data)

    @staticmethod
    def _listen(psm: int) -> socket.socket:
        s = socket.socket(AF_BLUETOOTH, socket.SOCK_SEQPACKET, BTPROTO_L2CAP)
        s.bind(("", psm))
        s.listen(1)
        return s


class _MockTransport(_Transport):
    """Logs every report to stdout + an optional file. For testing without a BT radio."""
    def __init__(self, log_path: Optional[str] = None):
        self.log_path = log_path
        if log_path:
            open(log_path, "w").close()  # truncate

    def setup(self) -> None:
        logging.info("MOCK transport — reports will be logged, not sent over BT")

    def send(self, data: bytes) -> None:
        kind = _decode_report(data)
        line = f"{time.strftime('%H:%M:%S')} {kind:24s} {data.hex()}"
        print(line)
        if self.log_path:
            with open(self.log_path, "a") as f:
                f.write(line + "\n")


def _decode_report(data: bytes) -> str:
    """Human-readable description of a HID InputReport for the mock transport log."""
    if len(data) < 2 or data[0] != 0xA1:
        return f"unknown(len={len(data)})"
    rid = data[1]
    if rid == 0x01 and len(data) == 6:
        buttons, dx, dy, wheel = data[2], _i8(data[3]), _i8(data[4]), _i8(data[5])
        return f"mouse btns={buttons:03b} dx={dx:+4d} dy={dy:+4d} w={wheel:+d}"
    if rid == 0x02 and len(data) == 10:
        modifier = data[2]
        codes = [b for b in data[4:10] if b]
        return f"kbd mod=0x{modifier:02x} keys={codes}"
    return f"reportid={rid} payload={data[2:].hex()}"


def _i8(v: int) -> int:
    return v - 256 if v > 127 else v


class HIDPeripheral:
    """Translates high-level intents (tap, type) into HID InputReports."""

    def __init__(self, screen_w: int = 1320, screen_h: int = 2868,
                 transport: Optional[_Transport] = None):
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.cur_x = screen_w // 2
        self.cur_y = screen_h // 2
        self.transport = transport or _L2CAPTransport()
        self.lock = threading.Lock()

    def serve(self):
        self.transport.setup()

    # ------- Mouse -------
    def _send_mouse_report(self, buttons: int, dx: int, dy: int, wheel: int = 0):
        """Send a relative-motion mouse report. dx/dy are -127..127."""
        with self.lock:
            # 0xA1 = DATA Input Report; report ID 1; buttons; x; y; wheel
            report = struct.pack("BBBbbb", 0xA1, 0x01,
                                 buttons & 0x07,
                                 max(-127, min(127, dx)),
                                 max(-127, min(127, dy)),
                                 max(-127, min(127, wheel)))
            self.transport.send(report)

    def _move_to(self, x: int, y: int, step: int = 60):
        """Move cursor to (x,y) by emitting a series of relative HID reports."""
        x = max(0, min(self.screen_w, x))
        y = max(0, min(self.screen_h, y))
        while self.cur_x != x or self.cur_y != y:
            dx = max(-step, min(step, x - self.cur_x))
            dy = max(-step, min(step, y - self.cur_y))
            self._send_mouse_report(0, dx, dy)
            self.cur_x += dx
            self.cur_y += dy
            time.sleep(0.005)

    def tap(self, x: int, y: int):
        self._move_to(x, y)
        self._send_mouse_report(1, 0, 0)  # left button down
        time.sleep(0.05)
        self._send_mouse_report(0, 0, 0)  # release

    def swipe(self, x1: int, y1: int, x2: int, y2: int):
        self._move_to(x1, y1)
        self._send_mouse_report(1, 0, 0)  # press
        time.sleep(0.05)
        self._move_to(x2, y2, step=30)
        self._send_mouse_report(0, 0, 0)  # release

    # ------- Keyboard -------
    def _send_kbd_report(self, modifier: int, keycode: int):
        with self.lock:
            report = struct.pack("BBBBBBBBBB", 0xA1, 0x02, modifier, 0,
                                 keycode, 0, 0, 0, 0, 0)
            self.transport.send(report)

    def type_string(self, s: str):
        for ch in s:
            if ch not in KEYMAP:
                logging.warning("no HID code for %r, skipping", ch)
                continue
            code, mod = KEYMAP[ch]
            self._send_kbd_report(mod, code)
            time.sleep(0.02)
            self._send_kbd_report(0, 0)
            time.sleep(0.02)

    def press_named(self, name: str):
        if name not in NAMED_KEYS:
            raise ValueError(f"unknown key {name!r}")
        self._send_kbd_report(0, NAMED_KEYS[name])
        time.sleep(0.05)
        self._send_kbd_report(0, 0)


# ---- HTTP control plane ----
class _Handler(BaseHTTPRequestHandler):
    server_version = "iphone_mirror_hid/0.1"
    hid: HIDPeripheral = None  # set by main()

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length", "0"))
        return json.loads(self.rfile.read(n) or b"{}")

    def _ok(self, body: dict = None):
        b = json.dumps(body or {"ok": True}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b)

    def _err(self, e):
        b = json.dumps({"error": str(e)}).encode()
        self.send_response(400); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        try:
            body = self._read_json()
            if self.path == "/tap":
                self.hid.tap(int(body["x"]), int(body["y"]))
            elif self.path == "/swipe":
                self.hid.swipe(int(body["x1"]), int(body["y1"]),
                                int(body["x2"]), int(body["y2"]))
            elif self.path == "/type":
                self.hid.type_string(str(body["text"]))
            elif self.path == "/key":
                self.hid.press_named(str(body["key"]))
            else:
                return self._err(f"unknown path {self.path}")
            self._ok()
        except Exception as e:
            logging.exception("request failed")
            self._err(e)

    def log_message(self, fmt, *args):
        logging.info("http %s", fmt % args)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--http-port", type=int, default=8765)
    p.add_argument("--screen-width", type=int, default=1320, help="iPhone native screen width in pixels")
    p.add_argument("--screen-height", type=int, default=2868, help="iPhone native screen height in pixels")
    p.add_argument("--mock", action="store_true",
                   help="don't bind L2CAP; log reports to stdout (test the bridge without a BT radio)")
    p.add_argument("--mock-log", default=None, help="(with --mock) also write reports to this file")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    transport = _MockTransport(args.mock_log) if args.mock else _L2CAPTransport()
    hid = HIDPeripheral(args.screen_width, args.screen_height, transport=transport)
    _Handler.hid = hid

    # The L2CAP accept() will block until iPhone connects. Run HTTP server
    # immediately so curl/agent.py can talk to us pre-connection (queues to a
    # 'no interrupt channel' error, but that's a clear signal).
    httpd = HTTPServer(("127.0.0.1", args.http_port), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    logging.info("HTTP listening on http://127.0.0.1:%d", args.http_port)
    logging.info("Now pair the iPhone with this machine in Settings > Bluetooth")

    try:
        hid.serve()  # blocks until iPhone connects
        logging.info("ready — try: curl -XPOST http://127.0.0.1:%d/tap -d '{\"x\":660,\"y\":1400}'", args.http_port)
        # Keep alive
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    sys.exit(main())
