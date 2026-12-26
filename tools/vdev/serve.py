#!/usr/bin/env python3
"""Interactive virtual devices in a browser: glass, touch, buttons, sensors, sound.

    tools/vdev/serve.py                     # http://127.0.0.1:8737/
    tools/vdev/serve.py --port 9000 --fresh # factory state instead of enrolled

Listens on 127.0.0.1 only. State lives in tools/vdev/build/state/<board>, apart
from any real device. The network behind the glass is the in-memory backend of
vdev.py: nothing typed or said here leaves this process, and no recording is
kept once the device has uploaded it.
"""
import argparse
import base64
import json
import pathlib
import secrets
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from vdev import BOARDS, RATE, REPO, Backend, Device, VdevError, build, png, tone  # noqa: E402

PAGE = pathlib.Path(__file__).with_name("viewer.html")
STATE = REPO / "tools/vdev/build/state"
TICK = 0.05
GONE_S = 5.0        # no word from the page for this long: let go and stop listening
FOLLOW_MS = 10_000  # most device time one request may spend while following the page
CATCH_UP_MS = 1_000
LOG_EVENTS = 600    # what a session holds on to, however long it runs
KEEP = 20
UNHEARD = 2 * 10 * RATE  # bytes of sound kept for a page that is slow to fetch it
STALE = "The device restarted before your last action reached it. Nothing was done."
TAKEN = "Another tab is using the buttons, glass or microphone of this device. Yours was ignored."


class Refused(VdevError):
    """The device was not told: the page's view or turn was out of date."""


class Page:
    """One open copy of the viewer."""

    def __init__(self):
        self.seen = 0.0   # when it last spoke
        self.request = 0  # the number of its newest request
        self.mark: tuple[float, float] | None = None  # its last action: (its ms, Session.clock)
        self.window = None  # which turning-on of its sound it listens for; None: off
        self.pcm: bytearray | None = None  # sound of that window it has not fetched


