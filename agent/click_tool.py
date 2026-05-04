"""
click_tool.py — visual-servoing iPhone cursor controller.

Drives the iPhone's BLE-mouse cursor to a target (x, y) in 440x956 screen-CSS
coordinates by combining:
  - Eyes: 10fps JPEG ring at /tmp/phone-NNNNN.jpg from the mirror pipeline
  - Hands: Windows BLE HID server at http://127.0.0.1:8765 (/move_rel + /click)
  - Vision: cv2.matchTemplate against agent/training/at_dot.png (alpha mask)

The loop is closed: each iteration snaps a fresh frame, locates the cursor,
computes the error vector, sends a /move_rel, waits for a NEW frame, repeats.
We do not depend on any iOS pointer-acceleration or tracking-speed setting; a
probe move at iter 1 calibrates per-axis effective scale live for the session.

Setup prerequisite: iOS Settings -> Accessibility -> Pointer Control ->
"Snap to Item" should be DISABLED for max precision (or pass
allow_snap_acceptance=True to accept iOS-magnetism near-target hits).
"""

from __future__ import annotations

import argparse
import glob
import json
import math
import os
import sys
import time
from typing import Optional, Tuple

import cv2
import numpy as np
import requests

HANDS_URL = "http://127.0.0.1:8765"
DOT_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "training", "at_dot.png")
JPEG_GLOB = "/tmp/phone-[0-9]*.jpg"
CSS_W, CSS_H = 440, 956
CSS_TO_PHONE = 3
PROBE_PHONE_PX = 50

MATCH_THRESHOLD = 0.70
MATCH_THRESHOLD_FLOOR = 0.65
SECOND_PEAK_MARGIN = 0.05
PROBE_PEAK_MARGIN = 0.02
SNAP_TO_ITEM_SCORE_FLOOR = 0.80
# TM_SQDIFF_NORMED: lower = better. Empirical thresholds tuned on iPhone snaps.
# strict accepts min_val < 0.30 and a margin of >=0.10 to next-best peak.
SQDIFF_STRICT_MAX = 0.30
SQDIFF_STRICT_MARGIN = 0.10
SQDIFF_PROBE_MAX = 0.40
SQDIFF_PROBE_MARGIN = 0.05

# Motion-detection thresholds (primary detector). After a frame-diff or
# jiggle-energy accumulation, the cursor's delta blob should produce a
# signal-to-noise ratio (peak / mean) well above ambient compression noise.
# Tune empirically per snap pipeline.
MOTION_SNR_THRESHOLD = 8.0
MOTION_MIN_PEAK = 5.0
# Region of interest for motion search. Masks out:
#   y = 0..MOTION_TOP_INSET — iOS status bar + dynamic island (clock ticks,
#     pill animations) AND tap-tester HUD (cursor-readout text changes per
#     frame and dominates motion energy).
#   y = (CSS_H - MOTION_BOTTOM_INSET)..CSS_H — home indicator + iOS gesture bar.
# These masks help in BOTH tap-tester (HUD covers top) AND real apps
# (status bar always animates).
MOTION_TOP_INSET = 130  # CSS px — covers status bar (62) + tap-tester HUD (~120)
MOTION_BOTTOM_INSET = 35  # CSS px — covers home indicator

DEFAULT_TOLERANCE = 20
SNAP_RADIUS = 25
DEFAULT_MAX_ITERS = 10
# Wider than the original (0.5, 2.0) — iOS "Tracking Speed" slider at the slow
# end produces effective scale ~0.18, requiring gains >>2 to converge. Width
# of 0.3..8.0 covers both extremes empirically.
GAIN_BOUNDS = (0.3, 8.0)
SCALE_FALLBACK = 1.0
WAIT_FOR_FRAME_TIMEOUT = 0.5
PIPELINE_FRESH_S = 3.0
# Large moves at step=4 hit the BLE HID-report rate cap. Choose step so any
# move completes within ~3s over BLE (each report is 1 connection interval,
# ~15ms; budget = 200 reports → step >= move/200).
MIN_STEP = 4
MAX_REPORTS_PER_MOVE = 200
MOVE_HTTP_TIMEOUT = 30.0

