import asyncio
import os
import re
import signal
import subprocess
import sys
import time
import tomllib
import wave
from pathlib import Path

import pytest

from tests.fake_soniox import FakeSoniox, write_test_wav
from transcriber import __version__
from transcriber.audio import FileSource
from transcriber.session import Session
from transcriber.transcript import Transcript
from transcriber.wav import WavWriter, repair

ROOT = Path(__file__).resolve().parent.parent
LINES = ["TH: สวัสดีครับ ทุกคน", "EN: Let's start the meeting.", "TH: วันนี้เราคุยเรื่อง data center"]


def body(path: Path) -> list[str]:
    """Transcript lines without the time stamps."""
    return [re.sub(r"^\[[^\]]*\] ", "", ln) for ln in path.read_text(encoding="utf-8").splitlines()
            if ln.startswith("[") and "---" not in ln]


def words(lines: list[str]) -> str:
    """All the words in order, ignoring where the lines break (a reconnect note ends a line)."""
    return "".join(re.sub(r"^(S\d+ )?[A-Z?]{2}: ", "", ln).replace(" ", "") for ln in lines)


# --- the .txt -------------------------------------------------------------------------------------------------
def test_transcript_written_word_by_word_and_labelled_in_place(tmp_path):
    p = tmp_path / "t.txt"
    tr = Transcript(p, None, "Title", ["info"])
    tr.word("Data", 1.0, "en")
    assert p.read_text(encoding="utf-8").endswith("[00:00:01] EN: Data"), "on disk before the line ends"
    tr.word(" center", 1.4, "en")
    tr.word("ของ", 1.8, "th")
    tr.word("เรา", 2.0, "th")
    tr.word("ใหญ่มาก", 2.2, "th")         # Thai now has more letters: the label turns to TH, nothing else moves
    tr.end_line()
    tr.note(3, "connection lost")
    tr.word(" Hello", 3725.0, None)       # leading space dropped at the start of a line; language from the script
    tr.close("Ended")
    text = p.read_text(encoding="utf-8")
    assert "[00:00:01] TH: Data centerของเราใหญ่มาก\n" in text
    assert "[00:00:03] --- connection lost ---\n" in text
    assert "[01:02:05] EN: Hello\n" in text
    assert text.startswith("Title\ninfo\n\n") and text.endswith("\nEnded\n")


def test_wall_clock_and_speakers(tmp_path):
    from datetime import datetime
    p = tmp_path / "t.txt"
    tr = Transcript(p, datetime(2026, 12, 9, 14, 0, 0), "T", [])
    tr.word("Hi", 65, "en", "1")
    tr.word(" there", 66, "en", "1")
    tr.word("ครับ", 67, "th", "2")        # another speaker: a new line
    tr.close()
    assert body(p) == ["S1 EN: Hi there", "S2 TH: ครับ"]
    assert "[14:01:05 | 00:01:05] S1 EN: Hi there" in p.read_text(encoding="utf-8")


# --- the WAV --------------------------------------------------------------------------------------------------
def test_wav_valid_while_recording_and_repair(tmp_path, monkeypatch):
    import transcriber.wav as w
    monkeypatch.setattr(w, "PATCH_EVERY_S", 0)
    p = tmp_path / "a.wav"
    rec = WavWriter(p, 16000)
    for _ in range(5):
        rec.write(b"\x01\x00" * 1600)
    with wave.open(str(p)) as f:          # still open: playable as it is
        assert (f.getframerate(), f.getnchannels(), f.getnframes()) == (16000, 1, 8000)
    rec._f.write(b"\x02\x00" * 1600)       # written after the last header update, then "killed"
    rec._f.flush()
    before = p.read_bytes()
    src = FileSource(p, None)
    assert src.stale == 9600 and src.duration == 0.6, "--file reads all of a crashed recording"
    got = []
    asyncio.run(FileSource(p, got.append).run(asyncio.Event()))
    assert sum(map(len, got)) == 19200 and p.read_bytes() == before, "...without changing the file"
    assert repair(p) == 19200
    with wave.open(str(p)) as f:
        assert f.getnframes() == 9600
    assert not FileSource(p, None).stale


def test_a_normal_wav_with_extra_chunks_is_not_taken_for_a_crashed_one(tmp_path):
    p = tmp_path / "b.wav"
    with wave.open(str(p), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000)
        w.writeframes(b"\x01\x00" * 1600)
    with p.open("ab") as f:
        f.write(b"LIST" + (8).to_bytes(4, "little") + b"INFOabcd")    # metadata after the audio
    src = FileSource(p, None)
    assert not src.stale and src.frames == 1600


