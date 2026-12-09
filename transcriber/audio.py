"""Audio sources. Each calls `on_audio(pcm)` in the event loop with PCM16 mono chunks of about 100 ms.

MicSource uses `sounddevice` (PortAudio; bundled in its macOS and Windows wheels, `libportaudio2` on Linux). The
capture callback runs on PortAudio's own thread and only hands the bytes to the event loop; it never blocks.
If the microphone stops delivering audio (unplugged, taken by another app), it is reopened every few seconds, the
gap is reported and its length passed on (silence in the WAV, skipped for Soniox) so times stay true to the clock. A
microphone that has given only exact zeros since the start (on a Mac: no microphone permission for the terminal) is
reported once on screen. (Later all-zero stretches are normal: BlackHole or VB-Cable give zeros when nobody speaks.)
"""
from __future__ import annotations

import array
import asyncio
import logging
import os
import string
import struct
import time
import wave
from pathlib import Path

log = logging.getLogger("transcriber.audio")

RATE = 16000
CHUNK_S = 0.1
SILENT_AFTER_S = 3.0            # no audio from the device for this long = it is gone; reopen it
ZEROS_AFTER_S = 5.0             # only exact zeros since the start for this long = no permission / muted
MAX_FILL_S = 3600.0             # longest microphone gap filled with silence
_CHUNK_ID = set((string.ascii_letters + string.digits + " ").encode())


