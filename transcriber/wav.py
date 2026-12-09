"""WAV file that is valid at every moment: the header's sizes are rewritten every few seconds and on close, so a
killed process still leaves a file that plays up to the last rewrite (at most PATCH_EVERY_S of sound is unindexed;
`repair()` recovers it from the file size)."""
from __future__ import annotations

import os
import struct
import time
from pathlib import Path

SAMPLE_WIDTH = 2  # PCM16
HEADER_BYTES = 44
PATCH_EVERY_S = 2.0


def header(data_bytes: int, rate: int, channels: int) -> bytes:
    return (b"RIFF" + struct.pack("<I", 36 + data_bytes) + b"WAVE"
            + b"fmt " + struct.pack("<IHHIIHH", 16, 1, channels, rate, rate * channels * SAMPLE_WIDTH,
                                    channels * SAMPLE_WIDTH, SAMPLE_WIDTH * 8)
            + b"data" + struct.pack("<I", data_bytes))


class WavWriter:
    def __init__(self, path: Path, rate: int, channels: int = 1) -> None:
        self.path, self.rate, self.channels = path, rate, channels
        self._f = path.open("w+b")
        self._data = 0
        self._f.write(header(0, rate, channels))
        self._last_patch = time.monotonic()

    @property
    def seconds(self) -> float:
        return self._data / (self.rate * self.channels * SAMPLE_WIDTH)

    def write(self, pcm: bytes) -> None:
        if self._f.closed:
            return
        self._f.write(pcm)
        self._data += len(pcm)
        if time.monotonic() - self._last_patch >= PATCH_EVERY_S:
            self._patch()

    def _patch(self) -> None:
        end = self._f.tell()
        self._f.seek(0)
        self._f.write(header(self._data, self.rate, self.channels))
        self._f.seek(end)
        self._f.flush()
        os.fsync(self._f.fileno())
        self._last_patch = time.monotonic()

    def close(self) -> None:
        if not self._f.closed:
            try:
                self._patch()
            finally:
                self._f.close()


def repair(path: Path) -> int:
    """Fix the header of a WAV left by a killed run (sizes from the file length). Returns the data bytes."""
    with path.open("r+b") as f:
        head = f.read(HEADER_BYTES)
        if len(head) < HEADER_BYTES or head[:4] != b"RIFF" or head[12:16] != b"fmt " or head[36:40] != b"data":
            raise ValueError(f"{path.name} is not a WAV written by this tool")
        channels, rate = struct.unpack("<HI", head[22:28])
        data = os.fstat(f.fileno()).st_size - HEADER_BYTES
        data -= data % (channels * SAMPLE_WIDTH)
        f.truncate(HEADER_BYTES + data)
        f.seek(0)
        f.write(header(data, rate, channels))
    return data
