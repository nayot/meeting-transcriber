"""transcribe: record a meeting and write a Thai / English transcript as it goes.

    transcribe                      # microphone + what the computer plays -> transcripts/meeting-YYYYMMDD-HHMMSS.txt
    transcribe --wav                # ... and keep the recording as .wav
    transcribe --mic-only           # the microphone alone (a meeting in the room)
    transcribe --file talk.wav      # transcribe a recording (e.g. one kept after a failure)
    transcribe --list-devices
    transcribe --email-setup        # once: sign in to Gmail; then each transcript is emailed to EMAIL_TO when you stop
    transcribe --email x.txt        # email a transcript (again)
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shlex
import signal
import sys
import time
from datetime import datetime
from pathlib import Path

from . import __version__, keys, mail
from .session import DEFAULT_MODEL, RESEND_SPEED, Session
from .transcript import Transcript, clock
from .wav import WavWriter, repair

REPO = Path(__file__).resolve().parent.parent
# What the app reads from a TRANSCRIBER_ENV_FILE; another tool's passwords and keys in it are left alone.
OWN_SETTINGS = ("SONIOX_", "TRANSCRIBER_", "GMAIL_", "OUTPUT_DIR", "EMAIL_TO")


def env_files() -> list[Path]:
    """TRANSCRIBER_ENV_FILE alone when set (another tool's settings file); else ./.env, then the app's folder."""
    named = os.environ.get("TRANSCRIBER_ENV_FILE", "").strip()
    if named:
        return [Path(named).expanduser()]
    return [Path.cwd() / ".env", REPO / ".env"]


def load_env() -> None:
    """KEY=value lines from the settings files (env_files); real environment variables win."""
    if os.environ.get("TRANSCRIBER_NO_DOTENV"):
        return
    shared = bool(os.environ.get("TRANSCRIBER_ENV_FILE", "").strip())   # another tool's file: only our settings
    for p in env_files():
        if not p.is_file():
            if os.environ.get("TRANSCRIBER_ENV_FILE", "").strip():
                print(f"Settings file not found: {p} (TRANSCRIBER_ENV_FILE)", file=sys.stderr)
            continue
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if shared and not k.startswith(OWN_SETTINGS):
                continue
            v = v.split(" #", 1)[0].strip().strip('"').strip("'")
            os.environ.setdefault(k, v)


class Screen:
    """Terminal output. A display problem must never stop the recording, so every write is guarded."""

    def __init__(self) -> None:
        self.tty = sys.stdout.isatty()
        self._status = ""

    def _out(self, text: str) -> None:
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except Exception:
            pass

    def line(self, text: str) -> None:
        self._out(("\r\033[K" if self.tty else "") + text + "\n")
        self._redraw()

    def warn(self, text: str) -> None:
        self.line(("\033[1;31m! " if self.tty else "! ") + text + ("\033[0m" if self.tty else ""))

    def status(self, text: str) -> None:
        if not self.tty:
            return
        try:
            width = os.get_terminal_size().columns - 1
        except OSError:
            width = 100
        self._status = text if len(text) <= width else text[: width // 3] + "…" + text[-(width - width // 3 - 1):]
        self._redraw()

    def _redraw(self) -> None:
        if self.tty and self._status:
            self._out("\r\033[K\033[2m" + self._status + "\033[0m")


def parse(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="transcribe", description="Meeting transcriber: Thai and English with Soniox; "
                                "the .txt is written as words are heard.")
    p.add_argument("-o", "--out", default=os.environ.get("OUTPUT_DIR") or "transcripts", help="output folder "
                   "(default: transcripts, or OUTPUT_DIR in .env)")
    p.add_argument("-n", "--name", help="file name without extension (default: meeting-YYYYMMDD-HHMMSS)")
    p.add_argument("--wav", action="store_true", help="keep the recording as a .wav next to the transcript")
    p.add_argument("-d", "--device", help="input device number or part of its name (see --list-devices)")
    both = p.add_mutually_exclusive_group()         # neither: args.system is None, "if it can be recorded"
    both.add_argument("-m", "--mic-only", dest="system", action="store_const", const=False, help="record the "
                      "microphone alone (default: also what the computer plays, e.g. a call in headphones; macOS "
                      "14.2+ and Linux)")
    both.add_argument("-s", "--system", dest="system", action="store_const", const=True, help="insist on the "
                      "computer's sound: do not start without it, and mark the transcript incomplete if it is silent")
    p.add_argument("--list-devices", action="store_true", help="list the audio inputs and exit")
    p.add_argument("-f", "--file", type=Path, help="transcribe a WAV file instead of the microphone")
    p.add_argument("--speakers", action="store_true", help="label speakers (S1, S2, ...) and start a new line "
                   "when the speaker changes")
    p.add_argument("--lang", default="th,en", help="language hints for Soniox (default: th,en)")
    p.add_argument("--terms", help="a text file with names and terms to recognise, one per line")
    p.add_argument("--speed", type=float, default=RESEND_SPEED, help=f"how much faster than real time a file or a "
                   f"backlog after a reconnect is sent (default {RESEND_SPEED:g})")
    p.add_argument("--repair", type=Path, metavar="WAV", help="fix the header of a WAV left by a crash and exit")
    p.add_argument("--no-email", action="store_true", help="do not email the transcript this time (EMAIL_TO in .env)")
    p.add_argument("--email", type=Path, metavar="TXT", help="email a transcript to EMAIL_TO and exit")
    p.add_argument("--email-setup", action="store_true", help="sign in to Gmail once (send only) and exit")
    p.add_argument("--version", action="version", version=f"meeting-transcriber {__version__}")
    p.add_argument("-v", "--verbose", action="store_true")
    return p.parse_args(argv)


def new_stem(out: Path, name: str | None) -> str:
    stem = name or f"meeting-{datetime.now():%Y%m%d-%H%M%S}"
    base, n = stem, 2
    while (out / f"{stem}.txt").exists() or (out / f"{stem}.wav").exists():
        stem, n = f"{base}-{n}", n + 1
    return stem


async def run(args: argparse.Namespace, screen: Screen, ended: dict | None = None) -> int:
    """Record and transcribe. `ended` gets the transcript path, its line count and the email recipients."""
    held: dict = {}
    try:
        return await _run(args, screen, {} if ended is None else ended, held)
    finally:
        if held.get("system") is not None:
            held["system"].close()                  # the capture helper never outlives us


async def _run(args: argparse.Namespace, screen: Screen, ended: dict, held: dict) -> int:
    key = os.environ.get("SONIOX_API_KEY", "").strip()
    if not key:
        screen.warn("SONIOX_API_KEY is missing. Put it in .env (copy .env.example) or the environment.")
        return 2
    model = os.environ.get("SONIOX_MODEL", "").split("#")[0].strip() or DEFAULT_MODEL
    terms = []
    if args.terms:
        terms = [t.strip() for t in Path(args.terms).read_text(encoding="utf-8").splitlines() if t.strip()]

    out = Path(args.out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    from . import audio

    test_mic = os.environ.get("TRANSCRIBER_TEST_MIC")       # tests: a WAV played as if it were the microphone
    is_file = args.file is not None
    if is_file:
        if not args.file.is_file():
            screen.warn(f"No such file: {args.file}")
            return 2
        src_probe = audio.FileSource(args.file, None)
        rate = src_probe.rate
        if src_probe.stale:
            screen.line(f"{args.file.name} was left by an interrupted recording: reading all of it "
                        f"({clock(src_probe.duration)}).")
        stem = new_stem(out, args.name or args.file.stem)
    else:
        if test_mic:
            rate, device = audio.FileSource(Path(test_mic), None).rate, None
        else:
            try:
                device = audio.pick_device(args.device)
                rate = audio.mic_rate(device)
            except Exception as e:                  # PortAudio missing, no input device, ...
                screen.warn(f"No audio input available ({e}). Check the microphone (transcribe --list-devices); "
                            "on Linux: sudo apt install libportaudio2")
                return 2
        stem = new_stem(out, args.name)

    system = mixer = None
    insist = args.system is True                    # --system; without it the computer's sound is recorded if possible
    no_system = ""                                  # why the computer's sound is not recorded, when it was tried
    if insist and is_file:
        screen.warn("--system records what the computer plays during a meeting; it does not go with --file.")
        return 2
    if args.system is not False and not is_file:
        from .system import Mixer, SystemAudioError, SystemSource, capture_for, in_thread
        mixer = Mixer(rate)

        def system_problem(text: str) -> None:
            problem(text)                           # defined below, before the recording starts

        def system_quiet(text: str) -> None:        # normal for a meeting in the room, unless --system was asked for
            problem(text) if insist else screen.warn(text[:1].upper() + text[1:])
        try:
            capture = await in_thread(capture_for, rate, out / f".{stem}.system.raw", screen.line)    # may build
            system = held["system"] = SystemSource(rate, capture, mixer.add, system_problem, screen.warn,
                                                    system_quiet)
            await system.open()
        except SystemAudioError as e:
            if insist:
                screen.warn(f"Cannot record the computer's sound: {e}. Nothing was recorded; start again with "
                            "--mic-only to record the microphone only.")
                return 2
            if system is not None:
                system.close()
            system = mixer = None
            no_system = str(e)
            screen.warn(f"Cannot record the computer's sound: {e}. Recording the MICROPHONE ONLY: the other side of "
                        "a call in headphones will be missing. (--mic-only skips this.)")

    txt = out / f"{stem}.txt"
    ended["txt"] = txt
    wav_path = out / f"{stem}.wav"
    started = None if is_file else datetime.now()
    info = [f"Started: {datetime.now():%d.%m.%Y %H:%M:%S}" if started else
            f"Source: {args.file.name}, transcribed {datetime.now():%d.%m.%Y %H:%M}",
            f"Soniox {model}, languages {args.lang}{', speakers labelled' if args.speakers else ''}"]
    if not is_file:
        info.append(f"Audio: {wav_path.name}" if args.wav else
                    f"Audio: safety copy {wav_path.name}, deleted after a clean finish")
    if system is not None:
        info.append(f"Input: microphone + computer sound ({system.capture.label})")
    elif no_system:
        info.append(f"Input: microphone only (the computer's sound could not be recorded: {no_system})")
    tr = Transcript(txt, started, f"Meeting transcript ({stem})", info)
    tr.on_line = lambda text: screen.line(text)

    session = Session(key, tr, rate=rate, model=model, languages=[x.strip() for x in args.lang.split(",") if x.strip()],
                      speakers=args.speakers, terms=terms, resend_speed=args.speed,
                      give_up_s=120 if is_file else None,     # a meeting never gives up; a file can be redone
                      on_interim=lambda text: show(text),
                      on_warning=screen.warn)

    heard = [""]
    paused_at: list[float] = []                         # [monotonic time] while paused (Space)
    paused_s = 0.0

    def show(text: str | None = None) -> None:          # status line: time and the words being heard now
        if text is not None:
            heard[0] = text.strip()
        if paused_at:
            screen.status(f"⏸ PAUSED {clock(session.position)}  not recording; Space to resume, Ctrl-C to stop")
        else:
            screen.status(f"● {clock(session.position)}  {heard[0] or 'listening…'}")

    wav = None
    disk_failed = False
    if not is_file:
        wav = WavWriter(wav_path, rate, 1)

    def on_audio(pcm: bytes) -> None:
        nonlocal disk_failed
        if mixer is not None:
            pcm = mixer.mix(pcm)                    # the computer's sound for the same moment
        if paused_at:                               # paused: not in the WAV, not sent; later words keep true times
            session.skip(len(pcm) // 2)
            if screen.tty:
                show()
            return
        if wav is not None and not disk_failed:
            try:
                wav.write(pcm)                      # disk first...
            except OSError as e:
                disk_failed = True
                screen.warn(f"Cannot write the WAV ({e}); transcribing without a recording.")
        session.feed(pcm)                           # ...then the network
        if screen.tty:
            show()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in ("SIGINT", "SIGTERM", "SIGHUP", "SIGBREAK"):
        try:
            loop.add_signal_handler(getattr(signal, sig), stop.set)
        except (AttributeError, NotImplementedError, RuntimeError, ValueError):
            pass                                    # Windows: Ctrl-C arrives as KeyboardInterrupt / cancellation

    def problem(text: str) -> None:                 # in the transcript and on screen
        try:
            tr.note(session.position, text)
        except (OSError, ValueError):
            pass                                    # the warning below still shows
        screen.warn(text[:1].upper() + text[1:])

    if is_file:
        source = audio.FileSource(args.file, on_audio, wait_room=session.wait_room)
        screen.line(f"Transcribing {args.file.name} ({clock(source.duration)}) → {txt}")
    elif test_mic:
        source = audio.FileSource(Path(test_mic), on_audio, live=True)
        screen.line(f"Recording (test input) → {txt}   (Space to pause, Ctrl-C to stop)")
    else:
        def mic_gap(samples: int) -> None:      # the microphone was away: silence in the WAV, a jump for Soniox
            nonlocal disk_failed
            if wav is not None and not disk_failed and not paused_at:
                try:
                    for i in range(0, samples, rate):
                        wav.write(bytes(2 * min(rate, samples - i)))
                except OSError as e:
                    disk_failed = True
                    screen.warn(f"Cannot write the WAV ({e}); transcribing without a recording.")
            session.skip(samples)
            if mixer is not None:
                mixer.clear()                   # the computer's sound of that time is lost with it (README)
        source = audio.MicSource(device, rate, on_audio, problem, mic_gap, screen.warn)
        screen.line(f"Recording{' microphone + computer sound' if system else ' microphone only'} → {txt}"
                    f"{'  +  ' + wav_path.name if args.wav else ''}   "
                    f"({'Space to pause, ' if keys.available() else ''}Ctrl-C to stop)")

    mail_to: list[str] = []
    if not args.no_email and os.environ.get("EMAIL_TO", "").strip():
        try:                                        # nothing about email may stop the recording
            mail_to = mail.recipients()
            p = mail.problem()
        except Exception as e:
            reason = str(e) if isinstance(e, mail.MailError) else f"{type(e).__name__}: {e}"
            screen.warn(f"Email at the end will not work: {reason}. The transcript is written anyway.")
        else:
            if p is not None:
                screen.warn(f"Email at the end will not work yet: {p}. The transcript is written anyway.")
            else:
                screen.line(f"When you stop, the transcript is emailed to {', '.join(mail_to)}.")
    ended["mail_to"] = mail_to

    def on_key(ch: str) -> None:
        nonlocal paused_s
        if ch != " " or stop.is_set():
            return
        if paused_at:
            paused_s += time.monotonic() - paused_at.pop()
            try:
                tr.note(session.position, "resumed")
            except (OSError, ValueError):
                pass
            screen.line(f"Resumed at {clock(session.position)}.")
        else:
            paused_at.append(time.monotonic())
            session.finalize()                      # the words just before the pause, now rather than at resume
            try:
                tr.note(session.position, "paused: not recorded until resumed")
            except (OSError, ValueError):
                pass
            screen.line(f"Paused at {clock(session.position)}: nothing is recorded or transcribed. "
                        "Space to resume.")
        show()

    session.start()
    key_task = asyncio.create_task(keys.watch(on_key, stop)) if not is_file else None
    src_task = asyncio.create_task(source.run(stop))
    sys_task = asyncio.create_task(system.run(stop)) if system is not None else None
    stopper = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({src_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:                  # Ctrl-C on Windows: stop cleanly instead
        task = asyncio.current_task()
        if task is not None:
            task.uncancel()
    stop.set()
    for sig in ("SIGINT",):
        try:
            loop.remove_signal_handler(getattr(signal, sig))   # a second Ctrl-C quits at once
        except Exception:
            pass
    for task in (src_task, sys_task, key_task):
        if task is not None:
            try:
                await asyncio.wait_for(task, 5)
            except BaseException:
                pass
    stopper.cancel()
    if paused_at:
        paused_s += time.monotonic() - paused_at.pop()
    screen.status(f"Finishing: waiting for the last words… (Ctrl-C again to quit now)")
    try:
        await session.finish()
    except BaseException:
        pass

    # --- the end: decide about the audio, write the footer ---------------------------------------------------
    st = session.stats
    reasons = []
    if st.fatal:
        reasons.append("transcription stopped early")
    if st.gaps:
        reasons.append(f"{st.lost_s:.0f} s of audio was not transcribed")
    if session.unconfirmed_s > 2 and not st.fatal:
        reasons.append(f"the last {session.unconfirmed_s:.0f} s may be missing from the transcript")
    if system is not None:
        system.close()
        if system.down_s >= 1:
            reasons.append(f"the computer's sound was missing for {system.down_s:.0f} s")
        elif system.never_heard and insist:
            reasons.append("there was no sound from the computer at all")
    if wav is not None:
        try:
            wav.close()
        except OSError as e:
            if not disk_failed:
                screen.warn(f"Cannot finish the WAV ({e}); `transcribe --repair` can fix its header.")
            disk_failed = True
    kept = ""
    if wav is not None and not disk_failed:
        if args.wav:
            kept = f"Audio saved: {wav_path.name} ({clock(wav.seconds)})"
        elif reasons:
            kept = f"Audio kept for re-transcription ({'; '.join(reasons)}): {wav_path.name}"
        else:
            wav_path.unlink(missing_ok=True)
    footer = [f"Ended: {datetime.now():%d.%m.%Y %H:%M:%S}  ({clock(session.position)} of audio, "
              f"{tr.lines} lines, {st.drops} reconnection{'s' if st.drops != 1 else ''})"]
    if paused_s >= 1:
        footer.append(f"Paused for {clock(paused_s)} in all (not recorded)")
    if kept:
        footer.append(kept)
    said = kept and not args.wav                    # "Audio kept for re-transcription (<reasons>)" already says why
    if reasons and not said:
        footer.append("Not complete: " + "; ".join(reasons))
    try:
        tr.close("\n".join(footer))
    except (OSError, ValueError) as e:
        screen.warn(f"Could not finish the transcript file ({e}); what was written before is there.")
        reasons.append("its end lines could not be written")
    ended["lines"] = tr.lines
    ended["note"] = ("Not complete: " + "; ".join(reasons)) if reasons else ""
    screen.status("")
    screen.line("")
    screen.line(f"Transcript: {txt}")
    if kept:
        (screen.warn if reasons else screen.line)(kept)
    if reasons and not said:
        screen.warn("Not complete: " + "; ".join(reasons))
    if system is not None and system.never_heard and not insist:
        screen.line("No sound came from the computer: only the microphone is in the transcript.")
    return 1 if st.fatal else 0


def resend_hint(txt: Path) -> str:
    return f"{mail.cmd()} --email " + (shlex.quote(str(txt)) if os.name != "nt" else f'"{txt}"')


def email_transcript(screen: Screen, txt: Path, to: list[str], note: str | None = None) -> bool:
    """Send the finished transcript. Never raises: a failure says how to send it later."""
    screen.line(f"Emailing the transcript to {', '.join(to)}…")
    try:
        mail.send(txt, to, note)
    except KeyboardInterrupt:
        screen.warn(f"Email not sent (stopped). To send it: {resend_hint(txt)}")
        return False
    except Exception as e:
        reason = str(e) if isinstance(e, mail.MailError) else f"{type(e).__name__}: {e}"
        screen.warn(f"Email not sent: {reason}. The transcript is safe; to send it: {resend_hint(txt)}")
        return False
    screen.line(f"Emailed to {', '.join(to)}.")
    return True


def email_only(args: argparse.Namespace, screen: Screen) -> int:
    """--email-setup and --email TXT."""
    if args.email_setup:
        try:
            token = mail.setup()
        except mail.MailError as e:
            screen.warn(f"Gmail is not set up: {e}")
            return 2
        screen.line(f"Gmail is set up (send only). The sign-in is kept in {token}.")
        if not os.environ.get("EMAIL_TO", "").strip():
            screen.line("Now put EMAIL_TO=<address> in .env to have each transcript emailed when you stop.")
        return 0
    try:
        to = mail.recipients()
    except mail.MailError as e:
        screen.warn(str(e))
        return 2
    if not to:
        screen.warn("No address: put EMAIL_TO=<address> in .env.")
        return 2
    if not args.email.is_file():
        screen.warn(f"No such file: {args.email}")
        return 2
    return 0 if email_transcript(screen, args.email, to) else 1


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")   # Thai on a Windows console
        except Exception:
            pass
    load_env()
    args = parse(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.WARNING,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    screen = Screen()
    if args.list_devices:
        from . import audio
        try:
            print(audio.list_devices())
        except Exception as e:
            screen.warn(f"No audio system available ({e}). On Linux: sudo apt install libportaudio2")
            return 2
        return 0
    if args.repair:
        try:
            n = repair(args.repair)
        except (OSError, ValueError) as e:
            screen.warn(str(e))
            return 2
        print(f"Fixed {args.repair.name}: {n} bytes of audio.")
        return 0
    if args.email_setup or args.email:
        return email_only(args, screen)
    ended: dict = {}
    try:
        code = asyncio.run(run(args, screen, ended))
    except KeyboardInterrupt:
        screen.warn("Stopped at once. Everything heard so far is in the transcript.")
        if ended.get("mail_to") and ended.get("txt"):
            screen.warn(f"Not emailed. To send it: {resend_hint(ended['txt'])}")
        return 130
    # Only now, with the transcript closed and the audio decided, and outside the event loop (Ctrl-C stays simple).
    if ended.get("mail_to") and "lines" in ended:
        if ended["lines"] or ended.get("note"):         # an empty run that failed is still news
            email_transcript(screen, ended["txt"], ended["mail_to"], ended.get("note"))
        else:
            screen.line("Nothing was transcribed, so no email was sent.")
    return code


if __name__ == "__main__":
    sys.exit(main())
