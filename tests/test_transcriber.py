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
def cli(tmp_path, url, *args, wav_s=6.0, env_extra=None, own_group=False):
    """own_group: in its own process group, like a terminal's foreground job (Ctrl-C reaches the whole group).
    Microphone only unless the test sets up the computer's sound: never this machine's real sound."""
    if not {"TRANSCRIBER_TEST_SYSTEM", "FAKE_SINK_FILE"} & set(env_extra or {}) and "--system" not in args:
        args = ("--mic-only", *args)
    mic = tmp_path / "mic.wav"
    write_test_wav(mic, wav_s)
    env = {**{k: v for k, v in os.environ.items() if k != "EMAIL_TO"}, "SONIOX_API_KEY": "test-key",
           "SONIOX_WS_URL": url, "TRANSCRIBER_TEST_MIC": str(mic), "PYTHONUNBUFFERED": "1",
           "TRANSCRIBER_NO_DOTENV": "1", **(env_extra or {})}
    out = tmp_path / "out"
    proc = subprocess.Popen([sys.executable, "-m", "transcriber", "-o", str(out), "-n", "m", *args], cwd=ROOT,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=own_group,
                            stdin=subprocess.PIPE if "TRANSCRIBER_TEST_KEYS" in env else subprocess.DEVNULL)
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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals; keys from a pipe")
async def test_space_pauses_and_resumes(tmp_path):
    """Space pauses: that audio is neither sent nor in the WAV, the transcript says so and later times stay true."""
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--wav", wav_s=20, env_extra={"TRANSCRIBER_TEST_KEYS": "1"})
        await wait_for(lambda: server.first_chunk and server.first_chunk[0] >= 0 and max(server.chunks) >= 10)
        proc.stdin.write(b"x ")                              # another key is ignored
        proc.stdin.flush()
        await asyncio.sleep(2.0)
        paused_seen = max(server.chunks)
        proc.stdin.write(b" ")
        proc.stdin.flush()
        await wait_for(lambda: max(server.chunks) >= paused_seen + 30)
        proc.send_signal(signal.SIGINT)
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 20)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "--- paused: not recorded until resumed ---" in text and "--- resumed ---" in text, text
    assert re.search(r"Paused for 00:00:0[12] in all", text), text
    missing = set(range(min(server.chunks), max(server.chunks))) - server.chunks
    assert len(missing) >= 15, "the paused audio was not sent"
    assert min(missing) <= paused_seen + 3
    with wave.open(str(out / "m.wav")) as f:
        recorded = f.getnframes() / 16000
    assert recorded < (len(server.chunks) + 5) / 10, "nor written to the WAV"
    assert "Paused at" in output and "Resumed at" in output
    assert server.finalizes == 1, "Soniox is asked for the words before the pause at once"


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


async def test_an_incomplete_transcript_is_flagged_in_the_footer_and_the_email_also_with_wav(tmp_path):
    box = tmp_path / "box"
    async with FakeSoniox(error=(0, 401, "unauthenticated")) as server:
        proc, out = cli(tmp_path, server.url, "--wav", wav_s=2.5,
                        env_extra={"EMAIL_TO": TO, "TRANSCRIBER_TEST_MAILBOX": str(box)})
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 30)
    output = proc.stdout.read().decode("utf-8", "replace")
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "Audio saved: m.wav" in text and "Not complete: transcription stopped early" in text, text
    from email import message_from_bytes, policy
    msg = message_from_bytes((box / "m.eml").read_bytes(), policy=policy.default)
    assert msg["Subject"] == "Meeting transcript: m (incomplete)", output
    assert msg.get_body(("plain",)).get_content().startswith(
        "THE TRANSCRIPT MAY BE INCOMPLETE:\nNot complete: transcription stopped early")


