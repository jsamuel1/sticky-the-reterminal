"""Microphone and sound paths: PDM + piezo on the reTerminal, ES8311 elsewhere."""
import json
import unittest

from common import BOARDS, COLOUR, Device, Scenario, VdevError, each
from vdev import dominant_hz, ramp, read_wav, rms, tone, tones


class Microphone(Scenario):
    @each()
    def test_voice_uploads_what_the_microphone_heard(self, d):
        d.mic(tone(440, 10))
        self.assertIn("virtual backend", d.invoke("voice 2"))
        rate, pcm = read_wav(d.backend.media[-1])
        self.assertEqual((rate, len(pcm)), (16000, 32000))
        self.assertAlmostEqual(dominant_hz(pcm), 440, delta=1)
        self.assertAlmostEqual(rms(pcm), 8000 / 2 ** 0.5, delta=20)

    @each()
    def test_recording_is_sample_exact(self, d):
        """No sample lost, repeated or reordered between the DMA ring and the WAV."""
        d.mic(ramp(12))
        d.invoke("voice 3")
        pcm = read_wav(d.backend.media[-1])[1]
        steps = {(b - a) & 0xFFFF for a, b in zip(pcm, pcm[1:]) if abs(b) > 1 and abs(a) > 1}
        self.assertEqual(steps, {1})
        self.assertEqual(d.telemetry()["audio"]["rx_overrun_frames"], 0)

    @each()
    def test_overrun_loses_exactly_the_counted_samples(self, d):
        """A 200 ms stall outlasts the DMA ring. The firmware does not notice."""
        d.mic(ramp(12))
        d.fault("i2s_read_stall", after=12)
        d.invoke("voice 3")
        pcm = read_wav(d.backend.media[-1])[1]
        lost = d.telemetry()["audio"]["rx_overrun_frames"]
        ring = 6 * 240 if d.board == "reterminal" else 4 * 240
        self.assertAlmostEqual(lost, 0.2 * 16000 - ring, delta=480)
        gaps = [(b - a) & 0xFFFF for a, b in zip(pcm, pcm[1:]) if (b - a) & 0xFFFF not in (0, 1, 2)]
        self.assertEqual(gaps, [lost + 1])

    @each()
    def test_the_room_outlasts_a_restart(self, d):
        d.mic(tone(300, 3), loop=True)
        d.power_cycle()
        d.boot()
        self.assertEqual(json.loads(d.invoke("miccheck 1"))["verdict"], "live")

    @each()
    def test_host_microphone_is_heard_only_while_it_is_on(self, d):
        def hears(live: bytes = b"") -> list[int]:
            """Record a second, with the host microphone delivering as it goes."""
            n = len(d.backend.media)
            d.backend.send("voice 1")
            while len(d.backend.media) == n:
                if live:
                    d.mic_live(live)
                d.run(100)
            d.run(10000)
            return read_wav(d.backend.media[-1])[1]
        host = tone(1000, 0.1).tobytes()
        d.mic(tone(300, 3), loop=True)
        with self.assertRaisesRegex(VdevError, "microphone is off"):
            d.mic_live(host)
        d.mic_host(True)
        self.assertAlmostEqual(dominant_hz(hears(host)), 1000, delta=10)
        for _ in range(100):  # 10 s said while nobody recorded
            d.mic_live(host)
        self.assertEqual(set(hears()[1600:]), {0}, "old sound, or the fixture in its place")
        for _ in range(100):
            d.mic_live(host)
        d.mic_host(False)
        self.assertAlmostEqual(dominant_hz(hears()), 300, delta=2)
        d.mic_host(True)
        self.assertEqual(set(hears()), {0}, "sound from before it was switched off")

    @each()
    def test_silence_and_dead_clock_are_told_apart(self, d):
        self.assertEqual(json.loads(d.invoke("miccheck 1"))["verdict"], "SILENT")
        d.fault("i2s_read_timeout", -1)
        self.assertIn("ESP_ERR_TIMEOUT", d.invoke("miccheck 1"))
        d.fault("i2s_read_timeout", 0)
        d.mic(tone(300, 3))
        self.assertEqual(json.loads(d.invoke("miccheck 1"))["verdict"], "live", "no recovery after a timeout")

    def test_failed_start_releases_the_controller(self):
        d = self.device("reterminal")
        for step in ("i2s_new", "i2s_init", "i2s_enable"):
            d.fault(step)
            self.assertIn("record failed", d.invoke("miccheck 1"), step)
            self.assertEqual(d.telemetry()["audio"]["open_channels"], 0, step)
        d.mic(tone(300, 3))
        self.assertEqual(json.loads(d.invoke("miccheck 1"))["verdict"], "live")

    @each()
    def test_no_memory_for_the_recording(self, d):
        d.set(alloc_fault_min=60000)
        d.fault("alloc", -1)
        self.assertIn("ESP_ERR_NO_MEM", d.invoke("miccheck 2"))
        d.fault("alloc", 0)
        d.mic(tone(300, 3))
        self.assertEqual(json.loads(d.invoke("miccheck 2"))["verdict"], "live")

    @each()
    def test_low_internal_heap_refuses_the_upload_not_the_device(self, d):
        """heap_internal_free is an input: this checks the firmware's own guard."""
        d.mic(tone(440, 5))
        d.set(heap_internal_free=30000)
        self.assertNotIn("virtual backend", d.invoke("voice 1"))
        self.assertEqual(d.backend.media, [])
        d.set(heap_internal_free=150000)
        self.assertIn("virtual backend", d.invoke("voice 1"))

    @each()
    def test_dictation_failure_from_the_backend_is_an_answer(self, d):
        d.mic(tone(440, 5))
        d.backend.answer = {"status": 422, "body": json.dumps({"error": "no speech"})}
        self.assertNotIn("virtual backend", d.invoke("voice 1"))
        self.assertIn(d.board, d.invoke("status"))


