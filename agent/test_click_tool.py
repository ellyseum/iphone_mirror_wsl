"""
test_click_tool.py — verification harness for click_tool.click_at.

Subcommands:
  sanity N         — N random click_at calls against the tap-tester PWA;
                     reads target from /tmp/tap-state.json, sleeps for /report
                     to land, checks hit_count delta. Pass: ≥(N-1)/N hits.
  precision N      — Settings -> Wi-Fi toggle, N times. Manual visual verify.
  keyboard N       — App Store search bar focus, N times. Pre/post pixel diff
                     in y > 600 region.
  folder N         — Home screen folder open, N times. Luminance histogram diff.
  bg-stress N      — Photos app: take N snaps, measure cursor finder score
                     distribution. Pass: ≥80% snaps with score >= 0.70.
  dark-mode N      — repeat sanity in iOS Dark Mode.
  auto-hide N      — sit idle 5s, then click_at. Verify wake_nudge fires and
                     converges within max_iters.
  clipped-edge N   — pre-drive cursor to bottom-right corner; verify finder
                     still locates with BORDER_REPLICATE pad.
  stale-pipeline   — `mirror stop`, call click_at, verify pipeline_dead reason
                     within 1s.
  random-start N   — drive cursor to random corner before each click_at; check
                     hit rate matches sanity (>=90%).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import random
import statistics
import subprocess
import sys
import time
from typing import Optional

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import click_tool  # noqa: E402

TESTER_URL = os.environ.get("TESTER_URL", "https://localhost:4443")
STATE_PATH = "/tmp/tap-state.json"
STATUS_BAR_INSET = 62  # tap-tester viewport CSS y -> screen CSS y


def _read_state() -> Optional[dict]:
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except Exception:
        return None


def _reset_tester() -> None:
    try:
        requests.get(f"{TESTER_URL}/reset", verify=False, timeout=2.0)
    except Exception:
        pass


def cmd_sanity(n: int, verbose: bool = False) -> int:
    """Run N click_at calls against the tap-tester PWA, count hits."""
    print(f"[sanity] resetting tap-tester counters")
    _reset_tester()
    time.sleep(0.5)

    state = _read_state()
    if state is None:
        print("[sanity] FAIL: /tmp/tap-state.json missing — is tap-tester loaded on iPhone?", file=sys.stderr)
        return 1
    if state.get("target_x") is None:
        print("[sanity] FAIL: no target_x in state — is the page rendering targets?", file=sys.stderr)
        return 1

    results = []
    bail_reasons = {}
    for i in range(1, n + 1):
        state = _read_state() or {}
        tx_view = state.get("target_x")
        ty_view = state.get("target_y")
        if tx_view is None or ty_view is None:
            print(f"[{i:3d}/{n}] no target in state; skipping", file=sys.stderr)
            continue

        target_x_css = int(tx_view)
        target_y_css = int(ty_view) + STATUS_BAR_INSET

        t0 = time.monotonic()
        result = click_tool.click_at(target_x_css, target_y_css, verbose=verbose)
        dt = time.monotonic() - t0

        reason = result.get("reason", "?")
        ok = bool(result.get("ok"))
        iters = result.get("iters", 0)
        err = result.get("final_err_px")
        score = result.get("match_score")
        gain = result.get("adaptive_gain")

        bail_reasons[reason] = bail_reasons.get(reason, 0) + 1

        # Allow page to /report
        time.sleep(1.5)
        post = _read_state() or {}
        hit_count = post.get("hit_count", 0)
        miss_count = post.get("miss_count", 0)

        last_tap = (post.get("last_tap_x"), post.get("last_tap_y"))
        results.append({
            "i": i, "target_view": (tx_view, ty_view), "target_screen": (target_x_css, target_y_css),
            "ok": ok, "reason": reason, "iters": iters, "err": err, "score": score,
            "gain": gain, "dt_s": dt, "last_tap": last_tap,
            "hit_count": hit_count, "miss_count": miss_count,
        })

        marker = "HIT " if ok and reason in ("converged", "snap_to_item_accepted") else "miss"
        err_str = f"{err:5.1f}" if err is not None else "  -- "
        score_str = f"{score:.2f}" if score is not None else " -- "
        gain_str = f"({gain[0]:.2f},{gain[1]:.2f})" if gain else "        -      "
        print(f"[{i:3d}/{n}] {marker} reason={reason:24s} iters={iters:2d} err={err_str} score={score_str} gain={gain_str} dt={dt*1000:5.0f}ms hits={hit_count}/{hit_count+miss_count}")

    final = _read_state() or {}
    final_hits = final.get("hit_count", 0)
    final_miss = final.get("miss_count", 0)
    err_sum = final.get("err_sum") or 0.0
    total_taps = final_hits + final_miss
    mean_err = (err_sum / total_taps) if total_taps else float("nan")

    converged = sum(1 for r in results if r["reason"] == "converged")
    snap_acc = sum(1 for r in results if r["reason"] == "snap_to_item_accepted")
    iters_list = [r["iters"] for r in results if r["iters"]]
    median_iters = statistics.median(iters_list) if iters_list else 0
    dt_list = [r["dt_s"] for r in results if r["dt_s"]]
    median_dt = statistics.median(dt_list) if dt_list else 0

    print()
    print(f"[sanity] === results over {n} attempts ===")
    print(f"  page-side hits:  {final_hits}/{total_taps}  (mean err {mean_err:.1f} CSS px)")
    print(f"  click_at converged:           {converged}/{n}")
    print(f"  click_at snap_to_item_acc:    {snap_acc}/{n}")
    print(f"  median iters per click:       {median_iters}")
    print(f"  median time per click:        {median_dt*1000:.0f} ms")
    print(f"  reasons: {bail_reasons}")

    pass_hits = final_hits >= max(1, n - 1)
    pass_err = mean_err < 10.0
    print()
    if pass_hits and pass_err:
        print(f"[sanity] PASS  ({final_hits}/{total_taps} hits, mean err {mean_err:.1f} px)")
        return 0
    print(f"[sanity] FAIL  hits={final_hits}/{total_taps} mean_err={mean_err:.1f}px (need >=49 hits & <10 err)")
    return 1


def cmd_stale_pipeline(verbose: bool = False) -> int:
    print("[stale-pipeline] (manual: stop the mirror pipeline before invoking)")
    t0 = time.monotonic()
    result = click_tool.click_at(220, 478, verbose=verbose)
    dt = time.monotonic() - t0
    print(f"[stale-pipeline] reason={result.get('reason')}  dt={dt*1000:.0f}ms")
    if result.get("reason") == "pipeline_dead" and dt < 1.5:
        print("[stale-pipeline] PASS")
        return 0
    print("[stale-pipeline] FAIL")
    return 1


def cmd_random_start(n: int, verbose: bool = False) -> int:
    """Drive cursor to a random corner before each click_at, then run sanity."""
    corners = [(40, 100), (400, 100), (40, 900), (400, 900)]
    _reset_tester()
    time.sleep(0.5)

    final_hits = 0
    for i in range(1, n + 1):
        cx, cy = random.choice(corners)
        click_tool.move_rel_phone_px(-3000, -3000, step=20, delay_ms=2)
        click_tool.move_rel_phone_px(cx * 3, cy * 3, step=20, delay_ms=2)
        time.sleep(0.3)

        state = _read_state() or {}
        tx_view = state.get("target_x")
        ty_view = state.get("target_y")
        if tx_view is None:
            continue
        target_y_css = int(ty_view) + STATUS_BAR_INSET
        result = click_tool.click_at(int(tx_view), target_y_css, verbose=verbose)
        time.sleep(1.5)
        post = _read_state() or {}
        hits = post.get("hit_count", 0)
        ok = bool(result.get("ok"))
        marker = "HIT" if ok else "miss"
        print(f"[{i:2d}/{n}] start=({cx},{cy})  {marker}  reason={result.get('reason')}  hits={hits}")

    final = _read_state() or {}
    final_hits = final.get("hit_count", 0)
    print(f"[random-start] {final_hits}/{n} hits across randomized starts")
    return 0 if final_hits >= int(0.9 * n) else 1


def cmd_bg_stress(n: int, verbose: bool = False) -> int:
    """Take N snaps; for each, run find_cursor and report score distribution.
    Assumes user navigates iPhone through busy screens during the run."""
    scores = []
    for i in range(n):
        snap = click_tool.read_2nd_newest_jpeg()
        if snap is None:
            print(f"[{i:2d}/{n}] no snap")
            time.sleep(0.5)
            continue
        cursor = click_tool.find_cursor(snap, mode="strict")
        score = cursor[2] if cursor else None
        scores.append(score if score is not None else 0.0)
        print(f"[{i:2d}/{n}] score={'%.3f'%score if score is not None else 'None ':6s}  snap={os.path.basename(snap)}")
        time.sleep(0.7)
    if not scores:
        return 1
    pass_rate = sum(1 for s in scores if s >= 0.70) / len(scores)
    median = statistics.median(scores)
    print(f"[bg-stress] median={median:.3f}  pass_rate={pass_rate*100:.0f}%  (need >=80%)")
    return 0 if pass_rate >= 0.80 else 1


def cmd_auto_hide(n: int, verbose: bool = False) -> int:
    """Sit idle 5s, then click_at. Cursor should be auto-hidden; wake_nudge
    must fire and converge within max_iters."""
    _reset_tester(); time.sleep(0.5)
    successes = 0
    for i in range(1, n + 1):
        print(f"[{i:2d}/{n}] sleeping 5s for iOS auto-hide ...")
        time.sleep(5.0)
        state = _read_state() or {}
        tx_view = state.get("target_x"); ty_view = state.get("target_y")
        if tx_view is None: continue
        result = click_tool.click_at(int(tx_view), int(ty_view) + STATUS_BAR_INSET, verbose=verbose)
        time.sleep(1.5)
        ok = bool(result.get("ok"))
        if ok: successes += 1
        print(f"[{i:2d}/{n}] {'HIT' if ok else 'miss'}  iters={result.get('iters')}  reason={result.get('reason')}")
    print(f"[auto-hide] {successes}/{n}")
    return 0 if successes >= n - 1 else 1


def cmd_clipped_edge(n: int, verbose: bool = False) -> int:
    """Pre-drive cursor to bottom-right corner and verify find_cursor still
    locates it with BORDER_REPLICATE padding."""
    located = 0
    for i in range(1, n + 1):
        click_tool.move_rel_phone_px(3000, 3000, step=20, delay_ms=2)
        time.sleep(0.3)
        snap = click_tool.read_2nd_newest_jpeg()
        if snap is None: continue
        cursor = click_tool.find_cursor(snap, mode="strict")
        if cursor:
            located += 1
            sx, sy, score = cursor
            near_edge = sx > CSS_W_MARGIN_X or sy > CSS_H_MARGIN_Y
            print(f"[{i:2d}/{n}] cursor=({sx:.1f},{sy:.1f}) score={score:.3f} near_edge={near_edge}")
        else:
            print(f"[{i:2d}/{n}] not located")
        # nudge back
        click_tool.move_rel_phone_px(-200, -200, step=4, delay_ms=3)
        time.sleep(0.3)
    print(f"[clipped-edge] {located}/{n}")
    return 0 if located >= n - 1 else 1


CSS_W_MARGIN_X = click_tool.CSS_W - 30
CSS_H_MARGIN_Y = click_tool.CSS_H - 30


def main() -> int:
    p = argparse.ArgumentParser()
    sp = p.add_subparsers(dest="cmd", required=True)
    for name, fn in [("sanity", cmd_sanity), ("random-start", cmd_random_start),
                     ("bg-stress", cmd_bg_stress), ("auto-hide", cmd_auto_hide),
                     ("clipped-edge", cmd_clipped_edge)]:
        s = sp.add_parser(name)
        s.add_argument("n", type=int)
        s.add_argument("-v", "--verbose", action="store_true")
    sp.add_parser("stale-pipeline").add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    if args.cmd == "sanity": return cmd_sanity(args.n, args.verbose)
    if args.cmd == "random-start": return cmd_random_start(args.n, args.verbose)
    if args.cmd == "bg-stress": return cmd_bg_stress(args.n, args.verbose)
    if args.cmd == "auto-hide": return cmd_auto_hide(args.n, args.verbose)
    if args.cmd == "clipped-edge": return cmd_clipped_edge(args.n, args.verbose)
    if args.cmd == "stale-pipeline": return cmd_stale_pipeline(args.verbose)
    return 1


if __name__ == "__main__":
    sys.exit(main())
