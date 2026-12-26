#!/usr/bin/env bash
# Every virtual-device scenario, headless, all boards. Needs a C++20 compiler,
# CMake and Python 3; no ESP-IDF, no board, no network.
#
#   tests/vdev/run.sh                 # scenarios, then the benchmark check
#   tests/vdev/run.sh test_audio      # one file (or test_audio.Sound.test_...)
set -euo pipefail
cd "$(dirname "$0")"
python3 -c 'import sys; sys.path.insert(0, "../../tools/vdev"); import vdev; vdev.build()'
if [ $# -gt 0 ]; then exec python3 -m unittest -v "$@"; fi
python3 -m unittest discover -p 'test_*.py'
python3 bench.py --check
