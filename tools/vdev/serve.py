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
GONE_S = 5.0        # no word from the page for this long: let go and stop listening
FOLLOW_MS = 10_000  # most device time one request may spend while following the page
CATCH_UP_MS = 1_000


class Session:
    """One board, advanced in step with the wall clock.

    A request can arrive late: the page has one in flight at a time, and a boot
    or a big frame holds it up. So the page stamps each action with its own clock,
    and the device spends the time between two actions before the second one. While
    a finger or button is down, or the host microphone is on, the device follows
    the page's clock only: a press lasts as long as it was held, however late the
    news of its end is.
    """

    def __init__(self, board: str, fresh: bool):
        self.board, self.fresh = board, fresh
        self.lock = threading.RLock()
        self.seq = self.boots = 0
        self.log: list[tuple[int, dict]] = []
        self.error = ""
        self.dev: Device | None = None
        self.held: set[str] = set()   # what the page is pressing
        self.mic_on = False           # the page's microphone, opt-in
        self.fixture = 440.0          # Hz, 0 = silence; outlives a new device
        self.clock = 0.0              # device ms spent since the session began
        self.mark: tuple[float, float] | None = None  # the last action: (page ms, clock)
        self.spent = self.seen = self.slept = time.monotonic()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
        return self

    def note(self, ev: dict):
        self.seq += 1
        self.boots += ev.get("event") == "boot"
        self.log.append((self.seq, ev))
        del self.log[:-600]
        if self.dev:
            del self.dev.events[:-50]
        if ev.get("event") == "reset":
            self.slept = time.monotonic()

    def boot(self, wipe: bool = False, pair: bool = False):
        with self.lock:
            self.let_go()
            self.error = ""
            if self.dev and not (wipe or pair):
                # Same device, same room: only the power went.
                self.dev.power_cycle(self.asleep_s())
                return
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
            self.play_fixture()
            if pair or (new and not self.fresh and not wipe):
                self.dev.enrol()

    def play_fixture(self):
        if self.fixture:
            self.dev.mic(tone(self.fixture, 2), loop=True)
        else:
            self.dev.mic_silence()

    # -- time --------------------------------------------------------------------
    def asleep_s(self) -> float:
        return time.monotonic() - self.slept if self.dev and self.dev.asleep else 0.0

    def following(self) -> bool:
        return bool(self.held or self.mic_on)

    def advance(self, ms: float):
        if ms <= 0:
            return
        self.clock += ms
        self.spent += ms / 1000
        if self.dev and self.dev.asleep is None and not self.error:
            try:
                self.dev.run(ms)
            except VdevError as e:
                self.error = str(e)

    def follow(self, at: float):
        """Spend device time up to the page's clock, counted from its last action."""
        if self.mark:
            due = self.mark[1] + at - self.mark[0]
            self.advance(min(due - self.clock, FOLLOW_MS if self.following() else CATCH_UP_MS))
        self.mark = (at, self.clock)

    def let_go(self):
        """End every press and stop listening to the host microphone."""
        d, held = self.dev, self.held
        self.held = set()
        self.listen(False)
        if d and d.asleep is None and not self.error:
            for name in held:
                if name == "touch":
                    d.touch(False, 0, 0)
                else:
                    d.release(name)

    def listen(self, on: bool):
        self.mic_on = on
        if self.dev:
            self.dev.mic_host(on)

    def step(self):
        """The wall clock's turn."""
        now = time.monotonic()
        if self.following():
            if now - self.seen < GONE_S:
                return
            self.let_go()
            self.spent = now
        behind = now - self.spent
        self.spent = max(self.spent, now - 0.5)  # a suspended laptop is not replayed
        self.advance(min(behind, 0.5) * 1000)
        d = self.dev
        if d and d.asleep and not self.error:
            timer_s = d.asleep["detail"]["wake_timer_us"] / 1e6
            if timer_s and self.asleep_s() >= timer_s:
                d.wake("timer")

    def loop(self):
        try:
            self.boot(wipe=self.fresh)
        except VdevError as e:
            self.error = str(e)
        self.spent = time.monotonic()
        while True:
            time.sleep(TICK)
            with self.lock:
                try:
                    self.step()
                except VdevError as e:
                    self.error = str(e)

    # -- the page ------------------------------------------------------------------
    def handle(self, c: dict) -> dict:
        """One round trip: the page's actions in order, then the device's news."""
        with self.lock:
            self.seen = time.monotonic()
            problem = ""
            for op in c.get("ops", []):
                try:
                    if "at" in op and op["op"] != "mic":  # sound is late by nature
                        self.follow(float(op["at"]))
                    self.do(op)
                except (VdevError, KeyError, ValueError, TypeError) as e:
                    problem = str(e)
            if "now" in c and self.following():
                self.follow(float(c["now"]))
            out = self.poll(int(c.get("since", 0)), str(c.get("frame", "")), bool(c.get("sound"))) if c.get("view", True) else {"error": self.error}
            out["error"] = out["error"] or problem
            self.seen = time.monotonic()
            return out

    def press(self, name: str, down: bool, act):
        """`act` tells the device. A sleeping one feels nothing."""
        self.held.discard(name)
        if self.dev.asleep is None:
            act()
            if down:
                self.held.add(name)

    def do(self, c: dict):
        d, op = self.dev, c["op"]
        if op == "reboot":
            self.boot(wipe=bool(c.get("wipe")), pair=bool(c.get("pair")))
            return
        if not d:
            raise VdevError("still starting")
        if op == "wake":
            d.wake(c.get("by", "ok"), self.asleep_s())
        elif op == "touch":
            down = bool(c["down"])
            self.press("touch", down, lambda: d.touch(down, c["x"], c["y"]))
        elif op == "button":
            name, down = str(c["name"]), bool(c["down"])
            if name != "pwr":
                self.press(name, down, lambda: (d.hold if down else d.release)(name))
            elif not down:
                d._cmd("pmu_key", long=c.get("ms", 0) >= 1000)
        elif op == "set":
            d.set(**{k: float(v) for k, v in c["inputs"].items()})
        elif op == "fault":
            d.fault(str(c["name"]), int(c["count"]))
        elif op == "clear_faults":
            d.clear_faults()
        elif op == "link":
            d.wifi(link=bool(c["up"]))
        elif op == "verb":
            d.backend.send(str(c["text"]))
        elif op == "mic_host":  # opt-in host microphone
            self.listen(bool(c["on"]))
        elif op == "mic":  # 16 kHz s16le from it; nothing is kept once it is off
            if self.mic_on and d.asleep is None:
                d.mic_live(base64.b64decode(c["pcm"]))
        elif op == "mic_fixture":
            self.fixture = float(c["tone"])
            self.play_fixture()
        else:
            raise VdevError(f"unknown op {op}")

    def poll(self, since: int, frame: str, sound: bool) -> dict:
        d = self.dev
        out: dict = {"seq": self.seq, "events": [e for n, e in self.log if n > since], "error": self.error,
                     "boot": self.boots, "mic_on": self.mic_on, "fixture": self.fixture}
        if not d:
            return out
        out["info"] = d.info
        out["link"] = d.link
        out["asleep"] = d.asleep and d.asleep["detail"]
        out["reply"] = next(reversed(d.backend.replies.values()), None)
        if d.asleep is None and not self.error:
            out["state"] = d.state(wait=False)  # None while a render is under way
            w, h, rgb, tag = d.frame()
            out["frame"] = tag
            if tag != frame:
                out["png"] = base64.b64encode(png(w, h, rgb)).decode()
            out["telemetry"] = d.telemetry()
            pcm = d.speaker(clear=True)  # also when nobody listens: turning it on starts now
            if sound:
                out["pcm"] = base64.b64encode(pcm.tobytes()).decode()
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
                    self.sessions[board] = Session(board, self.fresh).start()
            out = self.sessions[board].handle(c)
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
