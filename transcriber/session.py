"""One transcription: audio in (microphone or file), Soniox real-time over a WebSocket, words out to the transcript.

Fail-safe design:
- Audio goes to disk first (the WAV, when there is one), then into a buffer for Soniox. The disk never waits for
  the network.
- The buffer keeps every chunk Soniox has not yet turned into final words (`final_audio_proc_ms`). When the
  connection drops, the next connection resends from there, so a short outage loses no words. Resending is paced
  (Soniox asks for near real-time audio). If an outage outlasts the buffer (BUFFER_S), the oldest audio leaves the
  buffer: the transcript gets a line with the missing time range and the WAV is kept for later. Audio that was sent
  but not yet confirmed (a long quiet stretch may not be) leaves the buffer silently; it only counts as missing if
  the connection then drops before Soniox confirms it.
- No connection at the start is reported at once; the audio waits in the buffer and is sent when Soniox answers.
- If the transcript itself cannot be written (disk full), transcription stops loudly; the WAV is kept.
- Errors that retrying cannot fix (bad key, no credit, bad request) stop the transcription with a loud message and a
  line in the transcript, but the recording goes on; the WAV is kept so it can be transcribed later (`--file`).
- Stopping sends Soniox the end of the stream and waits (up to END_WAIT_S) for its last words before closing.
"""
from __future__ import annotations

import asyncio
import bisect
import json
import logging
import os
import time
from collections import deque
from dataclasses import dataclass, field

from .transcript import Transcript, clock

log = logging.getLogger("transcriber.session")

WS_URL = "wss://stt-rt.soniox.com/transcribe-websocket"
DEFAULT_MODEL = "stt-rt-v6"
BUFFER_S = 600                  # audio kept for resending after an outage (10 min, ~19 MB at 16 kHz mono)
RESEND_SPEED = 2.0              # how much faster than real time a backlog is resent (Soniox tolerates short bursts)
RETRY_DELAYS_S = (0.0, 1, 2, 5, 10, 20, 30)
END_WAIT_S = 15.0               # at Stop, wait this long for Soniox's last words
HAPPY_EYEBALLS_S = 0.25         # try IPv4 too after this long: on a network with dead IPv6 (phone hotspots) it would time out
KEEPALIVE_S = 10.0              # with no audio to send (microphone gone), keep the stream open
REPEAT_TOLERANCE_S = 0.05       # after a reconnect, a word ending this close to the last one written is a repeat
# Errors that a retry cannot fix (Soniox docs, error codes): bad request, bad key, no credit, no permission.
FATAL_CODES = {400, 401, 402, 403}


class FatalError(Exception):
    pass


class RetryableError(Exception):
    """A Soniox error that a new connection may fix (busy, timeout, connection replaced)."""


class WriteError(Exception):
    """The transcript file cannot be written (disk full, drive removed)."""


@dataclass
class Chunk:
    seq: int
    start: int                  # first sample (per channel) of this chunk, counted from the start of the audio
    data: bytes


@dataclass
class Stats:
    connections: int = 0
    drops: int = 0
    lost_s: float = 0.0                       # audio that never reached Soniox
    gaps: list[tuple[float, float]] = field(default_factory=list)
    fatal: str = ""


