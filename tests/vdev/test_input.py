"""Touch, buttons and the lock, through each board's own controller."""
import unittest

from common import COLOUR, LIST, Scenario, VdevError, each
from vdev import tone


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
        r, seen = d.region("right"), []

        def button() -> bytes:
            w, _, rgb, _ = d.frame("panel")
            return b"".join(rgb[(y * w + r["x"]) * 3:(y * w + r["x"] + r["w"]) * 3] for y in range(r["y"], r["y"] + r["h"]))
        before = button()
        first, done = d.tap_latency("right", then=lambda: seen.append(button()))
        self.assertNotEqual(seen[0], before, "nothing had changed at the first frame")
        self.assertEqual(button(), before, "not drawn back at the end")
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
