#!/usr/bin/env python3
"""Per-board workloads with machine-readable results and a regression check.

    tests/vdev/bench.py                       # print, and write bench-results.json
    tests/vdev/bench.py --check               # compare with bench_baseline.json; exit 1 on a regression
    tests/vdev/bench.py --update              # re-pin after an intended change

Two kinds of number, never mixed:

  model   exact and repeatable: allocation counts and bytes requested by the
          firmware, bytes sent to the panel, task switches, virtual time. They
          depend on the code alone, so they are held to 2 %.
  host    CPU time of the firmware's own code on THIS machine, also as a
          multiple of a fixed calibration loop. Held to 2.5x, which catches an
          accidental O(n^2), not a 20 % slowdown.

The leak limit covers allocations the firmware made, which mem.cpp tracks. It
says nothing about the simulated parts, this Python process or the viewer's page;
test_environment.py and test_viewer.py hold those.

None of them is an ESP32-S3 number. Virtual latency contains the firmware's
polling, delays and scheduling, plus the e-ink BUSY time the scenario was told
to use; it contains no CPU, bus or display time. docs/virtual-devices.md says
what to measure on hardware instead.
"""
import argparse
import json
import os
import pathlib
import platform
import statistics
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "tools/vdev"))
from vdev import BOARDS, Device, build, tone  # noqa: E402

HERE = pathlib.Path(__file__).resolve().parent
CARDS = {
    "text": {"type": "text", "title": "A title long enough to be cut on a small panel",
             "body": "The quick brown fox jumps over the lazy dog. " * 8, "footer": "footer"},
    "list": {"type": "list", "title": "today", "items": [f"row {i}: a line of text on the glass" for i in range(30)]},
    "chart": {"type": "chart", "title": "battery", "data": [98 - i % 40 for i in range(60)], "unit": "%", "y_min": 0, "y_max": 100},
    "qr": {"type": "qr", "title": "pair", "text": "https://tiny.technology/pair?code=ABCD-1234-EFGH", "caption": "or type ABCD-1234"},
    "chat": {"type": "chat", "title": "tiny", "messages": [{"role": "user" if i % 2 else "assistant", "body": "A few words of prose. " * 3} for i in range(8)]},
}
MODEL_TOLERANCE = 0.02
HOST_FACTOR = 2.5
LEAK_BYTES_PER_ITERATION = 16  # firmware allocations only


def calibrate() -> float:
    """CPU microseconds of a fixed pure-Python loop: the unit for host numbers."""
    best = 1e9
    for _ in range(7):
        t = time.process_time()
        x = 1
        for i in range(60000):
            x = (x * 1103515245 + i) & 0x7FFFFFFF
        best = min(best, (time.process_time() - t) * 1e6)
    return best


def measure(d: Device, work, n: int) -> dict:
    """Run `work` n times after one warm-up; per-iteration figures. `work` may
    return its own latency in us, or several by name with virtual_latency_ms first."""
    work()
    d.telemetry(reset_peak=True)
    lat, cpu, a, walls, more = [], [], d.telemetry(), [], {}
    first = a
    for _ in range(n):
        t0, w0 = d.t_us, time.perf_counter()
        extra = work()
        b = d.telemetry()
        walls.append((time.perf_counter() - w0) * 1e6)
        if isinstance(extra, dict):
            for k, v in extra.items():
                more.setdefault(k, []).append(v / 1000)
            extra = extra["virtual_latency_ms"]
        lat.append((extra if extra is not None else d.t_us - t0) / 1000)
        cpu.append(b["host_firmware_cpu_us"] - a["host_firmware_cpu_us"])
        a = b
    ha, hb = first["host_heap"], a["host_heap"]
    sw = lambda t: sum(x["switches"] for x in t["tasks"])  # noqa: E731
    return {
        "iterations": n,
        "model": {
            "virtual_latency_ms": round(statistics.median(lat), 3),
            **{k: round(statistics.median(v), 3) for k, v in more.items()},
            "allocations": round((hb["allocations"] - ha["allocations"]) / n, 2),
            "allocated_bytes": round((hb["allocated_bytes"] - ha["allocated_bytes"]) / n),
            "peak_bytes": round(hb["peak_bytes"]),
            "panel_bytes": round((a["panel"]["bytes"] - first["panel"]["bytes"]) / n),
            "task_switches": round((sw(a) - sw(first)) / n, 1),
        },
        "leak_bytes_per_iteration": round((hb["live_bytes"] - ha["live_bytes"]) / n, 1),
        "host": {
            "cpu_us_min": round(min(cpu), 1), "cpu_us_median": round(statistics.median(cpu), 1), "cpu_us_max": round(max(cpu), 1),
            "per_cpu_second": round(1e6 / max(min(cpu), 1), 1),
            "wall_us_median_with_harness": round(statistics.median(walls), 1),
        },
    }