# --- Soniox sessions (fake server) ----------------------------------------------------------------------------
async def transcribe_file(tmp_path, server, seconds=5.5, finish_timeout=5, speed=50, **kw) -> tuple[Path, Session]:
    wavf = tmp_path / "in.wav"
    write_test_wav(wavf, seconds)
    txt = tmp_path / "out.txt"
    tr = Transcript(txt, None, "T", [])
    kw.setdefault("key", "test-key")
    s = Session(transcript=tr, url=server.url, resend_speed=speed, **kw)
    src = FileSource(wavf, s.feed, wait_room=s.wait_room)
    s.start()
    await src.run(asyncio.Event())
    await s.finish(finish_timeout)
    tr.close()
    return txt, s


async def test_thai_and_english_lines_with_times(tmp_path):
    async with FakeSoniox() as server:
        txt, s = await transcribe_file(tmp_path, server)
    assert body(txt) == LINES
    assert "[00:00:00] TH: สวัสดีครับ" in txt.read_text(encoding="utf-8")
    assert "[00:00:01] EN: Let's" in txt.read_text(encoding="utf-8")
    assert "[00:00:03] TH: วันนี้" in txt.read_text(encoding="utf-8")
    cfg = server.configs[0]
    assert cfg["language_hints"] == ["th", "en"] and cfg["enable_language_identification"]
    assert (cfg["sample_rate"], cfg["num_channels"], cfg["audio_format"]) == (16000, 1, "pcm_s16le")
    assert s.stats.drops == 0 and not s.stats.gaps


async def test_connection_drop_resends_audio_and_loses_no_words(tmp_path):
    async with FakeSoniox(drops={0: 2500}) as server:       # the network fails 2.5 s in
        txt, s = await transcribe_file(tmp_path, server)
    assert words(body(txt)) == words(LINES), "every word once, none lost, none repeated"
    assert len(server.configs) == 2
    assert server.first_chunk[1] <= 23, "the second connection starts where Soniox had stopped finalising"
    text = txt.read_text(encoding="utf-8")
    assert "--- connection to Soniox lost" in text and "--- reconnected; resending" in text
    assert s.stats.drops == 1 and not s.stats.gaps


async def test_outage_longer_than_the_buffer_is_marked_as_a_gap(tmp_path, monkeypatch):
    import transcriber.session as sm
    monkeypatch.setattr(sm, "RETRY_DELAYS_S", (0.6,))
    async with FakeSoniox(drops={0: 1500, 1: 1}) as server:   # the 2nd connection fails at once too
        wavf = tmp_path / "in.wav"
        write_test_wav(wavf, 5.5)
        txt = tmp_path / "out.txt"
        tr = Transcript(txt, None, "T", [])
        s = Session("k", tr, url=server.url, resend_speed=50, buffer_s=0.5)
        src = FileSource(wavf, s.feed, live=True)              # real-time pace, small buffer
        s.start()
        await src.run(asyncio.Event())
        await s.finish(5)
        tr.close()
    assert s.stats.gaps and s.stats.lost_s > 0.5
    assert "--- audio from here was not transcribed" in txt.read_text(encoding="utf-8")


async def test_offline_at_the_start_is_reported_and_the_audio_sent_later(tmp_path, monkeypatch):
    import socket

    import transcriber.session as sm
    monkeypatch.setattr(sm, "RETRY_DELAYS_S", (0.3,))
    with socket.socket() as sock:                             # a port where nothing listens yet
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    wavf = tmp_path / "in.wav"
    write_test_wav(wavf, 5.5)
    txt, warnings = tmp_path / "out.txt", []
    tr = Transcript(txt, None, "T", [])
    s = Session("k", tr, url=f"ws://127.0.0.1:{port}", resend_speed=50, on_warning=warnings.append)
    s.start()
    await FileSource(wavf, s.feed, wait_room=s.wait_room).run(asyncio.Event())
    await wait_for(lambda: warnings)
    assert warnings[0].startswith("Cannot reach Soniox"), "said at once, not only after a first connection"
    async with FakeSoniox(port=port):                         # the network comes back
        await s.finish(5)
    tr.close()
    assert body(txt) == LINES
    assert any(w.startswith("Connected to Soniox; sending the 5.5 s") for w in warnings)
    assert s.stats.drops == 0 and not s.stats.gaps


