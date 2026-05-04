#!/usr/bin/env python3
"""
Agentic loop: iPhone screen -> vision LLM -> HID action -> iPhone screen.

Pipeline:
  1. snap.sh dumps a fresh JPEG of the iPhone screen to disk
  2. send the JPEG + an instruction prompt to a vision LLM (Claude / OpenAI / Ollama)
  3. parse the response as a JSON action: {"action":"tap","x":..,"y":..} etc.
  4. POST it to hid_emulator.py's local HTTP API
  5. wait a beat for the screen to update, loop

Run modes:
  agent.py --once "open snapchat"        single iteration
  agent.py --task "open snapchat"        loop until model says {"action":"done"}
  agent.py --dry                         print actions, don't send (no BT needed)

Vision backend selection (env or flags):
  --backend claude  (default; uses ANTHROPIC_API_KEY)
  --backend openai
  --backend ollama  (local, e.g. llama3.2-vision)
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import urllib.request
import urllib.error

ROOT = Path(__file__).resolve().parent.parent
SNAP = ROOT / "agent" / "snap.sh"
HID_URL_DEFAULT = "http://127.0.0.1:8765"

ACTION_PROTOCOL = """
You are driving an iPhone via screen capture + virtual mouse + virtual keyboard.

The user gives you a TASK. You see the current screen as a JPEG. Decide the
ONE next action that moves toward completing the task. Respond with JSON only
(no prose, no markdown fences):

  {"action":"tap",   "x": <int>, "y": <int>}
  {"action":"swipe", "x1": <int>, "y1": <int>, "x2": <int>, "y2": <int>}
  {"action":"type",  "text": "<string>"}
  {"action":"key",   "key": "return|home|escape|backspace|space|tab|up|down|left|right"}
  {"action":"wait",  "ms": <int>}                 (when waiting for screen update)
  {"action":"done"}                                (task complete)
  {"action":"abort", "reason": "<short reason>"}   (impossible / unclear)

Coordinates are JPEG pixels (the image you see). Coordinate origin is
top-left.

