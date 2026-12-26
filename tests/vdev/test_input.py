"""Touch, buttons and the lock, through each board's own controller."""
import json
import unittest

from common import COLOUR, LIST, Scenario, VdevError, each
from vdev import tone


def card(name: str, *buttons: str) -> dict:
    return {"type": "text", "card_id": name, "title": name, "body": "b", "buttons": [{"id": b, "label": b} for b in buttons]}


def button_pixels(d, button: str) -> bytes:
    r, (w, _, rgb, _) = d.region(button), d.frame("panel")
    return b"".join(rgb[(y * w + r["x"]) * 3:(y * w + r["x"] + r["w"]) * 3] for y in range(r["y"], r["y"] + r["h"]))


class Input(Scenario):
    @each(enrolled=False)
    def test_tap_walks_the_onboarding(self, d):
        d.tap_id("ob:next")
        d.run(3000)
        self.assertEqual(d.card_id, "ob-wifi")
        d.tap_id("ob:back")
        d.run(3000)
        self.assertEqual(d.card_id, "ob-welcome")

    @each(*COLOUR, enrolled=False)
    def test_boot_grace_ignores_the_first_touches(self, d):
        """kBootGraceMs: a palm on the glass at power-on is not a choice."""
        d.power_cycle()
        d.boot()
        d.tap_id("ob:next")
        d.run(2500)
        self.assertEqual(d.card_id, "ob-welcome")
        d.tap_id("ob:next")
        d.run(2500)
        self.assertEqual(d.card_id, "ob-wifi")

    @each()
    def test_tap_lands_where_the_picture_is_after_rotation(self, d):
        for deg in (0, 90, 180, 270):
            d.invoke(f"rotate {deg}")
            d.card({"type": "text", "card_id": "ask", "title": "t", "body": "b",
                    "buttons": [{"id": "left", "label": "left"}, {"id": "right", "label": "right"}]})
            d.backend.events.clear()
            d.tap_id("right")
            d.run_until("event device_note", 10000)  # sent on the 5 s relay poll
            self.assertIn("right", str(d.backend.events), f"{d.board} at {deg}")
            self.assertNotIn("left", str(d.backend.events))

    @each()
    def test_tap_shows_at_once_and_the_flash_ends_later(self, d):
        """The two ends of tiny_display_flash_button, which the benchmark reports."""
        d.card({"type": "text", "card_id": "ask", "title": "t", "body": "b",
                "buttons": [{"id": "left", "label": "left"}, {"id": "right", "label": "right"}]})
        seen = []
        before = button_pixels(d, "right")
        first, done = d.tap_latency("right", then=lambda: seen.append(button_pixels(d, "right")))
        self.assertNotEqual(seen[0], before, "nothing had changed at the first frame")
        self.assertEqual(button_pixels(d, "right"), before, "not drawn back at the end")
        # Touch polling, then a 220 ms hold plus two e-ink waveforms.
        self.assertLessEqual(first, 100e3)
        busy = 2 * 400e3 if d.info["caps"]["eink"] else 0
        self.assertAlmostEqual(done - first, 220e3 + busy, delta=15e3)

    @each()
    def test_swipe_scrolls(self, d):
        d.card(LIST)
        before = d.frame_hash()
        x, h = d.info["width"] // 2, d.info["height"]
        d.swipe(x, h * 0.6, x, h * 0.35, settle=2500)
        self.assertEqual(d.card_id, "long-list")
        self.assertNotEqual(d.frame_hash(), before)
        self.assertGlassShowsCanvas(d)

    @each()
    def test_a_swipe_does_nothing_to_a_card_that_came_after_it_began(self, d):
        """Wherever the new card gets in: under the finger, or while the swipe waits for
        the action task, or beeps. The same card drawn again meanwhile is still the same card."""
        fresh = {**LIST, "card_id": "other"}
        x, y = d.info["width"] // 2, d.info["height"] // 2 + 60
        moves = {"up": (0, -30), "sideways": (-35, 0), "back": (35, 0), "home": (0, -38)}
        starts = {"back": (10, y), "home": (x, d.info["height"] - 8), "sideways": (x + 70, y)}

        def swipe(way, change, after) -> str:
            d.card(LIST)
            d.run(300)
            (x0, y0), (dx, dy) = starts.get(way, (x, y)), moves[way]
            events = [(40 * i, (True, x0 + dx * i, y0 + dy * i)) for i in range(5)] + [(200, (False, x0 + dx * 4, y0 + dy * 4))]
            n, now = len(d.events), 0
            for at, step in sorted(events + ([(after, None)] if change else []), key=lambda e: e[0]):
                d.run(at - now)
                now = at
                d.touch(*step) if step else d.console(json.dumps(change))
            d.run(6000)
            self.assertTrue(any(e.get("text", "").startswith("UI_TAP swipe") for e in d.events[n:]), "no swipe")
            return d.card_id
        for busy in ((0, 1500) if d.info["caps"]["eink"] else (0,)):  # e-ink BUSY: also released before the commit
            d.set(epd_full_ms=busy, epd_partial_ms=busy // 4, epd_gray_ms=busy)
            d.card(fresh)
            d.run(300)
            untouched = d.frame_hash()
            for way in moves:
                self.assertNotEqual((swipe(way, None, 0), d.frame_hash()), ("long-list", untouched), way)
                for after in (20, 100, 190, 230, 250):
                    with self.subTest(way=way, busy=busy, after=after):
                        self.assertEqual((swipe(way, fresh, after), self.scrolled(d)), ("other", 0))
            with self.subTest("the same card again", busy=busy):
                self.assertEqual(swipe("up", LIST, 100), "long-list")
                self.assertGreater(self.scrolled(d), 0)

    def scrolled(self, d) -> int:
        """How far down the list is, from the receipt of a swipe up that starts there."""
        x, y = d.info["width"] // 2, d.info["height"] // 2
        d.invoke(f"swipe {x} {y} {x} {y - 60}")
        said = [m for m in d.logs() if "scroll -> " in m][-1]
        return int(said.split("scroll -> ")[1].split("/")[0]) - 60

    @each()
    def test_a_swipe_waits_for_the_action_before_it_and_then_looks_again(self, d):
        """A tap opens a page that is slow to come; the swipe is made on the old card."""
        d.set(epd_full_ms=0, epd_partial_ms=0, epd_gray_ms=0)
        d.card({**LIST, "buttons": [{"id": "m:inbox", "label": "messages"}]})
        d.backend.overrides["/api/devices/messages"] = {"status": 200, "latency_ms": 1500, "body": '{"threads": []}'}
        d.tap_id("messages", settle=0)
        x, y = d.info["width"] // 2, d.info["height"] // 2
        d.swipe(x, y, x, y - 90, settle=0)
        self.assertEqual(d.card_id, "long-list", "the page came too soon to test anything")
        d.run(9000)
        self.assertNotEqual(d.card_id, "long-list")
        self.assertTrue(any("swipe gesture" in m and "ESP_ERR_INVALID_STATE" in m for m in d.logs()), d.logs()[-8:])

    @each()
    def test_a_swipe_during_which_the_device_turned_does_nothing(self, d):
        d.card(LIST)
        x, y = d.info["width"] // 2, d.info["height"] // 2
        d.touch(True, x, y)
        d.run(60)
        d.backend.send("rotate 180")
        d.run_until("rotation -> 180", 20000)
        turned = d.frame_hash()
        for i in range(1, 4):
            d.touch(True, x, y - 40 * i)
            d.run(40)
        d.touch(False, x, y - 120)
        d.run(3000)
        self.assertTrue(any("swipe gesture" in m and "ESP_ERR_INVALID_STATE" in m for m in d.logs()))
        self.assertEqual(d.frame_hash(), turned)

    @each("reterminal")
    def test_the_flash_of_a_tap_is_not_drawn_on_the_next_card(self, d):
        """The panel is busy with a new card as the finger lifts, 100 ms in. The tap counts
        for the old one if that is still there, then beeps for 60 ms, and its flash waits for
        the panel. Wherever in this the new card is committed, it is left alone."""
        new = card("new", "new-action")
        d.card(new)
        d.run(500)
        right, in_the_beep = button_pixels(d, "new-action"), 0
        for busy in (40, 80, 100, 110, 120, 130, 140, 150, 160, 180, 220, 400, 1500):
            with self.subTest(busy=busy):
                d.set(epd_full_ms=busy, epd_partial_ms=busy, epd_gray_ms=busy)
                d.card(card("old", "old-action"))
                d.run(300)
                r = d.region("old-action")
                x, y = r["x"] + r["w"] // 2, r["y"] + r["h"] // 2
                d.backend.events.clear()
                n = len(d.logs())
                d.touch(True, x, y)
                d.run(60)
                d.console(json.dumps(new))
                d.run(100)
                d.touch(False, x, y)
                d.run(8000)
                logs = d.logs()[n:]
                at = {k: next((i for i, m in enumerate(logs) if k in m), -1) for k in ("card rendered", "tap on button", "tap ack")}
                self.assertNotIn("new-action", str(d.backend.events))
                if at["tap on button"] < 0:  # it was gone before the finger was
                    self.assertLess(busy, 100)
                    self.assertEqual((at["tap ack"], d.backend.events), (-1, []))
                else:
                    self.assertIn("button_id=old-action", str(d.backend.events))
                    self.assertIn("skipped", logs[at["tap ack"]])
                    in_the_beep += at["card rendered"] < at["tap on button"]
                self.assertEqual((d.card_id, button_pixels(d, "new-action")), ("new", right))
        self.assertGreater(in_the_beep, 0, "no card came during the beep")

    @each()
    def test_a_tapped_network_is_not_looked_up_in_the_next_scan(self, d):
        """A row is known by its number: tapped while [Rescan] is still at work, it must
        not join whatever that scan put there."""
        home = {"ssid": d.SSID, "key": "not-a-secret", "rssi": -52}
        shop, trap = ({"ssid": name, "open": True, "rssi": -60} for name in ("shop", "trap"))
        d.wifi([home, shop])
        for rescan, name in (True, "shop"), (False, "trap"):  # which is there from then on
            with self.subTest(rescan=rescan):
                d.invoke("page wifi")
                d.run(5000)
                row = next(r for r in d.state()["regions"] if r["label"].startswith(name))
                n = len(d.logs())
                if rescan:
                    d.wifi([home, trap])
                    d.tap_id("Rescan", settle=0)
                d.tap(row["x"] + row["w"] // 2, row["y"] + row["h"] // 2, 12000)
                said = [m for m in d.logs()[n:] if "wifi join" in m or "refused: another card" in m]
                self.assertEqual(len(said), 1, d.logs()[n:])
                self.assertIn('row "w:1" refused' if rescan else f'wifi join "{name}"', said[0])

    @each()
    def test_dead_touch_controller_leaves_the_rest_working(self, d):
        chip = "i2c_timeout:" + {"reterminal": "gt911", "fnk0104s": "ft6336", "amoled18": "cst820"}[d.board]
        d.card(LIST)
        d.fault(chip, -1)
        before = d.frame_hash()
        d.swipe(100, 300, 100, 150)
        self.assertEqual(d.frame_hash(), before)
        self.assertIn(d.board, d.invoke("status"))
        d.fault(chip, 0)
        d.run(3000)
        d.swipe(100, 300, 100, 150, settle=2500)
        self.assertNotEqual(d.frame_hash(), before, "touch did not come back")

    @each(*COLOUR)
    def test_garbage_touch_frames_are_not_taps(self, d):
        d.card({"type": "text", "card_id": "b", "title": "t", "body": "b", "buttons": ["one", "two"]})
        d.backend.events.clear()
        d.fault("touch_garbage", 20)
        d.run(2000)
        self.assertEqual([e for e in d.backend.events if "one" in str(e) or "two" in str(e)], [])

    @each()
    def test_talk_gesture_differs_by_board(self, d):
        """Colour boards: hold = push-to-talk, click = home. reTerminal: the reverse."""
        eink = d.info["caps"]["eink"]
        d.mic(tone(440, 20), loop=True)
        d.press("ok", ms=80 if eink else 2500, settle=0)
        d.run_until("AI button ask", 60000)
        seconds = (len(d.backend.media[-1]) - 44) / 32000
        if eink:
            self.assertEqual(seconds, 6)
        else:
            self.assertTrue(1 < seconds < 2.5, seconds)  # as long as it was held
        d.card(LIST)
        d.press("ok", ms=2500 if eink else 80, settle=3000)
        self.assertEqual(len(d.backend.media), 1)
        self.assertNotEqual(d.card_id, "long-list")

    def test_page_buttons_exist_only_on_the_reterminal(self):
        d = self.device("reterminal")
        d.card(LIST)
        before = d.frame_hash()
        d.press("down", settle=3000)
        self.assertNotEqual(d.frame_hash(), before)
        for b in COLOUR:
            with self.assertRaisesRegex(VdevError, "no down button"):
                self.device(b).press("down")

    def test_power_key_exists_only_on_the_amoled(self):
        d = self.device("amoled18")
        d.press("pwr", settle=3000)
        self.assertTrue(any("PWR key: short" in line for line in d.logs()))
        with self.assertRaisesRegex(VdevError, "no PMU key"):
            self.device("fnk0104s").press("pwr")

    @each()
    def test_lock_blocks_inputs_and_microphone_but_not_the_owner(self, d):
        d.card(LIST)
        d.invoke("lock")
        before = d.frame_hash()
        d.swipe(100, 300, 100, 150)
        self.assertEqual(d.frame_hash(), before)
        self.assertIn("pocket-locked", d.invoke("miccheck 1"))
        if d.board == "reterminal":  # the only body with an on-device way out
            d.hold("up")
            d.hold("down")
            d.run(1400)
            d.release("up")
            d.release("down")
            d.run(3000)
        else:
            d.invoke("unlock")
        self.assertFalse(d.state()["locked"])


if __name__ == "__main__":
    unittest.main()
