"""The computer's own sound (the other side of a Zoom or Google Meet call heard in headphones), mixed into the
microphone so both sides are transcribed. On by default; `transcribe --mic-only` leaves it out.

    macOS 14.2+  a Core Audio process tap (mac_tap.swift, built once with swiftc into ~/.cache/meeting-transcriber).
                 The terminal app needs System Settings > Privacy & Security > Screen & System Audio Recording.
    Linux        the monitor of the default output (PulseAudio or PipeWire), recorded with parec.
    Windows      not supported yet.

Adapted from nayot/meetingRecorder. The capture runs in a helper process and a thread reads it, so a busy event
loop never holds up the capture. The microphone stays the clock: each microphone chunk takes the same length of
system audio (silence when there is none), so a failing system capture cannot stop or delay the recording. If it
fails during the meeting, that is noted in the transcript and it is restarted every few seconds.
"""
from __future__ import annotations

import array
import asyncio
import collections
import hashlib
import os
import platform
import queue
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

RETRY_S = 3.0                   # between attempts to restart a failed capture
STALL_S = 5.0                   # a running capture that gives no data this long is stuck: restart it
QUIET_NOTICE_S = float(os.environ.get("TRANSCRIBER_TEST_QUIET_S", 30))  # only silence this long from the start: say so
FIRST_START_S = 30.0            # the first start may wait for the macOS permission question
FIRST_AUDIO_S = 3.0             # after its FORMAT line, a helper that sends no audio this long has not started
RESTART_S = 10.0
KEEP_S = 1.0                    # computer sound waiting for the microphone; older is dropped
SINK_CHECK_S = 3.0              # Linux: how often to look whether the sound output changed (headphones plugged in)
SWIFT = Path(__file__).with_name("mac_tap.swift")


class SystemAudioError(Exception):
    """The computer's sound cannot be recorded; the message says why in plain words."""


# --- format conversion and mixing (no numpy) -----------------------------------------------------------------------
def _s16(x: float) -> int:
    if x != x:                                  # NaN
        return 0
    x = 1.0 if x > 1.0 else -1.0 if x < -1.0 else x
    return int(x * 32767)


