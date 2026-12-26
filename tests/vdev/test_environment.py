"""Sensors, power, clock, storage, memory and the network, including their failures."""
import base64
import datetime
import json
import os
import struct
import unittest

from common import BOARDS, COLOUR, LIST, Device, Scenario, each


class Sensors(Scenario):
    @each()
    def test_readings_follow_the_inputs_or_are_null(self, d):
        caps = d.info["caps"]
        d.set(temperature_c=-3.5, humidity_percent=71, battery_mv=3700, battery_percent=22, accel_x_g=0.5, accel_z_g=0.866)
        s = json.loads(d.invoke("sensors"))
        if caps["env"]:
            self.assertAlmostEqual(s["temperature_c"], -3.5, delta=0.01)
            self.assertAlmostEqual(s["humidity_pct"], 71, delta=0.01)
        else:
            self.assertIsNone(s["temperature_c"])
        if caps["imu"]:
            self.assertAlmostEqual(s["accel_g"]["x"], 0.5, delta=0.01)
        else:
            self.assertIsNone(s["accel_g"])
        self.assertEqual(s["rtc"] is not None, caps["rtc"])
        self.assertAlmostEqual(s["battery"]["voltage_mv"], 3700, delta=10)
        self.assertEqual(s["battery"]["source"], {"reterminal": "bq27220", "fnk0104s": "adc", "amoled18": "axp2101"}[d.board])
        if d.board != "fnk0104s":  # there the percent is a voltage estimate
            self.assertEqual(s["battery"]["percent"], 22)

    @each()
    def test_dead_bus_reads_null_and_recovers(self, d):
        d.fault("i2c_timeout", -1)
        s = json.loads(d.invoke("sensors", ms=200000))
        self.assertTrue(s["errors"])
        for k in ("temperature_c", "accel_g", "rtc"):
            self.assertIsNone(s[k])
        d.fault("i2c_timeout", 0)
        self.assertIsNotNone(json.loads(d.invoke("sensors"))["battery"])

    def test_a_probe_meets_the_same_outage_as_a_transfer(self):
        """The CO5300 driver picks its column offset by probing for the CST820.
        Without the answer it takes the other revision's, 16 columns off."""
        for fault in (None, "i2c_nack:cst820", "i2c_timeout:cst820", "i2c_nack", "i2c_timeout"):
            with self.subTest(fault=fault), Device("amoled18") as d:
                if fault:
                    d.fault(fault, -1)
                d.boot()
                d.run(3000)
                if not fault:
                    self.assertGlassShowsCanvas(d)
                    continue
                self.assertGreater(d.telemetry()["i2c"]["cst820"]["failed"], 0)
                w, h, glass, _ = d.frame("panel")
                canvas = d.frame("canvas")[2]
                row = lambda px, y, a, b: px[(y * w + a) * 3:(y * w + b) * 3]  # noqa: E731
                self.assertEqual([y for y in range(h) if row(glass, y, 0, w - 16) != row(canvas, y, 16, w)], [])
                self.assertNotEqual(glass, canvas)

    def test_boot_bus_scan_reports_a_silent_part(self):
        for b, chip in (("fnk0104s", "ft6336"), ("amoled18", "qmi8658")):
            for fault, up in ((None, True), (f"i2c_nack:{chip}", False)):
                with self.subTest(board=b, fault=fault), Device(b) as d:
                    if fault:
                        d.fault(fault, -1)
                    d.boot()
                    line = next(line for line in d.logs() if "i2c 0x" in line and chip.upper() in line)
                    self.assertEqual(line.split()[-1], "present" if up else "absent")

    def test_corrupt_sample_is_refused(self):
        d = self.device("reterminal")
        d.fault("sht40_crc", -1)
        self.assertIsNone(json.loads(d.invoke("sensors"))["temperature_c"])

    def test_noisy_battery_divider_gives_no_percent(self):
        d = self.device("fnk0104s")
        d.set(battery_noise_mv=400)
        d.run(3000)
        self.assertIsNone((json.loads(d.invoke("sensors"))["battery"] or {}).get("percent"))

    @each()
    def test_gravity_turns_the_picture_only_with_an_imu(self, d):
        d.card(LIST)
        d.set(accel_y_g=1, accel_z_g=0)
        d.run(8000)
        self.assertEqual(d.state()["rotation"], 90 if d.info["caps"]["imu"] else 0)
        self.assertGlassShowsCanvas(d)

    def test_status_light(self):
        d = self.device("fnk0104s")
        d.events.clear()
        d.card({"type": "text", "card_id": "a", "title": "door", "body": "open", "priority": "alert"})
        d.run(1500)
        self.assertTrue(any(e["r"] or e["g"] or e["b"] for e in d.of("led")))