class Session:
    """One board, advanced in step with the wall clock.

    A request can arrive late: the page has one in flight at a time, and a boot
    or a big frame holds it up. So the page stamps each action with its own clock,
    and the device spends the time between two actions before the second one. While
    a finger or button is down, or the host microphone is on, the device follows
    that page's clock only: a press lasts as long as it was held, however late the
    news of its end is. Only one page at a time can hold anything. Until it lets
    go, the others can look and change the world, but not press, and nothing they
    send moves the time.

    That news can also be lost. So every request says what its page still holds,
    and anything the device holds for that page beyond that is let go. A press is
    known by its page and number: another copy of the viewer cannot end it or
    keep it alive, and hearing the same thing twice changes nothing.

    PWR and the glass act when they are let go, so the end of a press says whether
    the user completed it or it was cut short: the browser took the pointer away,
    the page went, the board was switched. A cut finger or PWR press does nothing.
    Neither does a PWR press whose end was lost. The other buttons are pins, which
    can only go up again: the firmware sees them released, however that came about.

    A page acts on what it sees, so each action names the boot it was made for,
    and does nothing to a later one. A finger names the picture it was put down on
    too, and does nothing if another card is there when it arrives; nor does a tap on
    a picture the firmware had not finished drawing. Every press, and
    the permission to use the host microphone, ends with the boot it was given to,
    whatever ended that.
    """

    def __init__(self, board: str, fresh: bool, backend=lambda: Backend(keep=KEEP)):
        self.board, self.fresh, self.backend = board, fresh, backend
        self.id = secrets.token_hex(4)
        self.lock = threading.RLock()
        self.seq = self.boots = 0
        self.log: list[tuple[int, dict]] = []
        self.error = ""
        self.dev: Device | None = None
        self.pages: dict[str, Page] = {}
        # "touch", a button or "mic" (the page's own microphone, opt-in) -> (page,
        # number). All of them belong to one page.
        self.held: dict[str, tuple[str, object]] = {}
        self.pwr_since = 0.0          # Session.clock when the held "pwr" went down
        self.fixture = 440.0          # Hz, 0 = silence; outlives a new device
        self.clock = 0.0              # device ms spent since the session began
        self.spent = self.slept = time.monotonic()

    def start(self):
        threading.Thread(target=self.loop, daemon=True).start()
        return self

    def note(self, ev: dict):
        self.seq += 1
        self.boots += ev.get("event") == "boot"
        self.log.append((self.seq, ev))
        del self.log[:-LOG_EVENTS]
        if self.dev:
            del self.dev.events[:-KEEP], self.dev.resets[:-KEEP]
        if ev.get("event") == "reset":
            self.held.clear()  # nothing outlives the boot it was meant for
            self.slept = time.monotonic()

    def boot(self, wipe: bool = False, pair: bool = False):
        with self.lock:
            self.held.clear()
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
            self.dev = Device(self.board, state=path, backend=self.backend())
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

    def boot_id(self) -> str:
        return f"{self.id}.{self.boots}"

    def failed(self, e: VdevError):
        self.error = str(e)
        self.held.clear()

    # -- time --------------------------------------------------------------------
    def asleep_s(self) -> float:
        return time.monotonic() - self.slept if self.dev and self.dev.asleep else 0.0

    def owner(self) -> str | None:
        """The page whose presses, and so whose clock, the device follows."""
        return next((page for page, _ in self.held.values()), None)

    def advance(self, ms: float):
        if ms <= 0:
            return
        self.clock += ms
        self.spent += ms / 1000
        if self.dev and self.dev.asleep is None and not self.error:
            try:
                self.dev.run(ms)
            except VdevError as e:
                self.failed(e)

    def follow(self, name: str, at: float):
        """Spend device time up to this page's clock, counted from its last action,
        unless the time is another page's."""
        page, owner = self.pages[name], self.owner()
        if page.mark and owner in (None, name):
            due = page.mark[1] + at - page.mark[0]
            self.advance(min(due - self.clock, FOLLOW_MS if owner else CATCH_UP_MS))
        page.mark = (at, self.clock)

    def let_go(self, names, lifted=()):
        """End these presses, "mic" among them, where they have not ended already.
        They are cut short, except for a finger that is known to have been lifted."""
        for name in names:
            if self.held.pop(name, None) is None:
                continue
            if name == "mic":
                self.dev.mic_host(False)
            elif name == "touch":
                self.dev.touch(False, 0, 0) if name in lifted else self.dev.touch_cut()
            elif name != "pwr":  # which has done nothing yet, and now never will
                self.dev.release(name)

    @staticmethod
    def input_of(op: dict) -> str | None:
        """The name in `held` that an action is about."""
        return {"touch": "touch", "mic_host": "mic", "button": op.get("name")}.get(op["op"])

    def reconcile(self, page: str, c: dict):
        """Let go of what this page neither holds nor is about to end itself."""
        claims = set(c.get("holding", {}).items())
        for op in c.get("ops", []):
            claims.add((self.input_of(op), op.get("id")))
        over = [name for name, (owner, n) in self.held.items() if owner == page and (name, n) not in claims]
        if over:
            lifted = []
            if "lost" in c:  # when the first release that went missing was made
                lifted = [name for name in over if self.held[name][1] not in c.get("cut", [])]
                self.follow(page, float(c["lost"]))
            self.let_go(over, lifted)

    def step(self):
        """The wall clock's turn."""
        now = time.monotonic()
        followed = self.owner()
        for name in [n for n, p in self.pages.items() if now - p.seen >= GONE_S]:
            del self.pages[name]
        self.let_go([what for what, (owner, _) in self.held.items() if owner not in self.pages])
        if not self.owner():
            if followed:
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
            self.failed(e)
        self.spent = time.monotonic()
        while True:
            time.sleep(TICK)
            with self.lock:
                try:
                    self.step()
                except VdevError as e:
                    self.failed(e)

    # -- the page ------------------------------------------------------------------
    def handle(self, c: dict) -> dict:
        """One round trip: the page's actions in order, then the device's news."""
        bad = (VdevError, KeyError, ValueError, TypeError)
        with self.lock:
            name = str(c.get("page", ""))
            page = self.pages.setdefault(name, Page())
            page.seen = time.monotonic()
            n = int(c.get("request", page.request + 1))
            if n <= page.request:  # the page gave this one up and has moved on
                return {"error": self.error}
            page.request = n
            problem = refused = ""
            try:
                self.reconcile(name, c)
            except bad as e:
                problem = str(e)
            for op in c.get("ops", []):
                try:
                    if "at" in op and op["op"] != "mic":  # sound is late by nature
                        self.follow(name, float(op["at"]))
                    self.do(op, name)
                except Refused as e:
                    refused = str(e)
                except bad as e:
                    problem = str(e)
            if "now" in c and self.owner():
                self.follow(name, float(c["now"]))
            out = {"error": self.error}
            if c.get("view", True):
                window = c.get("sound") or None
                if window != page.window:  # what an earlier one left unfetched is not for this one
                    page.window, page.pcm = window, None
                out = self.poll(int(c.get("since", 0)), str(c.get("frame", "")))
                if window:
                    out["pcm"] = base64.b64encode(page.pcm or b"").decode()
                    page.pcm = bytearray()  # what plays from here on
                out["mic_on"] = self.held.get("mic", (None,))[0] == name
            out["error"], out["refused"] = out["error"] or problem, refused
            page.seen = time.monotonic()
            return out

    def do(self, c: dict, page: str):
        d, op, me = self.dev, c["op"], (page, c.get("id"))
        if op == "reboot":  # for whatever is there: it is also the way back from a dead one
            self.boot(wipe=bool(c.get("wipe")), pair=bool(c.get("pair")))
            return
        if not d:
            raise VdevError("still starting")
        name, on = self.input_of(c), bool(c.get("down") or c.get("on"))
        if op == "mic":  # 16 kHz s16le; nothing is kept once that permission is over
            if self.held.get("mic") == me:
                d.mic_live(base64.b64decode(c["pcm"]))
            return
        if name and (not on or c.get("move")):
            # The rest of a press. If that press is over, there is nothing left to do.
            if self.held.get(name) == me:
                if not on and c.get("cut"):
                    self.let_go([name])
                    return
                if not on:
                    del self.held[name]
                self.press(name, on, c)
            return
        if c.get("boot") != self.boot_id():
            raise Refused(STALE)
        if name:
            if self.owner() not in (None, page):
                raise Refused(TAKEN)
            if d.asleep is None or name == "mic":  # a sleeping device feels nothing
                self.press(name, on, c)
                self.held[name] = me
        elif op == "wake":
            d.wake(c.get("by", "ok"), self.asleep_s())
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
        elif op == "mic_fixture":
            self.fixture = float(c["tone"])
            self.play_fixture()
        else:
            raise VdevError(f"unknown op {op}")

    def press(self, name: str, on: bool, c: dict):
        if name == "touch":
            self.dev.touch(on, c["x"], c["y"], c.get("picture"))
        elif name == "mic":
            self.dev.mic_host(on)
        elif name not in self.dev.info["buttons"]:
            raise VdevError(f"{self.board} has no {name} button")
        elif name == "pwr":  # the power chip reports a whole press, when it ends
            if on:
                self.pwr_since = self.clock
            else:
                self.dev._cmd("pmu_key", long=self.clock - self.pwr_since >= 1000)
        else:
            (self.dev.hold if on else self.dev.release)(name)

    def poll(self, since: int, frame: str) -> dict:
        d = self.dev
        out: dict = {"seq": self.seq, "events": [e for n, e in self.log if n > since], "error": self.error,
                     "boot": self.boot_id(), "fixture": self.fixture}
        if not d:
            return out
        out["info"] = d.info
        out["link"] = d.link
        out["asleep"] = d.asleep and d.asleep["detail"]
        out["reply"] = next(reversed(d.backend.replies.values()), None)
        if d.asleep is None and not self.error:
            try:
                self.look(out, d, frame)
            except VdevError as e:  # the actions above were still carried out
                out["error"] = str(e)
        return out

    def look(self, out: dict, d: Device, frame: str):
        out["state"] = d.state(wait=False)  # None while a render is under way
        w, h, rgb, tag = d.frame()
        out["frame"], out["picture"] = tag, d.picture
        if tag != frame:
            out["png"] = base64.b64encode(png(w, h, rgb)).decode()
        out["telemetry"] = d.telemetry()
        pcm = d.speaker(clear=True).tobytes()
        for page in self.pages.values():  # one page's poll does not take another's sound
            if page.pcm is not None:
                page.pcm += pcm
                del page.pcm[:-UNHEARD]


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
