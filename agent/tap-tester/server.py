#!/usr/bin/env python3
"""
Tap-tester server: serves index.html + accepts POST /report so the page can
send back where touches actually landed. Logs each report to stdout AND to
/tmp/tap-reports.log so the hands server's log of REQUESTED taps can be
correlated against the page's RECEIVED taps by timestamp.
"""
import json
import os
import ssl
import sys
import time
from http.server import HTTPServer, SimpleHTTPRequestHandler
from urllib.parse import urlparse

LOG_PATH = "/tmp/tap-reports.log"
STATE_PATH = "/tmp/tap-state.json"
ROOT = os.path.dirname(os.path.abspath(__file__))

_state = {
    "viewport_w": None, "viewport_h": None,
    "dpr": None, "screen_w": None, "screen_h": None,
    "last_tap_x": None, "last_tap_y": None, "last_tap_kind": None,
    "tap_count": 0, "last_seen": None,
    "cursor_x": None, "cursor_y": None, "cursor_t": None,
    # calibration "game" target (viewport CSS, page-side)
    "target_x": None, "target_y": None,
    "hit_count": 0, "miss_count": 0, "err_sum": 0.0,
}


def _persist():
    with open(STATE_PATH, "w") as f:
        json.dump(_state, f)


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/report", "/init", "/move", "/target"):
            self.send_error(404, "no such endpoint")
            return
        n = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(n).decode("utf-8") if n else "{}"
        try:
            d = json.loads(body)
        except json.JSONDecodeError as e:
            self.send_error(400, f"bad JSON: {e}")
            return
        ts = time.strftime("%H:%M:%S") + f".{int((time.time() % 1) * 1000):03d}"

        if path == "/target":
            _state["target_x"] = int(d.get("x", -1))
            _state["target_y"] = int(d.get("y", -1))
            _state["last_seen"] = ts
            _persist()
            line = f"{ts}  TARGET MOVED   ({_state['target_x']}, {_state['target_y']})  hits={_state['hit_count']} miss={_state['miss_count']}"
            print(line, flush=True)
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            return

        if path == "/move":
            _state["cursor_x"] = int(d.get("x", -1))
            _state["cursor_y"] = int(d.get("y", -1))
            _state["cursor_t"] = ts
            _persist()
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            return

        if path == "/init":
            _state.update({
                "viewport_w": d.get("vw"), "viewport_h": d.get("vh"),
                "dpr": d.get("dpr"),
                "screen_w": d.get("sw"), "screen_h": d.get("sh"),
                "last_seen": ts,
                "tap_count": 0, "last_tap_x": None, "last_tap_y": None,
            })
            _persist()
            line = f"{ts}  page INIT     viewport={d.get('vw')}x{d.get('vh')}  dpr={d.get('dpr')}  screen={d.get('sw')}x{d.get('sh')}"
            print(line, flush=True)
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")
        else:  # /report
            _state.update({
                "viewport_w": d.get("vw") or _state["viewport_w"],
                "viewport_h": d.get("vh") or _state["viewport_h"],
                "dpr": d.get("dpr") or _state["dpr"],
                "last_tap_x": int(d.get("x", -1)),
                "last_tap_y": int(d.get("y", -1)),
                "last_tap_kind": d.get("kind"),
                "tap_count": int(d.get("seq", 0)),
                "last_seen": ts,
            })
            err = d.get("err", -1)
            hit = d.get("hit", False)
            tx = d.get("target_x", -1)
            ty = d.get("target_y", -1)
            if hit:
                _state["hit_count"] += 1
            else:
                _state["miss_count"] += 1
            if isinstance(err, (int, float)) and err >= 0:
                _state["err_sum"] = (_state.get("err_sum") or 0.0) + float(err)
            _persist()
            mark = "HIT " if hit else "miss"
            line = f"{ts}  page #{d.get('seq','?'):>4}  {d.get('kind','?'):8s}  tap=({int(d.get('x',-1))}, {int(d.get('y',-1))})  target=({tx}, {ty})  err={err}  {mark}"
            print(line, flush=True)
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")

        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

    def do_GET(self):
        if urlparse(self.path).path == "/state":
            body = json.dumps(_state).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if urlparse(self.path).path == "/reset":
            _state["hit_count"] = 0
            _state["miss_count"] = 0
            _state["err_sum"] = 0.0
            _persist()
            line = f"{time.strftime('%H:%M:%S')}  GAME RESET"
            print(line, flush=True)
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")
            self.send_response(200)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            return
        super().do_GET()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
        self.end_headers()

    def log_message(self, fmt, *args):
        pass  # silence access log noise; we have explicit prints


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8081
    # Optional HTTPS — set HTTPS_CERT_DIR to a certbot live/ directory
    # containing fullchain.pem + privkey.pem. Without it, falls back to
    # HTTP. .dev TLDs need HTTPS for browser HSTS preload.
    cert_dir = os.environ.get("HTTPS_CERT_DIR", os.path.expanduser("~/.local/share/certbot/live/example.com"))
    use_https = os.path.isfile(f"{cert_dir}/fullchain.pem") and "--http" not in sys.argv

    open(LOG_PATH, "w").close()  # truncate at start
    server = HTTPServer(("0.0.0.0", port), Handler)
    proto = "http"
    if use_https:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(f"{cert_dir}/fullchain.pem", f"{cert_dir}/privkey.pem")
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        proto = "https"
    print(f"tap-tester serving {ROOT} on {proto}://0.0.0.0:{port}/", flush=True)
    print(f"reports log: {LOG_PATH}", flush=True)
    server.serve_forever()