async def test_zero_length_tokens_are_kept(tmp_path):
    from tests.fake_soniox import SCRIPT
    script = [t if t[0] != " meeting." else (" meeting", "en", 2300, 2650) for t in SCRIPT]
    script.insert(script.index((" meeting", "en", 2300, 2650)) + 1, (".", "en", 2650, 2650))
    async with FakeSoniox(script=script) as server:
        txt, _ = await transcribe_file(tmp_path, server)
    assert body(txt) == LINES, "a punctuation mark with no length of its own is not taken for a repeat"


async def test_long_silence_is_not_an_outage(tmp_path):
    """If Soniox does not move its progress mark through silence: no false gap, no hang, no kept WAV."""
    warnings = []
    async with FakeSoniox(freeze_in_silence=True) as server:
        txt, s = await asyncio.wait_for(transcribe_file(tmp_path, server, seconds=15, buffer_s=2,
                                                        on_warning=warnings.append), 20)
    assert body(txt) == LINES
    assert not s.stats.gaps and not warnings, warnings
    assert s.unconfirmed_s == 0, "the finished frame confirms everything sent"


async def test_a_transcript_that_cannot_be_written_stops_loudly(tmp_path):
    warnings = []
    async with FakeSoniox() as server:
        wavf = tmp_path / "in.wav"
        write_test_wav(wavf, 5.5)
        tr = Transcript(tmp_path / "out.txt", None, "T", [])
        real, n = tr.word, [0]

        def word(*a, **k):
            n[0] += 1
            if n[0] > 3:
                raise OSError(28, "No space left on device")
            real(*a, **k)
        tr.word = word
        s = Session("k", tr, url=server.url, resend_speed=50, on_warning=warnings.append)
        s.start()
        await FileSource(wavf, s.feed, wait_room=s.wait_room).run(asyncio.Event())
        await s.finish(5)
    assert "cannot write the transcript" in s.stats.fatal and "No space left" in s.stats.fatal
    assert any(w.startswith("TRANSCRIPTION STOPPED") for w in warnings)
    assert len(server.configs) == 1, "a disk problem is not a network problem: no reconnecting"


async def test_a_microphone_gap_keeps_later_times_true(tmp_path):
    """The microphone is away for a minute after 2.5 s: later words are stamped a minute later, nothing is lost."""
    async with FakeSoniox() as server:
        wavf = tmp_path / "in.wav"
        write_test_wav(wavf, 5.5)
        txt = tmp_path / "out.txt"
        tr = Transcript(txt, None, "T", [])
        s = Session("k", tr, url=server.url, resend_speed=50)
        n = [0]

        def feed(pcm):
            n[0] += 1
            if n[0] == 26:
                s.skip(60 * 16000)
            s.feed(pcm)
        s.start()
        await FileSource(wavf, feed, wait_room=s.wait_room).run(asyncio.Event())
        await s.finish(5)
        tr.close()
    text = txt.read_text(encoding="utf-8")
    assert body(txt) == LINES
    assert "[00:00:01] EN: Let's" in text and "[00:01:03] TH: วันนี้" in text, text
    assert not s.stats.gaps and s.unconfirmed_s == 0


async def test_soniox_ending_the_stream_itself_is_a_reconnect_not_the_end(tmp_path):
    warnings = []
    async with FakeSoniox(end_stream_at_ms=2000) as server:
        txt, s = await transcribe_file(tmp_path, server, on_warning=warnings.append)
    assert words(body(txt)) == words(LINES), "the words after it are still transcribed"
    assert len(server.configs) == 2 and s.stats.drops == 1 and not s.stats.fatal


async def test_a_long_file_is_waited_for_at_the_end(tmp_path):
    async with FakeSoniox() as server:
        txt, s = await transcribe_file(tmp_path, server, seconds=20, finish_timeout=1, speed=5)
    assert body(txt) == LINES and s.unconfirmed_s == 0, "the stop wait grows with the audio still to send"


async def test_a_file_gives_up_when_soniox_cannot_be_reached(tmp_path, monkeypatch):
    import socket

    import transcriber.session as sm
    monkeypatch.setattr(sm, "RETRY_DELAYS_S", (0.2,))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    wavf = tmp_path / "in.wav"
    write_test_wav(wavf, 5.5)
    tr = Transcript(tmp_path / "out.txt", None, "T", [])
    s = Session("k", tr, url=f"ws://127.0.0.1:{port}", give_up_s=1, buffer_s=1)
    s.start()
    await asyncio.wait_for(FileSource(wavf, s.feed, wait_room=s.wait_room).run(asyncio.Event()), 10)
    await s.finish(2)
    tr.close()
    assert "could not be reached" in s.stats.fatal


