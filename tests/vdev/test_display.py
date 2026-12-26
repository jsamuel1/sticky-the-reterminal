"""Rendering through the real panel drivers, and what happens when a panel fails."""
import unittest

from common import COLOUR, LIST, Device, Scenario, VdevError, each


class Display(Scenario):
    @each(enrolled=False)
    def test_first_boot_paints_onboarding(self, d):
        self.assertEqual(d.card_id, "ob-welcome")
        self.assertGlassShowsCanvas(d)

    @each()
    def test_glass_follows_card_scroll_and_rotation(self, d):
        d.card(LIST)
        self.assertGlassShowsCanvas(d)
        before = d.frame_hash()
        d.invoke("scroll down")
        self.assertNotEqual(d.frame_hash(), before)
        self.assertGlassShowsCanvas(d)
        for deg in (90, 180, 270, 0):
            d.invoke(f"rotate {deg}")
            self.assertEqual(d.state()["rotation"], deg)
            self.assertGlassShowsCanvas(d)

    @each()
    def test_regions_stay_on_the_glass(self, d):
        for page in ("home", "settings", "status", "wifi"):
            d.invoke(f"page {page}")
            d.run(3000)
            for r in d.state()["regions"]:
                self.assertTrue(0 <= r["x"] and 0 <= r["y"] and r["x"] + r["w"] <= d.info["width"]
                                and r["y"] + r["h"] <= d.info["height"], (page, r))

    @each()
    def test_small_change_is_a_small_transfer(self, d):
        """E-ink scrolls with one partial waveform; LCDs send only the dirty band."""
        d.card(LIST)
        a = d.telemetry()["panel"]
        d.invoke("glance")
        b = d.telemetry()["panel"]
        if d.info["caps"]["eink"]:
            self.assertEqual((b["partial_refreshes"] - a["partial_refreshes"], b["full_refreshes"] - a["full_refreshes"]), (1, 0))
        else:
            full = d.info["width"] * d.info["height"] * 2
            self.assertLess(b["bytes"] - a["bytes"], full)

    @each(*COLOUR)
    def test_brightness_dims_the_glass_and_survives_reboot(self, d):
        d.invoke("brightness 100")
        bright = sum(d.frame()[2])
        d.invoke("brightness 20")
        self.assertLess(sum(d.frame()[2]), bright)
        self.assertAlmostEqual(d.telemetry()["panel"]["brightness"], 20, delta=1)
        d.power_cycle()
        d.boot()
        self.assertAlmostEqual(d.telemetry()["panel"]["brightness"], 20, delta=1)

    @each()
    def test_themes_differ_by_board(self, d):
        """FNK0104S is dark on light, the AMOLED light on black, the e-ink pure gray."""
        d.card(LIST)
        rgb = d.frame("panel")[2]
        mean = sum(rgb) / len(rgb)
        self.assertEqual(mean > 128, d.board != "amoled18", mean)
        coloured = any(rgb[i] != rgb[i + 1] or rgb[i] != rgb[i + 2] for i in range(0, len(rgb), 3))
        self.assertEqual(coloured, d.info["caps"]["color"])

    @each()
    def test_failed_transfer_is_reported_and_the_next_card_repairs_the_glass(self, d):
        d.fault("spi_tx" if d.info["caps"]["eink"] else "lcd_draw", after=2)
        with self.assertRaisesRegex(VdevError, "card refused"):
            d.card(LIST)
        d.card({**LIST, "card_id": "again"})
        self.assertEqual(d.card_id, "again")
        self.assertGlassShowsCanvas(d)

    def test_stuck_busy_line_times_out_instead_of_hanging(self):
        d = self.device("reterminal")
        d.fault("epd_busy_stuck")
        t0 = d.t_us
        with self.assertRaisesRegex(VdevError, "card refused"):
            d.card(LIST, ms=60000)
        self.assertLess(d.t_us - t0, 60e6)

    @each(*COLOUR)
    def test_lost_dma_completion_does_not_wedge_a_colour_panel(self, d):
        d.fault("lcd_stall")
        try:
            d.card(LIST, ms=60000)
        except VdevError as e:
            self.assertIn("card refused", str(e))
        d.card({**LIST, "card_id": "after"}, ms=60000)
        self.assertGlassShowsCanvas(d)

    def test_panel_init_failure_still_boots_to_the_console(self):
        for b in COLOUR:
            with self.subTest(board=b), Device(b) as d:
                d.fault("lcd_init", -1)
                d.run(20000)
                self.assertTrue(d.resets or any("card console ready" in line for line in d.logs()))


if __name__ == "__main__":
    unittest.main()
