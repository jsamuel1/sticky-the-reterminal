"""Virtual Sticky devices: the shipped firmware on the host, driven from Python.

    from vdev import Device
    with Device("fnk0104s") as d:
        d.run(3000)            # 3 s of virtual time
        d.tap_id("ob:next")
        d.png("welcome.png")

Everything is deterministic: time is virtual, the network is `Backend` below,
and no socket is ever opened. See docs/virtual-devices.md for what is real
firmware, what is modelled and what only hardware can tell you.
"""
from __future__ import annotations

import array
import base64
import contextlib
import fcntl
import functools
import json
import math
import os
import pathlib
import shutil
import struct
import subprocess
import tempfile
import wave
import zlib

REPO = pathlib.Path(__file__).resolve().parents[2]
BOARDS = ("reterminal", "fnk0104s", "amoled18")
RATE = 16000
EPOCH = 1792845296  # 2026-10-24 12:34:56Z, main.cpp's default clock inputs


class VdevError(RuntimeError):
    pass


@functools.lru_cache(maxsize=None)
def build(asan: bool = False) -> pathlib.Path:
    """Configure and build all boards, once per process; returns the binaries' directory.

    VDEV_ASAN=1 builds with AddressSanitizer + UBSan; VDEV_BIN names prebuilt binaries."""
    asan = asan or os.environ.get("VDEV_ASAN") == "1"
    if os.environ.get("VDEV_BIN") and not asan:
        return pathlib.Path(os.environ["VDEV_BIN"])
    out = pathlib.Path(os.environ.get("VDEV_BUILD", REPO / "tools/vdev/build")) / ("asan" if asan else "host")
    out.mkdir(parents=True, exist_ok=True)
    with open(out / ".lock", "w") as lock:  # parallel test runs share one tree
        fcntl.flock(lock, fcntl.LOCK_EX)
        jobs = str(os.cpu_count() or 2)
        for cmd in (["cmake", "-S", str(REPO / "tools/vdev"), "-B", str(out), f"-DVDEV_ASAN={'ON' if asan else 'OFF'}"],
                    ["cmake", "--build", str(out), "-j", jobs]):
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if r.returncode:
                raise VdevError(f"virtual device build failed: {' '.join(cmd)}\n{r.stdout[-6000:]}")
    return out / "bin"


class Backend:
    """The tiny.technology API as far as the firmware uses it, in memory.

    It keeps every request, event, reply and recording for a test to look at.
    With `keep` it holds only the newest `keep` of each, no request bodies and no
    recordings: for a session that a person leaves running."""

    def __init__(self, keep: int | None = None):
        self.keep = keep
        self.requests: list[dict] = []
        self.inbox: list[dict] = []           # envelopes waiting for a poll
        self.replies: dict[str, str] = {}
        self.events: list[dict] = []
        self.media: list[bytes] = []          # what was uploaded: empty with `keep`
        self.uploads = 0
        self.unread = 0
        self.features: list[str] = []
        self.answer: object = "Hello from the virtual backend."  # str | dict (raw reply)
        self.transcript = "hello from the fixture"
        self.latency_ms = 40
        self.down: str | None = None          # "connect" | "timeout": every request fails
        self.overrides: dict[str, object] = {}  # path -> reply dict or callable
        self._n = 0

    def send(self, prompt: str) -> str:
        self._n += 1
        eid = f"env-{self._n}"
        self.inbox.append({"id": eid, "payload": {"prompt": prompt}})
        self._trim()
        return eid

    def _trim(self):
        if self.keep is None:
            return
        for seq in (self.requests, self.events, self.inbox):
            del seq[:-self.keep]
        while len(self.replies) > self.keep:
            del self.replies[next(iter(self.replies))]

    def handle(self, req: dict) -> dict:
        path = "/" + req["url"].split("://", 1)[-1].split("/", 1)[-1]
        try:
            body = json.loads(req["body"]) if req["body"] else {}
        except ValueError:
            body = {}
        self.requests.append({"path": path, "method": req["method"], "json": body if self.keep is None else {}, "t_us": req["t_us"]})
        self._trim()
        if self.down:
            return {"error": self.down}
        over = self.overrides.get(path)
        if over is not None:
            return over(req) if callable(over) else dict(over)  # type: ignore[arg-type]
        reply, status = self.route(req["method"], path, body), 200
        if reply is None:
            reply, status = {"error": "not found"}, 404
        if "chunks" in reply or "body" in reply or "status" in reply:
            return {"latency_ms": self.latency_ms, **reply}
        return {"status": status, "latency_ms": self.latency_ms, "body": json.dumps(reply)}

    def route(self, method: str, path: str, body: dict):
        if path == "/api/devices/heartbeat":
            return {"ok": True, "unread": self.unread, "features": self.features}
        if path == "/api/devices/relay" and method == "PUT":
            out, self.inbox = self.inbox[:body.get("max", 5)], self.inbox[body.get("max", 5):]
            return {"messages": out}
        if path == "/api/devices/relay" and method == "PATCH":
            self.replies[body["inReplyTo"]] = json.loads(body["payload"])["result"]
            return {"ok": True}
        if path == "/api/devices/event":
            self.events.append(body)
            return {"ok": True}
        if path == "/api/media":
            self.uploads += 1
            if self.keep is None:
                self.media.append(base64.b64decode(body["data"]))
            return {"url": f"https://plugin.tiny.technology/media/vdev-{self.uploads}"}
        if path == "/api/devices/transcribe":
            return {"text": self.transcript}
        if path == "/api/devices/ask":
            return self.answer if isinstance(self.answer, dict) else sse(self.answer)
        return None