class Converter:
    """Raw capture ("f32" or "s16", interleaved, any rate) -> PCM16 mono at `rate`. Keeps its state between chunks
    (a partial frame, the resampling position), so chunk boundaries do not matter."""

    def __init__(self, kind: str, src_rate: int, channels: int, rate: int) -> None:
        self.kind, self.channels = kind, channels
        self.frame = (4 if kind == "f32" else 2) * channels
        self.num, self.den = src_rate, rate       # input samples per output sample = num / den (kept exact)
        self.direct = kind == "s16" and channels == 1 and src_rate == rate
        self.rest = b""
        self.buf: list[float] = []
        self.pos = 0                              # where the next output sample starts, in 1/den input samples

    def __call__(self, raw: bytes) -> bytes:
        data = self.rest + raw
        cut = len(data) - len(data) % self.frame
        self.rest = data[cut:]
        if self.direct:
            return data[:cut]
        a = array.array("f" if self.kind == "f32" else "h")
        a.frombytes(data[:cut])
        c, scale = self.channels, (1.0 if self.kind == "f32" else 1 / 32768)
        if c == 1:
            self.buf.extend(x * scale for x in a)
        else:
            k = scale / c
            self.buf.extend(sum(a[i:i + c]) * k for i in range(0, len(a), c))
        return array.array("h", map(_s16, self._resample())).tobytes()

    def _resample(self) -> list[float]:
        buf, pos, num, den, n = self.buf, self.pos, self.num, self.den, len(self.buf)
        if num == den:
            self.buf = []
            return buf
        out = []
        if num > den:                             # down: the average of the samples each output sample covers
            while True:
                i0, i1 = pos // den, (pos + num) // den
                if i1 > n:
                    break
                out.append(sum(buf[i0:i1]) / (i1 - i0))
                pos += num
        else:                                     # up: straight line between neighbours
            while True:
                i = pos // den
                if i + 1 >= n:
                    break
                out.append(buf[i] + (buf[i + 1] - buf[i]) * (pos % den / den))
                pos += num
        done = min(pos // den, n)
        del buf[:done]
        self.pos = pos - done * den
        return out


class Mixer:
    """Holds the computer's sound until the microphone chunk for the same moment comes, then adds the two."""

    def __init__(self, rate: int, keep_s: float = KEEP_S) -> None:
        self.buf = array.array("h")
        self.max = int(rate * keep_s)
        self.dropped = 0

    def add(self, pcm: bytes) -> None:
        self.buf.frombytes(pcm[: len(pcm) - len(pcm) % 2])
        over = len(self.buf) - self.max
        if over > 0:                              # the microphone is away or slower: drop the oldest
            del self.buf[:over]
            self.dropped += over

    def clear(self) -> None:
        """The microphone was away: what is held belongs to that time, not to the next chunk."""
        del self.buf[:]

    def mix(self, mic: bytes) -> bytes:
        n = min(len(mic) // 2, len(self.buf))
        if n == 0:
            return mic
        m = array.array("h")
        m.frombytes(mic[: len(mic) - len(mic) % 2])
        s = self.buf[:n]
        del self.buf[:n]
        m[:n] = array.array("h", [min(32767, max(-32768, a + b)) for a, b in zip(m, s)])
        return m.tobytes()


# --- the helper processes ------------------------------------------------------------------------------------------
class _End:
    def __init__(self, text: str, quiet: bool = False) -> None:
        self.text, self.quiet = text, quiet       # quiet: an expected restart (the sound output changed)


_libc = None


def _spawn(cmd: list[str], **kw) -> subprocess.Popen:
    """Start a helper in its own session (Ctrl-C in the terminal is ours to handle). On Linux it also dies with us,
    so a crash never leaves it recording."""
    pre = None
    if sys.platform.startswith("linux"):
        global _libc
        try:
            import ctypes
            _libc = _libc or ctypes.CDLL(None, use_errno=True)
            pre = lambda: _libc.prctl(1, signal.SIGTERM)       # PR_SET_PDEATHSIG
        except OSError:
            pre = None
    try:
        return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True,
                                preexec_fn=pre, **kw)
    except OSError as e:
        raise SystemAudioError(f"cannot start {Path(cmd[0]).name} ({e})") from e


class _Capture:
    label = ""
    fmt: tuple[str, int, int] = ("s16", 16000, 1)

    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.err: collections.deque[str] = collections.deque(maxlen=5)

    def _drain_stderr(self, proc: subprocess.Popen) -> None:
        def run():
            for line in proc.stderr:
                text = line.decode("utf-8", "replace").strip()
                if text:
                    self.err.append(text)
        threading.Thread(target=run, daemon=True).start()

    def _why(self, default: str) -> str:
        return self.err[-1][:300] if self.err else default

    def start(self, put, timeout: float) -> None:
        raise NotImplementedError

    def stop(self) -> None:
        p, self.proc = self.proc, None
        if p is None:
            return
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGINT)      # both helpers finish their file / stream cleanly on SIGINT
                p.wait(2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(2)
            except OSError:
                pass

    def cleanup(self) -> None:
        pass


class _Helper(_Capture):
    """A helper that prints "FORMAT <rate> <channels>", then sends interleaved float32 on stdout (mac_tap)."""

    def __init__(self, cmd: list[str], label: str) -> None:
        super().__init__()
        self.cmd, self.label = cmd, label

    def start(self, put, timeout: float) -> None:
        self.err.clear()
        proc = _spawn(self.cmd, stdout=subprocess.PIPE)
        self.proc = proc
        self._drain_stderr(proc)
        ready, flowing, found = threading.Event(), threading.Event(), []

        def read():
            out = proc.stdout
            try:
                head = out.readline().decode("ascii", "replace").split()
                if len(head) == 3 and head[0] == "FORMAT" and head[1].isdigit() and head[2].isdigit() \
                        and int(head[1]) > 0 and int(head[2]) > 0:
                    found.append(("f32", int(head[1]), int(head[2])))
                    ready.set()
                    while data := out.read1(65536):
                        put(data)
                        flowing.set()
            except (OSError, ValueError):
                pass
            ready.set()
            flowing.set()
            proc.wait()
            put(_End(self._why(f"the capture helper stopped (exit {proc.returncode})")))

        threading.Thread(target=read, daemon=True).start()
        ready.wait(timeout)
        # A capture that is set up but never runs would also keep the microphone from starting (macOS): give up on
        # it now, so the recording goes on with the microphone alone.
        if not found or not flowing.wait(FIRST_AUDIO_S):
            self.stop()
            time.sleep(0.1)                       # let its last error line arrive
            raise SystemAudioError(self._why("the capture helper did not start" if not found else
                                             "the capture helper started but sent no audio"))
        self.fmt = found[0]


class _Parec(_Capture):
    """Linux: parec records the default output's monitor into a file, which is read as it grows. (meetingRecorder
    found that parec into a pipe gives nothing; into a file it works.) parec is asked for PCM16 mono at our rate."""

    def __init__(self, rate: int, path: Path) -> None:
        super().__init__()
        self.rate, self.path = rate, path
        self.sink = ""
        self.label = "sound output monitor"
        for old in path.parent.glob(".*.system.raw"):           # left by a crash (a running one is written to)
            try:
                if time.time() - old.stat().st_mtime > 120:
                    old.unlink()
            except OSError:
                pass

    def start(self, put, timeout: float) -> None:
        if not shutil.which("parec"):
            raise SystemAudioError("parec is missing (Ubuntu/Debian: sudo apt install pulseaudio-utils)")
        self.err.clear()
        sink = default_sink()
        monitor = monitor_of(sink)
        self.sink, self.label = sink, monitor
        self.path.unlink(missing_ok=True)
        proc = _spawn(["parec", f"--device={monitor}", "--file-format=raw", "--format=s16le", f"--rate={self.rate}",
                       "--channels=1", "--latency-msec=50", str(self.path)], stdout=subprocess.DEVNULL)
        self.proc = proc
        self._drain_stderr(proc)
        t0 = time.monotonic()
        while not (self.path.exists() and self.path.stat().st_size > 0):    # wait for the first sound data
            if proc.poll() is not None or time.monotonic() - t0 > timeout:
                code = proc.poll()
                self.stop()
                time.sleep(0.1)
                raise SystemAudioError(self._why("parec did not start" if code is None else
                                                 f"parec stopped (exit {code})"))
            time.sleep(0.05)
        self.fmt = ("s16", self.rate, 1)
        threading.Thread(target=self._tail, args=(proc, put), daemon=True).start()

    def _tail(self, proc: subprocess.Popen, put) -> None:
        checked, moved = time.monotonic(), ""
        try:
            with self.path.open("rb") as f:
                while True:
                    data = f.read(65536)
                    if data:
                        put(data)
                        continue
                    if proc.poll() is not None:
                        if data := f.read():
                            put(data)
                        break
                    if not moved and time.monotonic() - checked > SINK_CHECK_S:
                        checked = time.monotonic()
                        try:
                            now = default_sink()
                        except SystemAudioError:
                            now = self.sink
                        if now != self.sink:        # headphones plugged in, or another output chosen: follow it
                            moved = now
                            proc.terminate()
                    time.sleep(0.05)
        except OSError as e:
            put(_End(f"cannot read the capture ({e})"))
            return
        if moved:
            put(_End(f"The sound output changed to {moved}; recording that now.", quiet=True))
        else:
            put(_End(self._why(f"parec stopped (exit {proc.returncode})")))

    def cleanup(self) -> None:
        self.path.unlink(missing_ok=True)


def _pactl(*args: str) -> str:
    if not shutil.which("pactl"):
        raise SystemAudioError("pactl is missing (Ubuntu/Debian: sudo apt install pulseaudio-utils)")
    try:
        r = subprocess.run(["pactl", *args], capture_output=True, text=True, timeout=5,
                           env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.TimeoutExpired) as e:
        raise SystemAudioError(f"pactl does not answer ({e})") from e
    if r.returncode:
        raise SystemAudioError(f"pactl {args[0]}: {(r.stderr or r.stdout).strip()[:200]}")
    return r.stdout


def default_sink() -> str:
    try:
        name = _pactl("get-default-sink").strip()
    except SystemAudioError:
        name = ""                                   # older PulseAudio has no get-default-sink
    if not name:
        for line in _pactl("info").splitlines():
            if line.startswith("Default Sink:"):
                name = line.split(":", 1)[1].strip()
    if not name:
        raise SystemAudioError("no sound output found (pactl info names no default sink)")
    return name


def monitor_of(sink: str) -> str:
    names = [ln.split("\t")[1] for ln in _pactl("list", "short", "sources").splitlines() if ln.count("\t") >= 1]
    if sink + ".monitor" in names:
        return sink + ".monitor"
    monitors = [n for n in names if n.endswith(".monitor")]
    if monitors:
        return monitors[0]
    raise SystemAudioError("no monitor of the sound output found (pactl list short sources)")


def mac_tap(say=lambda text: None) -> list[str]:
    """The macOS helper, built with swiftc the first time (and again only when mac_tap.swift changes)."""
    ver = tuple(int(x) for x in (platform.mac_ver()[0] or "0").split(".")[:2] if x.isdigit())
    if ver < (14, 2):
        raise SystemAudioError(f"it needs macOS 14.2 or later (this Mac has {platform.mac_ver()[0] or '?'}); on an "
                               "older Mac use BlackHole with --device instead (see README)")
    src = SWIFT.read_bytes()
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "meeting-transcriber"
    exe = cache / f"mac_tap-{hashlib.sha256(src).hexdigest()[:12]}"
    if not exe.is_file():
        swiftc = shutil.which("swiftc")
        if not swiftc:
            raise SystemAudioError("the Swift compiler is missing; run  xcode-select --install  once, then again")
        say("Building the system-audio helper (first time only, up to a minute)…")
        cache.mkdir(parents=True, exist_ok=True)
        tmp = exe.with_name(f"{exe.name}.{os.getpid()}.tmp")
        try:
            r = subprocess.run([swiftc, "-O", str(SWIFT), "-o", str(tmp)], capture_output=True, text=True,
                               timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            tmp.unlink(missing_ok=True)
            raise SystemAudioError(f"could not build the system-audio helper ({e})") from e
        if r.returncode:
            tmp.unlink(missing_ok=True)
            last = (r.stderr.strip().splitlines() or ["no message"])[-1]
            raise SystemAudioError(f"could not build the system-audio helper: {last[:300]} (an old Xcode? "
                                   "run softwareupdate, or xcode-select --install)")
        os.replace(tmp, exe)
    return [str(exe)]


def capture_for(rate: int, raw_path: Path, say=lambda text: None) -> _Capture:
    """The capture for this computer. `raw_path`: where Linux keeps parec's file while recording."""
    test = os.environ.get("TRANSCRIBER_TEST_SYSTEM")          # tests: a helper that speaks mac_tap's protocol
    if test:
        return _Helper(shlex.split(test), "test helper")
    if sys.platform == "darwin":
        return _Helper(mac_tap(say), "Core Audio tap, all apps")
    if sys.platform.startswith("linux"):
        return _Parec(rate, raw_path)
    raise SystemAudioError("it is not supported on Windows yet (see README)")


# --- the source ----------------------------------------------------------------------------------------------------
class SystemSource:
    def __init__(self, rate: int, capture: _Capture, on_audio, on_problem, on_notice=None,
                 on_quiet=None) -> None:
        """on_audio(pcm): PCM16 mono at `rate`. on_problem(text): in the transcript and on screen. on_notice: screen.
        on_quiet(text): only silence so far (default: on_problem)."""
        self.rate, self.capture = rate, capture
        self.on_audio, self.on_problem = on_audio, on_problem
        self.on_notice = on_notice or (lambda text: None)
        self.on_quiet = on_quiet or on_problem
        self.down_s = 0.0                         # how long the computer's sound was missing
        self._down_since: float | None = None
        self._gen = 0
        self._closed = False
        self._heard = self._quiet_warned = False
        self._opened = self._last = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._q: asyncio.Queue | None = None
        self._conv: Converter | None = None
        self._worker = _Worker()

    @property
    def never_heard(self) -> bool:
        """Only silence from the computer since the start, for longer than QUIET_NOTICE_S."""
        return self._quiet_warned and not self._heard

    async def open(self) -> None:
        """Start the capture before the recording begins. Raises SystemAudioError; Ctrl-C meanwhile stops it."""
        self._loop = asyncio.get_running_loop()
        self._q = asyncio.Queue()
        try:
            await self._worker.call(self._start, FIRST_START_S)
        except asyncio.CancelledError:
            self.close()
            raise
        self._opened = time.monotonic()

    def _start(self, timeout: float) -> None:
        self._gen += 1
        gen, loop, q = self._gen, self._loop, self._q

        def put(item) -> None:                    # helper threads: hand over and return
            try:
                loop.call_soon_threadsafe(q.put_nowait, (gen, item))
            except RuntimeError:
                pass                              # loop closed while stopping
        self.capture.start(put, timeout)
        if self._closed:                          # stopped while this was starting: undo it
            self.capture.stop()
            self.capture.cleanup()
            raise SystemAudioError("stopped")
        self._conv = Converter(*self.capture.fmt, self.rate)
        self._last = time.monotonic()

    async def run(self, stop: asyncio.Event) -> None:
        live = True
        try:
            while not stop.is_set():
                if not live:
                    try:
                        await self._worker.call(self._start, RESTART_S)
                    except SystemAudioError as e:
                        self._down(str(e))        # also after an expected restart (a new output) that fails
                        await _pause(stop, RETRY_S)
                        continue
                    live = True
                    if self._down_since is not None:
                        self.down_s += time.monotonic() - self._down_since
                        self._down_since = None
                        self.on_problem("system audio is back")
                end = await self._pump(stop)
                if stop.is_set():
                    break
                await self._worker.call(self.capture.stop)
                live = False
                if end.quiet:
                    self.on_notice(end.text)
                else:
                    self._down(end.text)
        except Exception as e:                    # never let it take the recording down
            if not stop.is_set():
                self._down(f"{type(e).__name__}: {e}", "system audio failed ({}); the microphone goes on")
        finally:
            self.close()

    def _down(self, why: str, text: str = "system audio stopped ({}); trying to restart it") -> None:
        if self._down_since is None:
            self._down_since = time.monotonic()
            self.on_problem(text.format(why))

    async def _pump(self, stop: asyncio.Event) -> _End:
        while not stop.is_set():
            try:
                gen, item = await asyncio.wait_for(self._q.get(), 0.5)
            except asyncio.TimeoutError:
                gen, item = self._gen, None
            if gen != self._gen:
                continue                          # left over from an earlier start
            if isinstance(item, _End):
                return item
            if item is not None:
                self._last = time.monotonic()
                pcm = self._conv(item)
                self._check_quiet(pcm)
                if pcm:
                    self.on_audio(pcm)
            elif time.monotonic() - self._last > STALL_S:
                return _End(f"no data for {STALL_S:.0f} s")
            else:
                self._check_quiet(b"")
        return _End("stopped")

    def _check_quiet(self, pcm: bytes) -> None:
        if self._heard or self._quiet_warned:
            return
        if pcm.strip(b"\x00"):
            self._heard = True
        elif time.monotonic() - self._opened >= QUIET_NOTICE_S:
            self._quiet_warned = True
            self.on_quiet(f"no sound from the computer in the first {QUIET_NOTICE_S:.0f} s: nothing playing yet, "
                          "or (on a Mac) the terminal may not record system audio: System Settings > Privacy & "
                          "Security > Screen & System Audio Recording, then restart the terminal; recording goes on")

    def close(self) -> None:
        """Stop the helper and remove its file. Safe to call more than once."""
        self._closed = True
        try:
            self.capture.stop()
        finally:
            self.capture.cleanup()
            if self._down_since is not None:
                self.down_s += time.monotonic() - self._down_since
                self._down_since = None


def _settle(fut: asyncio.Future, ok: bool, value) -> None:
    if not fut.done():                            # not if the waiting side was cancelled (Ctrl-C)
        fut.set_result(value) if ok else fut.set_exception(value)


def _call(job, loop: asyncio.AbstractEventLoop, fut: asyncio.Future) -> None:
    fn, args = job
    try:
        r, ok = fn(*args), True
    except BaseException as e:
        r, ok = e, False
    try:
        loop.call_soon_threadsafe(_settle, fut, ok, r)
    except RuntimeError:
        pass                                      # the loop is gone


async def in_thread(fn, *args):
    """fn(*args) in a daemon thread. Unlike asyncio.to_thread, quitting never waits for it (building the helper)."""
    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    threading.Thread(target=_call, args=((fn, args), loop, fut), daemon=True).start()
    return await fut


class _Worker:
    """One daemon thread that starts and stops the helpers, for the whole recording. It must outlive them: on Linux
    a helper is ended when the thread that started it ends (PR_SET_PDEATHSIG)."""

    def __init__(self) -> None:
        self.jobs: queue.SimpleQueue = queue.SimpleQueue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            _call(*self.jobs.get())

    async def call(self, fn, *args):
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.jobs.put(((fn, args), loop, fut))
        return await fut


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except asyncio.TimeoutError:
        pass
