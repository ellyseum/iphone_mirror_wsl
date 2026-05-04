# Training data pipeline

Tools for capturing iPhone screen backgrounds, extracting the iOS
Pointer-Control cursor sprite, and synthesizing labelled training
samples for a cursor-finder CNN.

The actual model training + checkpointing lives in a separate
project: [`ios_pointer_finder`](https://github.com/ellyseum/ios_pointer_finder).
That repo owns `train.py`, `inference.py`, `decode.py`, and the
released `pointer_model_*.pt` / `.safetensors` artifacts.

What lives here is the data-collection side, kept in this repo
because it depends on the mirror pipeline (`mirror status`, the JPEG
ring at `/tmp/phone-NNNNN.jpg`, the tap-tester web UI):

- `capture_backgrounds.py` — drives the iPhone (via the agent HID
  emulator) to a sequence of plain-color and gradient pages, snaps
  the resulting screen via `snap.sh`, saves each as a candidate
  training background.
- `extract_sprite.py` — given a background + a cursor-on-background
  pair, extracts a clean cursor sprite via background subtraction.
  Produces the `at_dot.png` template the synthesizer composites onto
  fresh backgrounds.
- `keep_picker.py` + `keep_picker.html` — manual review UI for
  background captures. Serves the candidates over HTTP/HTTPS, lets
  you keep/reject each, and writes the keepers to
  `backgrounds_kept/`.
- `synthesize.py` (deprecated copy; see `ios_pointer_finder/synthesize.py`)
  — composes a training set by blending the cursor sprite onto each
  background at jittered positions with random rotation / scale /
  alpha.
- `train.py` (deprecated copy) — the v0.2 training loop. Newer
  versions live in `ios_pointer_finder`; this snapshot is kept for
  reference but not maintained here.
- `test_real.py` / `test_real_bbox.py` (deprecated copies) — eval
  harnesses that run the trained model against held-out real frames.

## Data dirs (gitignored)

- `dataset/imgs/` — generated training samples (~22 GB at v0.2).
- `dataset/labels.jsonl` — one label per sample.
- `backgrounds/` — raw background captures.
- `backgrounds_kept/` — backgrounds that passed manual review.
- `real_cursor_test/` — real iPhone frames for model evaluation.

Regenerate via `python capture_backgrounds.py` + `python keep_picker.py`.

## Configuration

- `REAL_TEST_OUT_DIR` / `REAL_BBOX_OUT_DIR`: where the eval scripts
  write per-frame visualizations. Defaults under `agent/training/out/`.
- `HTTPS_CERT_DIR`: path to a certbot `live/<domain>/` directory for
  serving the keep_picker over HTTPS. Optional.