def test_missing_key_says_so(tmp_path):
    env = {**{k: v for k, v in os.environ.items() if k != "SONIOX_API_KEY"}, "TRANSCRIBER_NO_DOTENV": "1"}
    r = subprocess.run([sys.executable, "-m", "transcriber", "-o", str(tmp_path)], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 2 and "SONIOX_API_KEY is missing" in r.stdout


# --- email (no Google: a folder stands in for Gmail, or a fake HTTP session) ------------------------------------
TO = "someone@example.invalid"


async def test_the_transcript_is_emailed_after_stopping_or_can_be_sent_later(tmp_path):
    box = tmp_path / "box"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, wav_s=4,
                        env_extra={"EMAIL_TO": TO, "TRANSCRIBER_TEST_MAILBOX": "fail"})
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 30)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert f"When you stop, the transcript is emailed to {TO}" in output
    assert proc.returncode == 0, output
    assert "Email not sent: test failure. The transcript is safe; to send it: uv run transcribe --email " in output
    assert "\nEnded: " in (out / "m.txt").read_text(encoding="utf-8"), "a failed email leaves the transcript whole"

    env = {**os.environ, "TRANSCRIBER_NO_DOTENV": "1", "EMAIL_TO": TO, "TRANSCRIBER_TEST_MAILBOX": str(box)}
    r = subprocess.run([sys.executable, "-m", "transcriber", "--email", str(out / "m.txt")], cwd=ROOT, env=env,
                       capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0 and f"Emailed to {TO}." in r.stdout, r.stdout
    from email import message_from_bytes, policy
    msg = message_from_bytes((box / "m.eml").read_bytes(), policy=policy.default)
    assert msg["To"] == TO and msg["Subject"] == "Meeting transcript: m"
    att = next(msg.iter_attachments())
    assert att.get_filename() == "m.txt" and att.get_content().replace("\r\n", "\n") == (out / "m.txt").read_text(
        encoding="utf-8")
    assert "สวัสดีครับ" in msg.get_body(("plain",)).get_content(), "the text is in the email body too"


async def test_no_email_when_asked_or_not_set_up(tmp_path):
    box = tmp_path / "box"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--no-email", wav_s=2.5,
                        env_extra={"EMAIL_TO": TO, "TRANSCRIBER_TEST_MAILBOX": str(box)})
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 30)
    assert proc.returncode == 0 and not box.exists()
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "-n", "m2", wav_s=2.5,
                        env_extra={"EMAIL_TO": TO, "GMAIL_TOKEN": str(tmp_path / "none.json")})
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 60)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert "Email at the end will not work yet: Gmail is not set up yet (run once: uv run transcribe --email-setup)" in output
    assert proc.returncode == 0 and "Email not sent: Gmail is not set up yet" in output, output
    assert "\nEnded: " in (out / "m2.txt").read_text(encoding="utf-8")
    async with FakeSoniox() as server:                       # a setting that breaks path handling itself
        proc, out = cli(tmp_path, server.url, "-n", "m3", wav_s=2.5,
                        env_extra={"EMAIL_TO": TO, "GMAIL_TOKEN": "~no-such-user-xyz/t.json"})
        await asyncio.get_running_loop().run_in_executor(None, proc.wait, 60)
    output = proc.stdout.read().decode("utf-8", "replace")
    assert proc.returncode == 0 and "Email at the end will not work: RuntimeError" in output, output
    assert "\nEnded: " in (out / "m3.txt").read_text(encoding="utf-8"), "it still recorded"


def test_email_message_says_when_the_transcript_is_incomplete(tmp_path):
    from transcriber import mail
    txt = tmp_path / "board.txt"
    txt.write_text("Meeting transcript (board)\n\n[10:00:01 | 00:00:01] TH: สวัสดีครับ\n\nEnded: ...\n"
                   "Not complete: 30 s of audio was not transcribed\n", encoding="utf-8")
    msg = mail.build(txt, [TO, "other@example.invalid"])
    assert msg["Subject"] == "Meeting transcript: board (incomplete)"
    assert msg["To"] == f"{TO}, other@example.invalid"
    text = msg.get_body(("plain",)).get_content()
    assert text.startswith("THE TRANSCRIPT MAY BE INCOMPLETE:\nNot complete: 30 s of audio was not transcribed")
    assert next(msg.iter_attachments()).get_content() == txt.read_text(encoding="utf-8")
    txt.write_text("Meeting transcript (board)\n\n[10:00:01 | 00:00:01] TH: สวัสดีครับ\n", encoding="utf-8")
    msg = mail.build(txt, [TO])                               # left by a crash: no end line
    assert msg["Subject"] == "Meeting transcript: board (incomplete)"
    assert "the recording was interrupted" in msg.get_body(("plain",)).get_content()
    txt.write_text("Meeting transcript (board)\n\nEnded: 09.12.2026 10:30:00\n", encoding="utf-8")
    assert mail.build(txt, [TO])["Subject"] == "Meeting transcript: board"


