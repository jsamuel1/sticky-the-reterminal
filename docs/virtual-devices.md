# Virtual devices

Every board in this repository can run on a computer with no hardware attached.
`tools/vdev/` compiles the shipped firmware for the host, one program per board,
and puts simulated chips where the real ones would be. You can use a device in
the browser, script it from Python, or run the whole test suite headless.

This is **software in the loop**, not an emulator. It runs the firmware's source
code, not its ESP32-S3 binary. It finds logic, layout, protocol and
error-handling bugs. It says nothing about speed, power, radio or sound quality
on a real board.

## Run it

Needs Linux with glibc 2.33 or later (Debian 12, Ubuntu 22.04, Amazon Linux
2023), a C++20 compiler, CMake 3.18+ and Python 3.10+. No ESP-IDF. The build
fails with an older glibc or with musl, because the memory report uses
`mallinfo2`.
With Node 22+ the suite also tests the browser page's script.

```sh
tools/vdev/serve.py                  # http://127.0.0.1:8737/ — all three boards
tests/vdev/run.sh                    # every scenario, then the benchmark check
tests/vdev/run.sh test_audio         # one file
tests/vdev/bench.py                  # print the numbers, write bench-results.json
VDEV_ASAN=1 tests/vdev/run.sh test_input   # AddressSanitizer + UBSan
```

In the browser you can touch the glass, press the buttons, send relay verbs,
move the sensors, break parts, and put a device to sleep and wake it. **Play
device sound here** and **Use my microphone** are off until you turn them on.

- An action goes to the board you made it on, with the time you made it. A slow
  answer from the server does not turn a tap into a long press.
- If the server misses a request, nothing is sent twice. Buttons, fingers and the
  microphone you have let go of are let go on the device as soon as it answers
  again. Anything else you did is reported as uncertain, for you to repeat.
- The controls are dimmed, and do nothing, until the device on screen has
  answered. The glass waits for its own first picture too.
- PWR on the AMOLED-1.8 acts when you let go: a short press turns the page, one of
  a second or more puts the device to sleep. A press that was refused, or whose
  end never reached the server, does nothing.
- A press is complete only when the mouse button, finger or key that began it comes
  up. If the browser takes the pointer away, or you leave the window or switch board
  first, the press is cut short: PWR does nothing, and a finger on the glass is no
  tap or swipe. To the firmware that finger vanished on a dead touch bus, so the log
  shows a few failed reads. A finger you put down before the firmware is done with the
  last one waits for that, up to 0.2 s after a cut, and then stays down for as long as
  you held it. AI, Up and Down are pins and can only go up again, so
  the firmware takes a short press of those as a click however it ended.
- A touch works only on the card you were looking at. If it reaches the firmware late
  and another card is there by then, or the device has turned or been locked or
  unlocked, it is ignored and the log says so. If the same card was drawn again, a
  swipe still works and a tap does not, because the buttons may have moved.
- A new card can be touched once the firmware has finished drawing it. On the reTerminal
  its picture is there up to two seconds earlier, while the panel is busy, and a tap or
  swipe that begins on that picture is ignored too, also when it is the same list being
  scrolled. On a real board such a touch goes to the old card, and still does if the
  drawing fails. A script sees that as well: `d.touch()` passes on every touch, unless
  you give it the `picture` it was made on.
- An action works only on the boot you were looking at. If the device has
  restarted since, by itself or from another tab, the action is refused and the
  page says so. **Power cycle**, **Factory state** and **Paired state** always
  work.
- Several tabs can show one device. While one of them holds a button, a finger or
  the microphone, device time follows that tab alone and the others cannot press.
  They can still move sliders, send verbs and restart the device.
- Your microphone works for one board, until that board next sleeps or restarts,
  whatever the cause. It also turns off when you switch board. Nothing already
  recorded is used after that, and only you can turn it on again. If the browser
  cannot use it after you gave permission, it is released at once and the page
  says why.
- Turning **Play device sound here** off also silences what is already queued. So do
  switching board and the restart buttons, though the sound then stays on for the
  device that comes next. Nothing from before you turned it on is played.
