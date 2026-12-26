### tools: every board runs without hardware

`tools/vdev/serve.py` opens all three boards in a browser, running the shipped
firmware with simulated chips: touch it, press its buttons, talk to it, unplug
its sensors. `tests/vdev/run.sh` runs the same devices headless, every scenario
and a benchmark check, on every pull request. It measures this computer, not the
ESP32-S3: see [Virtual devices](docs/virtual-devices.md).