Choose ONE action per response. You'll see the resulting screen on the next
turn. Be patient — a tap may take 200ms before the screen visibly changes.
"""


def snap(out: str = "/tmp/phone-snap.jpg") -> str:
    subprocess.run([str(SNAP), out], check=True, capture_output=True)
    return out


def b64(path: str) -> str:
    return base64.standard_b64encode(Path(path).read_bytes()).decode()


# ---- Vision backends ----

def call_claude(image_path: str, system: str, user_prompt: str, model: str = "claude-opus-4-7") -> str:
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        method="POST",
        headers={
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        },
        data=json.dumps({
            "model": model,
            "max_tokens": 256,
            "system": system,
            "messages": [{
                "role": "user",
                "content": [
                    {"type": "image", "source": {
                        "type": "base64", "media_type": "image/jpeg", "data": b64(image_path)
                    }},
                    {"type": "text", "text": user_prompt},
                ],
            }],
        }).encode(),
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read())
    return body["content"][0]["text"]


def call_openai(image_path: str, system: str, user_prompt: str, model: str = "gpt-4o") -> str:
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        raise RuntimeError("OPENAI_API_KEY not set")
    img_url = f"data:image/jpeg;base64,{b64(image_path)}"
    req = urllib.request.Request(
        "https://api.openai.com/v1/chat/completions",
        method="POST",
        headers={"authorization": f"Bearer {key}", "content-type": "application/json"},
        data=json.dumps({
            "model": model,
            "max_tokens": 256,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": img_url}},
                    {"type": "text", "text": user_prompt},
                ]},
            ],
        }).encode(),
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        body = json.loads(r.read())
    return body["choices"][0]["message"]["content"]


def call_ollama(image_path: str, system: str, user_prompt: str, model: str = "llama3.2-vision") -> str:
    host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434")
    req = urllib.request.Request(
        f"{host}/api/chat",
        method="POST",
        headers={"content-type": "application/json"},
        data=json.dumps({
            "model": model,
            "stream": False,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user_prompt, "images": [b64(image_path)]},
            ],
        }).encode(),
    )
    with urllib.request.urlopen(req, timeout=120) as r:
        body = json.loads(r.read())
    return body["message"]["content"]


def parse_action(text: str) -> dict[str, Any]:
    """Pull the first JSON object out of the model response."""
    text = text.strip()
    # Strip markdown fences if present
    if text.startswith("```"):
        text = text.split("```", 2)[1]
        if text.startswith("json"):
            text = text[4:]
        text = text.rsplit("```", 1)[0]
    # Find first { ... } span
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < 0:
        raise ValueError(f"no JSON found in: {text[:200]}")
    return json.loads(text[start:end+1])


def execute(action: dict, hid_url: str, dry: bool = False):
    a = action.get("action")
    if a in ("done", "abort"):
        return
    if a == "wait":
        time.sleep(action.get("ms", 500) / 1000)
        return
    if dry:
        print(f"  DRY: {action}")
        return
    path_map = {"tap": "/tap", "swipe": "/swipe", "type": "/type", "key": "/key"}
    if a not in path_map:
        raise ValueError(f"unknown action {a}")
    body = {k: v for k, v in action.items() if k != "action"}
    req = urllib.request.Request(
        f"{hid_url}{path_map[a]}",
        method="POST",
        headers={"content-type": "application/json"},
        data=json.dumps(body).encode(),
    )
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except urllib.error.URLError as e:
        raise RuntimeError(f"HID emulator unreachable at {hid_url}: {e}") from e


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--task", help="continuous task (looped)", default=None)
    p.add_argument("--once", help="single-step instruction", default=None)
    p.add_argument("--max-steps", type=int, default=20)
    p.add_argument("--dry", action="store_true", help="print actions, don't send to HID")
    p.add_argument("--backend", choices=["claude", "openai", "ollama"], default="claude")
    p.add_argument("--model", default=None)
    p.add_argument("--hid-url", default=HID_URL_DEFAULT)
    p.add_argument("--settle-ms", type=int, default=1200,
                   help="ms to wait between executing an action and snapping the next frame, lets iPhone animations finish (default 1200)")
    args = p.parse_args()

    if not args.task and not args.once:
        p.error("specify --task or --once")

    backend = {
        "claude": call_claude, "openai": call_openai, "ollama": call_ollama,
    }[args.backend]
    default_models = {
        "claude": "claude-opus-4-7", "openai": "gpt-4o", "ollama": "llama3.2-vision",
    }
    model = args.model or default_models[args.backend]

    task = args.task or args.once
    print(f"=== task: {task!r} (backend={args.backend}, model={model}) ===")

    for step in range(1, args.max_steps + 1):
        img = snap()
        prompt = f"TASK: {task}\n\nWhat is your next single action? Respond with JSON only."
        try:
            raw = backend(img, ACTION_PROTOCOL, prompt, model=model)
        except Exception as e:
            print(f"step {step}: backend error: {e}", file=sys.stderr)
            break

        try:
            action = parse_action(raw)
        except Exception as e:
            print(f"step {step}: parse error: {e}\nraw: {raw}", file=sys.stderr)
            break

        print(f"step {step}: {action}")
        try:
            execute(action, args.hid_url, dry=args.dry)
        except Exception as e:
            print(f"step {step}: execute error: {e}", file=sys.stderr)
            break

        if action.get("action") in ("done", "abort"):
            break
        if args.once:
            break
        # Settle delay before next snap. The iPhone keeps animating after a
        # tap/type (ripples, cursor blink, character entry animation, scroll
        # inertia) and capturing mid-animation produces visible artifacts in
        # the JPEG. 1.2s is enough for typing/tap; bump for scroll-heavy
        # tasks via --settle-ms.
        time.sleep(args.settle_ms / 1000)


if __name__ == "__main__":
    sys.exit(main())