- The viewer keeps no recordings. A voice message goes to the in-memory backend,
  which drops it. The last 600 log lines and the last 20 requests, replies and
  events stay in memory until you stop the server. A device in a Python script
  keeps everything, so that a test can look at it.
- **Power cycle** keeps the sliders, the Wi-Fi switch and the microphone fixture.
  Any restart clears armed faults.

From Python:

```python
from vdev import Device, tone            # tools/vdev on sys.path

with Device("fnk0104s") as d:
    d.enrol()                            # throwaway identity, in-memory backend
    d.mic(tone(440, 5))
    print(d.invoke("voice 2"))           # record, upload, ask, paint the answer
    d.fault("i2c_timeout:ft6336", -1)    # the touch controller stops answering
    d.png("glass.png")
```

## The boards

The targets come from `Kconfig.projbuild`. The build stops if a board is added
there and not here, and a test compares the list with the CI matrix.

| | reterminal | fnk0104s | amoled18 |
|---|---|---|---|
| Glass | 800×480, 4 grays | 320×480 colour, light theme | 368×448 colour, dark theme |
| Panel model | SSD1677, decoded from SPI | RGB565 strips | RGB565 strips |
| Touch | GT911 | FT6336U | CST820 behind the TCA9554 |
| Buttons | AI, Up, Down | BOOT | BOOT, PWR (AXP2101) |
| Microphone | PDM | ES8311 ADC | ES8311 ADC (see below) |
| Sound | piezo tones, no PCM | ES8311 DAC + amplifier | ES8311 DAC + amplifier (see below) |
| Battery | BQ27220 gauge | voltage divider on the ADC | AXP2101 |
| Clock chip | PCF8563 | none | PCF85063A |
| Motion | LSM6DS3TR-C | none | QMI8658 |
| Temperature, humidity | SHT40 | none | none |
| Other | microSD | microSD, status light | |

A part a board lacks is absent here too: the firmware reports `null` or "not
supported", exactly as it does on the device. On the AMOLED-1.8 the audio code is
built and runs here, but `board_caps.cpp` still says `mic`, `buzzer` and
`speaker` are false until someone proves them on hardware. A pass here is not
that proof.

## What is real and what is simulated

**Firmware that runs unmodified:** `app_main` and every module in
`firmware/main/CMakeLists.txt` for that board, except the two BLE ones. That
covers the renderer, cards, touch and gesture logic, buttons, lock, onboarding,
the setup portal's handlers, the relay loop, voice, chimes, settings, sleep and
wake. The vendored panel, touch, gauge and button drivers run too. The source
list and `sdkconfig` are read from the firmware tree at build time.

**Simulated:**

| Part | How | Limits |
|---|---|---|
| FreeRTOS, `esp_timer` | One thread, switched only at blocking calls, on a virtual clock | No preemption, no second core: races that need either cannot appear |
| I2C chips | Register level, on the board's own pins. Probes and transfers meet the same faults | Transfers take no time |
| Clock chip | Runs on through resets, sleep and power cuts, as on its battery | No drift |
| E-ink panel | Decodes the driver's commands; BUSY lasts as long as the scenario says | No ghosting or waveforms |
| Colour panels | At the `esp_lcd` call level | The ST7796 and CO5300 command sets are not checked |
| Microphone, speaker | At the I2S DMA ring, at the exact sample rate | No analogue behaviour; codec registers are not checked |
| Wi-Fi, HTTP, SNTP | Answers come from `Backend` in `vdev.py` | No TLS, TCP, DNS or radio |
| NVS, microSD | Files in the device's state directory | No wear, no real FAT; `sd format` is refused |
| Free heap | A scenario input, so low-memory guards can be tested | Never a measurement |

**Not simulated, and said so:** Bluetooth answers "not supported". JPEG photos
are refused, because the decoder lives in the chip's ROM. OTA runs every check
up to the first flash write, which is refused.

**Isolation.** The programs contain no socket calls, and a test enforces it.
Each device has its own state directory, a made-up device id and token, and a
locally administered MAC address. Nothing here can enrol, upload, or push an
image to a real board.

## Sound and microphone

The real code runs from the voice verb or button down to the I2S driver calls,
and from the chime name down to the samples or piezo tone.

