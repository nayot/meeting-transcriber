"""Single key presses from the terminal while recording (Space = pause / resume).

POSIX: the terminal is put in cbreak mode (keys arrive at once, not echoed; Ctrl-C still sends SIGINT) and restored
when watching ends, also at exit. Windows: msvcrt is polled. Without a terminal nothing is read, except for tests
(TRANSCRIBER_TEST_KEYS=1 reads keys from a pipe). Nothing here may stop the recording: any error just ends watching.
"""
from __future__ import annotations

import asyncio
import atexit
import os
import sys


async def watch(on_key, stop: asyncio.Event) -> bool:
    """Call on_key(ch) for each key until `stop`. Returns False at once if keys cannot be read here."""
    try:
        if os.name == "nt":
            return await _watch_windows(on_key, stop)
        return await _watch_posix(on_key, stop)
    except asyncio.CancelledError:
        raise
    except Exception:
        return False


def available() -> bool:
    try:
        return sys.stdin is not None and (sys.stdin.isatty() or bool(os.environ.get("TRANSCRIBER_TEST_KEYS")))
    except Exception:
        return False


async def _watch_posix(on_key, stop: asyncio.Event) -> bool:
    if not available():
        return False
    fd = sys.stdin.fileno()
    restore = None
    if sys.stdin.isatty():
        import termios
        import tty
        old = termios.tcgetattr(fd)

        def restore() -> None:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass
        atexit.register(restore)
        tty.setcbreak(fd)                       # keeps ISIG: Ctrl-C still stops the recording
    loop = asyncio.get_running_loop()

    def readable() -> None:
        try:
            data = os.read(fd, 64)
        except OSError:
            data = b""
        if not data:                            # end of input (a closed pipe): stop watching
            loop.remove_reader(fd)
            return
        for ch in data.decode("utf-8", "ignore"):
            try:
                on_key(ch)
            except Exception:
                pass
    loop.add_reader(fd, readable)
    try:
        await stop.wait()
    finally:
        loop.remove_reader(fd)
        if restore is not None:
            restore()
            atexit.unregister(restore)
    return True


async def _watch_windows(on_key, stop: asyncio.Event) -> bool:
    if not sys.stdin.isatty():
        return False
    import msvcrt
    while not stop.is_set():
        while msvcrt.kbhit():
            ch = msvcrt.getwch()
            if ch in ("\x00", "\xe0"):          # arrows, function keys: two codes, ignored
                msvcrt.getwch()
                continue
            try:
                on_key(ch)
            except Exception:
                pass
        try:
            await asyncio.wait_for(stop.wait(), 0.1)
        except asyncio.TimeoutError:
            pass
    return True