class Power(Scenario):
    @each()
    def test_sleep_and_wake_by_button(self, d):
        d.invoke("sleep")
        d.run(20000)
        self.assertIsNotNone(d.asleep)
        pins = {d.info["buttons"][b] for b in ("ok", "up", "down") if b in d.info["buttons"]}
        self.assertEqual(set(d.asleep["detail"]["wake_pins"]), pins)
        d.wake("ok")
        d.run(15000)
        self.assertTrue(any("glance_wake=1" in line for line in d.logs()))
        self.assertGlassShowsCanvas(d)

    @each()
    def test_timer_wake_keeps_time_where_there_is_a_clock(self, d):
        d.invoke("sleep 600")
        d.run(20000)
        self.assertEqual(d.asleep["detail"]["wake_timer_us"], 600e6)
        d.wake("timer")
        d.boot()
        log = " ".join(line for line in d.logs() if "clock from rtc" in line)
        self.assertEqual(log.rsplit("clock from rtc: ", 1)[1].split()[0] == "ESP_OK", d.info["caps"]["rtc"])

    def clock_chip(self, d) -> float:
        """What the board's own clock chip shows, as an epoch."""
        t = datetime.datetime.fromisoformat(json.loads(d.invoke("sensors"))["rtc"])
        return t.replace(tzinfo=datetime.timezone.utc).timestamp()

    @each("reterminal", "amoled18")
    def test_clock_chip_runs_on_without_the_processor(self, d):
        """No SNTP: the time after each kind of power loss can only come from the chip."""
        d.set(sntp_ok=0)
        d.run(120000)
        shown, at, elapsed = self.clock_chip(d), d.t_us, 0.0

        def check(what):
            nonlocal shown, at, elapsed
            now = self.clock_chip(d)
            self.assertAlmostEqual(now - shown, elapsed + (d.t_us - at) / 1e6, delta=2, msg=what)
            shown, at, elapsed = now, d.t_us, 0.0

        def cut(off_s):
            nonlocal at, elapsed
            elapsed = (d.t_us - at) / 1e6 + off_s
            d.power_cycle(off_s)
            at = 0
            d.boot()
        cut(0)
        check("power cycle")
        cut(3600)
        check("an hour without power")
        for by, off_s in (("timer", 600), ("ok", 90)):
            d.invoke("sleep 600")
            d.run(20000)
            elapsed = (d.asleep["t_us"] - at) / 1e6 + off_s
            d.wake(by, off_s if by == "ok" else 0)
            at = 0
            d.boot()
            check(f"sleep, woken by {by}")

    @each()
    def test_system_clock_runs_on_in_deep_sleep(self, d):
        """The processor's own low-power clock, all the FNK0104S has."""
        d.set(sntp_ok=0)
        saved = lambda: struct.unpack("d", (d.state_dir / "rtc.bin").read_bytes()[:8])[0]  # noqa: E731
        for by, off_s in (("timer", 600), ("ok", 90)):
            d.invoke("sleep 600")
            d.run(20000)
            before = saved()
            d.wake(by, off_s if by == "ok" else 0)
            d.run(0)
            d._cmd("save")
            self.assertAlmostEqual(saved() - before, off_s, delta=1, msg=by)
            d.boot()

    @each()
    def test_power_cycle_keeps_the_world(self, d):
        d.set(battery_mv=3600, battery_percent=31)
        d.wifi(link=False)
        d.power_cycle()
        self.assertEqual({k: d.state()["inputs"][k] for k in ("battery_mv", "battery_percent")},
                         {"battery_mv": 3600, "battery_percent": 31})
        n = len(d.backend.requests)
        d.boot(120000)
        d.run(30000)
        self.assertEqual(len(d.backend.requests), n, "the network came back with the power")

    def test_first_error_check_failure_is_a_reboot_with_a_reason(self):
        with Device("reterminal") as d:
            d.fault("ledc")  # the piezo timer is ESP_ERROR_CHECKed at boot
            d.boot()
            self.assertEqual(d.resets[0]["reason"], "panic")
            self.assertIn("sticky_buzzer_init", d.resets[0]["detail"]["expr"])