PAD = 18
SECOND_PEAK_KILL_RADIUS = 5

_TEMPLATE_RGB: Optional[np.ndarray] = None
_TEMPLATE_MASK: Optional[np.ndarray] = None
_TEMPLATE_W: int = 0
_TEMPLATE_H: int = 0


def _load_template() -> None:
    global _TEMPLATE_RGB, _TEMPLATE_MASK, _TEMPLATE_W, _TEMPLATE_H
    if _TEMPLATE_RGB is not None:
        return
    img = cv2.imread(DOT_PATH, cv2.IMREAD_UNCHANGED)
    if img is None:
        raise RuntimeError(f"could not load template: {DOT_PATH}")
    if img.shape[2] != 4:
        raise RuntimeError(f"template must be RGBA, got shape {img.shape}")
    _TEMPLATE_RGB = img[:, :, :3].copy()
    _TEMPLATE_MASK = img[:, :, 3].copy()
    _TEMPLATE_H, _TEMPLATE_W = _TEMPLATE_RGB.shape[:2]


def _safe_sorted_jpegs() -> list:
    """Return JPEG paths sorted newest-first, tolerating files that get
    rotated out by multifilesink between glob and stat."""
    files = glob.glob(JPEG_GLOB)
    pairs = []
    for f in files:
        try:
            pairs.append((os.path.getmtime(f), f))
        except OSError:
            continue
    pairs.sort(reverse=True)
    return [p[1] for p in pairs]


def read_2nd_newest_jpeg() -> Optional[str]:
    """Return path of 2nd-newest JPEG, falling back to newest if only 1 exists."""
    files = _safe_sorted_jpegs()
    if not files:
        return None
    return files[1] if len(files) >= 2 else files[0]


