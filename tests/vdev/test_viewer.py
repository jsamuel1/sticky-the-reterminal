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


PAGE = pathlib.Path(__file__).with_name("viewer_page.mjs")


def node_or_skip(test: unittest.TestCase) -> str:
    """Skipped without Node, except in CI."""
    node = shutil.which("node")
    if not node and not os.environ.get("CI"):
        test.skipTest("Node is not installed")
    return node or "node"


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
        self.seen: dict[tuple, str] = {}

    def session(self, board: str, pair: bool = False, inspect: bool = True) -> serve.Session:
        """`inspect`: with a backend that keeps recordings, unlike the viewer's own."""
        s = self.sessions[board] = serve.Session(board, fresh=not pair, **({"backend": Backend} if inspect else {}))
        s.boot(wipe=not pair, pair=pair)
        for known in (self.holding, self.seen):  # new pages with it
            for k in [k for k in known if k[0] == board]:
                del known[k]
        self.addCleanup(lambda: s.dev.close())
        s.dev.boot()
        s.advance(4000)
        return s

    def post(self, board: str, *ops, page: str = "a", **kw) -> dict:
        """One request, saying what the page holds after `ops`, and with each the
        boot that this page last heard of, as the page does."""
        holding = self.holding.setdefault((board, page), {})
        seen = self.seen.setdefault((board, page), self.sessions[board].boot_id())
        ops = tuple({"boot": seen, **o} for o in ops)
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
        self.seen[board, page] = out.get("boot", seen)
        return out

    def at(self, ms: float, /, **op) -> dict:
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
        self.assertEqual(s.owner(), "a")
        s.pages["a"].seen -= serve.GONE_S
        s.step()
        self.assertIsNone(s.owner())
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
                    self.assertIsNone(s.owner())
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
                    self.assertIsNone(s.owner())
                    s.advance(4000)
                    self.assertEqual(str(s.dev.backend.events).count("button_id=a "), 1, s.dev.backend.events)

    def test_a_new_press_does_not_stand_in_for_one_whose_end_was_lost(self):
        s = self.session("fnk0104s", pair=True)
        self.post("fnk0104s", self.at(0, op="button", name="ok", id=1, down=True))
        lost = self.at(80)["at"]
        self.page_ms += 500
        self.post("fnk0104s", holding={"ok": 2}, lost=lost)  # press 2 went missing too
        self.assertIsNone(s.owner())
        self.post("fnk0104s", self.at(80, op="button", name="ok", id=2, down=False))
        s.advance(4000)
        self.assertEqual(s.dev.backend.media, [])

    def test_microphone_off_that_got_lost_still_ends_it(self):
        pcm = {"op": "mic", "id": 1, "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}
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
                    self.assertIsNone(s.owner())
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

    def test_only_the_page_that_presses_moves_the_time(self):
        """An 80 ms press whose release is late. Meanwhile another tab polls, moves
        a slider and sends news of a lost release of its own; its clock is not
        this page's. A press held on purpose is still a long one."""
        for b in BOARDS:
            for others in (False, True):
                for held_ms, spoken in ((80, 0), (1500, 1)):
                    with self.subTest(board=b, others=others, held_ms=held_ms):
                        s = self.session(b, pair=True)
                        ok = {"op": "button", "name": "ok", "id": 1}

                        def other(ms):
                            if others:
                                now = self.page_ms + ms
                                self.post(b, page="b", now=now)
                                self.post(b, {"at": now, "op": "set", "inputs": {"battery_mv": 3700}}, page="b", now=now, lost=now)
                                self.post(b, page="c", now=5.0)
                        other(-50)
                        self.post(b, self.at(0, down=True, **ok))
                        t0 = s.dev.t_us
                        other(1000)
                        for _ in range(held_ms // 100):
                            self.page_ms += 100
                            self.post(b)
                            other(1000)
                        self.assertAlmostEqual(s.dev.t_us - t0, held_ms // 100 * 100e3, delta=1e3)
                        self.post(b, self.at(held_ms % 100, down=False, **ok))
                        self.assertAlmostEqual(s.dev.t_us - t0, held_ms * 1e3, delta=1e3)
                        s.advance(8000)
                        # Only a long press talks, except on the reTerminal, whose AI button always does.
                        self.assertEqual(s.dev.backend.uploads, spoken if b in COLOUR else 1)

    def test_only_one_page_presses_at_a_time(self):
        b = "amoled18"
        s = self.session(b)
        contenders = [{"op": "button", "name": "ok"}, {"op": "touch", "x": 5, "y": 5}, {"op": "button", "name": "pwr"}]
        for mine in ({"op": "button", "name": "ok"}, {"op": "touch", "x": 9, "y": 9}, {"op": "button", "name": "pwr"}, {"op": "mic_host"}):
            down = {"on": True} if mine["op"] == "mic_host" else {"down": True}
            up = dict.fromkeys(down, False)
            with self.subTest(held=mine):
                self.assertEqual(self.post(b, self.at(0, id=1, **mine, **down))["refused"], "")
                before = dict(s.held)
                for i, other in enumerate(contenders):
                    self.assertEqual(self.post(b, self.at(0, id=i, **other, down=True), page="b")["refused"], serve.TAKEN)
                    self.assertEqual(s.held, before)
                out = self.post(b, self.at(0, op="mic_host", id=8, on=True), page="b")
                self.assertEqual((out["refused"], out["mic_on"], s.held), (serve.TAKEN, False, before))
                self.post(b, self.at(0, id=1, **mine, **up))
                self.assertEqual(s.held, {})
                # The refused finger is still down on that page's glass: too late.
                self.post(b, self.at(0, op="touch", id=1, down=True, move=True, x=6, y=6), page="b")
                self.assertEqual(s.held, {})
                self.assertEqual(self.post(b, self.at(0, op="touch", id=9, down=True, x=6, y=6), page="b")["refused"], "")
                self.assertEqual(s.owner(), "b")
                self.post(b, self.at(0, op="touch", id=9, down=False, x=6, y=6), page="b")
                self.assertEqual(s.held, {})

    def pwr(self, down: bool, ms: float = 0, n: int = 1) -> dict:
        return self.at(ms, op="button", name="pwr", id=n, down=down)

    def pwr_heard(self, s) -> list[str]:
        """What the shipped firmware made of the PWR key, given time to notice."""
        s.advance(3000)
        return [e["msg"].split(": ")[1] for _, e in s.log if e.get("msg", "").startswith("PWR key: ")]

    def test_pwr_acts_once_when_an_accepted_press_ends(self):
        b = "amoled18"
        for ms, heard in ((80, "short"), (900, "short"), (1300, "long - sleeping")):
            for batched in (True, False):
                with self.subTest(ms=ms, batched=batched):
                    s = self.session(b, pair=True)
                    if batched:
                        self.post(b, self.pwr(True), self.pwr(False, ms))
                    else:
                        self.post(b, self.pwr(True))
                        self.page_ms += ms / 2
                        self.post(b)
                        self.assertEqual(s.owner(), "a")
                        self.post(b, self.pwr(False, ms / 2))
                    self.assertEqual(s.held, {})
                    self.post(b, self.pwr(False))  # heard twice
                    self.assertEqual(self.pwr_heard(s), [heard])
                    self.assertEqual(s.dev.asleep is not None, ms > 1000)

    def test_pwr_does_nothing_for_a_press_that_was_refused_or_cut_short(self):
        b = "amoled18"

        def refused(s):  # the other tab lets go before this one does
            self.post(b, self.at(0, op="touch", id=1, down=True, x=5, y=5), page="b")
            self.assertEqual(self.post(b, self.pwr(True))["refused"], serve.TAKEN)
            self.post(b, self.at(60, op="touch", id=1, down=False, x=5, y=5), page="b")
            self.post(b, self.pwr(False, 1300))

        def never_began(s):
            self.post(b, self.pwr(False, 1300))

        def another_press(s):
            self.post(b, self.pwr(True))
            self.post(b, self.pwr(False, 1300, n=2), holding={"pwr": 1})
            self.assertEqual(s.owner(), "a")

        def another_page(s):
            self.post(b, self.pwr(True))
            self.post(b, self.pwr(False, 1300), page="b")
            self.assertEqual(s.owner(), "a")

        def lost_end(s):
            self.post(b, self.pwr(True))
            end = self.pwr(False, 1300)
            self.post(b, holding={}, lost=end["at"])
            self.assertIsNone(s.owner())
            self.post(b, end)

        def page_gone(s):
            self.post(b, self.pwr(True))
            s.pages["a"].seen -= serve.GONE_S
            s.step()
            self.assertIsNone(s.owner())
            self.post(b, self.pwr(False, 1300))

        def restarted(s):
            self.post(b, self.pwr(True))
            self.post(b, self.at(0, op="reboot"), page="b")
            s.dev.boot()
            self.post(b, self.pwr(False, 1300))

        def restarted_itself(s):
            self.post(b, self.pwr(True))
            n = s.boots
            s.dev.console(json.dumps({"config": {"name": "x"}}))
            self.post(b, self.pwr(False, 5000))
            self.assertEqual(s.boots, n + 1)
            s.dev.boot()
        for spoil in (refused, never_began, another_press, another_page, lost_end, page_gone, restarted, restarted_itself):
            with self.subTest(spoil.__name__):
                s = self.session(b, pair=True)
                spoil(s)
                self.assertEqual(self.pwr_heard(s), [])
                self.assertIsNone(s.dev.asleep)

    def play(self, board: str, *steps):
        """These gestures in the page's own script, sent to this server."""
        r = subprocess.run([node_or_skip(self), str(PAGE), f"http://127.0.0.1:{self.port}", board, json.dumps(steps)],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_pwr_from_the_page_acts_only_for_the_pointer_or_key_that_pressed_it(self):
        b, space, shift = "amoled18", {"key": " ", "code": "Space"}, {"key": "Shift", "code": "ShiftLeft"}

        def pwr(what, **event):
            return ["PWR", what, event]
        by_pointer, by_key = pwr("pointerdown", pointerId=7), pwr("keydown", **space)
        lifted, key_up = pwr("pointerup", pointerId=7), pwr("keyup", **space)
        cancelled, other_key, other_pointer = pwr("pointercancel", pointerId=7), pwr("keyup", **shift), pwr("pointerup", pointerId=8)
        long, short = ["pass", 1300], ["pass", 80]
        for name, steps, heard in (
                ("pointer, short", [by_pointer, short, lifted], ["short"]),
                ("pointer, long", [by_pointer, long, lifted], ["long - sleeping"]),
                ("key, short", [by_key, short, key_up], ["short"]),
                ("key, long", [by_key, long, key_up], ["long - sleeping"]),
                ("cancelled", [by_pointer, long, cancelled, lifted], []),
                ("cancelled early", [by_pointer, short, cancelled, lifted], []),
                ("focus moved", [by_key, long, pwr("blur"), key_up], []),
                ("window left", [by_pointer, long, ["window", "blur", {}], lifted], []),
                ("another key", [by_key, long, other_key], []),
                ("another pointer", [by_pointer, long, other_pointer], []),
                ("cancelled, then a short one", [by_pointer, long, cancelled, ["pass", 40], by_pointer, short, lifted], ["short"]),
                ("another key, then its own", [by_key, short, other_key, long, key_up], ["long - sleeping"]),
                ("another pointer, then its own", [by_pointer, short, other_pointer, lifted], ["short"])):
            with self.subTest(name):
                s = self.session(b, pair=True)
                self.play(b, *steps)
                self.assertEqual(self.pwr_heard(s), heard)
                self.assertEqual(s.dev.asleep is not None, heard == ["long - sleeping"])

    def test_a_cancelled_button_does_not_stay_down(self):
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                self.play(b, ["AI / BOOT", "pointerdown", {"pointerId": 7}], ["pass", 900], ["AI / BOOT", "pointercancel", {"pointerId": 7}])
                self.assertEqual(s.held, {})
                s.advance(9000)
                self.assertEqual(s.dev.backend.uploads, 1)
                if b in COLOUR:  # it talks for as long as it is down
                    self.assertLess(len(s.dev.backend.media[-1]), 1.5 * 32000)

    def test_a_finger_taps_only_if_it_was_lifted(self):
        b_card = {"type": "text", "card_id": "t", "title": "t", "body": "b", "buttons": [{"id": "a", "label": "a"}]}
        for b in BOARDS:
            s = self.session(b, pair=True)

            def taps() -> int:
                nonlocal seen
                before = seen
                s.advance(3000)
                seen = s.seq
                return sum(n > before and e.get("msg", "").startswith("tap on button") for n, e in s.log)
            seen = s.seq
            s.dev.card(b_card)
            r = s.dev.region("a")
            x, y = r["x"] + r["w"] // 2, r["y"] + r["h"] // 2
            down, wait = ["glass", "pointerdown", {"pointerId": 7, "clientX": x, "clientY": y}], ["pass", 90]
            lifted, cancelled, other = (["glass", what, {"pointerId": n, "clientX": x, "clientY": y}]
                                        for what, n in (("pointerup", 7), ("pointercancel", 7), ("pointerup", 8)))
            for name, steps, n in (("lifted", [lifted], 1), ("cancelled", [cancelled, lifted], 0), ("window left", [["window", "blur", {}], lifted], 0),
                                   ("another pointer", [other], 0), ("lifted again", [lifted], 1)):
                with self.subTest(name, board=b):
                    self.play(b, down, wait, *steps)
                    if name == "another pointer":  # and then the page is gone, its finger still down
                        for page in s.pages.values():
                            page.seen -= serve.GONE_S
                        s.step()
                    self.assertEqual(s.held, {})
                    self.assertEqual(taps(), n)
            for name, cut, n in (("its end was lost", [], 1), ("so was that it was cut short", [5], 0)):
                with self.subTest(name, board=b):
                    self.post(b, self.at(0, op="touch", id=5, down=True, x=x, y=y))
                    up = self.at(90)["at"]
                    self.post(b, holding={}, lost=up, cut=cut)
                    self.assertEqual((s.held, taps()), ({}, n))
            s.dev.card(LIST)
            before, cy = s.dev.frame_hash(), s.dev.info["height"] // 2
            for cut in (True, False):
                swipe = [self.at(0, op="touch", id=6, down=True, x=100, y=cy + 60),
                         *[self.at(40, op="touch", id=6, down=True, move=True, x=100, y=cy + 60 - 30 * i) for i in range(1, 5)]]
                with self.subTest("swipe", board=b, cut=cut):
                    self.post(b, *swipe, self.at(40, op="touch", id=6, down=False, cut=cut, x=100, y=cy - 60))
                    s.advance(3000)
                    self.assertEqual(s.dev.frame_hash() == before, cut)

    def test_a_touch_that_was_cut_does_not_take_the_next_one_with_it(self):
        """Through the page, the handler and the shipped driver. The driver needs
        about 0.15 s to forget a cut finger; another one lands before that."""
        card = {"type": "text", "card_id": "t", "title": "t", "body": "b", "buttons": [{"id": i, "label": i} for i in "abc"]}
        down, up, cut = "pointerdown", "pointerup", "pointercancel"
        for b in BOARDS:
            s = self.session(b, pair=True)

            def edge(button, what):
                r = s.dev.region(button)
                return ["glass", what, {"pointerId": ord(button), "clientX": r["x"] + r["w"] // 2, "clientY": r["y"] + r["h"] // 2}]

            def tapped() -> list[str]:
                s.advance(3000)
                new, s.log = s.log, []
                return [e["msg"].split('"')[1] for _, e in new if e.get("msg", "").startswith("tap on button")]
            s.dev.card(card)
            left = [["window", "blur", {}], edge("a", up)]
            cases = [(f"{name}, {gap} ms", [edge("a", down), ["pass", 90], *end, ["pass", gap], edge("b", down), ["pass", 70], edge("b", up)], heard)
                     for name, end, heard in (("lifted", [edge("a", up)], ["a", "b"]), ("cancelled", [edge("a", cut)], ["b"]), ("window left", left, ["b"]))
                     for gap in (0, 10, 40, 100, 160)]
            cases += [
                ("three", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 10], edge("b", down), ["pass", 40], edge("b", up),
                           ["pass", 10], edge("c", down), ["pass", 40], edge("c", up)], ["b", "c"]),
                # After the first tap the reTerminal beeps for 60 ms without looking.
                ("three, with a pause", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 10], edge("b", down), ["pass", 50], edge("b", up),
                                         ["pass", 100], edge("c", down), ["pass", 40], edge("c", up)], ["b", "c"]),
                ("both cut", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 20], edge("b", down), ["pass", 20], edge("b", cut),
                              ["pass", 10], edge("c", down), ["pass", 70], edge("c", up)], ["c"]),
                ("second cut once it is on", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 20], edge("b", down), ["pass", 400], edge("b", cut)], []),
                ("last cut", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 10], edge("b", down), ["pass", 40], edge("b", up),
                              ["pass", 10], edge("c", down), ["pass", 20], edge("c", cut)], ["b"]),
                ("last cut while the one before is on", [edge("a", down), ["pass", 90], edge("a", cut), ["pass", 10], edge("b", down), ["pass", 120],
                                                        edge("b", up), ["pass", 10], edge("c", down), ["pass", 50], edge("c", cut)], ["b"]),
                ("lifted, then one cut", [edge("a", down), ["pass", 90], edge("a", up), ["pass", 5], edge("b", down), ["pass", 70], edge("b", cut)], ["a"])]
            for name, steps, heard in cases:
                with self.subTest(name, board=b):
                    tapped()
                    self.play(b, *steps)
                    self.assertEqual((tapped(), s.held), (heard, {}))
            at = {i: dict(zip("xy", (edge(i, "")[2]["clientX"], edge(i, "")[2]["clientY"]))) for i in "ab"}
            for lost_cut, heard in (([1], ["b"]), ([], ["a", "b"])):
                with self.subTest("the end of the first was lost", board=b, cut=lost_cut):
                    self.post(b, self.at(0, op="touch", id=1, down=True, **at["a"]))
                    end = self.at(90)["at"]
                    self.post(b, self.at(40, op="touch", id=2, down=True, **at["b"]), lost=end, cut=lost_cut)
                    self.post(b, self.at(70, op="touch", id=2, down=False, **at["b"]))
                    self.assertEqual(tapped(), heard)
            for phase in range(0, 30, 5):  # some of these are gone before the driver looks
                with self.subTest("cut at once", board=b, phase=phase):
                    s.advance((phase * 1000 - s.dev.t_us) % 30000 / 1000)
                    self.post(b, self.at(0, op="touch", id=1, down=True, **at["a"]), self.at(5, op="touch", id=1, down=False, cut=True, **at["a"]),
                              self.at(5, op="touch", id=2, down=True, **at["b"]), self.at(70, op="touch", id=2, down=False, **at["b"]))
                    self.assertEqual(tapped(), ["b"])
            for fault in ("i2c_timeout", "i2c_nack"):
                for cut_first in (True, False):
                    with self.subTest("on a dead bus", board=b, fault=fault, cut=cut_first):
                        self.post(b, self.at(0, op="touch", id=3, down=True, **at["a"]))
                        self.page_ms += 90
                        self.post(b)
                        s.dev.fault(fault, -1)
                        self.post(b, self.at(0, op="touch", id=3, down=False, cut=cut_first, **at["a"]))
                        self.post(b, self.at(40, op="touch", id=4, down=True, **at["b"]), self.at(70, op="touch", id=4, down=False, **at["b"]))
                        s.advance(1000)
                        s.dev.clear_faults()
                        self.assertEqual(tapped(), [], "kept for when the bus works again")
                        self.post(b, self.at(0, op="touch", id=5, down=True, **at["b"]), self.at(70, op="touch", id=5, down=False, **at["b"]))
                        self.assertEqual(tapped(), ["b"])

    def test_quick_taps_after_a_touch_that_was_cut_act_as_they_do_without_it(self):
        """The reTerminal's driver does not look for 60 ms after a tap, while it beeps.
        A tap that is made after that must not be moved into it."""
        for b in BOARDS:
            s = self.session(b, pair=True)
            s.dev.card({"type": "text", "card_id": "t", "title": "t", "body": "b", "buttons": [{"id": i, "label": i} for i in "abc"]})
            at = {i: {"x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2} for i in "abc" for r in [s.dev.region(i)]}

            def tapped(phase, gap, first) -> list[str]:
                s.advance((phase * 1000 - s.dev.t_us) % 30000 / 1000)  # where the driver is in its 30 ms round
                s.log = []
                self.post(b, *first, self.at(gap, op="touch", id=2, down=True, **at["b"]), self.at(35, op="touch", id=2, down=False, **at["b"]),
                          self.at(40, op="touch", id=3, down=True, **at["c"]), self.at(35, op="touch", id=3, down=False, **at["c"]))
                s.advance(3000)
                return [e["msg"].split('"')[1] for _, e in s.log if e.get("msg", "").startswith("tap on button")]
            for phase in (0, 11, 23):
                for gap in (40, 85, 119, 121, 150):
                    with self.subTest(board=b, phase=phase, gap=gap):
                        alone = tapped(phase, gap, [self.at(0, op="set", inputs={}), self.at(90, op="set", inputs={})])
                        after = tapped(phase, gap, [self.at(0, op="touch", id=1, down=True, **at["a"]), self.at(90, op="touch", id=1, down=False, cut=True, **at["a"])])
                        self.assertIn("b", after)
                        self.assertLessEqual(set(alone), set(after))
                        self.assertEqual(after, sorted(set(after) - {"a"}))

    def test_a_swipe_after_a_touch_that_was_cut_is_whole(self):
        for b in BOARDS:
            with self.subTest(board=b):
                shown = []
                for cut_first in (False, True):
                    s = self.session(b, pair=True)
                    s.dev.card(LIST)
                    before, cy = s.dev.frame_hash(), s.dev.info["height"] // 2
                    if cut_first:
                        self.post(b, self.at(0, op="touch", id=1, down=True, x=100, y=cy), self.at(90, op="touch", id=1, down=False, cut=True, x=100, y=cy))
                    self.post(b, self.at(40, op="touch", id=2, down=True, x=100, y=cy + 60),
                              *[self.at(40, op="touch", id=2, down=True, move=True, x=100, y=cy + 60 - 30 * i) for i in range(1, 5)],
                              self.at(40, op="touch", id=2, down=False, x=100, y=cy - 60))
                    s.advance(3000)
                    shown.append(s.dev.frame_hash())
                    self.assertNotEqual(shown[-1], before)
                self.assertEqual(*shown)

    def test_a_touch_that_comes_late_does_nothing_to_another_card(self):
        """The driver sees a waiting finger as put down on what is there by then."""
        def card(name, button, title="t"):
            return json.dumps({"type": "text", "card_id": name, "title": title, "body": "b", "buttons": [{"id": button, "label": button}]})
        rows = {**LIST, "card_id": "new"}
        for b in BOARDS:
            s = self.session(b, pair=True)
            d = s.dev
            d.set(epd_full_ms=0, epd_partial_ms=0, epd_gray_ms=0)  # or a card takes longer than the wait

            def gesture(first, gap, ops, change=None, after=0.0) -> tuple[list[str], int]:
                """`ops`: (ms, down, dy) of a second finger, `gap` after the first; `change`
                goes to the console `after` it landed. Returns the taps, and the drops."""
                r = d.region("old-action")
                x, y = r["x"] + r["w"] // 2, r["y"] + r["h"] // 2
                s.log = []
                if first:
                    d.touch(True, x, y)
                    d.run(90)
                    d.touch_cut() if first == "cut" else d.touch(False, x, y)
                    d.run(gap)
                now = 0.0
                for at, step in sorted([(at, (down, y + dy)) for at, down, dy in ops] + ([(after, None)] if change else []), key=lambda o: o[0]):
                    d.run(at - now)
                    now = at
                    d.touch(step[0], x, step[1]) if step else d.console(change)
                d.run(1500)
                taps = [e["msg"].split('"')[1] for _, e in s.log if e.get("msg", "").startswith("tap on button")]
                return taps, sum(e["event"] == "touch_dropped" for _, e in s.log)

            tap = [(0, True, 0), (90, False, 0)]
            wobble = [(0, True, 0), (30, True, -6), (90, False, -6)]
            for name, first, gap, ops, heard in (("tap", "cut", 40, tap, ["old-action"]), ("at once", "cut", 0, tap, ["old-action"]),
                                                 ("not quite still", "cut", 40, wobble, ["old-action"]),
                                                 ("after a tap", "lift", 3, tap, ["old-action"] * 2)):
                with self.subTest("the card stays", board=b, name=name):
                    d.card(json.loads(card("old", "old-action")))
                    self.assertEqual(gesture(first, gap, ops), (heard, 0))
                for change in (card("new", "new-action"), card("old", "new-action")):
                    dropped = 0
                    for after in range(0, 240, 20):
                        with self.subTest("the card changes", board=b, name=name, change=change, after=after):
                            d.card(json.loads(card("old", "old-action")))
                            taps, n = gesture(first, gap, ops, change, after)
                            self.assertNotIn("new-action", taps)
                            self.assertEqual(taps, heard[:len(taps)])
                            dropped += n
                            d.run(300)
                            r = d.region("new-action")  # and the next one works
                            s.log = []
                            d.tap(r["x"] + r["w"] // 2, r["y"] + r["h"] // 2, 1500)
                            self.assertTrue([e for _, e in s.log if e.get("msg", "").startswith('tap on button 0 "new-action"')])
                    self.assertGreater(dropped, 0)

            up = [(0, True, 0), *[(40 * i, True, -30 * i) for i in range(1, 5)], (200, False, -120)]
            for after in range(0, 200, 40):
                with self.subTest("swipe", board=b, after=after):
                    d.card(json.loads(card("old", "old-action")))
                    _, dropped = gesture("cut", 40, up, json.dumps(rows), after)
                    self.assertEqual((d.card_id, dropped), ("new", 1))
                    self.assertFalse([e for _, e in s.log if e.get("text", "").startswith("UI_TAP swipe")])
                d.swipe(100, d.info["height"] // 2 + 60, 100, d.info["height"] // 2 - 60, settle=1500)
                self.assertTrue([e for _, e in s.log if e.get("text", "").startswith("UI_TAP swipe")])

            with self.subTest("a swipe made while it was locked", board=b):
                d.card(LIST)
                d.invoke("lock")
                was = d.frame() and d.picture
                d.invoke("unlock")
                self.assertEqual(d.card_id, LIST["card_id"])  # the same card, drawn again
                for picture, scrolls in ((was, False), (None, True)):
                    s.log = []
                    y = d.info["height"] // 2 + 60
                    d.touch(True, 100, y, picture)
                    for k in range(1, 5):
                        d.run(35)
                        d.touch(True, 100, y - 30 * k)
                    d.run(35)
                    d.touch(False, 100, y - 120)
                    d.run(1500)
                    self.assertEqual(any(e.get("text", "").startswith("UI_TAP swipe") for _, e in s.log), scrolls)

    def test_two_swipes_after_a_touch_that_was_cut_both_scroll(self):
        """The first draws the list again, while the second is waiting."""
        for b in BOARDS:
            shown = []
            for cut_first in (False, True):
                with self.subTest(board=b, cut=cut_first):
                    d = self.device(b)
                    d.set(epd_full_ms=0, epd_partial_ms=0, epd_gray_ms=0)
                    d.card(LIST)
                    y = d.info["height"] // 2
                    if cut_first:
                        d.touch(True, 100, y)
                        d.run(90)
                        d.touch_cut()
                        d.run(5)
                    for _ in range(2):
                        for i in range(5):
                            d.touch(True, 100, y + 60 - 30 * i)
                            d.run(35)
                        d.touch(False, 100, y - 60)
                        d.run(60)
                    d.run(3000)
                    shown.append(d.frame_hash())
                    self.assertEqual(d.of("touch_dropped"), [])
            self.assertEqual(*shown)

    def test_a_touch_is_for_the_picture_the_page_showed(self):
        """The page asks for a picture now and then, and its touch can be late."""
        def card(name, button):
            return {"type": "text", "card_id": name, "title": "t", "body": "b", "buttons": [{"id": button, "label": button}]}
        for b in BOARDS:
            s = self.session(b, pair=True)
            s.dev.card(card("old", "old-action"))
            r = s.dev.region("old-action")
            xy = {"op": "touch", "x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2}
            for replaced, name in ((None, "old"), ("new", "new"), ("old", "old")):
                with self.subTest(board=b, replaced=replaced):
                    s.dev.card(card("old", "old-action"))
                    picture = self.post(b)["picture"]
                    if replaced:
                        s.dev.card(card(replaced, "new-action"))
                    s.log = []
                    self.post(b, self.at(0, id=1, down=True, picture=picture, **xy), self.at(80, id=1, down=False, **xy))
                    s.advance(3000)
                    taps = [e["msg"].split('"')[1] for _, e in s.log if e.get("msg", "").startswith("tap on button")]
                    self.assertEqual((taps, s.dev.card_id, s.held), ([] if replaced else ["old-action"], name, {}))
                    self.assertEqual(sum(e["event"] == "touch_dropped" for _, e in s.log), bool(replaced))
            with self.subTest("nonsense", board=b):
                self.assertIn("not a picture", self.post(b, self.at(0, id=2, down=True, picture="x", **xy))["error"])

    def test_a_picture_still_being_drawn_takes_no_tap(self):
        """The panel shows a new card before the firmware publishes its buttons. The same
        pixels work from then on."""
        def card(name):
            return {"type": "text", "card_id": name, "title": name, "body": "b", "buttons": [{"id": name + "-action", "label": name + "-action"}]}
        for b, fault in (("reterminal", None), ("reterminal", "epd_busy_stuck"), *((b, "lcd_stall") for b in COLOUR)):
            s = self.session(b, pair=True)
            d = s.dev
            d.card(card("old"))
            r = d.region("old-action")
            xy = {"op": "touch", "x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2}
            old = self.post(b)

            def tap(picture) -> list[str]:
                s.log = []
                self.post(b, self.at(0, id=1, down=True, picture=picture, **xy), self.at(95, id=1, down=False, **xy))
                s.advance(12000)
                self.assertEqual(s.held, {})
                return [e["msg"].split('"')[1] for _, e in s.log if e.get("msg", "").startswith("tap on button")]

            def draw() -> dict:
                """The first poll that shows any of the new card."""
                if fault:
                    d.fault(fault, 1, 0 if b == "reterminal" else 3)  # a colour card comes in strips
                d.console(json.dumps(card("new")))
                for _ in range(100):
                    s.advance(10)
                    out = self.post(b)
                    if out["frame"] != old["frame"]:
                        return out
                self.fail("nothing was drawn")
            with self.subTest("touched while it is drawn", board=b, fault=fault):
                part = draw()
                self.assertEqual(part["picture"], "~" + old["picture"])
                self.assertEqual(tap(part["picture"]), [])
                self.assertEqual(sum(e["event"] == "touch_dropped" for _, e in s.log), 1)
            with self.subTest("touched just before", board=b, fault=fault):
                d.card(card("old"))
                old = self.post(b)
                draw()
                self.assertEqual(tap(old["picture"]), ["old-action"])
            with self.subTest("touched when it is over", board=b, fault=fault):
                d.card(card("old"))
                old = self.post(b)
                draw()
                s.advance(12000)
                now = self.post(b)
                if fault:  # taken back
                    self.assertEqual((now["frame"], now["picture"]), (old["frame"], old["picture"]))
                else:
                    self.assertEqual((now["frame"], now["state"]["card_id"]), (part["frame"], "new"))
                self.assertEqual(tap(now["picture"]), ["old-action" if fault else "new-action"])

    def test_a_card_that_flashes_a_button_is_still_that_card(self):
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                s.dev.card({"type": "text", "card_id": "t", "title": "t", "body": "b", "buttons": [{"id": i, "label": i} for i in "ab"]})
                still = self.post(b)
                for n, button in enumerate("ab"):
                    r = s.dev.region(button)
                    xy = {"op": "touch", "id": n, "x": r["x"] + r["w"] // 2, "y": r["y"] + r["h"] // 2}
                    self.post(b, self.at(0, down=True, picture=self.post(b)["picture"], **xy), self.at(80, down=False, **xy))
                    for _ in range(40):  # the reTerminal beeps first
                        out = self.post(b)
                        if out["frame"] != still["frame"]:
                            break
                        s.advance(10)
                    self.assertNotEqual(out["frame"], still["frame"])
                    self.assertEqual(out["picture"], still["picture"])
                s.advance(4000)
                self.assertEqual([e["msg"].split('"')[1] for _, e in s.log if e.get("msg", "").startswith("tap on button")], ["a", "b"])

    def test_a_swipe_from_the_page_is_for_the_card_it_began_on(self):
        for b in BOARDS:
            s = self.session(b, pair=True)
            d = s.dev
            y = d.info["height"] // 2 + 60

            def swipe(change=None, during=False) -> bool:
                """Did it scroll? `during`: it begins once the new card shows, before its commit,
                and is not for anything: the firmware may still take that card back."""
                d.card(LIST)
                old = self.post(b)
                if during:
                    d.console(json.dumps(change))
                    while self.post(b)["frame"] == old["frame"]:
                        s.advance(10)
                s.log = []
                self.post(b, self.at(0, op="touch", id=1, down=True, x=100, y=y, picture=self.post(b)["picture"]))
                self.post(b, self.at(45, op="touch", id=1, down=True, move=True, x=100, y=y - 30))
                if change and not during:
                    d.console(json.dumps(change))
                self.post(b, *[self.at(40, op="touch", id=1, down=True, move=True, x=100, y=y - 30 * i) for i in (2, 3, 4)],
                          self.at(40, op="touch", id=1, down=False, x=100, y=y - 120))
                s.advance(9000)
                self.assertEqual((d.card_id, s.held), ((change or LIST)["card_id"], {}))
                return any("scroll -> " in e.get("msg", "") for _, e in s.log)
            again = {**LIST, "title": "tomorrow"}
            with self.subTest(board=b):
                self.assertTrue(swipe())
                self.assertTrue(swipe(again))
                self.assertFalse(swipe({**LIST, "card_id": "new"}))
                if b == "reterminal":
                    self.assertFalse(swipe(again, during=True))
                    self.assertFalse(swipe({**again, "card_id": "new"}, during=True))
                    self.assertTrue(swipe())

    def test_a_gesture_on_a_card_that_failed_does_nothing_to_the_one_that_came_back(self):
        """Made on what the panel shows of a new card, whenever the finger gets there; the
        refresh then fails and the old card is back. On that, or before, each one works."""
        new = json.dumps({**LIST, "card_id": "new", "title": "replacement"})
        for b, fault in (("reterminal", ("epd_busy_stuck", 1)), *((b, ("lcd_stall", 1, 3)) for b in COLOUR)):
            s = self.session(b, pair=True)
            d = s.dev
            w, h = d.info["width"], d.info["height"]
            ways = {"scroll": (100, h // 2 + 65, 0, -120), "sideways": (w // 2 + 70, h // 2, -140, 0),
                    "back": (10, h // 2, 140, 0), "home": (w // 2, h - 8, 0, -152)}
            for way, (x, y, dx, dy) in ways.items():
                for on, wait in (("old", 0), ("new", 0), ("new", 60), ("new", 12000)):
                    with self.subTest(board=b, way=way, on=on, wait=wait):
                        d.invoke("page home")  # so that back has somewhere to go
                        d.card({**LIST, "card_id": "old"})
                        s.advance(300)
                        old = snap = self.post(b)
                        if on == "new":
                            d.fault(*fault)
                            d.console(new)
                            for _ in range(100):
                                s.advance(10)
                                snap = self.post(b)
                                if snap["frame"] != old["frame"]:
                                    break
                            self.assertEqual(snap["picture"], "~" + old["picture"])
                            s.advance(wait)

                        def swipe(picture) -> bool:
                            s.log = []
                            self.post(b, self.at(0, op="touch", id=1, x=x, y=y, down=True, picture=picture),
                                      *[self.at(40, op="touch", id=1, x=x + dx * i // 4, y=y + dy * i // 4, down=True, move=True) for i in range(1, 5)],
                                      self.at(40, op="touch", id=1, x=x + dx, y=y + dy, down=False))
                            s.advance(16000)
                            self.assertEqual(s.held, {})
                            return any("UI_TAP swipe" in e.get("text", "") for _, e in s.log)
                        if on == "new":
                            self.assertFalse(swipe(snap["picture"]))
                            self.assertEqual(sum(e["event"] == "touch_dropped" for _, e in s.log), 1)
                            snap = self.post(b)
                            self.assertEqual(snap["picture"], old["picture"])  # nothing was committed
                        self.assertTrue(swipe(snap["picture"]))
                        self.assertNotEqual(self.post(b)["picture"], old["picture"])

    def test_a_button_the_board_lacks_is_an_error(self):
        for b, name in (("reterminal", "pwr"), ("fnk0104s", "pwr"), ("amoled18", "up")):
            with self.subTest(board=b):
                s = self.session(b)
                out = self.post(b, self.at(0, op="button", name=name, id=1, down=True))
                self.assertEqual((out["error"], s.held), (f"{b} has no {name} button", {}))

    EVERY = ({"op": "set", "inputs": {"battery_mv": 3660}}, {"op": "link", "up": False}, {"op": "fault", "name": "nvs_write", "count": -1},
             {"op": "mic_fixture", "tone": 0}, {"op": "verb", "text": "status"}, {"op": "touch", "id": 1, "down": True, "x": 5, "y": 5},
             {"op": "button", "name": "ok", "id": 2, "down": True}, {"op": "mic_host", "id": 3, "on": True})

    def untouched(self, s):
        self.assertEqual((s.held, s.fixture, s.dev.link, s.dev.backend.inbox), ({}, 440, True, []))
        state = s.dev.state()
        self.assertEqual(state["faults"], [])
        self.assertNotEqual(state["inputs"]["battery_mv"], 3660)

    def test_an_action_does_nothing_to_a_later_boot(self):
        for b in BOARDS:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                self.post(b)
                self.post(b, self.at(0, op="reboot"), page="b")
                s.dev.boot()
                old = self.seen[b, "a"]
                for op in ({"op": "clear_faults"}, {"op": "wake"}, {"op": "button", "name": "pwr", "id": 9, "down": True}, *self.EVERY):
                    self.assertEqual(self.post(b, self.at(0, boot=old, **op))["refused"], serve.STALE, op)
                    self.assertEqual(self.post(b, self.at(0, **{**op, "boot": ""}))["refused"], serve.STALE, op)
                self.untouched(s)
                # Having seen the new boot, the same page can do all of it,
                for op in self.EVERY:
                    self.assertEqual(self.post(b, self.at(0, **op))["refused"], "", op)
                self.assertEqual(set(s.held), {"touch", "ok", "mic"})
                self.assertEqual(s.dev.state()["inputs"]["battery_mv"], 3660)
                # and a restart is for whatever is there.
                self.assertEqual(self.post(b, self.at(0, op="reboot", boot=old))["refused"], "")
                self.assertNotEqual(self.seen[b, "a"], old)

    def test_a_restart_inside_a_batch_stops_the_rest_of_it(self):
        def by_page(s, b):
            return [self.at(0, op="reboot")]

        def by_firmware(s, b):  # provisioning ends in a restart, in the time before the next action
            s.dev.console(json.dumps({"config": {"name": "x"}}))
            return [self.at(0, op="touch", id=7, down=True, x=1, y=1),
                    self.at(5000, op="touch", id=7, down=True, move=True, x=2, y=2)]
        for b in BOARDS:
            for restart in (by_page, by_firmware):
                with self.subTest(board=b, restart=restart.__name__):
                    s = self.session(b, pair=True)
                    n = s.boots
                    out = self.post(b, *restart(s, b), *[self.at(0, **op) for op in self.EVERY])
                    self.assertEqual((s.boots, out["refused"]), (n + 1, serve.STALE))
                    s.dev.boot()
                    self.untouched(s)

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
        pcm = {"op": "mic", "id": 1, "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}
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
                        if not s.owner():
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

    def test_permission_to_listen_ends_with_the_boot_it_was_given_to(self):
        def sleep(s):
            s.dev.backend.send("sleep 600")
            for _ in range(200):
                self.page_ms += 100
                self.post(s.board, sound_of(1))
                if s.dev.asleep:
                    break
            self.assertIsNotNone(s.dev.asleep)
            self.assertFalse(self.post(s.board)["mic_on"], "asleep")

        def timer_wake(s):
            sleep(s)
            s.slept -= 600
            s.step()

        def button_wake(s):
            sleep(s)
            self.post(s.board, self.at(0, op="wake", by="ok"), page="b")

        def firmware_restart(s):
            s.dev.console(json.dumps({"config": {"name": "x"}}))
            self.page_ms += 5000
            self.post(s.board, sound_of(1))

        def another_tab(s):
            self.post(s.board, self.at(0, op="reboot"), page="b")

        def death(s):
            s.dev.proc.kill()
            s.dev.proc.wait()
            self.page_ms += 100
            self.assertFalse(self.post(s.board, sound_of(1))["mic_on"])
            self.post(s.board, self.at(0, op="reboot"), page="b")

        def sound_of(n):
            return {"op": "mic", "id": n, "pcm": base64.b64encode(tone(1000, 0.1).tobytes()).decode()}

        def heard(s, *each) -> float:
            n = len(s.dev.backend.media)
            s.dev.backend.send("voice 1")
            while len(s.dev.backend.media) == n:
                self.page_ms += 100
                self.post(s.board, *each)
                if not s.owner():
                    s.advance(100)
            s.advance(8000)
            return dominant_hz(read_wav(s.dev.backend.media[-1])[1])
        for b in BOARDS:
            for end in (timer_wake, button_wake, firmware_restart, another_tab, death):
                with self.subTest(board=b, end=end.__name__):
                    s = self.session(b, pair=True)
                    self.assertTrue(self.post(b, self.at(0, op="mic_host", id=1, on=True), sound_of(1))["mic_on"])
                    old = self.seen[b, "a"]
                    end(s)
                    s.dev.boot()
                    self.assertNotEqual(s.boot_id(), old)
                    self.assertFalse(self.post(b, sound_of(1))["mic_on"])
                    with self.assertRaises(serve.VdevError):
                        s.dev.mic_live(b"\0\0")
                    # The browser's permission can come late, for the boot that was asked.
                    out = self.post(b, self.at(0, op="mic_host", id=2, on=True, boot=old), sound_of(2))
                    self.assertEqual((out["mic_on"], out["refused"]), (False, serve.STALE))
                    self.assertAlmostEqual(heard(s, sound_of(1), sound_of(2)), 440, delta=2)
                    # Asked again, it listens to that permission's sound and no other.
                    self.assertTrue(self.post(b, self.at(0, op="mic_host", id=3, on=True))["mic_on"])
                    self.assertEqual(heard(s, sound_of(1)), 0)
                    self.assertAlmostEqual(heard(s, sound_of(3)), 1000, delta=30)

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

    def test_sound_turned_on_again_starts_from_there(self):
        for b in COLOUR:
            with self.subTest(board=b):
                s = self.session(b, pair=True)
                self.post(b, sound=1)
                s.dev.backend.send("say hello")
                s.advance(8000)
                self.post(b, page="b")  # another tab's poll takes the sound from the device
                self.assertEqual(self.post(b, sound=2)["pcm"], "", "sound of the window before")
                s.dev.backend.send("say hello")
                s.advance(8000)
                self.assertGreater(len(self.post(b, sound=2)["pcm"]), 1000)

    def test_every_tab_that_listens_hears_all_of_it(self):
        s = self.session("fnk0104s", pair=True)
        heard = {"a": b"", "b": b""}
        for page in heard:
            self.post("fnk0104s", page=page, sound=True)
        s.dev.backend.send("say hello")
        for i in range(80):
            s.advance(100)
            self.post("fnk0104s", page="c")
            for page in ("a", "b") if i % 3 else ("b",):
                heard[page] += base64.b64decode(self.post("fnk0104s", page=page, sound=True)["pcm"])
        self.assertGreater(len(heard["a"]), 1000)
        self.assertEqual(heard["a"], heard["b"])


class Page(unittest.TestCase):
    def test_script(self):
        """Queue ownership, gestures, sound and microphone permission, in the page's
        own script."""
        r = subprocess.run([node_or_skip(self), "--test", str(PAGE.with_name("viewer_page_test.mjs"))],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
