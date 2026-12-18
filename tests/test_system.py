"""--system: the computer's sound mixed into the microphone. The real captures (macOS tap, parec) cannot run here;
fake_tap.py speaks mac_tap's protocol and fake_pulse.py stands in for pactl and parec."""
import array
import asyncio
import math
import os
import signal
import subprocess
import sys
import wave
from pathlib import Path

import pytest

from tests.fake_soniox import FakeSoniox
from tests.test_transcriber import LINES, body, cli
from transcriber.system import Converter, Mixer

HERE = Path(__file__).resolve().parent
TAP = f"{sys.executable} {HERE / 'fake_tap.py'}"


def tone(rate, seconds, channels=1, freq=440.0, amp=0.5) -> array.array:
    a = array.array("f")
    for i in range(int(rate * seconds)):
        a.extend([amp * math.sin(2 * math.pi * freq * i / rate)] * channels)
    return a


def peak(pcm: bytes) -> int:
    a = array.array("h")
    a.frombytes(pcm)
    return max(abs(x) for x in a)


# --- conversion and mixing ------------------------------------------------------------------------------------------
@pytest.mark.parametrize("src_rate,channels,rate", [(48000, 2, 16000), (44100, 2, 16000), (44100, 1, 48000),
                                                     (16000, 1, 16000)])
def test_any_capture_format_becomes_16_bit_mono_at_our_rate_whatever_the_chunks(src_rate, channels, rate):
    raw = tone(src_rate, 1.0, channels).tobytes()
    whole = Converter("f32", src_rate, channels, rate)(raw)
    conv, parts, i, step = Converter("f32", src_rate, channels, rate), [], 0, 997    # cuts through frames
    while i < len(raw):
        parts.append(conv(raw[i:i + step]))
        i += step
    pieces = b"".join(parts)
    assert pieces == whole, "chunk boundaries change nothing"
    assert abs(len(whole) // 2 - rate) <= 2, "one second stays one second"
    assert 0.45 * 32767 < peak(whole) <= 0.5 * 32767 + 1, "the level is kept"


def test_bad_samples_are_clipped_and_16_bit_mono_at_our_rate_passes_through():
    weird = array.array("f", [float("nan"), float("inf"), -float("inf"), 2.0, -2.0, 0.25]).tobytes()
    out = array.array("h")
    out.frombytes(Converter("f32", 16000, 1, 16000)(weird))
    assert list(out) == [0, 32767, -32767, 32767, -32767, 8191]
    pcm = array.array("h", range(-500, 500)).tobytes()
    conv = Converter("s16", 16000, 1, 16000)
    assert conv(pcm[:101]) + conv(pcm[101:]) == pcm


def test_the_mixer_adds_what_it_has_clips_and_never_holds_up_the_microphone():
    m = Mixer(16000, keep_s=0.01)                                       # holds 160 samples
    mic = array.array("h", [1000] * 100).tobytes()
    assert m.mix(mic) == mic, "nothing from the computer yet: the microphone as it is"
    m.add(array.array("h", [32000] * 40 + [-200] * 10).tobytes())
    out = array.array("h")
    out.frombytes(m.mix(mic))
    assert list(out) == [32767] * 40 + [800] * 10 + [1000] * 50, "added, clipped, and padded with silence"
    m.add(array.array("h", range(300)).tobytes())
    assert len(m.buf) == 160 and m.buf[0] == 140 and m.dropped == 140, "only the newest second is kept"


# --- the command ----------------------------------------------------------------------------------------------------
def wav_peak(path: Path) -> int:
    with wave.open(str(path)) as w:
        return peak(w.readframes(w.getnframes()))


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def finish(proc) -> str:
    await asyncio.get_running_loop().run_in_executor(None, proc.wait, 30)
    return proc.stdout.read().decode("utf-8", "replace")


async def test_the_computer_sound_is_mixed_in_and_its_helper_ends_with_us(tmp_path):
    pid = tmp_path / "tap.pid"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--system", "--wav", wav_s=6,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --pid-file {pid}"})
        output = await finish(proc)
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert body(out / "m.txt") == LINES, text
    assert "Input: microphone + computer sound (test helper)" in text
    assert "system audio" not in text and "Not complete" not in text, text
    assert wav_peak(out / "m.wav") > 0.4 * 32767, "the tone from the computer is in the recording (and so was sent)"
    assert not alive(int(pid.read_text())), "the capture helper is gone"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