- **Input** is a 16 kHz WAV (`d.mic_wav`), generated samples (`d.mic`), or your
  own microphone in the browser. The same fixture gives the same recording,
  sample for sample.
- **Output** is captured as it plays. `d.speaker()` returns the PCM that left the
  DMA ring while the amplifier was on, newest 60 seconds. The reTerminal gives
  `buzzer` events with frequency and duty, because it has no PCM output.
- **Buffering** is counted: `rx_overrun_frames` when a recording falls behind,
  `tx_underrun_frames` when a sound has a hole in it. The hole is in the captured
  PCM too, as silence of that length.

The suite covers start and stop, amplifier timing, a stalled reader and writer,
a stopped clock, a missing codec, a failed start, no memory, and silence. None of
it says how a device sounds.

## Faults and inputs

`d.set(...)` changes the world: battery, USB, temperature, tilt, clock, card,
free heap. `d.fault(name, count, after)` lets `after` uses pass, then fails
`count` of them (`-1` = until cleared). An unknown name is an error. The names
are in `tools/vdev/src/main.cpp`; the common ones:

| Area | Faults |
|---|---|
| Buses | `i2c_timeout`, `i2c_nack`, either with `:<chip>` for one part |
| Panels | `spi_tx`, `epd_busy_stuck`, `lcd_draw`, `lcd_stall`, `lcd_init` |
| Audio | `i2s_new`, `i2s_init`, `i2s_enable`, `i2s_read_timeout`, `i2s_read_stall`, `i2s_write_timeout`, `i2s_write_stall` |
| Data | `sht40_crc`, `touch_garbage`, `adc`, `nvs_write`, `sd_io`, `sd_data` |
| Memory | `alloc` (with `alloc_fault_min`), `task_create`, `queue_create` |

`d.power_cycle(off_s)` cuts the power for that long, and `d.wake("ok", after_s)`
wakes a sleeping device after that long. The clock chip shows the difference.

The network fails through the backend: `backend.down = "connect"` or
`"timeout"`, a reply with `cut_after`, a stream that resets, or
`d.wifi(link=False)`.

## Measurements

`bench.py` runs eleven workloads on each board: five card types, a relay scroll,
a tap, a status request, a two-second voice question, a chime and an idle minute.
It writes JSON with two separate groups of numbers.

| Group | Contains | Repeatable? | Fails the check when |
|---|---|---|---|
| `model` | Allocations and bytes, peak heap, bytes sent to the panel, task switches, virtual latency | Identical every run | more than 2 % above the baseline |
| `host` | CPU time of the firmware's own code on this computer | Varies | more than 2.5× the baseline, relative to a calibration loop |

A workload that leaves more than 16 bytes behind per iteration also fails. That
count covers the firmware's own allocations and nothing else. It does not see the
simulated parts, the Python process or the browser page. Their memory has its own
tests: `test_the_simulated_parts_leave_nothing_behind` and
`test_a_long_session_keeps_no_recording_and_little_else`, and the page's log and
sound queue in `viewer_page_test.mjs`.

The report includes peak process memory and stack use per task.

**These are host numbers.** The build is 64-bit, on another processor, with
another allocator. Compare one revision with another; do not read them as
ESP32-S3 CPU load, heap, PSRAM or screen refresh time. Virtual latency contains
the firmware's own waiting (polling, delays, debounce) plus the e-ink BUSY time
the scenario sets. It contains no computing, bus or display time.

`tap_to_first_frame` has two latencies, both from the moment the finger lifts.
`virtual_latency_ms` ends when the inverted button is sent to the simulated
glass, before any e-ink BUSY time. `flash_cycle_ms` ends when the button has been
drawn back, so it includes the firmware's 220 ms hold and, on the reTerminal, two
BUSY periods.

After an intended change: `tests/vdev/bench.py --update`, and explain the diff.

## What only hardware can tell you

