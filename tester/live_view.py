#!/usr/bin/env python3
"""Live cursor overlay on the mirror JPEG ring.

Reads /tmp/phone-NNNNN.jpg (10 fps ring buffer of 8 files), runs an
ios_pointer_finder model on every new frame, draws cursor overlay,
displays in a WSLg window. Press 'q' to quit.

We poll the 2nd-newest JPEG to avoid reading mid-write (multifilesink
writes new files while older ones stay stable). At 10 fps, ~100ms per
new frame.

Configuration (environment variables):
    CURSOR_FINDER_REPO  Path to the ios_pointer_finder checkout.
                        Defaults to ~/projects/ios_pointer_finder.
    CURSOR_FINDER_WEIGHTS  Path to a .pt or .safetensors checkpoint.
                        Defaults to <repo>/pointer_model.pt.

Run:
    python live_view.py
"""
import os, sys, time, glob, argparse

CURSOR_FINDER_REPO = os.environ.get(
    "CURSOR_FINDER_REPO",
    os.path.expanduser("~/projects/ios_pointer_finder"),
)
sys.path.insert(0, CURSOR_FINDER_REPO)

import cv2
import numpy as np
import torch
from train import CursorNet, NATIVE_W, NATIVE_H, TRAIN_W, TRAIN_H

DEFAULT_WEIGHTS = os.environ.get(
    "CURSOR_FINDER_WEIGHTS",
    os.path.join(CURSOR_FINDER_REPO, "pointer_model.pt"),
)
JPEG_GLOB = "/tmp/phone-[0-9]*.jpg"


def load_model(weights_path):
    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    ckpt = torch.load(weights_path, map_location=device, weights_only=False)
    model = CursorNet().to(device).eval()
    model.load_state_dict(ckpt["model"])
    return model, device


def find(model, device, img):
    small = cv2.resize(img, (TRAIN_W, TRAIN_H), interpolation=cv2.INTER_AREA)
    x = torch.from_numpy(small.astype(np.float32) / 255.0).permute(2, 0, 1)
    x = ((x - 0.5) / 0.25).unsqueeze(0).to(device)
    with torch.no_grad():
        _, conf_logit, hm = model(x)
    conf = float(torch.sigmoid(conf_logit).item())
    prob = torch.sigmoid(hm)[0, 0].cpu().numpy()
    H, W = prob.shape
    flat = int(prob.argmax())
    iy, ix = flat // W, flat % W
    cx = int(round(ix / max(1, W - 1) * NATIVE_W))
    cy = int(round(iy / max(1, H - 1) * NATIVE_H))
    return cx, cy, conf, float(prob.max())


def latest_finalized_jpeg():
    """Return path of 2nd-newest JPEG by mtime (1st may be mid-write).

    multifilesink rotates files via max-files=8 — they can vanish between
    glob and stat. Build a (mtime, path) list with per-file try/except so
    a deleted file just drops out instead of crashing the sort.

    Filename-only sort is wrong: stale 6-digit ring files from a previous
    session can outlast the active 5-digit ones lexicographically.
    """
    pairs = []
    for p in glob.glob(JPEG_GLOB):
        try:
            pairs.append((os.path.getmtime(p), p))
        except OSError:
            pass
    pairs.sort(reverse=True)
    if len(pairs) >= 2:
        return pairs[1][1]
    if pairs:
        return pairs[0][1]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--weights", default=DEFAULT_WEIGHTS)
    ap.add_argument("--scale", type=float, default=0.5,
                    help="display downscale factor")
    ap.add_argument("--no-display", action="store_true")
    args = ap.parse_args()

    print(f"[live_view] loading {os.path.basename(args.weights)}", file=sys.stderr)
    model, device = load_model(args.weights)
    print(f"[live_view] model on {device}", file=sys.stderr)
    print(f"[live_view] watching {JPEG_GLOB}", file=sys.stderr)

    win = "live cursor view (q to quit)"
    if not args.no_display:
        cv2.namedWindow(win, cv2.WINDOW_NORMAL)

    n = 0
    fps_t0 = time.time()
    fps_n0 = 0
    fps_str = ""
    last_inf_ms = 0.0

    try:
        while True:
            path = latest_finalized_jpeg()
            if path is None:
                time.sleep(0.05)
                continue

            img = cv2.imread(path)
            if img is None:
                # File got deleted under us by ring rotation; try next iter
                if not args.no_display:
                    cv2.waitKey(20)
                else:
                    time.sleep(0.02)
                continue

            # Resize to model's native dims if needed (JPEG ring is already 994x2160).
            if img.shape[:2] != (NATIVE_H, NATIVE_W):
                img = cv2.resize(img, (NATIVE_W, NATIVE_H), interpolation=cv2.INTER_AREA)

            t0 = time.perf_counter()
            cx, cy, conf, peak = find(model, device, img)
            last_inf_ms = (time.perf_counter() - t0) * 1000.0

            color = (0, 255, 0) if (conf >= 0.5 and peak >= 0.5) else (0, 165, 255)
            cv2.circle(img, (cx, cy), 28, color, 3)
            cv2.line(img, (cx - 36, cy), (cx + 36, cy), (0, 255, 255), 2)
            cv2.line(img, (cx, cy - 36), (cx, cy + 36), (0, 255, 255), 2)

            n += 1
            now = time.time()
            if now - fps_t0 >= 1.0:
                fps = (n - fps_n0) / (now - fps_t0)
                fps_str = f"{fps:.1f} fps"
                fps_t0 = now
                fps_n0 = n

            label = (f"{os.path.basename(path)}  ({cx:>4},{cy:>4})  "
                     f"conf={conf:.2f}  peak={peak:.2f}  "
                     f"inf={last_inf_ms:5.1f}ms  {fps_str}")
            cv2.putText(img, label, (12, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (0, 0, 0), 5)
            cv2.putText(img, label, (12, 38), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (255, 255, 255), 2)

            if n <= 3 or n % 10 == 0:
                print(f"[live_view] frame {n}: {label}", file=sys.stderr, flush=True)

            if not args.no_display:
                if args.scale != 1.0:
                    h, w = img.shape[:2]
                    img = cv2.resize(img, (int(w * args.scale), int(h * args.scale)),
                                     interpolation=cv2.INTER_AREA)
                cv2.imshow(win, img)
                k = cv2.waitKey(40) & 0xFF
                if k == ord("q") or k == 27:
                    break
            else:
                time.sleep(0.05)

    except KeyboardInterrupt:
        pass
    finally:
        if not args.no_display:
            cv2.destroyAllWindows()
        print(f"[live_view] processed {n} frames", file=sys.stderr)


if __name__ == "__main__":
    main()
