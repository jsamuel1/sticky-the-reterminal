"""Shared fixtures for the virtual-device scenarios."""
import atexit
import functools
import pathlib
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tools/vdev"))
from vdev import BOARDS, REPO, Backend, Device, VdevError  # noqa: E402,F401

COLOUR = ("fnk0104s", "amoled18")
LIST = {"type": "list", "card_id": "long-list", "title": "today",
        "items": [f"row {i}: a line of text on the glass" for i in range(30)]}


@functools.lru_cache(maxsize=None)
def _enrolled_state(board: str) -> str:
    """One bench-provisioned state directory per board and test process."""
    d = tempfile.mkdtemp(prefix=f"vdev-enrolled-{board}-")
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    with Device(board, state=d) as dev:
        dev.enrol()
    return d


def each(*boards, **kw):
    """Run a test method once per board with a booted device: @each(...) def test(self, d)."""
    def wrap(fn):
        @functools.wraps(fn)
        def test(self):
            for b in boards or BOARDS:
                with self.subTest(board=b):
                    fn(self, self.device(b, **kw))
        del test.__wrapped__  # unittest would see the extra argument
        return test
    return wrap


class Scenario(unittest.TestCase):
    def device(self, board: str, enrolled: bool = True, **kw) -> Device:
        """A booted board: on the fake relay, or factory-fresh."""
        if not enrolled:
            d = Device(board, **kw)
            self.addCleanup(d.close)
            d.boot()
            d.run(3000)  # past the touch driver's boot grace
            return d
        state = tempfile.mkdtemp(prefix=f"vdev-{board}-")
        self.addCleanup(shutil.rmtree, state, ignore_errors=True)
        shutil.copytree(_enrolled_state(board), state, dirs_exist_ok=True)
        d = Device(board, state=state, **kw)
        self.addCleanup(d.close)
        d.wifi([{"ssid": Device.SSID, "key": "not-a-secret", "rssi": -52}])
        d.run_until("heartbeat -> 200", 60000)
        d.run(1000)
        return d

    def assertGlassShowsCanvas(self, d: Device):
        """Panel RAM, decoded from the driver's own bus traffic, is what was drawn."""
        w, h, glass, _ = d.frame("panel")
        _, _, canvas, _ = d.frame("canvas")
        if not d.info["caps"]["color"]:  # card commits are two-level on the e-ink
            canvas = bytes(255 if v >= 0xAA else 0 for v in canvas)
        wrong = sum(glass[i:i + 3] != canvas[i:i + 3] for i in range(0, len(glass), 3)) if glass != canvas else 0
        self.assertEqual(wrong, 0, f"{d.board}: {wrong} of {w * h} glass pixels differ from the canvas")
        self.assertGreater(len(set(glass)), 1, f"{d.board}: blank glass")
