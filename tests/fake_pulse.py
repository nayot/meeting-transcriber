"""Stands in for pactl and parec in tests (Linux system audio). Installed under both names in a folder put first
on PATH; it looks at the name it was called by.

    pactl: the default sink is read from $FAKE_SINK_FILE, so a test can "plug in headphones" mid-run.
    parec: writes a PCM16 tone to the file named last, in real time, until SIGINT/SIGTERM; logs its --device to
           $FAKE_PAREC_LOG.
"""
import array
import math
import os
import signal
import sys
import time
from pathlib import Path

name = Path(sys.argv[0]).name
args = sys.argv[1:]

if name == "pactl":
    sink = Path(os.environ["FAKE_SINK_FILE"]).read_text().strip()
    if args == ["get-default-sink"]:
        print(sink)
    elif args == ["info"]:
        print(f"Server Name: fake\nDefault Sink: {sink}\nDefault Source: mic")
    elif args == ["list", "short", "sources"]:
        print("1\talsa_output.speakers.monitor\tPipeWire\ts16le 2ch 48000Hz\tSUSPENDED")
        print("2\tbluez_output.headphones.monitor\tPipeWire\ts16le 2ch 48000Hz\tSUSPENDED")
        print("3\talsa_input.mic\tPipeWire\ts16le 1ch 48000Hz\tRUNNING")
    else:
        sys.exit(f"fake pactl: {args}")
    sys.exit(0)

# parec
opts = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
assert opts["format"] == "s16le" and opts["channels"] == "1" and opts["file-format"] == "raw", opts
rate = int(opts["rate"])
with open(os.environ["FAKE_PAREC_LOG"], "a") as log:
    log.write(opts["device"] + "\n")
stopped = []
signal.signal(signal.SIGINT, lambda *a: stopped.append(1))
signal.signal(signal.SIGTERM, lambda *a: stopped.append(1))
block, k, t0 = rate // 20, 0, time.monotonic()
with open(args[-1], "wb") as f:
    while not stopped:
        f.write(array.array("h", (int(12000 * math.sin(2 * math.pi * 440 * (k + i) / rate))
                                  for i in range(block))).tobytes())
        f.flush()
        k += block
        ahead = k / rate - (time.monotonic() - t0)
        if ahead > 0:
            time.sleep(ahead)
