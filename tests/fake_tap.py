"""Stands in for mac_tap in tests: prints "FORMAT <rate> <channels>", then a float32 tone on stdout in real time.

    --fail-starts 2,4 --count FILE   the 2nd and 4th start fail the way mac_tap does (FILE counts the starts)
    --die-after S                    stop by itself after S seconds, as if the capture broke
    --pid-file FILE                  where to write its process id (to check that it is gone afterwards)
    --no-audio                       print FORMAT, then send nothing (a tap that never starts)
"""
import argparse
import array
import math
import sys
import time
from pathlib import Path

p = argparse.ArgumentParser()
p.add_argument("--rate", type=int, default=48000)
p.add_argument("--channels", type=int, default=2)
p.add_argument("--freq", type=float, default=440.0)
p.add_argument("--amp", type=float, default=0.5)
p.add_argument("--die-after", type=float)
p.add_argument("--fail-starts", default="")
p.add_argument("--count", type=Path)
p.add_argument("--pid-file", type=Path)
p.add_argument("--no-audio", action="store_true")
a = p.parse_args()

n = 1
if a.count:
    n = int(a.count.read_text()) + 1 if a.count.exists() else 1
    a.count.write_text(str(n))
if str(n) in a.fail_starts.split(","):
    sys.stderr.write("mac_tap: cannot create process tap — macOS 14.2+ and System Audio Recording permission "
                     "required (OSStatus 1852797029)\n")
    sys.exit(1)
if a.pid_file:
    import os
    a.pid_file.write_text(str(os.getpid()))

out = sys.stdout.buffer
out.write(f"FORMAT {a.rate} {a.channels}\n".encode())
out.flush()
if a.no_audio:
    try:
        time.sleep(3600)
    except KeyboardInterrupt:
        pass
    sys.exit(0)
block = a.rate // 100                                   # 10 ms, like Core Audio
t0, k = time.monotonic(), 0
try:
    while a.die_after is None or time.monotonic() - t0 < a.die_after:
        frames = array.array("f")
        for i in range(block):
            v = a.amp * math.sin(2 * math.pi * a.freq * (k + i) / a.rate)
            frames.extend([v] * a.channels)
        out.write(frames.tobytes())
        out.flush()
        k += block
        ahead = k / a.rate - (time.monotonic() - t0)
        if ahead > 0:
            time.sleep(ahead)
except (KeyboardInterrupt, BrokenPipeError):
    pass
if a.die_after is not None:
    sys.stderr.write("mac_tap: device went away\n")
    sys.exit(3)