async def test_ctrl_c_in_the_terminal_stops_cleanly_with_the_computer_sound(tmp_path):
    pid = tmp_path / "tap.pid"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--system", wav_s=20, own_group=True,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --pid-file {pid}"})
        while not (pid.exists() and " meeting." in server.emitted):
            await asyncio.sleep(0.1)
        tap = int(pid.read_text())
        assert os.getsid(tap) != os.getsid(proc.pid), "the helper is out of the terminal's reach: we stop it"
        os.killpg(proc.pid, signal.SIGINT)                              # Ctrl-C: the whole foreground group
        output = await finish(proc)
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "\nEnded: " in text and "system audio" not in text and "Not complete" not in text, text
    assert not alive(int(pid.read_text()))


async def test_a_capture_that_breaks_is_noted_restarted_and_flagged_but_the_recording_goes_on(tmp_path):
    box = tmp_path / "box"
    tap = f"{TAP} --die-after 1.5 --fail-starts 2 --count {tmp_path / 'starts'}"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--system", wav_s=8,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": tap, "EMAIL_TO": "me@example.invalid",
                                   "TRANSCRIBER_TEST_MAILBOX": str(box)})
        output = await finish(proc)
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "system audio stopped (mac_tap: device went away); trying to restart it" in text, text
    assert "system audio is back" in text, text
    assert body(out / "m.txt")[:1] == LINES[:1], "the microphone was transcribed all along"
    assert "Audio kept for re-transcription (the computer's sound was missing for " in text, text
    assert (out / "m.wav").exists(), "an incomplete transcript always keeps its audio"
    mail = (box / "m.eml").read_text(encoding="utf-8")
    assert "(incomplete)" in mail and "the computer's sound was missing" in mail


async def test_silence_from_the_computer_all_along_is_noted_and_flags_the_transcript(tmp_path):
    box = tmp_path / "box"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--system", wav_s=5,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --amp 0", "TRANSCRIBER_TEST_QUIET_S": "2",
                                   "EMAIL_TO": "me@example.invalid", "TRANSCRIBER_TEST_MAILBOX": str(box)})
        output = await finish(proc)
    assert proc.returncode == 0, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "no sound from the computer in the first 2 s" in text and "Screen & System Audio Recording" in text, text
    assert "system audio stopped" not in text, "silence is data, not a stall"
    assert "Audio kept for re-transcription (there was no sound from the computer at all)" in text, text
    assert (out / "m.wav").exists()
    assert "(incomplete)" in (box / "m.eml").read_text(encoding="utf-8")


def test_no_system_capture_no_recording(tmp_path):
    proc, out = cli(tmp_path, "ws://127.0.0.1:9", "--system", wav_s=1,
                    env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --fail-starts 1"})
    output = proc.communicate(timeout=30)[0].decode("utf-8", "replace")
    assert proc.returncode == 2, output
    assert "Cannot record the computer's sound: mac_tap: cannot create process tap" in output
    assert "start again with --mic-only" in output
    assert not (out / "m.txt").exists() and not (out / "m.wav").exists()


async def test_the_computer_sound_is_recorded_by_default(tmp_path):
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--wav", wav_s=6, env_extra={"TRANSCRIBER_TEST_SYSTEM": TAP})
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert "Input: microphone + computer sound (test helper)" in (out / "m.txt").read_text(encoding="utf-8")
    assert wav_peak(out / "m.wav") > 0.4 * 32767


async def test_mic_only_never_starts_the_capture(tmp_path):
    pid = tmp_path / "tap.pid"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--mic-only", wav_s=6,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --pid-file {pid}"})
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert body(out / "m.txt") == LINES and not pid.exists()
    assert "computer" not in (out / "m.txt").read_text(encoding="utf-8")