def test_email_addresses(monkeypatch):
    from transcriber import mail
    monkeypatch.setenv("EMAIL_TO", f" {TO}, b@example.invalid;c@example.invalid ")
    assert mail.recipients() == [TO, "b@example.invalid", "c@example.invalid"]
    monkeypatch.setenv("EMAIL_TO", "someone")
    with pytest.raises(mail.MailError, match="not an email address: someone"):
        mail.recipients()


def test_gmail_sign_in_is_checked_without_the_network(tmp_path, monkeypatch):
    import json
    from transcriber import mail
    token = tmp_path / "t.json"
    monkeypatch.setenv("GMAIL_TOKEN", str(token))
    monkeypatch.delenv("TRANSCRIBER_TEST_MAILBOX", raising=False)
    assert "not set up yet" in mail.problem()
    for bad in ("[]", "null", "{oops"):
        token.write_text(bad)
        assert "cannot read the Gmail sign-in" in mail.problem(), "a broken token must not stop the recording"
    ok = {"refresh_token": "r", "client_id": "c", "client_secret": "s", "scopes": mail.SCOPES}
    token.write_text(json.dumps({**ok, "refresh_token": ""}))
    assert "incomplete" in mail.problem()
    token.write_text(json.dumps({**ok, "client_secret": None}))
    assert "incomplete" in mail.problem()
    token.write_text(json.dumps({**ok, "scopes": ["https://www.googleapis.com/auth/gmail.readonly"]}))
    assert "cannot send mail" in mail.problem()
    token.write_text(json.dumps(ok))
    assert mail.problem() is None
    monkeypatch.setenv("GMAIL_TOKEN", "rel/t.json")
    assert mail.paths()[1] == ROOT / "rel/t.json", "relative paths are from the app folder, not the working folder"


@pytest.mark.parametrize("answers, calls, error", [
    ([503, 200], 2, None),
    ([429, 503, 503], 3, "Gmail is busy (HTTP 503)"),
    (["down"] * 3, 3, "cannot reach Gmail"),
    (["refused", 200], 2, None),
    (["slow"], 1, "it may have been sent"),                  # never a duplicate email
    (["reset"], 1, "it may have been sent"),
    ([500], 1, "it may have been sent"),
    ([ValueError("no client_secret")], 1, "--email-setup again"),
    ([401], 1, "Gmail refused the message (HTTP 401"),
])
def test_gmail_send_retries_only_what_surely_was_not_sent(tmp_path, monkeypatch, answers, calls, error):
    import google.auth.transport.requests as gtr
    import requests
    import urllib3
    made = {"down": lambda: requests.ConnectTimeout("down"), "slow": lambda: requests.ReadTimeout("slow"),
            "reset": lambda: requests.ConnectionError(urllib3.exceptions.ProtocolError("reset by peer")),
            "refused": lambda: requests.ConnectionError(urllib3.exceptions.MaxRetryError(
                None, "/", reason=urllib3.exceptions.NewConnectionError(None, "refused")))}
    answers = [made[a]() if isinstance(a, str) else a for a in answers]
    from transcriber import mail
    sent = []

    class FakeSession:
        def __init__(self, creds):
            pass

        def post(self, url, json, timeout):
            sent.append(json["raw"])
            a = answers[len(sent) - 1]
            if isinstance(a, Exception):
                raise a
            return type("R", (), {"status_code": a, "text": "no"})()

    monkeypatch.delenv("TRANSCRIBER_TEST_MAILBOX", raising=False)
    monkeypatch.setattr(gtr, "AuthorizedSession", FakeSession)
    monkeypatch.setattr(mail, "_credentials", lambda: object())
    monkeypatch.setattr(mail, "RETRY_DELAYS_S", (0, 0))
    txt = tmp_path / "m.txt"
    txt.write_text("EN: hello\n", encoding="utf-8")
    if error:
        with pytest.raises(mail.MailError, match=re.escape(error)):
            mail.send(txt, [TO])
    else:
        mail.send(txt, [TO])
    assert len(sent) == calls