class Session:
    def __init__(self, key: str, transcript: Transcript, rate: int = 16000, channels: int = 1, model: str = "",
                 languages: list[str] | None = None, speakers: bool = False, terms: list[str] | None = None,
                 url: str = "", resend_speed: float = RESEND_SPEED, buffer_s: float = BUFFER_S,
                 give_up_s: float | None = None, on_interim=None, on_warning=None) -> None:
        """give_up_s: stop trying after Soniox has been unreachable this long (for files; a meeting never gives up)."""
        self.key, self.tr, self.rate, self.channels = key, transcript, rate, channels
        self.url = url or os.environ.get("SONIOX_WS_URL") or WS_URL
        self.speakers = speakers
        self.resend_speed = resend_speed
        self.give_up_s = give_up_s
        self.config = {
            "model": model or DEFAULT_MODEL,
            "audio_format": "pcm_s16le",
            "sample_rate": rate,
            "num_channels": channels,
            "language_hints": languages or ["th", "en"],
            "enable_language_identification": True,
            "enable_endpoint_detection": True,
            "enable_speaker_diarization": speakers,
            "client_reference_id": "meeting-transcriber",
        }
        if terms:
            self.config["context"] = {"terms": terms}
        self.on_interim = on_interim or (lambda text: None)
        self.on_warning = on_warning or (lambda text: None)
        self.stats = Stats()
        self._bytes_per_sample = 2 * channels
        self._max_chunks_bytes = int(buffer_s * rate * self._bytes_per_sample)
        self._buf: deque[Chunk] = deque()
        self._buf_bytes = 0
        self._next_seq = 0
        self._head = 0                  # samples received so far
        self._sent_high = 0             # highest sample ever sent to Soniox
        self._confirmed = 0             # samples Soniox has turned into final words
        self._written_to = 0            # end sample of the last word written
        self._cutoff = 0                # _written_to when this connection began: earlier words are repeats
        # This connection's clock -> the recording's clock: (sample on the connection, sample in the recording) at
        # each point where the audio sent is not continuous (a microphone gap skipped, chunks that left the buffer).
        self._map: list[tuple[int, int]] = []
        self._stream_pos = 0            # samples sent on this connection
        self._expect = -1               # recording sample the next chunk continues from (-1: nothing sent yet)
        self._new_audio = asyncio.Event()
        self._room = asyncio.Event()
        self._room.set()
        self._ending = False
        self._finalize = False          # ask Soniox to finish the words heard so far (the user paused)
        self._finished = asyncio.Event()
        self._connected = False
        self._down_since: float | None = None
        self._lost_at: float | None = None
        self._task: asyncio.Task | None = None

    # --- audio in ----------------------------------------------------------------------------------------------
    def seconds(self, samples: int) -> float:
        return samples / self.rate

    @property
    def position(self) -> float:
        return self.seconds(self._head)

    @property
    def unconfirmed_s(self) -> float:
        return self.seconds(self._head - self._confirmed)

    def feed(self, pcm: bytes) -> None:
        """Add audio (PCM16, interleaved). Never blocks."""
        if not pcm or self.stats.fatal:
            self._head += len(pcm) // self._bytes_per_sample
            return
        c = Chunk(self._next_seq, self._head, pcm)
        self._next_seq += 1
        self._head += len(pcm) // self._bytes_per_sample
        self._buf.append(c)
        self._buf_bytes += len(pcm)
        while self._buf_bytes > self._max_chunks_bytes and len(self._buf) > 1:
            old = self._buf.popleft()
            self._buf_bytes -= len(old.data)
            end = old.start + len(old.data) // self._bytes_per_sample
            if old.start >= self._sent_high and end > self._confirmed:     # never reached Soniox: a gap
                self._mark_gap(old.start, end)
        self._update_room()
        self._new_audio.set()

    def _update_room(self) -> None:
        """File input may read ahead until half the buffer is audio not yet sent (not: not yet confirmed, which
        can stand still in a long silence)."""
        if (self._head - self._sent_high) * self._bytes_per_sample > self._max_chunks_bytes // 2:
            self._room.clear()
        else:
            self._room.set()

    def skip(self, samples: int) -> None:
        """Time with no audio at all (the microphone was away): later audio keeps its true time, nothing is sent."""
        if samples <= 0:
            return
        caught_up = self._confirmed >= self._head
        self._head += samples          # (_sent_high stays: the next chunk's jump is then not taken for lost audio)
        if caught_up:
            self._confirmed = self._head

    def finalize(self) -> None:
        """No audio for a while (paused): ask Soniox to make the words heard so far final now, once it has all the
        audio. Lost with a dropped connection, which is harmless: the words then come with the next audio."""
        self._finalize = True
        self._new_audio.set()

    async def wait_room(self) -> None:
        """For file input: wait while the buffer is more than half full (a file can be read faster than sent)."""
        await self._room.wait()

    def _mark_gap(self, start: int, end: int) -> None:
        a, b = self.seconds(start), self.seconds(end)
        if b <= a:
            return
        self.stats.lost_s += b - a
        if self.stats.gaps and abs(self.stats.gaps[-1][1] - a) < 0.01:
            self.stats.gaps[-1] = (self.stats.gaps[-1][0], b)
        else:
            self.stats.gaps.append((a, b))
            self._note(a, "audio from here was not transcribed (connection down too long); it is in the WAV")
            self.on_warning(f"Connection down too long: audio from {clock(a)} will not be transcribed now "
                            "(it stays in the WAV)")

    def _note(self, t: float, message: str) -> None:
        """A line in the transcript that must not stop anything if the disk fails (the warning still shows)."""
        try:
            self.tr.note(t, message)
        except (OSError, ValueError):
            pass

    def _prune(self) -> None:
        while self._buf and self._buf[0].start + len(self._buf[0].data) // self._bytes_per_sample <= self._confirmed:
            old = self._buf.popleft()
            self._buf_bytes -= len(old.data)

    # --- run -----------------------------------------------------------------------------------------------------
    def start(self) -> None:
        self._task = asyncio.create_task(self._run())
        self._task.add_done_callback(self._ended)

    def _ended(self, task: asyncio.Task) -> None:
        """Last line of defence: transcription must never stop without anyone noticing."""
        if task.cancelled() or task.exception() is None:
            return
        e = task.exception()
        log.error("transcription task failed", exc_info=e)
        self._stop_transcribing(f"unexpected error: {type(e).__name__}: {e}")

    def _stop_transcribing(self, reason: str, note: bool = True) -> None:
        if self.stats.fatal:
            return
        self.stats.fatal = reason
        if note:
            self._note(self.position, f"transcription stopped: {reason}. The audio is still recorded; "
                                      "transcribe the WAV later with --file")
        self.on_warning(f"TRANSCRIPTION STOPPED: {reason}. Recording continues; the WAV will be kept.")
        self._buf.clear()
        self._buf_bytes = 0
        self._room.set()

    async def finish(self, timeout: float = END_WAIT_S) -> None:
        """Stop: let Soniox finish the audio it has, then write the last line."""
        self._ending = True
        self._new_audio.set()
        if self._down_since is None:            # a backlog (a file, or after an outage) goes at resend speed
            unsent = sum(len(c.data) for c in self._buf if c.start >= self._sent_high) // self._bytes_per_sample
            timeout += self.seconds(unsent) / self.resend_speed
        if self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except BaseException:
                    pass
            except BaseException:
                pass
        try:
            self.tr.end_line()
        except (OSError, ValueError):
            pass

    async def _run(self) -> None:
        failures = 0
        while not self.stats.fatal:
            if self._ending and (not self._buf or self._finished.is_set()):
                return
            reason = ""
            try:
                reason = await self._connect_once()
                if reason == "finished":
                    return
                if self._got_words:
                    failures = 0
            except asyncio.CancelledError:
                raise
            except FatalError as e:
                self._stop_transcribing(str(e))
                return
            except WriteError:
                return                 # already reported in _handle
            except Exception as e:     # network errors, closed connections, timeouts
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in FATAL_CODES:  # refused at the handshake (e.g. a bad key): retrying cannot help
                    self._stop_transcribing(f"Soniox refused the connection (HTTP {status})")
                    return
                reason = f"{type(e).__name__}: {e}".strip(": ")
            now = time.monotonic()
            if self._down_since is None:
                self._down_since = now
            elif self.give_up_s is not None and now - self._down_since > self.give_up_s:
                self._stop_transcribing(f"Soniox could not be reached for {self.give_up_s:.0f} s ({reason})")
                return
            if self._lost_at is None:
                self._lost_at = self.position
                if self._connected_once:
                    self.stats.drops += 1
                    self._note(self.position, f"connection to Soniox lost ({reason}); reconnecting, audio is kept")
                    self.on_warning(f"Connection lost ({reason}); reconnecting. Audio is kept and will be resent.")
                else:
                    self._note(self.position, f"cannot reach Soniox ({reason}); retrying, audio is kept")
                    self.on_warning(f"Cannot reach Soniox ({reason}); retrying. Recording goes on and the audio "
                                    "will be sent when it connects.")
            if self._ending and self._finished.is_set():
                return
            delay = RETRY_DELAYS_S[min(failures, len(RETRY_DELAYS_S) - 1)]
            failures += 1
            log.info("reconnecting in %.0f s (%s)", delay, reason)
            if delay:
                await asyncio.sleep(delay)

    _connected_once = False
    _got_words = False

    async def _connect_once(self) -> str:
        from websockets.asyncio.client import connect

        self._got_words = False
        async with connect(self.url, additional_headers={"Authorization": f"Bearer {self.key}"},
                           max_size=2**22, open_timeout=10, ping_interval=10, ping_timeout=20, close_timeout=3,
                           happy_eyeballs_delay=HAPPY_EYEBALLS_S) as ws:
            await ws.send(json.dumps(self.config))
            self._connected, self._down_since = True, None
            self._map, self._stream_pos, self._expect = [], 0, -1
            self._prune()
            offset = self._buf[0].start if self._buf else self._head
            first_seq = self._buf[0].seq if self._buf else self._next_seq
            if self._confirmed < offset:
                # Sent before, never confirmed, and no longer in the buffer: Soniox cannot finish it now.
                self._mark_gap(self._confirmed, min(offset, self._sent_high))
                self._confirmed = offset
            self._cutoff = self._written_to
            self.stats.connections += 1
            if self._lost_at is not None:
                back = self.seconds(self._head - offset)
                if self._connected_once:
                    self._note(self.position, f"reconnected; resending the last {back:.1f} s of audio")
                    self.on_warning(f"Reconnected; resending {back:.1f} s of audio.")
                else:
                    self._note(self.position, f"connected to Soniox; sending the {back:.1f} s recorded so far")
                    self.on_warning(f"Connected to Soniox; sending the {back:.1f} s recorded so far.")
                self._lost_at = None
            self._connected_once = True
            sender = asyncio.create_task(self._send(ws, first_seq))
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    msg = json.loads(raw)
                    self._handle(msg)
                    if msg.get("finished"):
                        if not self._ending:       # Soniox ended the stream on its own (a time limit): carry on
                            return "Soniox ended the stream"
                        # Our end of the stream: all audio was sent before it and Soniox has processed it, even if
                        # the progress mark stopped short in a final silence.
                        self._confirmed = self._head
                        self._prune()
                        self._finished.set()
                        return "finished"
            finally:
                self._connected = False
                sender.cancel()
                try:
                    await sender
                except BaseException:
                    pass
            return f"closed {ws.close_code or ''} {ws.close_reason or ''}".strip()

    async def _send(self, ws, seq: int) -> None:
        t0, sent = time.monotonic(), 0.0       # pacing: audio seconds sent on this connection
        last = time.monotonic()
        while True:
            base = self._buf[0].seq if self._buf else self._next_seq
            if seq < base:
                seq = base                     # those chunks left the buffer before they could be resent
            i = seq - base
            if i < len(self._buf):
                c = self._buf[i]
                ahead = sent - (time.monotonic() - t0) * self.resend_speed
                if ahead > 2.0:                # resending a backlog: no faster than RESEND_SPEED x real time
                    await asyncio.sleep(min(ahead - 2.0, 1.0) / self.resend_speed)
                    continue
                if c.start != self._expect:
                    if 0 <= self._expect < c.start:
                        # Left the buffer during a resend: sent on an earlier connection, never confirmed. (Audio
                        # that was never sent at all was counted when it left the buffer.)
                        self._mark_gap(max(self._confirmed, self._expect), min(c.start, self._sent_high))
                    self._map.append((self._stream_pos, c.start))
                await ws.send(c.data)
                n = len(c.data) // self._bytes_per_sample
                self._stream_pos += n
                self._expect = c.start + n
                sent += len(c.data) / self._bytes_per_sample / self.rate
                self._sent_high = max(self._sent_high, c.start + len(c.data) // self._bytes_per_sample)
                self._update_room()
                seq += 1
                last = time.monotonic()
                continue
            if self._ending:
                await ws.send("")              # empty text frame = end of stream; then wait for "finished"
                return
            if self._finalize:
                self._finalize = False
                await ws.send(json.dumps({"type": "finalize"}))
                last = time.monotonic()
                continue
            self._new_audio.clear()
            try:
                await asyncio.wait_for(self._new_audio.wait(), KEEPALIVE_S)
            except asyncio.TimeoutError:
                if time.monotonic() - last >= KEEPALIVE_S:
                    await ws.send(json.dumps({"type": "keepalive"}))
                    last = time.monotonic()

    # --- responses ---------------------------------------------------------------------------------------------
    def _abs(self, ms: float) -> int:
        """A time on this connection (Soniox's ms) -> a sample in the recording."""
        s = int(ms * self.rate / 1000)
        i = bisect.bisect_right(self._map, (s, float("inf"))) - 1
        if i < 0:
            return self._map[0][1] if self._map else self._head
        at, start = self._map[i]
        return start + s - at

    def _handle(self, msg: dict) -> None:
        try:
            self._handle_msg(msg)
        except OSError as e:          # from the transcript file; network errors do not pass through here
            self._stop_transcribing(f"cannot write the transcript ({e})", note=False)   # at once, not after closing
            raise WriteError(str(e)) from e

    def _handle_msg(self, msg: dict) -> None:
        code = msg.get("error_code")
        if code or msg.get("error_type"):
            text = f"Soniox error {code or ''} {msg.get('error_type', '')}: {msg.get('error_message', '')}".strip()
            if code in FATAL_CODES and msg.get("error_type") not in ("connection_replaced", "reconnect_failed"):
                raise FatalError(text)
            raise RetryableError(text)
        interim = ""
        for t in msg.get("tokens") or []:
            text = t.get("text", "")
            if not t.get("is_final"):
                if text not in ("<end>", "<fin>"):
                    interim += text
                continue
            if text == "<end>":
                self.tr.end_line()
                continue
            if text == "<fin>" or not text:
                continue
            start = self._abs(t["start_ms"]) if "start_ms" in t else self._confirmed
            end = self._abs(t["end_ms"]) if "end_ms" in t else start
            if "start_ms" in t and start < self._cutoff and end <= self._cutoff + REPEAT_TOLERANCE_S * self.rate:
                continue                       # heard on an earlier connection: already written. (A token that
                                               # goes on past it is kept: a repeated syllable beats a lost one.)
            self._written_to = max(self._written_to, end)
            self._got_words = True
            spk = str(t["speaker"]) if self.speakers and t.get("speaker") not in (None, "") else None
            self.tr.word(text, self.seconds(start), t.get("language"), spk)
        if "final_audio_proc_ms" in msg and self._map:
            self._confirmed = max(self._confirmed, self._abs(msg["final_audio_proc_ms"]))
        elif self._written_to:
            self._confirmed = max(self._confirmed, self._written_to)
        self._confirmed = min(self._confirmed, self._head)
        self._prune()
        self.on_interim(self.tr.open_text + interim)