class Sound(Scenario):
    def test_piezo_speaks_in_tones_only(self):
        d = self.device("reterminal")
        d.events.clear()
        d.invoke("say hello")
        d.run(500)
        self.assertEqual(tones(d.of("buzzer")), [(2400, 60.0)])
        self.assertEqual(len(d.speaker()), 0, "the reTerminal has no PCM output")

    @each(*COLOUR)
    def test_speaker_plays_the_same_word_as_pcm(self, d):
        d.speaker(clear=True)
        d.events.clear()
        d.invoke("say hello")
        d.run(1000)
        pcm = [v for v in d.speaker()]
        loud = [i for i, v in enumerate(pcm) if v]
        note = pcm[loud[0]:loud[-1] + 1]
        self.assertAlmostEqual(dominant_hz(note), 2400, delta=10)
        self.assertAlmostEqual(len(note) / 16, 60, delta=1)  # ms
        self.assertEqual(d.of("buzzer"), [], "no piezo here")
        # The amplifier opens before the note and closes after the silence.
        amp = d.of("amp")
        self.assertEqual([e["on"] for e in amp], [True, False])
        # 120 ms of silence queued behind the note, the last ring of it unplayed.
        tail = pcm[loud[-1] + 1:]
        self.assertEqual(set(tail), {0})
        self.assertAlmostEqual(len(tail), 0.12 * 16000 - 4 * 240, delta=2)
        self.assertEqual(d.telemetry()["audio"]["tx_underrun_frames"], 0)

    @each(*COLOUR)
    def test_underrun_is_heard_as_a_gap(self, d):
        def say():
            d.speaker(clear=True)
            d.invoke("say hello")
            d.run(1500)
            a, pcm = d.telemetry()["audio"], d.speaker().tolist()
            self.assertFalse(a["amp_on"])
            return pcm, a["tx_underrun_frames"]
        whole, none = say()
        self.assertEqual(none, 0)
        d.fault("i2s_write_stall", after=2)
        holed, lost = say()
        self.assertAlmostEqual(lost, 0.2 * 16000 - 2 * 240, delta=240)
        # The same sound, with exactly the counted silence inside the note.
        self.assertEqual(len(holed), len(whole) + lost)
        at = next(i for i, (a, b) in enumerate(zip(whole, holed)) if a != b)
        self.assertEqual(holed[at:at + lost], [0] * lost)
        self.assertEqual(holed[:at] + holed[at + lost:], whole)
        self.assertTrue(any(whole[:at]) and any(whole[at:]), "the gap is not in the note")

    @each(*COLOUR)
    def test_capture_is_what_has_played_not_what_is_queued(self, d):
        d.speaker(clear=True)
        d.backend.send("say hello")
        d.run_until('"event":"amp"', 20000)
        t0 = d.t_us
        for ms in (10, 40, 70):
            d.run(ms - (d.t_us - t0) / 1000)
            self.assertAlmostEqual(len(d.speaker()), ms * 16, delta=16)

    @each(*COLOUR)
    def test_reading_the_capture_empties_it(self, d):
        d.speaker(clear=True)
        d.invoke("say hello")
        d.run(1000)
        self.assertGreater(len(d.speaker(clear=True)), 0)
        self.assertEqual(len(d.speaker()), 0)
        self.assertEqual(d.telemetry()["audio"]["capture_dropped_frames"], 0)

    @each(*COLOUR)
    def test_stalled_output_drops_the_sound_not_the_device(self, d):
        d.fault("i2s_write_timeout", -1)
        d.invoke("say one")
        d.run(3000)
        self.assertFalse(d.telemetry()["audio"]["amp_on"], "amplifier left on")
        d.fault("i2s_write_timeout", 0)
        d.speaker(clear=True)
        d.invoke("say two")
        d.run(1000)
        self.assertGreater(rms(d.speaker()), 100)

    @each(*COLOUR)
    def test_soft_tier_is_an_eighth(self, d):
        levels = []
        for _ in range(2):
            d.speaker(clear=True)
            d.invoke("say x")
            d.run(1000)
            levels.append(max(d.speaker()))
            d.invoke("page settings")
            d.tap_id("beepvol", settle=3000)
        self.assertAlmostEqual(levels[0] / levels[1], 8, delta=0.2)

    def test_missing_codec_degrades_to_a_silent_device(self):
        for b in COLOUR:
            with self.subTest(board=b), Device(b) as d:
                d.fault("i2c_nack:es8311", -1)
                d.boot()
                d.run(3000)
                self.assertEqual(d.card_id, "ob-welcome")
                self.assertFalse(d.telemetry()["audio"]["codec_ready"])
                d.tap_id("ob:next")
                d.run(1000)
                self.assertEqual(d.card_id, "ob-wifi")
                self.assertEqual(len(d.speaker()), 0)

    def test_boot_chime_on_every_board(self):
        for b in BOARDS:
            with self.subTest(board=b), Device(b) as d:
                d.boot()
                d.run(1000)
                self.assertTrue(tones(d.of("buzzer")) if b == "reterminal" else rms(d.speaker()) > 100)


if __name__ == "__main__":
    unittest.main()
