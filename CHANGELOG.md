# Changelog

All notable changes to iphone_mirror_wsl are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning: SemVer (pre-1.0 — minor for breaking changes, patch
otherwise).

## [0.1.1] — 2026-05-04

### Changed

- CI workflow bumps `actions/checkout@v4 → @v6` and
  `actions/setup-python@v5 → @v6` to drop the Node 20 deprecation
  warnings GitHub started surfacing in run logs. No behavior change
  in the lint pipeline itself.

## [0.1.0] — 2026-05-04

Initial public release.

### Added

- **Relay supervisor** (`mirror`): `start`/`stop`/`restart`/`status`/
  `logs`/`sdp`/`test` subcommands. Spawns UxPlay + a multi-branch
  GStreamer pipeline that taps UxPlay's pre-decode H264 stream and
  republishes via TCP-MPEGTS, a WSLg `ximagesink` window, and a 10
  fps JPEG ring.
- **Configuration** (`config.env`): `RECEIVER_NAME`, `DISPLAY_RES`,
  `FPS`, `DECODER`, `TRANSPORT` (tcp/udp), `RELAY_PORT`,
  `RELAY_MCAST`. Defaults target a 4K iPhone capture into a 60 fps
  NVDEC consumer.
- **Installer** (`install.sh`): apt deps + WSL2 + NVIDIA + mirrored-
  networking checks. Idempotent.
- **systemd user service** (`systemd/iphone-mirror.service`): unit
  for `systemctl --user enable --now`.
- **WSLg stream tester** (`tester/test-stream.sh`,
  `tester/live_view.py`): consumes the relay output via GStreamer
  in a WSLg window, plus a Python overlay that runs an
  `ios_pointer_finder` checkpoint on every new JPEG and draws the
  predicted cursor.
- **Agent loop** (`agent/agent.py`,
  `agent/click_tool.py`, `agent/hid_emulator.py`, plus helper
  scripts): closed-loop driver that reads the JPEG ring, calls a
  vision model for the next action, and sends tap/type/scroll
  commands to the iPhone over Bluetooth HID.
- **Tap calibration** (`agent/tap-tester/`): web UI + server pair
  that diffs requested taps against where they actually landed on
  the iPhone screen.
- **Training data pipeline** (`agent/training/`):
  `capture_backgrounds.py`, `extract_sprite.py`, `keep_picker.py`,
  `synthesize.py` for building synthetic cursor-finder training
  samples. Heavyweight data dirs (datasets, backgrounds, real-frame
  evals, model checkpoints) are gitignored — regenerate locally.
- **Vendored quicktime_video_hack** under `extras/qvh/` (MIT) for
  USB-side iPhone screen capture as a non-AirPlay fallback.
- **GPL-3.0 license**, `.editorconfig`, `.gitignore`.

### Notes

- Pre-1.0; breaking changes possible with minor bumps.
- Tooling targets WSL2; some pieces (BlueZ HID emulator, mirrored
  networking) won't run on macOS or stock Linux.