def sse(text: str, delay_ms: float = 120) -> dict:
    """An ask answer as the backend streams it: one word per event."""
    chunks = [{"delay_ms": delay_ms, "data": "data: " + json.dumps({"t": w + " "}) + "\n\n"} for w in str(text).split()]
    chunks.append({"delay_ms": delay_ms, "data": "data: [DONE]\n\n"})
    return {"status": 200, "headers": {"Content-Type": "text/event-stream"}, "chunks": chunks}


class Device:
    """One virtual board. State (NVS, RTC memory, card) lives in its own directory."""

    def __init__(self, board: str, state: str | os.PathLike | None = None, backend: Backend | None = None,
                 inputs: dict | None = None, log: bool = True, asan: bool = False, bindir=None):
        if board not in BOARDS:
            raise VdevError(f"unknown board {board!r}: {', '.join(BOARDS)}")
        self.bin = pathlib.Path(bindir or build(asan)) / f"vdev-{board}"
        self.board = board
        self._own = state is None
        self.state_dir = pathlib.Path(state or tempfile.mkdtemp(prefix=f"vdev-{board}-"))
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.backend = backend or Backend()
        self.inputs = dict(inputs or {})
        self.networks: list[dict] = []
        self.link = True
        self._mic: dict | None = None         # the fixture playing into the microphone
        self.log_level = 3 if log else 0
        self.events: list[dict] = []
        self.resets: list[dict] = []
        self.reset_count = 0                  # `resets` may be trimmed by its reader
        self.asleep: dict | None = None
        self.info: dict = {}
        self.picture = ""                     # what the last frame() showed, for touch()
        self.t_us = 0
        self.on_event = None
        self.proc: subprocess.Popen | None = None
        try:
            self._start("poweron")
        except BaseException:  # nobody else has it, to close it
            self.close()
            raise

    # -- process ---------------------------------------------------------------
    def _start(self, reset: str, wake: str = "none", ext1: int = 0, slept_s: float = 0):
        self._err = open(self.state_dir / "stderr.txt", "w+")  # this process's only
        # Coroutine stacks defeat LeakSanitizer; leaks are counted by mem.cpp.
        env = {"ASAN_OPTIONS": "detect_leaks=0:detect_stack_use_after_return=0", **os.environ}
        self.proc = subprocess.Popen(
            [str(self.bin), "--state", str(self.state_dir), "--reset", reset, "--wake", wake, "--ext1", str(ext1),
             "--slept-us", str(int(slept_s * 1e6))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._err, env=env, text=True, encoding="utf-8", errors="replace")
        self.t_us = 0
        self.asleep = None
        self._up = False
        self.info = self._read()
        self.events.append(self.info)
        if self.on_event:
            self.on_event(self.info)
        # The world outside the board is what it was before the reset.
        if self.inputs:
            self._cmd("set", inputs=self.inputs)
        self._cmd("wifi", networks=self.networks, link=self.link)
        if self.log_level != 3:
            self._cmd("log", level=self.log_level)
        if self._mic:
            self._cmd("mic", **self._mic)

    def _read(self) -> dict:
        line = self.proc.stdout.readline()
        if not line:
            raise self._died()
        return json.loads(line)

    def _write(self, message: dict):
        try:
            self.proc.stdin.write(json.dumps(message) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError:
            raise self._died() from None

    def _died(self) -> VdevError:
        code = self.proc.wait()
        self._err.seek(0)
        return VdevError(f"{self.board} died with status {code}\n{self._err.read()[-4000:]}")

    def _hang_up(self):
        self.proc.wait()
        for f in (self.proc.stdin, self.proc.stdout, self._err):
            with contextlib.suppress(BrokenPipeError):  # what a dead process never read
                f.close()

    def _cmd(self, cmd: str, **kw) -> dict:
        if self.asleep is not None:
            raise VdevError(f"{self.board} is in deep sleep; wake it first")
        self._write({"cmd": cmd, **kw})
        while True:
            ev = self._read()
            kind = ev.get("event")
            if kind == "http":
                self._write(self.backend.handle(ev))
                continue
            if kind is None:
                self.t_us = ev.get("t_us", self.t_us)
                if not ev["ok"]:
                    raise VdevError(f"{self.board}: {cmd}: {ev.get('error')}")
                return ev
            self.events.append(ev)
            self._up = self._up or "card console ready" in ev.get("msg", "")
            if self.on_event:
                self.on_event(ev)
            if kind == "reset":
                self._after_reset(ev)
                return {"ok": True, "reset": ev["reason"], "hit": False}

    def _after_reset(self, ev: dict):
        self._hang_up()
        self.resets.append(ev)
        self.reset_count += 1
        self.inputs["rtc_epoch"] = ev["rtc_epoch"]  # the firmware may have set the chip
        self.inputs["rtc_valid"] = ev["rtc_valid"]
        self._pass(ev["t_us"] / 1e6)
        if ev["reason"] == "deepsleep":
            self.asleep = ev
        else:
            self._start(ev["reason"])

    def _pass(self, seconds: float):
        """Clocks outside the processor run on: the clock chip and the true time."""
        for k in ("rtc_epoch", "world_epoch"):
            self.inputs[k] = self.inputs.get(k, EPOCH) + seconds

    def power_cycle(self, off_s: float = 0):
        """Cut the power for `off_s`: RAM and RTC memory go. Flash, the card, e-ink
        and the battery-backed clock chip stay. Also restarts a device that died."""
        if self.asleep is None:
            if self.proc.poll() is None:
                r = self._cmd("save")
                self.inputs.update(rtc_epoch=r["rtc_epoch"], rtc_valid=r["rtc_valid"])
                self.proc.kill()
            self._pass(self.t_us / 1e6)
            self._hang_up()
        self._pass(off_s)
        self._start("poweron")

    def close(self):
        if self.proc and self.asleep is None and not self._err.closed:
            if self.proc.poll() is None:
                try:
                    self._cmd("quit")
                except VdevError:
                    self.proc.kill()
            self._hang_up()
        if self._own:
            shutil.rmtree(self.state_dir, ignore_errors=True)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    # -- time --------------------------------------------------------------------
    def run(self, ms: float, until: str | None = None) -> bool:
        """Advance virtual time. `until`: stop at the first event containing it."""
        end = self.t_us + ms * 1000
        r = self._cmd("run", ms=ms, **({"until": until} if until else {}))
        if r.get("reset") and self.asleep is None and not until:
            # The board rebooted part-way: spend the rest of the time booting.
            self.run(max(0, (end - self.resets[-1]["t_us"]) / 1000))
        return bool(r.get("hit"))

    def run_until(self, text: str, ms: float = 30000):
        """Like run(until=...), across reboots; fails if it never happens."""
        left = ms
        while left > 0:
            before, n = self.t_us, self.reset_count
            if self.run(left, until=text):
                return
            if self.asleep is not None or self.reset_count == n:
                break
            left -= (self.resets[-1]["t_us"] - before) / 1000
        raise VdevError(f"{self.board}: {text!r} not seen within {ms} ms\n" + "\n".join(self.logs()[-25:]))

    def wake(self, by: str = "ok", after_s: float = 0):
        """Leave deep sleep: a button name `after_s` into it, or "timer" when that fires."""
        if self.asleep is None:
            raise VdevError("not asleep")
        d = self.asleep["detail"]
        timer_s = d["wake_timer_us"] / 1e6
        if by == "timer":
            if not timer_s:
                raise VdevError("no timer wake is armed")
            self._pass(timer_s)
            self._start("deepsleep", "timer", slept_s=timer_s)
            return
        pin = self.info["buttons"][by]
        if pin not in d["wake_pins"]:
            raise VdevError(f"{by} (GPIO{pin}) is not a wake pin: {d['wake_pins']}")
        if timer_s and after_s >= timer_s:
            raise VdevError(f"the timer woke it after {timer_s} s")
        self._pass(after_s)
        self._start("deepsleep", "ext1", 1 << pin, slept_s=after_s)

    def boot(self, ms: float = 60000):
        """Run until this boot reaches the bench console (the end of app_main)."""
        if not self._up:
            self.run_until("card console ready", ms)

    # -- the outside world ---------------------------------------------------------
    def set(self, **inputs):
        self._cmd("set", inputs=inputs)
        self.inputs.update(inputs)

    def fault(self, name: str, count: int = 1, after: int = 0):
        """Fail `count` uses after letting `after` pass; -1 = until cleared, 0 = clear."""
        self._cmd("fault", name=name, count=count, after=after)

    def clear_faults(self):
        self._cmd("fault", name="*", count=0)

    def wifi(self, networks: list[dict] | None = None, link: bool | None = None):
        if networks is not None:
            self.networks = networks
        if link is not None:
            self.link = link
        self._cmd("wifi", networks=self.networks, link=self.link)

    def press(self, button: str = "ok", ms: float = 80, settle: float = 400):
        if button == "pwr":
            self._cmd("pmu_key", long=ms >= 1000)
            self.run(settle)
            return
        if button not in self.info["buttons"]:
            raise VdevError(f"{self.board} has no {button} button")
        self.hold(button)
        self.run(ms)
        self.release(button)
        self.run(settle)

    def hold(self, button: str):
        self._cmd("gpio", pin=self.info["buttons"][button], level=0)

    def release(self, button: str):
        self._cmd("gpio", pin=self.info["buttons"][button], level=1)

    def touch(self, down: bool, x: int, y: int, picture: str | None = None):
        """`picture`: the `self.picture` a finger was put down on, if that was not just
        now. A press that reaches the driver late does nothing if another card is there
        by then: a "touch_dropped" event says so. Nor does a tap on a picture that starts
        with "~": the firmware was still drawing it, and its buttons were not there yet."""
        self._cmd("touch", down=down, x=int(x), y=int(y), **({"picture": picture} if picture else {}))

    def touch_cut(self):
        """Take the finger away without lifting it. The controller leaves the next four
        reads unanswered, and the shipped driver forgets the finger: no tap, no swipe.
        A finger that lands meanwhile is shown to the driver after that, for as long
        as it was down."""
        self._cmd("touch", down=False, x=0, y=0, cut=True)

    def tap(self, x: int, y: int, settle: float = 200):
        self.touch(True, x, y)
        self.run(90)
        self.touch(False, x, y)
        self.run(90 + settle)

    def swipe(self, x0, y0, x1, y1, steps: int = 6, settle: float = 200):
        for i in range(steps + 1):
            self.touch(True, x0 + (x1 - x0) * i / steps, y0 + (y1 - y0) * i / steps)
            self.run(35)
        self.touch(False, x1, y1)
        self.run(90 + settle)

    def region(self, button_id: str) -> dict:
        """A published tap region, by id or label."""
        regions = self.state()["regions"]
        for r in regions:
            if button_id in (r["id"], r["label"]):
                return r
        raise VdevError(f"no region {button_id!r}: {[r['id'] or r['label'] for r in regions]}")

    def tap_id(self, button_id: str, settle: float = 200):
        """Tap the centre of a published region."""
        r = self.region(button_id)
        self.tap(r["x"] + r["w"] // 2, r["y"] + r["h"] // 2, settle)

    def tap_latency(self, button_id: str, then=None) -> tuple[int, int]:
        """Tap a card button; virtual us from release to (first changed frame,
        end of the flash). The first is the moment the inverted button is
        committed to the simulated glass, before any e-ink BUSY time. The second
        is when the button has been drawn back. `then` runs at the first."""
        r = self.region(button_id)
        x, y = r["x"] + r["w"] // 2, r["y"] + r["h"] // 2

        def on_button(e):
            return (e.get("event") == "glass" and e["x"] < r["x"] + r["w"] and r["x"] < e["x"] + e["w"]
                    and e["y"] < r["y"] + r["h"] and r["y"] < e["y"] + e["h"])

        def acked(e):
            return e.get("event") == "log" and e["msg"].startswith("tap ack ") and f'"{r["label"]}"' in e["msg"]

        def when(text, match) -> int:
            while True:
                self.run_until(text, 10000)
                for e in self.events[seen:]:
                    if match(e):
                        return e["t_us"] - t0
        self._cmd("watch_glass", on=True)
        try:
            self.touch(True, x, y)
            self.run(60)
            self.touch(False, x, y)
            t0, seen = self.t_us, len(self.events)
            first = when('"event":"glass"', on_button)
            if then:
                then()
            return first, when("tap ack ", acked)
        finally:
            self._cmd("watch_glass", on=False)

    def console(self, line: str):
        self._cmd("console", line=line)

    def card(self, card: dict, ms: float = 5000) -> dict:
        """Render a card through the bench console, as tools/render_card.py does.
        Returns the console event that reported it."""
        self.boot()
        self.console(json.dumps(card))
        self.run_until("CARD_RESULT", ms)
        done = [e for e in self.of("console") if e["text"].startswith("CARD_RESULT")][-1]
        result = done["text"].split()[1]
        if result != "ESP_OK":
            raise VdevError(f"card refused: {result}")
        return done

    def portal(self, method: str, uri: str, body: str = "") -> dict:
        r = self._cmd("portal", method=method, uri=uri, body=body)
        return r["response"]

    # -- shortcuts -------------------------------------------------------------------
    SSID = "vdev-lab"

    def enrol(self, **config):
        """Bench provisioning with a throwaway identity, then boot onto the fake relay."""
        self.wifi([{"ssid": self.SSID, "key": "not-a-secret", "rssi": -52}])
        self.boot()
        cfg = {"networks": [{"ssid": self.SSID, "key": "not-a-secret"}], "device_id": f"vdev-{self.board}",
               "token": "vdev-token-not-real", "name": f"virtual {self.board}", **config}
        self.console(json.dumps({"config": cfg}))
        self.run_until("heartbeat -> 200", 60000)

    def invoke(self, prompt: str, ms: float = 90000) -> str:
        """Send one relay verb and return the device's reply text."""
        eid = self.backend.send(prompt)
        self.run_until(f"reply {eid} -> 200", ms)
        return self.backend.replies[eid]

    # -- observation -----------------------------------------------------------------
    def state(self, wait: bool = True) -> dict | None:
        """Card, rotation, lock, tap regions, inputs. While a render holds the
        display lock: run on until it is free, or None with wait=False."""
        for _ in range(400):
            try:
                return self._cmd("state")["state"]
            except VdevError as e:
                if not str(e).endswith(": busy"):
                    raise
                if not wait:
                    return None
                self.run(50)
        raise VdevError(f"{self.board}: the display lock is stuck")

    @property
    def card_id(self) -> str:
        return self.state()["card_id"]

    def telemetry(self, reset_peak: bool = False) -> dict:
        return self._cmd("telemetry", reset_peak=reset_peak)["telemetry"]

    def of(self, kind: str) -> list[dict]:
        return [e for e in self.events if e.get("event") == kind]

    def logs(self) -> list[str]:
        return [f"{e['t_us'] / 1000:.0f} {e['level']} {e['tag']}: {e['msg']}" for e in self.of("log")]

    def frame(self, source: str = "lit") -> tuple[int, int, bytes, str]:
        """(w, h, rgb, fnv1a) of the lit glass, the "panel" RAM or the "canvas"."""
        path = self.state_dir / "frame.rgb"
        r = self._cmd("frame", path=str(path), source=source)
        self.picture = r["picture"]
        return r["w"], r["h"], path.read_bytes(), r["fnv1a"]

    def frame_hash(self) -> str:
        return self._cmd("frame")["fnv1a"]

    def png(self, path: str | os.PathLike):
        w, h, rgb, _ = self.frame()
        pathlib.Path(path).write_bytes(png(w, h, rgb))

    # -- audio -------------------------------------------------------------------------
    # A fixture is part of the room, so it outlasts a reset, and starts again from
    # its first sample then. The host microphone does not: it is off after one.
    def mic_wav(self, path: str | os.PathLike, loop: bool = False):
        self._cmd("mic", path=str(path), loop=loop)
        self._mic = {"path": str(path), "loop": loop}

    def mic(self, samples, loop: bool = False):
        path = self.state_dir / "mic.wav"
        write_wav(path, samples)
        self.mic_wav(path, loop)

    def mic_silence(self):
        """No fixture."""
        self._cmd("mic")
        self._mic = None

    def mic_host(self, on: bool):
        """Listen to mic_live() instead of the fixture, until off or the end of
        this boot. Either way, what was waiting to be heard is thrown away."""
        self._cmd("mic", host=on)

    def mic_live(self, pcm: bytes):
        """More 16 kHz s16le from the host microphone; an error while it is off."""
        self._cmd("mic", pcm_b64=base64.b64encode(pcm).decode())

    def speaker(self, clear: bool = False) -> array.array:
        """What the amplifier has played while it was on (colour boards), silence
        in an underrun included. The device keeps the newest 60 s; `clear` takes
        them out, so a long session holds only what nobody has read."""
        path = self.state_dir / "speaker.pcm"
        self._cmd("speaker", path=str(path), clear=clear)
        a = array.array("h")
        a.frombytes(path.read_bytes())
        return a


# ---- fixtures ---------------------------------------------------------------------
def png(w: int, h: int, rgb: bytes) -> bytes:
    raw = b"".join(b"\0" + rgb[y * w * 3:(y + 1) * w * 3] for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def tone(hz: float, seconds: float, amp: int = 8000) -> array.array:
    return array.array("h", (int(amp * math.sin(2 * math.pi * hz * i / RATE)) for i in range(int(RATE * seconds))))


def ramp(seconds: float) -> array.array:
    """Every sample distinct over 4 s, so a lost or repeated one is visible."""
    return array.array("h", ((i % 65535) - 32767 or 1 for i in range(int(RATE * seconds))))


def write_wav(path, samples):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(array.array("h", samples).tobytes())


def read_wav(data: bytes) -> tuple[int, array.array]:
    import io
    with wave.open(io.BytesIO(data)) as w:
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        return w.getframerate(), a


def rms(s) -> float:
    return math.sqrt(sum(v * v for v in s) / len(s)) if len(s) else 0.0


def dominant_hz(s) -> float:
    """Frequency from zero crossings: enough to tell one chime note from another."""
    crossings = [i for i in range(1, len(s)) if s[i - 1] < 0 <= s[i]]
    if len(crossings) < 2:
        return 0.0
    return RATE * (len(crossings) - 1) / (crossings[-1] - crossings[0])


def tones(events: list[dict]) -> list[tuple[int, float]]:
    """Buzzer events as (hz, ms) notes."""
    out, start = [], None
    for e in events:
        if e["hz"] and start is None:
            start = e
        elif not e["hz"] and start:
            out.append((start["hz"], (e["t_us"] - start["t_us"]) / 1000))
            start = None
    return out
