# Agent loop — iPhone screen → vision LLM → BT HID

## Architecture

```
┌─────────────────────── WSL ───────────────────────┐
│                                                    │
│   uxplay (running)  ──vdmp tap──┐                  │
│                                  ▼                  │
│                            relay.gst (tee)          │
│                              │     │                │
│                ┌─────────────┘     └─────────┐     │
│                ▼                              ▼     │
│           udp:5004                    /tmp/phone-N.jpg
│           (OBS / tester)                      │     │
│                                                │     │
│              ┌─────────────────────────────────┘     │
│              │                                       │
│              ▼                                       │
│         agent.py (this dir)                          │
│         eyes:  snap.sh -> JPEG                       │
│         brain: vision LLM call                       │
│         hands: HTTP POST to hid_emulator.py          │
│                            │                         │
│                            ▼                         │
│                  hid_emulator.py                     │
│                  (BT L2CAP HID peripheral)           │
│                            │                         │
└────────────────────────────┼─────────────────────────┘
                             │ Bluetooth
                             ▼
                          iPhone
```

## Files

| File | What |
|---|---|
| `snap.sh` | Reads latest JPEG from the relay's `multifilesink` to a path. Eyes. |
| `setup_bluez.sh` | One-time bluez config: alias=WSL-Mouse, class=combo HID, discoverable, disable input plugin. |
| `hid_emulator.py` | L2CAP server on PSMs 0x11/0x13. Translates HTTP POSTs (tap/swipe/type) to BT HID InputReports. Hands. |
| `agent.py` | Loop: `snap → vision LLM → action → HTTP to hid_emulator → repeat`. Brain. |

## Bring-up sequence

### Prereqs

1. `mirror start` running (the screen pipeline).
2. iPhone currently mirroring (you should be seeing fresh JPEGs in `/tmp/phone-*.jpg`).
3. A USB BT adapter visible to WSL.

### One-time: get a BT radio into WSL

Either dedicate a cheap USB BT dongle to WSL, or temporarily grab the host's
built-in BT (Windows side, admin PowerShell):

```
usbipd list                                    # find Bluetooth busid
usbipd bind --busid <id> --force
usbipd attach --wsl --busid <id>
```

To give it back to Windows: `usbipd detach --busid <id>`.

Verify in WSL: `hciconfig` should show `hci0` with status UP.

### Configure bluez

```
sudo ./setup_bluez.sh
```

This disables bluez's `input` plugin (so PSMs 0x11/0x13 are free for our own
listeners), sets the adapter's name to "WSL-Mouse", marks it as a combo HID
device, and turns on discoverable + pairable.

### Start the HID emulator

```
sudo python3 hid_emulator.py
```

Why sudo: L2CAP server sockets on the standard HID PSMs require capability
`CAP_NET_BIND_SERVICE`. Setcap on python3 if you'd rather not sudo.

The script blocks waiting for the iPhone to connect.

### Pair from the iPhone

iPhone → Settings → Bluetooth → tap **WSL-Mouse**. Accept the pairing prompt.

A small cursor dot should appear on the iPhone screen — that's the iOS
AssistiveTouch BT-mouse cursor. The HID emulator log prints
"interrupt channel connected".

### Sanity check

```
curl -X POST http://127.0.0.1:8765/tap -d '{"x":660,"y":1400}'
```

You should see the cursor jump and click on the iPhone.

### Run the agent loop

```
export ANTHROPIC_API_KEY=...           # or OPENAI_API_KEY for --backend openai
python3 agent.py --task "open Snapchat and tap on the For You tab"
```

Or dry-run (no HID, just prints actions — useful to verify the vision side):

```
python3 agent.py --task "open Settings" --dry
```

## Caveats

- **HID mouse vs real touch:** iOS shows a visible cursor dot. Some apps with
  custom gesture recognizers may behave slightly differently than under finger
  touch. Standard Apple UIKit apps work fine.
- **Coordinate scaling:** the JPEG is the iPhone's native screen res (e.g.
  1320×2868 on iPhone 17 Pro Max). The HID emulator emits relative motion
  reports clamped to ±127 per packet, so multi-step moves are stitched
  internally.
- **Pairing PIN:** older bluez versions may require a PIN on first pair.
  `setup_bluez.sh` registers the default agent which uses "0000" or "Just
  Works" pairing. If iPhone asks for a number to confirm, accept on both
  sides.
- **Multiple agents on same iPhone:** only one HID host can be paired at a
  time for active BT-mouse use. Disconnect WSL-Mouse to use a different mouse.