def wait_for_new_frame(after_t_wall: float, timeout: float = WAIT_FOR_FRAME_TIMEOUT) -> Optional[str]:
    """
    Poll the JPEG glob until the 2nd-newest file's mtime > after_t_wall, then
    return its path. after_t_wall MUST be wall-clock (time.time()) so it can
    be compared to os.path.getmtime() which is also wall. timeout deadline
    uses time.monotonic() so NTP/DST jumps don't shorten or extend it.

    files[1] is checked (not files[0]) because files[0] may be mid-write under
    multifilesink rotation. Once files[1] post-dates the move, the frame was
    finalized AFTER the command was issued.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        files = _safe_sorted_jpegs()
        if len(files) >= 2:
            try:
                if os.path.getmtime(files[1]) > after_t_wall:
                    return files[1]
            except OSError:
                pass
        time.sleep(0.02)
    return None


def _read_snap_gray(path: Optional[str]) -> Optional[np.ndarray]:
    if path is None:
        return None
    img = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    return img


def _motion_argmax(energy: np.ndarray) -> Tuple[int, int, float, float]:
    """
    Find brightest blob in a motion-energy map. Masks out top status-bar/HUD
    and bottom home-indicator zones (always-animating regions that swamp
    the cursor's signal).
    Returns (x, y, max, mean) — coords in original (un-masked) image space.
    """
    masked = energy.copy()
    masked[:MOTION_TOP_INSET, :] = 0
    if MOTION_BOTTOM_INSET > 0:
        masked[-MOTION_BOTTOM_INSET:, :] = 0
    blurred = cv2.GaussianBlur(masked, (21, 21), 0)
    _, max_v, _, max_loc = cv2.minMaxLoc(blurred)
    # mean over searchable area only (not whole image including masked zones)
    search_area = blurred[MOTION_TOP_INSET:blurred.shape[0] - MOTION_BOTTOM_INSET, :]
    mean = float(np.mean(search_area)) if search_area.size > 0 else float(np.mean(blurred))
    return int(max_loc[0]), int(max_loc[1]), float(max_v), mean


# Jiggle pattern: traces a ~200-phone-px square. Must be large enough to
# overcome iOS pointer damping at the slowest Tracking Speed setting AND
# big enough that iPhone's H264 encoder will actually encode a visible
# delta (small motions get skip-blocked). 200 phone-px ≈ ~12-67 CSS-px
# of cursor motion per leg depending on iOS speed.
_JIGGLE_LEGS = [(200, 0), (0, 200), (-200, 0), (0, -200)]


def _signed_diff_argmax(pre_gray: np.ndarray, post_gray: np.ndarray) -> Tuple[int, int, float, float]:
    """
    Signed difference (post - pre) clipped to non-negative finds where new
    bright content APPEARED. Cursor is bright-gray on dark UI, so the brightest
    +delta blob is the cursor's POST position (not its pre position which
    leaves a dark hole, ignored by the clip). Returns (x, y, max, mean).
    Top status-bar and bottom home-indicator zones are masked out.
    """
    pre_f = pre_gray.astype(np.float32)
    post_f = post_gray.astype(np.float32)
    appeared = np.maximum(post_f - pre_f, 0.0)
    return _motion_argmax(appeared)


def locate_cursor_via_jiggle(verbose: bool = False) -> Optional[Tuple[float, float, float]]:
    """
    "Where am I?" probe: send a single distinctive directional move, then look
    for where new bright content APPEARED (signed diff post-pre clipped to
    non-negative). The cursor is the only thing that moves and adds brightness.
    Returns (x_css, y_css, snr) — coords are the POST-jiggle cursor position.
    """
    def log(m: str) -> None:
        if verbose:
            print(f"[locate_jiggle] {m}", file=sys.stderr, flush=True)

    pre = snapshot_gray()
    if pre is None:
        log("no pre snap available")
        return None

    # Bigger single move beats tiny multi-leg jiggle: more pixels of cursor
    # displacement = stronger signal, and one direction = one peak (no loop
    # ambiguity that placed the energy peak in the path interior).
    JIGGLE_DX, JIGGLE_DY = 250, 250
    t_wall = move_rel_timed(JIGGLE_DX, JIGGLE_DY)
    post_path = wait_for_new_frame(after_t_wall=t_wall)
    if post_path is None:
        log("no post-jiggle frame")
        return None
    post = _read_snap_gray(post_path)
    if post is None or post.shape != pre.shape:
        return None

    cx, cy, max_v, mean_v = _signed_diff_argmax(pre, post)
    snr = max_v / max(mean_v, 1e-6)
    log(f"signed-diff peak ({cx},{cy}) max={max_v:.1f} mean={mean_v:.2f} snr={snr:.1f}")
    if snr < MOTION_SNR_THRESHOLD or max_v < MOTION_MIN_PEAK:
        return None
    return (float(cx), float(cy), float(snr))


def find_cursor_motion_diff(pre, post,
                            verbose: bool = False) -> Optional[Tuple[float, float, float]]:
    """
    After a commanded move, the cursor's NEW position is wherever bright
    pixels appeared. Signed (post - pre) clipped to non-negative isolates
    "added brightness" = cursor at its post-move location.
    Args may be ndarrays (preferred — race-safe) or paths (legacy).
    Returns (x_css, y_css, snr) or None.
    """
    pre_arr = pre if isinstance(pre, np.ndarray) else _read_snap_gray(pre)
    post_arr = post if isinstance(post, np.ndarray) else _read_snap_gray(post)
    if pre_arr is None or post_arr is None:
        return None
    if pre_arr.shape != post_arr.shape:
        return None
    cx, cy, max_v, mean_v = _signed_diff_argmax(pre_arr, post_arr)
    snr = max_v / max(mean_v, 1e-6)
    if verbose:
        print(f"[motion_diff] peak ({cx},{cy}) max={max_v:.1f} mean={mean_v:.2f} snr={snr:.1f}",
              file=sys.stderr, flush=True)
    if snr < MOTION_SNR_THRESHOLD or max_v < MOTION_MIN_PEAK:
        return None
    return (float(cx), float(cy), float(snr))


def find_cursor(snap_path: str, mode: str = "strict") -> Optional[Tuple[float, float, float]]:
    """
    Static-image template-match fallback. Kept for diagnostic use; main loop
    now uses motion-based detectors (locate_cursor_via_jiggle, find_cursor_motion_diff).

    mode='strict' / 'probe' as before. Returns (x_css, y_css, pseudo_score) or None.
    """
    _load_template()
    snap = cv2.imread(snap_path, cv2.IMREAD_COLOR)
    if snap is None:
        return None
    padded = cv2.copyMakeBorder(snap, PAD, PAD, PAD, PAD, cv2.BORDER_REPLICATE)
    result = cv2.matchTemplate(padded, _TEMPLATE_RGB, cv2.TM_SQDIFF_NORMED, mask=_TEMPLATE_MASK)
    result = np.nan_to_num(result, nan=1.0, posinf=1.0, neginf=1.0)
    min_val, _, min_loc, _ = cv2.minMaxLoc(result)
    h, w = result.shape
    x0 = max(0, min_loc[0] - SECOND_PEAK_KILL_RADIUS)
    y0 = max(0, min_loc[1] - SECOND_PEAK_KILL_RADIUS)
    x1 = min(w, min_loc[0] + SECOND_PEAK_KILL_RADIUS + 1)
    y1 = min(h, min_loc[1] + SECOND_PEAK_KILL_RADIUS + 1)
    masked = result.copy()
    masked[y0:y1, x0:x1] = 1.0
    second_val, _, _, _ = cv2.minMaxLoc(masked)
    margin = second_val - min_val
    score = max(0.0, 1.0 - min_val)
    if mode == "strict":
        if min_val > SQDIFF_STRICT_MAX or margin < SQDIFF_STRICT_MARGIN:
            return None
    else:
        if min_val > SQDIFF_PROBE_MAX or margin < SQDIFF_PROBE_MARGIN:
            return None
    cursor_x = min_loc[0] + _TEMPLATE_W / 2.0 - PAD
    cursor_y = min_loc[1] + _TEMPLATE_H / 2.0 - PAD
    return (cursor_x, cursor_y, float(score))


def move_rel_phone_px(dx: int, dy: int, step: Optional[int] = None, delay_ms: int = 3) -> None:
    """Send a relative-motion command. step auto-scales for big moves so the
    BLE HID-report sequence finishes within MOVE_HTTP_TIMEOUT."""
    if step is None:
        biggest = max(abs(int(dx)), abs(int(dy)), 1)
        step = max(MIN_STEP, (biggest + MAX_REPORTS_PER_MOVE - 1) // MAX_REPORTS_PER_MOVE)
    requests.post(
        f"{HANDS_URL}/move_rel",
        json={"dx": int(dx), "dy": int(dy), "step": step, "delay_ms": delay_ms},
        timeout=MOVE_HTTP_TIMEOUT,
    )


def move_rel_timed(dx: int, dy: int) -> float:
    """
    Capture wall-clock t BEFORE the move, then perform it. Returns t for
    direct hand-off to wait_for_new_frame() so freshness gate post-dates the
    actual hardware command.
    """
    t_wall = time.time()
    move_rel_phone_px(dx, dy)
    return t_wall


def click(hold_ms: int = 60) -> None:
    requests.post(f"{HANDS_URL}/click", json={"hold_ms": hold_ms}, timeout=2.0)


def wake_nudge_clamped(near_xy: Optional[Tuple[float, float]]) -> float:
    """
    Wake an auto-hidden cursor by jiggling +/-30 phone-px in both axes.
    Direction is clamped AWAY from the nearest screen edge so the nudge never
    triggers iOS edge gestures (Control Center top-right swipe, notification
    pulldown from top, home indicator at bottom).

    Returns t_wall captured immediately BEFORE the first hardware move so the
    caller's wait_for_new_frame() freshness gate is correct.
    """
    EDGE_GUARD = 60
    nudge = 30
    sx, sy = near_xy if near_xy is not None else (CSS_W // 2, CSS_H // 2)
    dx = +nudge if sx < CSS_W // 2 else -nudge
    dy = +nudge if sy < CSS_H // 2 else -nudge
    if sx < EDGE_GUARD:
        dx = +nudge
    if sx > CSS_W - EDGE_GUARD:
        dx = -nudge
    if sy < EDGE_GUARD:
        dy = +nudge
    if sy > CSS_H - EDGE_GUARD:
        dy = -nudge
    t_wall = time.time()
    move_rel_phone_px(dx, dy)
    move_rel_phone_px(-dx, -dy)
    time.sleep(0.30)
    return t_wall


def reset_cursor_to_center() -> float:
    """
    Drive the cursor to a known centered starting position. Sequence:
      1. Big neg-neg move pins cursor to top-left corner regardless of where
         it was (iOS clamps at edges, so this absorbs whatever residual gain
         is in the system).
      2. Positive move to roughly screen center (220 CSS, 478 CSS = mid-grid).
      3. wake_nudge to ensure the cursor is rendered visibly.

    Returns t_wall captured before the wake_nudge, suitable for
    wait_for_new_frame() to fetch the post-reset snap.
    """
    # 1. Drive to top-left
    move_rel_phone_px(-3000, -3000, step=20, delay_ms=2)
    # 2. Move to center: 220 CSS * 3 = 660 phone-px from top-left
    move_rel_phone_px(660, 1434, step=20, delay_ms=2)
    time.sleep(0.15)
    # 3. Wake to make visible + return its t_wall for freshness check
    return wake_nudge_clamped(near_xy=(220.0, 478.0))


def reacquire_cursor(near_xy: Optional[Tuple[float, float]],
                     budget: int = 3,
                     total_timeout: float = 2.0) -> Optional[Tuple[float, float, float]]:
    """
    Bounded retry to find a cursor after a strict-mode miss. Each attempt:
    wake_nudge_clamped + wait_for_new_frame + find_cursor(mode='probe').
    Caller MUST update its (sx, sy) to the returned position before any
    further corrective move.
    """
    deadline = time.monotonic() + total_timeout
    for _ in range(budget):
        if time.monotonic() > deadline:
            break
        t_wall = wake_nudge_clamped(near_xy=near_xy)
        snap = wait_for_new_frame(after_t_wall=t_wall, timeout=WAIT_FOR_FRAME_TIMEOUT)
        if snap is None:
            continue
        cursor = find_cursor(snap, mode="probe")
        if cursor is not None:
            return cursor
    return None


def _preflight() -> Optional[dict]:
    try:
        r = requests.get(f"{HANDS_URL}/status", timeout=2.0)
        if r.status_code != 200:
            return {"ok": False, "reason": "hands_dead"}
        body = r.json()
        if not body.get("subscribed"):
            return {"ok": False, "reason": "hands_dead", "detail": "not subscribed (iPhone unpaired?)"}
    except Exception as e:
        return {"ok": False, "reason": "hands_dead", "detail": str(e)}

    files = sorted(glob.glob(JPEG_GLOB), key=os.path.getmtime, reverse=True)
    if len(files) < 2:
        return {"ok": False, "reason": "pipeline_dead", "detail": f"only {len(files)} JPEGs"}
    age = time.time() - os.path.getmtime(files[0])
    if age > PIPELINE_FRESH_S:
        return {"ok": False, "reason": "pipeline_dead", "detail": f"newest JPEG age {age:.1f}s"}

    img = cv2.imread(files[1], cv2.IMREAD_COLOR)
    if img is None:
        return {"ok": False, "reason": "pipeline_dead", "detail": "snap unreadable"}
    h, w = img.shape[:2]
    if (w, h) != (CSS_W, CSS_H):
        return {"ok": False, "reason": "orientation_invalid", "detail": f"snap {w}x{h}, expected {CSS_W}x{CSS_H}"}
    return None


def _sign(x: float) -> int:
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def _calibrate_scale(intended_phone: int, observed_css: float) -> Optional[float]:
    if abs(intended_phone) < 10:
        return None
    observed_phone = observed_css * CSS_TO_PHONE
    if _sign(intended_phone) != _sign(observed_phone):
        return None
    if abs(observed_phone) < 1.0:
        return None
    return observed_phone / intended_phone


def click_at(target_x_css: int,
             target_y_css: int,
             tolerance: int = DEFAULT_TOLERANCE,
             max_iters: int = DEFAULT_MAX_ITERS,
             snap_radius: int = SNAP_RADIUS,
             allow_snap_acceptance: bool = False,
             verbose: bool = False) -> dict:
    """Drive the cursor to (target_x_css, target_y_css) and click."""
    pre = _preflight()
    if pre is not None:
        return pre

    def log(msg: str) -> None:
        if verbose:
            print(f"[click_at] {msg}", file=sys.stderr, flush=True)

    # ===== Iter 1: locate cursor via deliberate jiggle =====
    # The "where am I?" wiggle. Drives a 4-leg square pattern; the cursor is
    # the only thing on screen that moves coherently. Motion energy peak =
    # cursor location. Robust against round UI elements, HUD text, and other
    # static features that confused template matching.
    cursor0 = locate_cursor_via_jiggle(verbose=verbose)
    for attempt in range(2):
        if cursor0 is not None:
            break
        log(f"iter1 jiggle missed (attempt {attempt+1}/2); retry")
        cursor0 = locate_cursor_via_jiggle(verbose=verbose)
    if cursor0 is None:
        return {"ok": False, "reason": "cursor_lost", "iters": 0}

    sx0, sy0, snr0 = cursor0
    log(f"iter1 cursor at ({sx0:.1f},{sy0:.1f}) snr={snr0:.1f}")

    err_x0 = target_x_css - sx0
    err_y0 = target_y_css - sy0
    if math.hypot(err_x0, err_y0) < tolerance:
        time.sleep(0.05)
        click()
        return {
            "ok": True, "reason": "converged", "iters": 1,
            "final_xy": (sx0, sy0), "final_err_px": math.hypot(err_x0, err_y0),
            "match_score": snr0, "adaptive_gain": None,
        }

    # ===== Iter 2: probe move + scale calibration via signed motion diff =====
    pre_arr = snapshot_gray()  # read as ndarray now; race-safe vs file rotation
    probe_dx_phone = _sign(err_x0) * PROBE_PHONE_PX
    probe_dy_phone = _sign(err_y0) * PROBE_PHONE_PX
    log(f"iter1 probe move dx={probe_dx_phone} dy={probe_dy_phone}")
    t1_wall = move_rel_timed(probe_dx_phone, probe_dy_phone)
    post_path = wait_for_new_frame(after_t_wall=t1_wall)
    if post_path is None:
        return {"ok": False, "reason": "stale_frame_timeout", "iters": 1}
    post_arr = _read_snap_gray(post_path)
    cursor1 = find_cursor_motion_diff(pre_arr, post_arr, verbose=verbose) if pre_arr is not None else None
    if cursor1 is None:
        # Fallback: jiggle to relocate
        log("iter2 motion-diff missed; fallback to jiggle")
        cursor1 = locate_cursor_via_jiggle(verbose=verbose)
        if cursor1 is None:
            return {"ok": False, "reason": "cursor_lost", "iters": 2}
    sx1, sy1, snr1 = cursor1
    obs_dx_css = sx1 - sx0
    obs_dy_css = sy1 - sy0
    log(f"iter2 cursor at ({sx1:.1f},{sy1:.1f}) snr={snr1:.1f} observed_delta_css=({obs_dx_css:.1f},{obs_dy_css:.1f})")

    scale_x = _calibrate_scale(probe_dx_phone, obs_dx_css) or SCALE_FALLBACK
    scale_y = _calibrate_scale(probe_dy_phone, obs_dy_css) or SCALE_FALLBACK
    adaptive_gain_x = _clamp(1.0 / scale_x, *GAIN_BOUNDS) if scale_x else 0.85
    adaptive_gain_y = _clamp(1.0 / scale_y, *GAIN_BOUNDS) if scale_y else 0.85
    log(f"iter2 adaptive_gain=({adaptive_gain_x:.2f},{adaptive_gain_y:.2f})")

    prev_cursor = (sx1, sy1)
    stuck_count = 0
    sx, sy, score = sx1, sy1, snr1

    # ===== Iter 3..max_iters: visual fine-tune via motion diff =====
    for iteration in range(3, max_iters + 1):
        err_x = target_x_css - sx
        err_y = target_y_css - sy
        dist = math.hypot(err_x, err_y)
        log(f"iter{iteration} cursor=({sx:.1f},{sy:.1f}) target=({target_x_css},{target_y_css}) dist={dist:.1f}")

        if dist < tolerance:
            time.sleep(0.05)
            click()
            return {
                "ok": True, "reason": "converged", "iters": iteration,
                "final_xy": (sx, sy), "final_err_px": dist,
                "match_score": score,
                "adaptive_gain": (adaptive_gain_x, adaptive_gain_y),
            }

        moved = math.hypot(sx - prev_cursor[0], sy - prev_cursor[1])
        if moved < 2.0:
            stuck_count += 1
            log(f"iter{iteration} stuck (moved={moved:.1f}, stuck_count={stuck_count})")
            if stuck_count >= 2:
                if (dist <= snap_radius and allow_snap_acceptance
                        and score >= SNAP_TO_ITEM_SCORE_FLOOR):
                    print(
                        "[click_at] WARN: snap_to_item_accepted fired — "
                        "iOS Pointer Control 'Snap to Item' likely on; consider disabling.",
                        file=sys.stderr, flush=True,
                    )
                    time.sleep(0.05)
                    click()
                    return {
                        "ok": True, "reason": "snap_to_item_accepted", "iters": iteration,
                        "final_xy": (sx, sy), "final_err_px": dist,
                        "match_score": score,
                        "adaptive_gain": (adaptive_gain_x, adaptive_gain_y),
                    }
                return {
                    "ok": False, "reason": "stuck_off_target", "iters": iteration,
                    "final_xy": (sx, sy), "final_err_px": dist,
                    "match_score": score,
                    "adaptive_gain": (adaptive_gain_x, adaptive_gain_y),
                }
        else:
            stuck_count = 0

        send_dx_phone = round(err_x * CSS_TO_PHONE * adaptive_gain_x)
        send_dy_phone = round(err_y * CSS_TO_PHONE * adaptive_gain_y)
        log(f"iter{iteration} send dx={send_dx_phone} dy={send_dy_phone}")
        # Capture pre-move snap as ndarray (race-safe), then move, then wait
        # for post-move frame. Signed-diff detector finds cursor's NEW position.
        pre_arr = snapshot_gray()
        t_wall = move_rel_timed(send_dx_phone, send_dy_phone)
        post_path = wait_for_new_frame(after_t_wall=t_wall)
        if post_path is None:
            return {"ok": False, "reason": "stale_frame_timeout", "iters": iteration}
        post_arr = _read_snap_gray(post_path)
        cursor = (find_cursor_motion_diff(pre_arr, post_arr, verbose=verbose)
                  if pre_arr is not None and post_arr is not None else None)
        if cursor is None:
            log(f"iter{iteration} motion-diff missed; fallback jiggle")
            cursor = locate_cursor_via_jiggle(verbose=verbose)
            if cursor is None:
                return {
                    "ok": False, "reason": "cursor_lost", "iters": iteration,
                    "final_xy": (sx, sy), "final_err_px": dist,
                    "match_score": score,
                    "adaptive_gain": (adaptive_gain_x, adaptive_gain_y),
                }
        new_sx, new_sy, new_score = cursor
        prev_cursor = (sx, sy)
        sx, sy, score = new_sx, new_sy, new_score

    final_dist = math.hypot(target_x_css - sx, target_y_css - sy)
    return {
        "ok": False, "reason": "max_iters", "iters": max_iters,
        "final_xy": (sx, sy), "final_err_px": final_dist,
        "match_score": score,
        "adaptive_gain": (adaptive_gain_x, adaptive_gain_y),
    }


def _cli() -> int:
    p = argparse.ArgumentParser(description="Drive iPhone cursor to (x,y) CSS and click.")
    p.add_argument("x", type=int, help="target x in 440-wide CSS pixels")
    p.add_argument("y", type=int, help="target y in 956-tall CSS pixels")
    p.add_argument("--tolerance", type=int, default=DEFAULT_TOLERANCE)
    p.add_argument("--max-iters", type=int, default=DEFAULT_MAX_ITERS)
    p.add_argument("--snap-radius", type=int, default=SNAP_RADIUS)
    p.add_argument("--allow-snap-acceptance", action="store_true")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    result = click_at(
        args.x, args.y,
        tolerance=args.tolerance,
        max_iters=args.max_iters,
        snap_radius=args.snap_radius,
        allow_snap_acceptance=args.allow_snap_acceptance,
        verbose=args.verbose,
    )
    print(json.dumps(result, default=str))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(_cli())
