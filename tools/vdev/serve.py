#!/usr/bin/env python3
"""Interactive virtual devices in a browser: glass, touch, buttons, sensors, sound.

    tools/vdev/serve.py                     # http://127.0.0.1:8737/
    tools/vdev/serve.py --port 9000 --fresh # factory state instead of enrolled

Listens on 127.0.0.1 only. State lives in tools/vdev/build/state/<board>, apart
from any real device. The network behind the glass is the in-memory backend of
vdev.py: nothing typed or said here leaves this process.
"""
import argparse
import base64
import json
import pathlib
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vdev import BOARDS, REPO, Device, VdevError, build, png, tone  # noqa: E402

PAGE = pathlib.Path(__file__).with_name("viewer.html")
STATE = REPO / "tools/vdev/build/state"
TICK = 0.05


class Session:
    """One board, advanced in step with the wall clock."""

    def __init__(self, board: str, fresh: bool):
        self.board, self.fresh = board, fresh
        self.lock = threading.RLock()
        self.seq = 0
        self.log: list[tuple[int, dict]] = []
        self.error = ""
        self.dev: Device | None = None
        threading.Thread(target=self.loop, daemon=True).start()

    def note(self, ev: dict):
        self.seq += 1
        self.log.append((self.seq, ev))
        del self.log[:-600]
        if self.dev:
            del self.dev.events[:-50]

    def boot(self, wipe: bool = False, pair: bool = False):
        with self.lock:
            if self.dev:
                self.dev.close()
                self.dev = None
            path = STATE / self.board
            if wipe or pair:
                shutil.rmtree(path, ignore_errors=True)
            new = not (path / "nvs.tsv").exists()
            self.dev = Device(self.board, state=path)
            self.dev.on_event = self.note
            self.note(self.dev.info)
            self.dev.wifi([{"ssid": Device.SSID, "key": "not-a-secret", "rssi": -52}])
            self.dev.mic(tone(440, 2), loop=True)
            if pair or (new and not self.fresh and not wipe):
                self.dev.enrol()
            self.error = ""

    def loop(self):
        try:
            self.boot(wipe=self.fresh)
        except VdevError as e:
            self.error = str(e)
        last = time.monotonic()
        while True:
            time.sleep(TICK)
            now = time.monotonic()
            with self.lock:
                if self.dev and self.dev.asleep is None and not self.error:
                    try:
                        self.dev.run(min(now - last, 0.5) * 1000)
                    except VdevError as e:
                        self.error = str(e)
            last = now

    def do(self, c: dict):
        d, op = self.dev, c["op"]
        if op == "reboot":
            self.boot(wipe=bool(c.get("wipe")), pair=bool(c.get("pair")))
            return
        if not d:
            raise VdevError("still starting")
        if op == "wake":
            d.wake(c.get("by", "ok"))
        elif op == "touch":
            d.touch(bool(c["down"]), c["x"], c["y"])
        elif op == "button":
            if c["name"] != "pwr":
                (d.hold if c["down"] else d.release)(c["name"])
            elif not c["down"]:
                d._cmd("pmu_key", long=c.get("ms", 0) >= 1000)
        elif op == "set":
            d.set(**{k: float(v) for k, v in c["inputs"].items()})
        elif op == "fault":
            d.fault(str(c["name"]), int(c["count"]))
        elif op == "link":
            d.wifi(link=bool(c["up"]))
        elif op == "verb":
            d.backend.send(str(c["text"]))
        elif op == "mic":  # opt-in host microphone, 16 kHz s16le
            d.mic_live(base64.b64decode(c["pcm"]))
        elif op == "mic_fixture":
            d._cmd("mic")
            if c.get("tone"):
                d.mic(tone(float(c["tone"]), 2), loop=True)
        else:
            raise VdevError(f"unknown op {op}")

    def poll(self, since: int, frame: str, sound: bool) -> dict:
        d = self.dev
        out: dict = {"seq": self.seq, "events": [e for n, e in self.log if n > since], "error": self.error}
        if not d:
            return out
        out["info"] = d.info
        out["asleep"] = d.asleep and d.asleep["detail"]
        out["reply"] = next(reversed(d.backend.replies.values()), None)
        if d.asleep is None and not self.error:
            out["state"] = d.state(wait=False)  # None while a render is under way
            w, h, rgb, tag = d.frame()
            out["frame"] = tag
            if tag != frame:
                out["png"] = base64.b64encode(png(w, h, rgb)).decode()
            out["telemetry"] = d.telemetry()
            if sound:
                out["pcm"] = base64.b64encode(d.speaker(new_only=True).tobytes()).decode()
        return out


class Handler(BaseHTTPRequestHandler):
    sessions: dict[str, Session] = {}
    starting = threading.Lock()
    fresh = False

    def log_message(self, *_):
        pass

    def reply(self, code: int, body: bytes, kind="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        try:
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the page was closed or reloaded

    def do_GET(self):
        if self.path.split("?")[0] == "/":
            self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        else:
            self.reply(404, b"{}")

    def do_POST(self):
        # Another site's page can post to localhost, but not with this header.
        if self.headers.get("X-Vdev") != "1":
            self.reply(403, b'{"error":"missing X-Vdev header"}')
            return
        try:
            c = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            board = c["board"]
            if board not in BOARDS:
                raise VdevError(f"unknown board {board}")
            with self.starting:
                if board not in self.sessions:
                    self.sessions[board] = Session(board, self.fresh)
            s = self.sessions[board]
            with s.lock:
                problem = ""
                for op in c.get("ops", []):
                    try:
                        s.do(op)
                    except (VdevError, KeyError, ValueError, TypeError) as e:
                        problem = str(e)
                out = s.poll(int(c.get("since", 0)), str(c.get("frame", "")), bool(c.get("sound")))
                out["error"] = out["error"] or problem
            self.reply(200, json.dumps(out).encode())
        except (VdevError, KeyError, ValueError, TypeError) as e:
            self.reply(400, json.dumps({"error": str(e)}).encode())


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=8737)
    ap.add_argument("--fresh", action="store_true", help="start from factory state every time")
    a = ap.parse_args()
    print("building virtual devices ...", flush=True)
    build()
    Handler.fresh = a.fresh
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"http://127.0.0.1:{srv.server_address[1]}/  (Ctrl-C stops)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
