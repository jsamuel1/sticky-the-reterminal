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

from common import BOARDS, COLOUR, LIST, Scenario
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

    def session(self, board: str, pair: bool = False) -> serve.Session:
        s = self.sessions[board] = serve.Session(board, fresh=not pair)
        s.boot(wipe=not pair, pair=pair)
        self.addCleanup(lambda: s.dev.close())
        s.dev.boot()
        s.advance(4000)
        return s

    def post(self, board: str, *ops, **kw) -> dict:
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
        s.seen -= serve.GONE_S
        s.step()
        self.assertFalse(s.following())
        self.assertFalse(self.post("fnk0104s")["mic_on"])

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
                self.assertEqual(out["boot"], boots + 1)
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