def test_a_muted_microphone_is_reported_once_but_pauses_are_not():
    from transcriber import audio
    notices = []
    mic = audio.MicSource(None, 16000, lambda pcm: None, None, on_notice=notices.append)
    for _ in range(120):
        mic._check_zeros(bytes(3200))                          # 12 s of exact zeros from the start
    assert len(notices) == 1 and "microphone permission" in notices[0]
    ok = audio.MicSource(None, 16000, lambda pcm: None, None, on_notice=notices.append)
    ok._check_zeros(b"\x01\x00" * 1600)                       # sound, then a long pause through BlackHole
    for _ in range(120):
        ok._check_zeros(bytes(3200))
    assert len(notices) == 1, "a pause after sound is not a muted microphone"


async def test_a_key_refused_at_the_handshake_is_fatal_too(tmp_path):
    from websockets.asyncio.server import serve
    from websockets.http11 import Response
    from websockets.datastructures import Headers

    async def refuse(conn, request):
        return Response(401, "Unauthorized", Headers(), b"")
    async with serve(lambda ws: None, "127.0.0.1", 0, process_request=refuse) as srv:
        port = srv.sockets[0].getsockname()[1]
        tr = Transcript(tmp_path / "t.txt", None, "T", [])
        s = Session("bad", tr, url=f"ws://127.0.0.1:{port}")
        s.start()
        await wait_for(lambda: s.stats.fatal, timeout=5)
        await s.finish(1)
        tr.close()
    assert "HTTP 401" in s.stats.fatal


async def test_the_fake_server_needs_the_key_like_soniox(tmp_path):
    async with FakeSoniox() as server:
        txt, s = await transcribe_file(tmp_path, server, key="")
    assert "401" in s.stats.fatal


async def test_bad_key_stops_transcription_loudly_but_not_the_recording(tmp_path):
    warnings = []
    async with FakeSoniox(error=(0, 401, "unauthenticated")) as server:
        txt, s = await transcribe_file(tmp_path, server, on_warning=warnings.append)
    assert len(server.configs) == 1, "no retrying a bad key"
    assert "unauthenticated" in s.stats.fatal
    assert "--- transcription stopped: Soniox error 401 unauthenticated" in txt.read_text(encoding="utf-8")
    assert any("TRANSCRIPTION STOPPED" in w for w in warnings)


async def test_stop_waits_for_the_last_words(tmp_path):
    async with FakeSoniox(hold_tail_ms=2800) as server:      # Soniox keeps the last line until the stream ends
        txt, _ = await transcribe_file(tmp_path, server)
    assert body(txt) == LINES


async def test_keepalive_when_no_audio_arrives(tmp_path, monkeypatch):
    import transcriber.session as sm
    monkeypatch.setattr(sm, "KEEPALIVE_S", 0.2)
    async with FakeSoniox() as server:
        tr = Transcript(tmp_path / "t.txt", None, "T", [])
        s = Session("k", tr, url=server.url)
        s.start()
        await asyncio.sleep(1.0)                              # microphone silent (gone)
        await s.finish(2)
        tr.close()
    assert server.keepalives >= 2


# --- the microphone (PortAudio stood in by a fake: it delivers from its own thread, then goes quiet) ------------
async def test_microphone_thread_handoff_and_reopen(monkeypatch):
    import threading
    import types

    from transcriber import audio
    opened = []

    class FakeStream:
        def __init__(self, samplerate, channels, dtype, device, blocksize, callback):
            self.cb, self.n = callback, len(opened)
            opened.append(self)

        def __enter__(self):
            if self.n == 0:                                 # first opening: 5 chunks, then the device "unplugs"
                def feed():
                    for k in range(5):
                        self.cb(bytes([k + 1, 0]) * 1600, 1600, None, None)
                        time.sleep(0.02)
                threading.Thread(target=feed, daemon=True).start()
            elif self.n == 1:
                raise OSError("device unavailable")
            else:                                           # third opening: works again
                threading.Thread(target=lambda: [self.cb(b"\x09\x00" * 1600, 1600, None, None)
                                                 for _ in range(3)], daemon=True).start()
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setitem(sys.modules, "sounddevice", types.SimpleNamespace(RawInputStream=FakeStream))
    monkeypatch.setattr(audio, "SILENT_AFTER_S", 0.3)
    got, problems, gaps = [], [], []
    stop = asyncio.Event()
    mic = audio.MicSource(None, 16000, got.append, problems.append, gaps.append)
    task = asyncio.create_task(mic.run(stop))
    await wait_for(lambda: sum(1 for c in got if c[:1] == b"\x09") >= 3, timeout=10)
    stop.set()
    await task
    assert [c[0] for c in got[:5]] == [1, 2, 3, 4, 5] and all(c[0] == 9 for c in got[5:8])
    assert len(gaps) == 1 and gaps[0] >= 0.3 * 16000, "the time the microphone was away is passed on"
    assert problems[0].startswith("microphone problem (no audio from the microphone)")
    assert problems[-1] == "microphone is back" and len(opened) >= 3


