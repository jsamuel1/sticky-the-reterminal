"""The browser viewer: serve.py over its own HTTP handler, and the page's script."""
import base64
import http.client
import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from common import BOARDS, COLOUR, LIST, Backend, Scenario
from vdev import dominant_hz, read_wav, tone

import serve


class Server(Scenario):
    """Sessions without their wall-clock thread: time moves only as a test says."""

    def setUp(self):
        state = pathlib.Path(tempfile.mkdtemp(prefix="vdev-viewer-"))
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        self.addCleanup(setattr, serve, "STATE", serve.STATE)
        serve.STATE = state
        handler = type("Handler", (serve.Handler,), {"sessions": {}})
        self.sessions = handler.sessions
        srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.port = srv.server_address[1]
        self.page_ms = 1_800_000_000_000.0
        self.holding: dict[tuple, dict] = {}

    def session(self, board: str, pair: bool = False, inspect: bool = True) -> serve.Session:
        """`inspect`: with a backend that keeps recordings, unlike the viewer's own."""
        s = self.sessions[board] = serve.Session(board, fresh=not pair, **({"backend": Backend} if inspect else {}))
        s.boot(wipe=not pair, pair=pair)
        self.addCleanup(lambda: s.dev.close())
        s.dev.boot()
        s.advance(4000)
        return s

    def post(self, board: str, *ops, page: str = "a", **kw) -> dict:
        """One request, saying what the page holds after `ops`, as the page does."""
        holding = self.holding.setdefault((board, page), {})
        for o in ops:
            name = {"touch": "touch", "mic_host": "mic"}.get(o["op"], o.get("name"))
            if o.get("down") or o.get("on"):
                holding[name] = o.get("id")
            elif o["op"] == "reboot":
                holding.clear()
            elif "down" in o or "on" in o:
                holding.pop(name, None)
        kw = {"page": page, "holding": holding, **kw}
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        c.request("POST", "/", json.dumps({"board": board, "now": self.page_ms, "ops": ops, **kw}), {"X-Vdev": "1"})
        r = c.getresponse()
        out = json.loads(r.read())
        c.close()
        self.assertEqual(r.status, 200, out)
        return out

    def at(self, ms: float, **op) -> dict:
        """An action made `ms` after the last one."""
        self.page_ms += ms
        return {"at": self.page_ms, **op}

    def test_a_tap_works_in_one_batch_or_two(self):
        for b in BOARDS:
            for batched in (True, False):
                with self.subTest(board=b, batched=batched):
                    s = self.session(b)
                    r = s.dev.region("ob:next")
                    xy = {"op": "touch", "x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2}
                    down = self.at(0, down=True, **xy)
                    if batched:
                        self.post(b, down, self.at(80, down=False, **xy))
                    else:
                        self.post(b, down)
                        self.post(b, self.at(80, down=False, **xy))
                    s.advance(3000)
                    self.assertEqual(s.dev.card_id, "ob-wifi")

    def test_a_press_lasts_as_long_as_it_was_held(self):
        """The release is 80 ms younger than the press, but arrives late, with the
        wall clock's turns in between. It must not become a long press."""
        for b in COLOUR:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                s.dev.card(LIST)
                self.post(b, self.at(0, op="button", name="ok", down=True))
                for _ in range(20):
                    s.spent -= 0.2
                    s.step()
                t0 = s.dev.t_us
                self.post(b, self.at(80, op="button", name="ok", down=False))
                self.assertAlmostEqual(s.dev.t_us - t0, 80e3, delta=1e3)
                s.advance(4000)
                self.assertNotEqual(s.dev.card_id, "long-list")
                self.assertEqual(s.dev.backend.media, [], "a click was taken for push-to-talk")

    def test_time_replayed_for_the_page_is_not_run_twice(self):
        s = self.session("fnk0104s")
        s.spent = serve.time.monotonic()
        before = s.clock
        self.post("fnk0104s", self.at(0, op="touch", down=True, x=5, y=5), self.at(400, op="touch", down=False, x=5, y=5))
        s.step()
        self.assertLess(s.clock - before, 600)

    def test_a_page_that_vanishes_lets_go(self):
        s = self.session("fnk0104s")
        self.post("fnk0104s", self.at(0, op="button", name="ok", down=True), self.at(0, op="mic_host", on=True))
        s.step()
        self.assertTrue(s.following())
        s.pages["a"].seen -= serve.GONE_S
        s.step()
        self.assertFalse(s.following())
        self.assertFalse(self.post("fnk0104s")["mic_on"])

    def test_a_release_that_got_lost_ends_the_press_when_it_was_made(self):
        """The page's request with the release fails, before or after the server
        acted on it. The next one only says that nothing is held any more."""
        for b in BOARDS:
            for arrived in (False, True):
                with self.subTest(board=b, arrived=arrived):
                    s = self.session(b, pair=True)
                    s.dev.card(LIST)
                    self.post(b, self.at(0, op="button", name="ok", id=1, down=True))
                    t0 = s.dev.t_us
                    up = self.at(80, op="button", name="ok", id=1, down=False)
                    if arrived:
                        self.post(b, up)
                    self.page_ms += 3000
                    self.post(b, holding={}, lost=up["at"])
                    self.assertFalse(s.following())
                    self.assertAlmostEqual(s.dev.t_us - t0, 80e3, delta=1e3)
                    s.advance(4000)
                    self.assertEqual(s.dev.backend.media, [], "a click was taken for push-to-talk")
                    # and the finger likewise
                    s.dev.card({"type": "text", "card_id": "t", "title": "t", "body": "b", "buttons": [{"id": "a", "label": "a"}]})
                    r = s.dev.region("a")
                    xy = {"op": "touch", "id": 2, "x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2}
                    s.dev.backend.events.clear()
                    self.post(b, self.at(0, down=True, **xy))
                    up = self.at(80, down=False, **xy)
                    if arrived:
                        self.post(b, up)
                    self.page_ms += 3000
                    self.post(b, holding={}, lost=up["at"])
                    self.assertFalse(s.following())
                    s.advance(4000)
                    self.assertEqual(str(s.dev.backend.events).count("button_id=a "), 1, s.dev.backend.events)

    def test_a_new_press_does_not_stand_in_for_one_whose_end_was_lost(self):
        s = self.session("fnk0104s", pair=True)
        self.post("fnk0104s", self.at(0, op="button", name="ok", id=1, down=True))
        lost = self.at(80)["at"]
        self.page_ms += 500
        self.post("fnk0104s", holding={"ok": 2}, lost=lost)  # press 2 went missing too
        self.assertFalse(s.following())
        self.post("fnk0104s", self.at(80, op="button", name="ok", id=2, down=False))
        s.advance(4000)
        self.assertEqual(s.dev.backend.media, [])

    def test_microphone_off_that_got_lost_still_ends_it(self):
        pcm = {"op": "mic", "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}
        for b in BOARDS:
            for arrived in (False, True):
                with self.subTest(board=b, arrived=arrived):
                    s = self.session(b, pair=True)
                    self.assertTrue(self.post(b, self.at(0, op="mic_host", id=1, on=True), pcm)["mic_on"])
                    off = self.at(50, op="mic_host", id=1, on=False)
                    if arrived:
                        self.post(b, off)
                    self.page_ms += 300
                    self.assertFalse(self.post(b, pcm, holding={}, lost=off["at"])["mic_on"])
                    self.assertFalse(s.following())
                    s.dev.invoke("voice 1")
                    self.assertAlmostEqual(dominant_hz(read_wav(s.dev.backend.media[-1])[1]), 440, delta=2)

    def test_each_copy_of_the_page_answers_for_its_own_presses(self):
        s = self.session("fnk0104s")
        b = "fnk0104s"
        self.post(b, self.at(0, op="button", name="ok", id=1, down=True), self.at(0, op="mic_host", id=2, on=True))
        # Another tab neither ends them nor counts as listening,
        self.assertFalse(self.post(b, self.at(10, op="button", name="ok", id=1, down=False), page="b")["mic_on"])
        self.assertEqual(set(s.held), {"ok", "mic"})
        # nor keeps them going when the first one is gone.
        s.pages["a"].seen -= serve.GONE_S
        self.post(b, page="b")
        s.step()
        self.assertEqual(s.held, {})
        self.assertEqual(list(s.pages), ["b"])

    def test_a_request_the_page_gave_up_on_changes_nothing_later(self):
        s = self.session("fnk0104s")
        self.post("fnk0104s", request=7)
        self.post("fnk0104s", self.at(0, op="button", name="ok", id=1, down=True), self.at(0, op="set", inputs={"battery_mv": 3600}), request=6)
        self.assertEqual(s.held, {})
        self.assertNotEqual(self.post("fnk0104s", request=8, holding={})["state"]["inputs"]["battery_mv"], 3600)

    def test_a_long_session_keeps_no_recording_and_little_else(self):
        """Counted in this process: the device's own leak check cannot see it."""
        def kept(x, seen) -> int:
            """Bytes of text and data reachable from here."""
            if id(x) in seen:
                return 0
            seen.add(id(x))
            if isinstance(x, (str, bytes, bytearray)):
                return len(x)
            if isinstance(x, dict):
                return sum(kept(k, seen) + kept(v, seen) for k, v in x.items())
            if isinstance(x, (list, tuple, set)):
                return sum(kept(v, seen) for v in x)
            return kept(vars(x), seen) if type(x).__module__ in ("vdev", "serve") else 0
        pcm = {"op": "mic", "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True, inspect=False)
                backend = s.dev.backend

                def record():
                    n = backend.uploads
                    self.post(b, self.at(0, op="mic_host", id=1, on=True), self.at(0, op="verb", text="voice 1"))
                    while backend.uploads == n:
                        self.page_ms += 100
                        self.post(b, pcm)
                    self.post(b, self.at(0, op="mic_host", id=1, on=False))
                    s.advance(8000)
                for i in range(serve.LOG_EVENTS):
                    s.note({"event": "log", "t_us": 0, "level": "I", "tag": "filler", "msg": "x" * 40})
                record()
                before = kept(s, set())
                for _ in range(3):
                    record()
                self.assertEqual((backend.uploads, backend.media), (4, []))
                self.assertLess(kept(s, set()) - before, 32000, "less than one second of sound")
                for _ in range(2 * serve.KEEP):
                    self.post(b, self.at(0, op="verb", text="status"))
                    s.advance(6000)
                self.post(b, self.at(0, op="reboot"))
                s.dev.boot()
                for held in (backend.requests, backend.events, backend.inbox, backend.replies, s.dev.events, s.dev.resets):
                    self.assertLessEqual(len(held), serve.KEEP + 1)
                self.assertLessEqual(len(s.log), serve.LOG_EVENTS)
                self.assertIn(s.dev.board, self.post(b)["reply"])

    def test_the_fixture_shown_is_the_one_that_plays(self):
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                self.assertEqual(self.post(b)["fixture"], 440)
                self.assertEqual(json.loads(s.dev.invoke("miccheck 1"))["verdict"], "live")
                self.post(b, self.at(0, op="mic_fixture", tone=1000))
                self.post(b, self.at(0, op="reboot", pair=True))
                self.assertEqual(self.post(b)["fixture"], 1000)
                s.dev.invoke("voice 1")
                self.assertAlmostEqual(dominant_hz(read_wav(s.dev.backend.media[-1])[1]), 1000, delta=2)
                self.post(b, self.at(0, op="mic_fixture", tone=0))
                self.assertEqual(json.loads(s.dev.invoke("miccheck 1"))["verdict"], "SILENT")

    def test_host_microphone_stops_at_off_and_at_a_restart(self):
        pcm = {"op": "mic", "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True)

                def record(*each) -> float:
                    n = len(s.dev.backend.media)
                    self.post(b, self.at(0, op="verb", text="voice 1"))
                    while len(s.dev.backend.media) == n:
                        self.page_ms += 100
                        self.post(b, *each)
                        if not s.following():
                            s.advance(100)
                    s.advance(8000)
                    return dominant_hz(read_wav(s.dev.backend.media[-1])[1])
                self.assertTrue(self.post(b, self.at(0, op="mic_host", on=True))["mic_on"])
                self.assertAlmostEqual(record(pcm), 1000, delta=30)
                self.post(b, *[pcm] * 20)
                # Sound still on its way when it was switched off counts for nothing.
                self.assertFalse(self.post(b, pcm, self.at(0, op="mic_host", on=False), pcm)["mic_on"])
                self.assertAlmostEqual(record(pcm), 440, delta=2)
                self.post(b, self.at(0, op="mic_host", on=True), pcm)
                self.assertFalse(self.post(b, self.at(0, op="reboot"), pcm)["mic_on"])
                s.dev.boot()
                self.assertAlmostEqual(record(pcm), 440, delta=2)

    def test_power_cycle_keeps_the_room_and_its_clock(self):
        for b in ("reterminal", "amoled18"):
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                s.dev.set(sntp_ok=0)
                self.post(b, self.at(0, op="set", inputs={"battery_mv": 3600}), self.at(0, op="fault", name="nvs_write", count=-1))
                self.assertEqual(self.post(b)["state"]["faults"], ["nvs_write"])
                s.advance(120000)
                before = json.loads(s.dev.invoke("sensors"))["rtc"]
                boots = self.post(b)["boot"]
                out = self.post(b, self.at(0, op="reboot"))
                self.assertNotEqual(out["boot"], boots)
                s.dev.boot()
                out = self.post(b)
                self.assertEqual((out["state"]["inputs"]["battery_mv"], out["state"]["faults"]), (3600, []))
                self.assertGreater(json.loads(s.dev.invoke("sensors"))["rtc"], before)

    def test_sleep_lasts_by_the_wall_clock_and_the_timer_ends_it(self):
        s = self.session("reterminal", pair=True)
        s.dev.set(sntp_ok=0)
        s.dev.invoke("sleep 600")
        s.advance(20000)
        self.assertIsNotNone(self.post("reterminal")["asleep"])
        shown = s.dev.inputs["rtc_epoch"]
        s.slept -= 90
        self.post("reterminal", self.at(0, op="wake", by="ok"))
        self.assertAlmostEqual(s.dev.inputs["rtc_epoch"] - shown, 90, delta=1)
        s.dev.boot()
        s.dev.invoke("sleep 600")
        s.advance(20000)
        s.step()
        self.assertIsNotNone(s.dev.asleep)
        s.slept -= 600
        s.step()
        self.assertIsNone(s.dev.asleep)

    def test_a_dead_device_can_be_power_cycled(self):
        s = self.session("fnk0104s")
        s.dev.proc.kill()
        s.dev.proc.wait()
        s.advance(100)
        self.assertIn("died", self.post("fnk0104s")["error"])
        s.error = ""  # a poll that is the first to find out answers too
        self.assertIn("died", self.post("fnk0104s")["error"])
        self.assertEqual(self.post("fnk0104s", self.at(0, op="reboot"))["error"], "")

    def test_sound_starts_when_it_is_turned_on(self):
        s = self.session("fnk0104s")  # its boot chime has played
        s.dev.console(json.dumps({"config": {"name": "x"}}))
        self.post("fnk0104s")
        self.assertEqual(self.post("fnk0104s", sound=True)["pcm"], "")


class Page(unittest.TestCase):
    def test_script(self):
        """Queue ownership, gestures and microphone permission, in the page's own
        script. Skipped without Node, except in CI."""
        node = shutil.which("node")
        if not node and not os.environ.get("CI"):
            self.skipTest("Node is not installed")
        r = subprocess.run([node or "node", "--test", str(pathlib.Path(__file__).with_name("viewer_page_test.mjs"))],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