async def test_by_default_a_capture_that_cannot_start_leaves_the_microphone(tmp_path):
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, wav_s=6,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --fail-starts 1 --count {tmp_path / 'n'}"})
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert "MICROPHONE ONLY" in output, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert body(out / "m.txt") == LINES, text
    assert "Input: microphone only (the computer's sound could not be recorded: mac_tap: cannot create" in text, text


async def test_a_capture_that_never_sends_audio_leaves_the_microphone(tmp_path):
    """macOS: a tap set up but never running held up the microphone and the recording hung at its start."""
    pid = tmp_path / "tap.pid"
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, wav_s=6,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --no-audio --pid-file {pid}"})
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert "MICROPHONE ONLY" in output, output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert body(out / "m.txt") == LINES, text
    assert "Input: microphone only (the computer's sound could not be recorded: the capture helper started but " \
           "sent no audio" in text, text
    assert subprocess.run(["kill", "-0", pid.read_text()], capture_output=True).returncode != 0, "helper left running"


async def test_by_default_a_silent_computer_is_normal(tmp_path):
    """A meeting in the room: a hint on screen, but the transcript is complete."""
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, wav_s=6,
                        env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --amp 0", "TRANSCRIBER_TEST_QUIET_S": "2"})
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert "No sound from the computer in the first 2 s" in output
    assert "No sound came from the computer: only the microphone" in output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert "no sound" not in text and "Not complete" not in text and "Audio kept" not in text, text
    assert not (out / "m.wav").exists()


async def test_a_file_is_transcribed_without_the_computer_sound(tmp_path):
    pid, wav = tmp_path / "tap.pid", tmp_path / "talk.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(bytes(32000))
    async with FakeSoniox() as server:
        proc, _ = cli(tmp_path, server.url, "--file", str(wav),
                      env_extra={"TRANSCRIBER_TEST_SYSTEM": f"{TAP} --pid-file {pid}"})
        output = await finish(proc)
    assert proc.returncode == 0 and not pid.exists(), output


def test_system_does_not_go_with_a_file(tmp_path):
    wav = tmp_path / "talk.wav"
    with wave.open(str(wav), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(bytes(3200))
    proc, _ = cli(tmp_path, "ws://127.0.0.1:9", "--system", "--file", str(wav))
    output = proc.communicate(timeout=30)[0].decode("utf-8", "replace")
    assert proc.returncode == 2 and "does not go with --file" in output, output


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the Linux capture")
async def test_linux_records_the_output_monitor_and_follows_headphones(tmp_path):
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name in ("pactl", "parec"):
        exe = bin_ / name
        exe.write_text(f"#!{sys.executable}\n" + (HERE / "fake_pulse.py").read_text(encoding="utf-8"))
        exe.chmod(0o755)
    sink, log = tmp_path / "sink", tmp_path / "parec.log"
    sink.write_text("alsa_output.speakers")
    env = {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}", "FAKE_SINK_FILE": str(sink), "FAKE_PAREC_LOG": str(log)}
    async with FakeSoniox() as server:
        proc, out = cli(tmp_path, server.url, "--system", "--wav", wav_s=9, env_extra=env)
        while " meeting." not in server.emitted:
            await asyncio.sleep(0.1)
            assert proc.poll() is None
        assert list(out.glob(".m.system.raw")), "parec writes to a file beside the transcript"
        sink.write_text("bluez_output.headphones")                     # headphones connected mid-meeting
        output = await finish(proc)
    assert proc.returncode == 0, output
    assert log.read_text().split() == ["alsa_output.speakers.monitor", "bluez_output.headphones.monitor"]
    assert "The sound output changed to bluez_output.headphones; recording that now." in output
    text = (out / "m.txt").read_text(encoding="utf-8")
    assert body(out / "m.txt") == LINES, text
    assert "Input: microphone + computer sound (alsa_output.speakers.monitor)" in text
    assert "system audio" not in text and "Not complete" not in text, text
    assert wav_peak(out / "m.wav") > 10000
    assert not list(out.glob(".*.raw")), "parec's file is removed at the end"