# --- the command (a real process; the "microphone" is a test WAV played in real time) --------------------------
def cli(tmp_path, url, *args, wav_s=6.0):
    mic = tmp_path / "mic.wav"
    write_test_wav(mic, wav_s)
    env = {**os.environ, "SONIOX_API_KEY": "test-key", "SONIOX_WS_URL": url, "TRANSCRIBER_TEST_MIC": str(mic),
           "PYTHONUNBUFFERED": "1", "TRANSCRIBER_NO_DOTENV": "1"}
    out = tmp_path / "out"
    proc = subprocess.Popen([sys.executable, "-m", "transcriber", "-o", str(out), "-n", "m", *args], cwd=ROOT,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    return proc, out


async def wait_for(cond, timeout=15):
    t = time.monotonic()
    while not cond():
        assert time.monotonic() - t < timeout, "timed out"
        await asyncio.sleep(0.1)


async def test_killed_process_keeps_every_word_heard_and_the_audio(tmp_path):
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, wav_s=20)
        await wait_for(lambda: " meeting." in server.emitted)
        await asyncio.sleep(0.5)
        proc.kill()                                          # SIGKILL: no clean-up at all
        proc.wait()
    lines = body(out / "m.txt")
    assert lines[:2] == LINES[:2], lines
    assert (out / "m.wav").exists(), "the safety copy of the audio stays after a crash"
    repair(out / "m.wav")
    with wave.open(str(out / "m.wav")) as f:
        assert f.getnframes() > 2.5 * 16000


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("keep", [False, True])
async def test_ctrl_c_finishes_cleanly(tmp_path, keep):
    async with FakeSoniox(hold_tail_ms=2800) as server:
        proc, out = cli(tmp_path, server.url, *(["--wav"] if keep else []), wav_s=20)
        await wait_for(lambda: server.first_chunk and server.first_chunk[0] >= 0 and "<end>" in server.emitted)
        await asyncio.sleep(3.5)                             # past the third line's audio
        proc.send_signal(signal.SIGINT)
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 20)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert body(out / "m.txt") == LINES, text
    assert "\nEnded: " in text and "0 reconnections" in text
    assert (out / "m.wav").exists() is keep, "the safety copy is deleted after a clean finish unless --wav"
    if keep:
        with wave.open(str(out / "m.wav")) as f:
            assert f.getnframes() > 4 * 16000


async def test_cli_bad_key_keeps_recording_and_the_wav(tmp_path):
    async with FakeSoniox(error=(0, 401, "unauthenticated")) as server:
        proc, out = cli(tmp_path, server.url, wav_s=3)
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 20)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert proc.returncode == 1
    assert "TRANSCRIPTION STOPPED" in output
    assert "Audio kept for re-transcription (transcription stopped early)" in (out / "m.txt").read_text(encoding="utf-8")
    with wave.open(str(out / "m.wav")) as f:
        assert f.getnframes() >= 2.9 * 16000, "the whole meeting is still recorded"


def test_missing_key_says_so(tmp_path):
    env = {**{k: v for k, v in os.environ.items() if k != "SONIOX_API_KEY"}, "TRANSCRIBER_NO_DOTENV": "1"}
    r = subprocess.run([sys.executable, "-m", "transcriber", "-o", str(tmp_path)], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "SONIOX_API_KEY is missing" in r.stdout


def test_one_version_everywhere():
    with (ROOT / "pyproject.toml").open("rb") as f:
        v = tomllib.load(f)["project"]["version"]
    assert __version__ == v
    assert (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1].startswith(v)
