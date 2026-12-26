"""Sensors, power, clock, storage, memory and the network, including their failures."""
import base64
import json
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