| Question | Measure on a board with |
|---|---|
| CPU load per task | `CONFIG_FREERTOS_GENERATE_RUN_TIME_STATS` and `vTaskGetRunTimeStats` in a bench build |
| Free heap and PSRAM, and their lowest point | `status` over the relay, and the `heapmark` lines in the boot log |
| Stack headroom | `uxTaskGetStackHighWaterMark` on the target; the host value is a placeholder |
| Card and touch latency | `status` first-paint fields; a GPIO toggle and a logic analyser for touch to glass |
| Panel refresh, ghosting, colour | the panel, and the `screenshot` verb for what was sent |
| Loudness, noise, clipping | `miccheck`, and a recording in the room |
| Power, sleep current, RF, signal integrity | instruments on the bench |

No estimate of these is derived from host numbers anywhere in this repository,
because nothing has calibrated one.

## Why not an emulator

Both candidates were checked on 26 December 2026.

### Espressif QEMU

Release [`esp-develop-9.2.2-20261109`](https://github.com/espressif/qemu/releases/tag/esp-develop-9.2.2-20261109)
(its binary reports `esp_develop_9.2.2_20261109`), with the three images CI built
from `2169e086`. `tools/vdev/qemu_spike.py` repeats the runs.

- **It runs our firmware's real instructions, up to the first screen.** The
  reTerminal image boots, finds its 8 MB PSRAM, enters `app_main`, passes the
  board and display steps, and stops while painting the splash. The panel hangs
  off the SPI controller QEMU lacks. This needed a scratch copy restamped for
  16 MB flash, because QEMU refuses 32 MB.
- **The colour boards show nothing after the bootloader.** They log over USB,
  which QEMU does not have. Their app code was executing, and never reached
  anything visible.
- **The missing parts are the ones we need.** Espressif's [feature
  matrix](https://github.com/espressif/esp-toolchain-docs/blob/main/qemu/README.md)
  marks I2C, I2S, general SPI, LEDC, RMT, SD/MMC, USB, Wi-Fi, Bluetooth and the
  GPIO matrix as unsupported on the ESP32-S3. That is every panel, touch
  controller, sensor, microphone and speaker here.

Using QEMU would mean writing those peripherals inside QEMU first. It is open
source (GPLv2) and runs headless and offline, so it stays the right tool for
code that touches only CPU, memory and UART. Its timing is not cycle-accurate
either.

### Cirkit Designer

Read from the vendor's
[ESP32-S3 page](https://www.cirkitdesigner.com/docs/platforms/esp32-s3/), all 27
pages in its documentation sitemap, and its founder's [article on Espressif's
developer site](https://developer.espressif.com/blog/2026/10/cirkit-esp32-s3-browser-simulation/).
We did not run our firmware in it: that means uploading to a third-party
service.

| Question | What the documentation says |
|---|---|
| Runs ESP32-S3 instructions? | Yes, in the browser, through Espressif's ROM and bootloader |
| Our own ESP-IDF build? | Yes, custom `.bin` upload. No size, layout or 32 MB statement |
| I2S, PDM? | Not in the ESP32-S3 list. I2S is listed for the original ESP32 only |
| Our panels and chips? | None shown. Parts can be added with its custom component system |
| CPU or heap measurements? | None described |
| Headless, CLI or CI? | Not mentioned on any page |
| Source, licence, offline use? | No source or licence found. The emulator runs locally; compiling, AI and internet access use Cirkit's servers |

It suits drawing a circuit and trying a sketch. It cannot be this project's
regression platform while audio is missing and there is no documented way to run
it unattended or pin a version.

### The choice

Compiling the source reaches every peripheral driver on every board, is
deterministic, and runs in CI in seconds. The price is that Xtensa code
generation, 32-bit sizes, interrupts and real concurrency are out of reach. If
QEMU gains I2C, SPI and I2S for the ESP32-S3, run the spike again.

## Keeping it working

- A new ESP-IDF call in the firmware fails to compile or link here. Declare it in
  `tools/vdev/idf/vdev_idf.h` and implement it in `tools/vdev/src/`, or answer
  `ESP_ERR_NOT_SUPPORTED` and add it to the list above. Do not return a made-up
  success.
- A new chip goes in `chips.cpp`. Model the registers its driver reads.
- A new board needs its name in `tools/vdev/CMakeLists.txt` and `vdev.py`, its
  parts in `chips.cpp`, and a row in `tests/vdev/test_boards.py`.