def to_mono(pcm: bytes, channels: int) -> bytes:
    if channels == 1:
        return pcm
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - len(pcm) % (2 * channels)])
    out = array.array("h", (sum(a[i:i + channels]) // channels for i in range(0, len(a), channels)))
    return out.tobytes()


def list_devices() -> str:
    import sounddevice as sd
    lines = []
    default_in = sd.default.device[0] if isinstance(sd.default.device, (list, tuple)) else sd.default.device
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0:
            mark = "*" if i == default_in else " "
            lines.append(f"{mark} {i:>3}  {d['name']}  ({int(d['default_samplerate'])} Hz, "
                         f"{d['max_input_channels']} ch)")
    return "\n".join(lines) or "No input devices found."


def pick_device(name: str | None):
    """A device number, or the first input whose name contains `name` (case-insensitive); None = default."""
    if name is None or name == "":
        return None
    if name.isdigit():
        return int(name)
    import sounddevice as sd
    for i, d in enumerate(sd.query_devices()):
        if d["max_input_channels"] > 0 and name.lower() in d["name"].lower():
            return i
    raise SystemExit(f"No input device matches {name!r}. See: transcribe --list-devices")


def mic_rate(device) -> int:
    """16 kHz if the device takes it (what Soniox gets anyway), else the device's own rate."""
    import sounddevice as sd
    try:
        sd.check_input_settings(device=device, samplerate=RATE, channels=1, dtype="int16")
        return RATE
    except Exception:
        return int(sd.query_devices(device, "input")["default_samplerate"])


class MicSource:
    def __init__(self, device, rate: int, on_audio, on_problem, on_gap=None, on_notice=None) -> None:
        """on_problem(text): written in the transcript and shown. on_notice(text): shown only.
        on_gap(samples): the microphone was away this long (silence in the WAV, skipped for Soniox)."""
        self.device, self.rate = device, rate
        self.on_audio, self.on_problem, self.on_gap = on_audio, on_problem, on_gap
        self.on_notice = on_notice or (lambda text: None)
        self.overflows = 0
        self._last = time.monotonic()
        self._last_audio: float | None = None     # when the last chunk arrived (for filling a gap)
        self._zeros_s = 0.0
        self._heard = False                       # any sound at all since the start
        self._zeros_warned = False

    async def run(self, stop: asyncio.Event) -> None:
        import sounddevice as sd
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        def callback(indata, frames, t, status):      # PortAudio thread: hand over and return
            if status and status.input_overflow:
                self.overflows += 1
            try:
                loop.call_soon_threadsafe(queue.put_nowait, bytes(indata))
            except RuntimeError:
                pass                                   # loop closed while stopping

        async def pump():
            while True:
                pcm = await queue.get()
                self._last = self._last_audio = time.monotonic()
                self._check_zeros(pcm)
                self.on_audio(pcm)

        pumper = asyncio.create_task(pump())
        problem = False
        try:
            while not stop.is_set():
                try:
                    with sd.RawInputStream(samplerate=self.rate, channels=1, dtype="int16", device=self.device,
                                           blocksize=int(self.rate * CHUNK_S), callback=callback):
                        self._last = time.monotonic()
                        if problem:
                            self._fill_gap()
                            self.on_problem("microphone is back")
                            problem = False
                        while not stop.is_set():
                            try:
                                await asyncio.wait_for(stop.wait(), 0.5)
                            except asyncio.TimeoutError:
                                pass
                            if time.monotonic() - self._last > SILENT_AFTER_S:
                                raise OSError("no audio from the microphone")
                except Exception as e:
                    if stop.is_set():
                        break
                    if not problem:
                        self.on_problem(f"microphone problem ({e}); trying to reopen it")
                        problem = True
                    try:
                        await asyncio.wait_for(stop.wait(), 2.0)
                    except asyncio.TimeoutError:
                        pass
        finally:
            await asyncio.sleep(0.05)
            while not queue.empty():
                self.on_audio(queue.get_nowait())
            pumper.cancel()


    def _fill_gap(self) -> None:
        """Report the time the microphone was away, so later audio keeps its true time."""
        if self._last_audio is None or self.on_gap is None:
            return
        n = int(min(time.monotonic() - self._last_audio, MAX_FILL_S) * self.rate)
        self._last_audio = time.monotonic()
        if n > 0:
            self.on_gap(n)

    def _check_zeros(self, pcm: bytes) -> None:
        if self._heard or self._zeros_warned:
            return
        if pcm.strip(b"\x00"):
            self._heard = True
            return
        self._zeros_s += len(pcm) / 2 / self.rate
        if self._zeros_s >= ZEROS_AFTER_S:
            self._zeros_warned = True
            self.on_notice("No sound from the input yet (only digital silence). Is it muted, or (on a Mac) does "
                           "the terminal have microphone permission? Recording goes on.")


class FileSource:
    """A WAV file (PCM16). `live=True` plays it at real-time pace as if it were the microphone (used by tests);
    otherwise it is read as fast as the session can take it."""

    def __init__(self, path: Path, on_audio, wait_room=None, live: bool = False) -> None:
        self.path, self.on_audio, self.wait_room, self.live = path, on_audio, wait_room, live
        try:
            with wave.open(str(path), "rb") as w:
                ok = w.getsampwidth() == 2 and w.getcomptype() == "NONE"
                self.rate, self.channels, self.frames = w.getframerate(), w.getnchannels(), w.getnframes()
        except (wave.Error, EOFError) as e:
            raise SystemExit(f"{path.name}: not a WAV file this tool can read ({e})")
        if not ok:
            raise SystemExit(f"{path.name}: only 16-bit PCM WAV files are supported "
                             "(convert with: ffmpeg -i in.m4a -ac 1 -ar 16000 out.wav)")
        self.stale = self._stale_frames()       # a recording cut off by a crash: its header undercounts it
        if self.stale:
            self.frames = self.stale

    def _stale_frames(self) -> int:
        """Frames in a WAV of ours whose header was not updated before the process died (0 if not that case).
        Only a plain 44-byte header with nothing but audio after the counted data qualifies; the file is not changed."""
        with self.path.open("rb") as f:
            head = f.read(44)
            size = os.fstat(f.fileno()).st_size
            if len(head) < 44 or head[:4] != b"RIFF" or head[8:16] != b"WAVEfmt " or head[36:40] != b"data":
                return 0
            declared = struct.unpack("<I", head[40:44])[0]
            if size - 44 <= declared:
                return 0
            f.seek(44 + declared)
            nxt = f.read(4)
        if len(nxt) == 4 and all(c in _CHUNK_ID for c in nxt):
            return 0                            # another chunk follows the data (LIST, id3...): a normal file
        return (size - 44) // (2 * self.channels)

    def _open(self):
        if not self.stale:
            return wave.open(str(self.path), "rb")
        return _RawPcm(self.path, 2 * self.channels)

    @property
    def duration(self) -> float:
        return self.frames / self.rate

    async def run(self, stop: asyncio.Event) -> None:
        n = int(self.rate * CHUNK_S)
        t0 = time.monotonic()
        done = 0
        with self._open() as w:
            while not stop.is_set():
                pcm = w.readframes(n)
                if not pcm:
                    return
                self.on_audio(to_mono(pcm, self.channels))
                done += len(pcm) // (2 * self.channels)
                if self.live:
                    ahead = done / self.rate - (time.monotonic() - t0)
                    if ahead > 0:
                        await asyncio.sleep(ahead)
                else:
                    if self.wait_room:
                        await self.wait_room()
                    await asyncio.sleep(0)


class _RawPcm:
    """PCM after a 44-byte header, read to the end of the file (for a WAV whose header a crash left out of date)."""

    def __init__(self, path: Path, frame_bytes: int) -> None:
        self._f, self._fb = path.open("rb"), frame_bytes
        self._f.seek(44)

    def readframes(self, n: int) -> bytes:
        data = self._f.read(n * self._fb)
        return data[: len(data) - len(data) % self._fb]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self._f.close()
