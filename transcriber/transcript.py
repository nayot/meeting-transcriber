"""The .txt transcript, written word by word as Soniox finalises them.

Every finished word is written and flushed at once (so a crash or a closed terminal loses nothing already heard), and
the file is synced to disk every few seconds and at the end of each line (so a power cut loses at most that much).
A line looks like

    [14:05:15 | 00:03:12] TH: สวัสดีครับ วันนี้เราจะคุยเรื่อง data center
    [14:05:21 | 00:03:18] EN: Let's start with the schedule.

with the wall-clock time, the time into the recording and the line's language (the one most of its letters are
in; Thai sentences keep their English terms). The language label is two letters wide and is corrected in place as
the line grows, so nothing written before is ever removed.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta
from pathlib import Path

SYNC_EVERY_S = 2.0
MAX_LINE_CHARS = 400          # a speaker who never pauses still gets a new line about this often...
SENTENCE_END = (".", "?", "!", "。", "ฯ")


def detect_lang(text: str) -> str:
    """'th' if most letters are Thai script, else 'en'."""
    thai = sum(1 for c in text if "฀" <= c <= "๿")
    latin = sum(1 for c in text if c.isascii() and c.isalpha())
    return "th" if thai and thai >= latin else "en"


def clock(seconds: float) -> str:
    s = int(max(0.0, seconds))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def _letters(text: str) -> int:
    return sum(1 for c in text if c.isalpha())


class Transcript:
    def __init__(self, path: Path, started: datetime | None, title: str, info: list[str]) -> None:
        """`started` is the wall-clock time of the audio's start (None for a file: then only the offset is shown)."""
        self.path, self.started = path, started
        path.touch()
        self._f = path.open("r+b")         # not "ab": append mode would ignore the seek used for the label
        self._line_open = False
        self._line_text = ""
        self._label_at = 0                 # file offset of the open line's language label
        self._label = ""
        self._speaker = None
        self._weights: dict[str, int] = {}
        self._last_sync = time.monotonic()
        self.lines = 0
        self.on_line = None                # callback(str) for the terminal, set by the caller
        head = [title, *info, ""]
        self._raw("\n".join(head) + "\n")
        self._sync()

    # --- low level --------------------------------------------------------------------------------------------
    def _raw(self, text: str) -> int:
        """Append text, flush it to the OS (survives a killed process) and return its start offset."""
        self._f.seek(0, os.SEEK_END)
        at = self._f.tell()
        self._f.write(text.encode("utf-8"))
        self._f.flush()
        return at

    def _sync(self) -> None:
        try:
            os.fsync(self._f.fileno())
        except OSError:
            pass
        self._last_sync = time.monotonic()

    def _maybe_sync(self) -> None:
        if time.monotonic() - self._last_sync >= SYNC_EVERY_S:
            self._sync()

    def _stamp(self, t: float) -> str:
        if self.started is None:
            return f"[{clock(t)}]"
        return f"[{(self.started + timedelta(seconds=t)):%H:%M:%S} | {clock(t)}]"

    # --- lines ------------------------------------------------------------------------------------------------
    def word(self, text: str, t: float, lang: str | None = None, speaker: str | None = None) -> None:
        """One finished token (a word or part of one, usually with its leading space) heard at `t` seconds."""
        if not text:
            return
        if self._line_open and (speaker != self._speaker or self._too_long(text)):
            self.end_line()
        if not self._line_open:
            text = text.lstrip()
            if not text:
                return
            self._start_line(t, speaker)
        lang = (lang or detect_lang(text)).lower()[:2]
        n = _letters(text)
        if n:
            self._weights[lang] = self._weights.get(lang, 0) + n
        self._line_text += text
        self._raw(text)
        self._set_label()
        self._maybe_sync()

    def _too_long(self, nxt: str) -> bool:
        n = len(self._line_text)
        if n < MAX_LINE_CHARS:
            return False
        return nxt[:1].isspace() or self._line_text.rstrip().endswith(SENTENCE_END) or n >= MAX_LINE_CHARS * 1.5

    def _start_line(self, t: float, speaker: str | None) -> None:
        who = f"S{speaker} " if speaker else ""
        prefix = f"{self._stamp(t)} {who}"
        at = self._raw(prefix + "??: ")
        self._label_at = at + len(prefix.encode("utf-8"))
        self._label, self._speaker, self._weights, self._line_text = "??", speaker, {}, ""
        self._line_open = True

    def _set_label(self) -> None:
        if not self._weights:
            return
        best = max(self._weights.items(), key=lambda kv: kv[1])[0]
        label = (best.upper() + "??")[:2]
        if label != self._label and label.isascii():
            self._f.seek(self._label_at)
            self._f.write(label.encode("ascii"))   # same width: overwrites in place
            self._f.flush()
            self._label = label

    def end_line(self) -> None:
        if not self._line_open:
            return
        self._raw("\n")
        self._line_open = False
        self.lines += 1
        self._sync()
        if self.on_line:
            self.on_line(f"{self._label}: {self._line_text.strip()}")

    @property
    def open_text(self) -> str:
        return self._line_text if self._line_open else ""

    def note(self, t: float, message: str) -> None:
        """A line about the recording itself (connection lost, audio kept...)."""
        self.end_line()
        self._raw(f"{self._stamp(t)} --- {message} ---\n")
        self._sync()

    def close(self, footer: str = "") -> None:
        if self._f.closed:
            return
        self.end_line()
        if footer:
            self._raw(f"\n{footer}\n")
        self._sync()
        self._f.close()