def run_board(board: str, n: int) -> dict:
    out = {}
    with Device(board) as d:
        d.enrol()
        d.run(3000)

        def card(c):
            count = [0]

            def work():
                count[0] += 1
                t0 = d.t_us
                return d.card({**c, "card_id": f"bench-{count[0] % 2}"})["t_us"] - t0
            return work
        for name, c in CARDS.items():
            out[f"render_{name}"] = measure(d, card(c), n)

        d.card({**CARDS["list"], "card_id": "scroll"})
        step = [0]

        def scroll():
            step[0] += 1
            d.invoke("scroll down" if step[0] % 2 else "scroll top")
        out["relay_scroll"] = measure(d, scroll, n)

        d.card({"type": "text", "card_id": "tap", "title": "t", "body": "b", "buttons": [{"id": "a", "label": "a"}, {"id": "b", "label": "b"}]})

        def tap():
            """Finger lifted -> the inverted button is committed to the simulated
            glass; and -> it has been drawn back."""
            first, done = d.tap_latency("b")
            d.run(6000)
            return {"virtual_latency_ms": first, "flash_cycle_ms": done}
        out["tap_to_first_frame"] = measure(d, tap, n)

        def status():
            d.invoke("status")
        out["relay_status"] = measure(d, status, n)

        d.mic(tone(440, 4), loop=True)

        def record():
            d.invoke("voice 2")
        out["voice_2s_record_upload_ask"] = measure(d, record, max(3, n // 3))

        def chime():
            d.invoke("say hi")
            d.run(500)
        out["say_with_chime"] = measure(d, chime, n)

        def idle():
            d.run(60000)
        out["idle_60s"] = measure(d, idle, max(3, n // 3))
        t = d.telemetry()
        out["_process"] = {"host_rss_peak_kb": t["host_rss_peak_kb"], "audio": t["audio"],
                           "host_stack_peak_bytes": {k["name"]: k["host_stack_used"] for k in t["tasks"]}}
    return out


def compare(base: dict, now: dict) -> list[str]:
    bad = []
    for board, loads in base["boards"].items():
        for name, b in loads.items():
            if name.startswith("_"):
                continue
            m = now["boards"][board].get(name)
            if m is None:
                bad.append(f"{board}/{name}: workload is gone")
                continue
            for k, v in b["model"].items():
                got = m["model"][k]
                # Growth fails; an improvement only asks for --update.
                if got > v * (1 + MODEL_TOLERANCE) + 1:
                    bad.append(f"{board}/{name}: {k} {v} -> {got} (+{(got / v - 1) * 100 if v else 100:.1f} %)")
            b_rel = b["host"]["cpu_us_min"] / base["host"]["calibration_us"]
            m_rel = m["host"]["cpu_us_min"] / now["host"]["calibration_us"]
            if m_rel > b_rel * HOST_FACTOR + 0.05:
                bad.append(f"{board}/{name}: host CPU {b_rel:.3f} -> {m_rel:.3f} calibration units (limit {HOST_FACTOR}x)")
    return bad


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--update", action="store_true")
    ap.add_argument("-n", type=int, default=12)
    ap.add_argument("--board", choices=BOARDS, action="append")
    ap.add_argument("--out", type=pathlib.Path, default=pathlib.Path(os.environ.get("VDEV_BENCH_OUT", build() / "../bench-results.json")))
    a = ap.parse_args()
    res = {
        "schema": 1,
        "provenance": "Host software-in-the-loop run. Not ESP32-S3 CPU, heap, PSRAM, bus or display timing.",
        "host": {"machine": platform.machine(), "system": platform.system(), "calibration_us": round(calibrate(), 1)},
        "boards": {b: run_board(b, a.n) for b in a.board or BOARDS},
    }
    a.out.write_text(json.dumps(res, indent=1) + "\n")
    print(f"{'workload':38}{'virt ms':>9}{'allocs':>8}{'alloc B':>10}{'peak B':>10}{'panel B':>9}{'leak B':>8}{'host CPU us':>12}")
    failures = []
    for b, loads in res["boards"].items():
        for name, m in loads.items():
            if name.startswith("_"):
                continue
            k = m["model"]
            print(f"{b + '/' + name:38}{k['virtual_latency_ms']:9.1f}{k['allocations']:8.0f}{k['allocated_bytes']:10d}"
                  f"{k['peak_bytes']:10d}{k['panel_bytes']:9d}{m['leak_bytes_per_iteration']:8.1f}{m['host']['cpu_us_min']:12.0f}")
            if m["leak_bytes_per_iteration"] > LEAK_BYTES_PER_ITERATION:
                failures.append(f"{b}/{name}: {m['leak_bytes_per_iteration']} bytes of firmware allocations per iteration never freed")
    print(f"\nresults: {a.out.resolve()}")
    ref = HERE / "bench_baseline.json"
    if a.update:
        slim = json.loads(json.dumps(res))
        for loads in slim["boards"].values():
            loads.pop("_process")
            for m in loads.values():
                m["host"] = {"cpu_us_min": m["host"]["cpu_us_min"]}
        ref.write_text(json.dumps(slim, indent=1) + "\n")
        print(f"baseline: {ref}")
    if a.check:
        base = json.loads(ref.read_text())
        base["boards"] = {b: v for b, v in base["boards"].items() if b in res["boards"]}
        failures += compare(base, res)
    for f in failures:
        print("REGRESSION", f)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
