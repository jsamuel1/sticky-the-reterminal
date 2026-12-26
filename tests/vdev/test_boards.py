"""Which boards exist, what each one has, and that none can touch the real world."""
import json
import os
import re
import subprocess
import tempfile
import unittest
from unittest import mock

from common import BOARDS, REPO, Device, Scenario, VdevError, each

GEOMETRY = {"reterminal": (800, 480), "fnk0104s": (320, 480), "amoled18": (368, 448)}
# What each body lacks. The rest of the table must be true.
ABSENT = {
    "reterminal": {"color", "dark_theme", "brightness"},
    "fnk0104s": {"eink", "dark_theme", "rtc", "imu", "env", "power_latch", "page_buttons"},
    "amoled18": {"eink", "mic", "buzzer", "speaker", "env", "sd", "power_latch", "page_buttons"},
}
BUTTONS = {"reterminal": {"ok", "up", "down"}, "fnk0104s": {"ok"}, "amoled18": {"ok", "pwr"}}


class Boards(Scenario):
    def test_every_build_target_has_a_virtual_device(self):
        kconfig = (REPO / "firmware/main/Kconfig.projbuild").read_text()
        self.assertEqual({b.lower() for b in re.findall(r"^\s*config TINY_BOARD_(\w+)", kconfig, re.M)}, set(BOARDS))
        ci = (REPO / ".github/workflows/firmware-build.yml").read_text()
        matrix = re.search(r"matrix:\s*\n\s*board: \[([^\]]+)\]", ci).group(1)
        self.assertEqual({b.strip() for b in matrix.split(",")}, set(BOARDS))

    @each(enrolled=False)
    def test_geometry_capabilities_and_buttons(self, d):
        self.assertEqual((d.info["width"], d.info["height"]), GEOMETRY[d.board])
        self.assertEqual({k for k, v in d.info["caps"].items() if not v}, ABSENT[d.board])
        self.assertEqual(set(d.info["buttons"]), BUTTONS[d.board])

    @each()
    def test_status_reports_this_body_and_the_simulated_inputs(self, d):
        d.set(battery_percent=37, battery_mv=3712)
        s = json.loads(d.invoke("status"))
        self.assertEqual(s["board"], d.board)
        self.assertEqual(s["caps"], {**s["caps"], **{k: d.info["caps"][k] for k in s["caps"] if k in d.info["caps"]}})
        self.assertEqual(s["rssi_dbm"], -52)

    @each()
    def test_heartbeat_advertises_brightness_only_where_it_exists(self, d):
        beat = next(r for r in d.backend.requests if r["path"] == "/api/devices/heartbeat")
        self.assertEqual("brightness" in json.dumps(beat["json"]), d.info["caps"]["brightness"])
        reply = d.invoke("brightness 40")
        self.assertEqual("not supported" in reply, not d.info["caps"]["brightness"], reply)

    @each()
    def test_identity_is_synthetic(self, d):
        self.assertEqual({r["json"].get("device_id", r["json"].get("deviceId", f"vdev-{d.board}"))
                          for r in d.backend.requests}, {f"vdev-{d.board}"})
        self.assertEqual({r["json"]["token"] for r in d.backend.requests if "token" in r["json"]}, {"vdev-token-not-real"})

    @each(enrolled=False)
    def test_binaries_cannot_open_a_socket(self, d):
        syms = subprocess.run(["nm", "-D", "--undefined-only", str(d.bin)], capture_output=True, text=True, check=True).stdout
        names = {line.split()[-1].split("@")[0] for line in syms.splitlines()}
        self.assertFalse(names & {"socket", "connect", "getaddrinfo", "gethostbyname", "sendto"})

    @each()
    def test_ble_is_reported_absent_not_faked(self, d):
        self.assertTrue(any("ble beacon: ESP_ERR_NOT_SUPPORTED" in line for line in d.logs()))

    def test_a_device_that_fails_to_start_leaves_nothing_running(self):
        def children():
            return subprocess.run(["pgrep", "-P", str(os.getpid()), "-f", "vdev-"], capture_output=True, text=True).stdout
        for b in BOARDS:
            with self.subTest(board=b), tempfile.TemporaryDirectory() as tmp, mock.patch.object(tempfile, "tempdir", tmp):
                before = children()
                with self.assertRaisesRegex(VdevError, "unknown input") as failed:
                    Device(b, inputs={"batery_mv": 1})
                self.assertEqual((children(), os.listdir(tmp)), (before, []), failed.exception)

    @each(enrolled=False)
    def test_a_file_that_cannot_be_written_is_an_error_and_is_closed(self, d):
        fds = f"/proc/{d.proc.pid}/fd"
        before = len(os.listdir(fds))
        with self.assertRaisesRegex(VdevError, "cannot write"):
            d._cmd("frame", path="/dev/full")
        self.assertEqual(len(os.listdir(fds)), before)

    @each(enrolled=False)
    def test_misspelt_faults_and_inputs_are_refused(self, d):
        for bad in ("i2c_timout", "i2c_nack:no-such-chip"):
            with self.assertRaisesRegex(VdevError, "unknown fault"):
                d.fault(bad)
        with self.assertRaisesRegex(VdevError, "unknown input"):
            d.set(batery_mv=1)

    def test_same_script_same_run(self):
        """Two runs of one script agree event for event and pixel for pixel."""
        def script(board):
            with Device(board) as d:
                d.enrol()
                d.invoke("sensors")
                d.press("ok")
                d.run(5000)
                return [e for e in d.events if e.get("event") != "boot"], d.frame_hash()
        for b in BOARDS:
            with self.subTest(board=b):
                self.assertEqual(script(b), script(b))


if __name__ == "__main__":
    unittest.main()