# --- the launcher script ----------------------------------------------------------------------------------------
@pytest.mark.skipif(sys.platform == "win32", reason="a POSIX shell script")
def test_launcher_through_links_writes_to_the_working_folder(tmp_path):
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "uv").write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\necho "$TRANSCRIBER_CMD"\n')
    (fake / "uv").chmod(0o755)
    links, work = tmp_path / "links", tmp_path / "my meetings"
    links.mkdir()
    work.mkdir()
    (links / "t1").symlink_to(ROOT / "transcribe.sh")                 # absolute link ...
    (work / "transcribe").symlink_to(Path("..") / "links" / "t1")     # ... reached through a relative one
    env = {k: v for k, v in os.environ.items() if k != "PWD"}
    env["PATH"] = f"{fake}{os.pathsep}{env['PATH']}"
    r = subprocess.run(["./transcribe", "--wav", "-n", "x y"], cwd=work, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["run", "--quiet", "--project", str(ROOT), "transcribe", "-o", str(work),
                                     "--wav", "-n", "x y", "./transcribe"]
    assert os.access(ROOT / "transcribe.sh", os.X_OK)


def test_one_version_everywhere():
    with (ROOT / "pyproject.toml").open("rb") as f:
        v = tomllib.load(f)["project"]["version"]
    assert __version__ == v
    assert (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").split("\n## ")[1].startswith(v)


# --- settings ---------------------------------------------------------------------------------------------------
def test_a_named_settings_file_is_the_only_one_read_and_real_variables_still_win(tmp_path, monkeypatch):
    from transcriber import cli as c
    here, elsewhere = tmp_path / "work", tmp_path / "config"
    here.mkdir()
    elsewhere.mkdir()
    (here / ".env").write_text("OUTPUT_DIR=from-the-working-folder\nSONIOX_MODEL=from-the-working-folder\n")
    settings = elsewhere / "shared.env"
    settings.write_text("# another tool's file\nOTHER_TOOL_PASSWORD=x\nSONIOX_MODEL=stt-from-file  # comment\n"
                        "SONIOX_API_KEY=key-from-file\n", encoding="utf-8")
    monkeypatch.chdir(here)
    monkeypatch.setattr(os, "environ", {"SONIOX_API_KEY": "real-variable", "TRANSCRIBER_ENV_FILE": str(settings)})
    c.load_env()
    assert os.environ["SONIOX_MODEL"] == "stt-from-file"
    assert os.environ["SONIOX_API_KEY"] == "real-variable"
    assert "OUTPUT_DIR" not in os.environ, "the working folder's .env is not read when a settings file is named"
    assert "OTHER_TOOL_PASSWORD" not in os.environ, "another tool's secrets in its file are not loaded"

    monkeypatch.setattr(os, "environ", {})                  # without it: the working folder's .env, as before
    c.load_env()
    assert os.environ["OUTPUT_DIR"] == "from-the-working-folder"


def test_a_missing_settings_file_is_reported(tmp_path, monkeypatch, capsys):
    from transcriber import cli as c
    monkeypatch.setattr(os, "environ", {"TRANSCRIBER_ENV_FILE": str(tmp_path / "nope.env")})
    c.load_env()
    assert "Settings file not found: " in capsys.readouterr().err


def test_gmail_paths_in_a_named_settings_file_are_relative_to_it(tmp_path, monkeypatch):
    from transcriber import mail
    monkeypatch.setattr(os, "environ", {"TRANSCRIBER_ENV_FILE": str(tmp_path / "cfg" / "shared.env"),
                                        "GMAIL_TOKEN": "tokens/g.json", "GMAIL_CLIENT": "/abs/client.json"})
    client, token = mail.paths()
    assert token == (tmp_path / "cfg" / "tokens" / "g.json").resolve()
    assert client == Path("/abs/client.json")
    monkeypatch.setattr(os, "environ", {"GMAIL_TOKEN": "tokens/g.json"})
    assert mail.paths()[1] == mail.REPO / "tokens" / "g.json"