class Storage(Scenario):
    @each()
    def test_card_reader(self, d):
        if not d.info["caps"]["sd"]:
            d.set(sd_present=1)
            self.assertIn('"mounted":false', d.invoke("sd"))
            return
        self.assertIn('"present":false', d.invoke("sd"))
        d.set(sd_present=1)
        d.run(15000)
        s = json.loads(d.invoke("sd"))
        self.assertTrue(s["mounted"], s)
        self.assertAlmostEqual(s["size_gb"], 1.0, delta=0.1)
        d.set(sd_present=0)
        d.run(3000)
        self.assertFalse(json.loads(d.invoke("sd"))["mounted"])

    @each(*COLOUR)
    def test_settings_survive_and_a_full_nvs_is_an_error(self, d):
        d.fault("nvs_write", -1)
        self.assertIn('"persisted":false', d.invoke("brightness 35"))
        d.fault("nvs_write", 0)
        self.assertIn('"persisted":true', d.invoke("brightness 35"))

    @each()
    def test_allocation_failures_never_kill_the_device(self, d):
        """Fail one allocation at a time through a card render."""
        for n in range(0, 60, 3):
            d.fault("alloc", after=n)
            d.console(json.dumps({**LIST, "card_id": f"c{n}"}))
            d.run_until("CARD_RESULT", 20000)
            d.fault("alloc", 0)
        self.assertGreaterEqual(d.telemetry()["host_heap"]["refused_by_fault"], 10)
        self.assertEqual(d.resets, [])
        d.card({**LIST, "card_id": "fine"})
        self.assertGlassShowsCanvas(d)


class Network(Scenario):
    def test_wrong_password_and_missing_network_are_told_apart(self):
        for reason, aps in ((15, [{"ssid": "home", "key": "right"}]), (201, [])):
            for b in BOARDS:
                with self.subTest(board=b, reason=reason), Device(b) as d:
                    d.wifi(aps)
                    d.boot()
                    d.console(json.dumps({"config": {"networks": [{"ssid": "home", "key": "wrong"}]}}))
                    d.run_until("card console ready", 120000)
                    self.assertTrue(any(f"{reason}" in line for line in d.logs() if "tiny_wifi" in line))
                    self.assertFalse(d.backend.requests)

    @each(enrolled=False)
    def test_setup_portal_takes_a_network(self, d):
        page = d.portal("GET", "/")
        self.assertEqual(page["status"], "200 OK")
        self.assertIn("<", page["body"])

    @unittest.skipIf(os.environ.get("VDEV_ASAN") == "1", "AddressSanitizer has no heap totals")
    @each(enrolled=False)
    def test_the_simulated_parts_leave_nothing_behind(self, d):
        """The firmware's leak count leaves the harness out; this one has both."""
        def heap() -> int:
            return d.telemetry()["host_process_heap_bytes"]
        size = len(d.portal("GET", "/")["body"])
        self.assertGreater(size, 1000)
        for work in (lambda: d.portal("GET", "/"), lambda: d.run(1000)):
            for _ in range(5):
                work()
            before = heap()
            for _ in range(50):
                work()
            self.assertLess(heap() - before, 5 * size)

    @each()
    def test_backend_outage_is_ridden_out(self, d):
        for how in ("connect", "timeout"):
            d.backend.down = how
            d.run(120000)
            d.backend.down = None
            self.assertIn(d.board, d.invoke("status", ms=400000), how)
        self.assertEqual(d.resets, [])

    @each()
    def test_link_loss_and_return(self, d):
        d.wifi(link=False)
        d.run(30000)
        d.wifi(link=True)
        self.assertIn(d.board, d.invoke("status", ms=400000))

    @each()
    def test_answer_cut_off_mid_stream(self, d):
        d.backend.answer = {"status": 200, "headers": {"Content-Type": "text/event-stream"},
                            "chunks": [{"delay_ms": 50, "data": 'data: {"t":"half an ans"}\n\n'}, {"delay_ms": 50, "reset": True}]}
        d.invoke("ask anything", ms=300000)
        d.backend.answer = "whole answer"
        self.assertIn("whole answer", d.invoke("ask again", ms=300000))

    @each()
    def test_ota_for_another_board_is_refused_before_flash(self, d):
        def image(board):
            head = bytearray(288 + 32)
            head[0] = 0xE9
            head[32:36] = (0xABCD5432).to_bytes(4, "little")
            head[32 + 48:32 + 48 + 11] = b"tiny_sticky"
            head[288:296] = b"TINYBRD1"
            head[296:296 + len(board)] = board.encode()
            return bytes(head) + b"\0" * 1000
        url = "https://plugin.tiny.technology/media/fw"
        for stamp in BOARDS:
            d.backend.overrides["/media/fw"] = {"status": 200, "body_b64": base64.b64encode(image(stamp)).decode()}
            d.invoke(f"ota {url} {'0' * 64}")
            verdict = [line for line in d.logs() if "board guard" in line][-1]
            self.assertIn("board guard ok" if stamp == d.board else "REFUSED board guard", verdict)
            self.assertEqual(d.resets, [], "a virtual device never flashes")


if __name__ == "__main__":
    unittest.main()
