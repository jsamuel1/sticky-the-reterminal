#!/usr/bin/env python3
"""Boot a real CI firmware image in Espressif's QEMU and record how far it gets.

    gh run download <firmware-build run> -D img
    tools/vdev/qemu_spike.py --qemu path/to/qemu-system-xtensa img/devbench-fnk0104s

This is evidence for docs/virtual-devices.md, not part of the test suite: QEMU's
ESP32-S3 has no I2C, I2S, general SPI, LEDC, RMT, SD/MMC or Wi-Fi, so it cannot
reach the panel, touch, audio or network of any board here. Re-run it when a new
QEMU release changes that matrix.
"""
import argparse
import collections
import hashlib
import json
import pathlib
import re
import socket
import struct
import subprocess
import tempfile
import time



def sample(mon, proc, seconds):
    """PC of both cores twice a second: the colour boards log over USB, which
    QEMU lacks, so where the CPU is says more than an empty console."""
    pcs, end, s = collections.Counter(), time.time() + seconds, None
    while time.time() < end and proc.poll() is None:
        time.sleep(0.5)
        try:
            if s is None:
                s = socket.socket(socket.AF_UNIX)
                s.settimeout(1)
                s.connect(str(mon))
            s.sendall(b"info registers -a\n")
            time.sleep(0.2)
            pcs.update(re.findall(r"PC=([0-9a-f]{8})", s.recv(1 << 20).decode(errors="replace")))
        except OSError:
            s = None
    return pcs


ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("image_set", type=pathlib.Path, help="devbench image set (manifest.json + parts)")
ap.add_argument("--qemu", default="qemu-system-xtensa")
ap.add_argument("--seconds", type=float, default=40)
ap.add_argument("--flash-mb", type=int, help="restamp a scratch copy for this flash size (QEMU stops at 16)")
a = ap.parse_args()

man = json.loads((a.image_set / "manifest.json").read_text())
mb = a.flash_mb or int(man["flash_settings"]["flash_size"].rstrip("MB"))
flash = bytearray(b"\xff" * (mb << 20))
for p in man["parts"]:
    data = (a.image_set / p["file"]).read_bytes()
    if a.flash_mb and data[:1] == b"\xe9":  # restamp the size nibble and the appended digest
        data = bytearray(data)
        data[3] = {4: 0x20, 8: 0x30, 16: 0x40}[a.flash_mb] | data[3] & 0x0F
        if data[23] == 1:
            data[-32:] = hashlib.sha256(data[:-32]).digest()
    if a.flash_mb and p["offset"] == "0x8000":  # clip the last partition, redo the table's MD5
        data = bytearray(data)
        n = next(i for i in range(0, len(data), 32) if data[i:i + 2] == b"\xeb\xeb")
        off, size = struct.unpack_from("<II", data, n - 28)
        struct.pack_into("<I", data, n - 24, min(size, (mb << 20) - off))
        data[n + 16:n + 32] = hashlib.md5(data[:n]).digest()
    flash[int(p["offset"], 16):int(p["offset"], 16) + len(data)] = data
with tempfile.TemporaryDirectory() as td:
    img, serial = pathlib.Path(td, "flash.bin"), pathlib.Path(td, "serial.txt")
    usb, mon = pathlib.Path(td, "err.txt"), pathlib.Path(td, "mon")
    img.write_bytes(flash)
    cmd = [a.qemu, "-nographic", "-monitor", f"unix:{mon},server,nowait", "-nic", "none", "-machine", "esp32s3", "-m", "8M",
           "-global", "driver=ssi_psram,property=is_octal,value=true",
           "-global", "driver=timer.esp32s3.timg,property=wdt_disable,value=true",
           "-drive", f"file={img},if=mtd,format=raw", "-serial", f"file:{serial}"]
    print("version:", subprocess.run([a.qemu, "--version"], capture_output=True, text=True).stdout.splitlines()[0])
    print("image:  ", man["version"], "flash", mb, "MB")
    t0, pcs = time.time(), collections.Counter()
    with open(usb, "w") as err:
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=err, stderr=err)
        try:
            pcs = sample(mon, p, a.seconds)
            p.wait(0.1)
            print(f"qemu exited {p.returncode} after {time.time() - t0:.1f} s")
        except subprocess.TimeoutExpired:
            print(f"stopped after {a.seconds:.0f} s, still running")
        finally:
            p.kill()
            p.wait()
    print("--- program counters (0x42xxxxxx = app code in flash, 0x403xxxxx = internal RAM, 0x40000000+ = ROM)")
    print("   ", ", ".join(f"{pc} x{n}" for pc, n in pcs.most_common(8)) or "none")
    print("--- UART0"), print(serial.read_text(errors="replace") if serial.exists() else "(nothing)")
    print("--- qemu"), print(usb.read_text(errors="replace")[-3000:])
