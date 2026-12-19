# CLAUDE.md — meeting-transcriber

Command-line meeting transcriber: microphone (or a WAV) → Soniox real-time → Thai / English `.txt` written word by
word, optional `.wav`. Built from live-captions' Soniox engine (9 Dec 2026).

## Rules for this repo (public)

- **Public.** Never commit `.env`, keys, OAuth client files or Gmail tokens, transcripts, recordings, meeting names or people's names. Test data is made
  up (`tests/fake_soniox.py`).
- **Never lose what was heard.** Words are written and flushed as they become final; audio goes to disk before the
  network; anything that may leave the transcript incomplete keeps the WAV and says so in the end line. A display
  error must never stop recording.
- Real Soniox costs money: tests use the fake server. A live check runs on the owner's laptop, by hand.
- Cross-platform (macOS, Windows, Linux). Audio capture is `sounddevice` (PortAudio); its callback thread only hands
  bytes to the event loop.

## Layout

```
transcriber/cli.py         the command: options, .env / TRANSCRIBER_ENV_FILE, terminal, stop and the end line, keep or delete the WAV
transcriber/session.py     Soniox WebSocket: buffer, resend after a reconnect, fatal errors, keepalive, stop
transcriber/transcript.py  the .txt: word by word, label fixed in place, notes, fsync
transcriber/keys.py        Space = pause: single keys from the terminal (cbreak, restored at exit; msvcrt on Windows)
transcriber/audio.py       MicSource (reopen when it disappears), FileSource, device list
transcriber/system.py      the computer's sound, on by default, --mic-only leaves it out (macOS tap helper / Linux parec), Converter, Mixer
transcriber/mac_tap.swift  macOS 14.2+ Core Audio tap; prints FORMAT, then float32 on stdout; built once by swiftc
transcriber/wav.py         WAV valid while recording; repair()
transcriber/mail.py        email the finished transcript via Gmail (OAuth, gmail.send); Google libraries imported lazily
transcribe.sh              launcher for a symlink in any folder: uv run --project <app> transcribe -o "$PWD"
tests/                     fake Soniox server + tests (uv run pytest -q)
```

## Versions

Semantic versioning, set only in `pyproject.toml` (`uv lock` after a bump). Each release: bump, add the top entry of
`CHANGELOG.md`, tag `vX.Y.Z` on the merged commit. `test_one_version_everywhere` checks they agree.

## Status

- 19.12.2026 — **v1.5.0** Space pauses / resumes (audio dropped from WAV and Soniox, `session.skip` keeps times
  true, Soniox `finalize` sent on pause). Tested with keys from a pipe and in a pseudo-terminal against the fake
  Soniox. **Not yet run with real Soniox** (its reply to `{"type": "finalize"}` assumed) or on Windows.

- 18.12.2026 — **v1.4.1** macOS: the tap no longer autostarts (it waited for sound to play and held up the microphone:
  the recording hung at its start in a quiet room); a helper that sends no audio within 3 s falls back to the
  microphone. Run here with the real microphone and tap against the fake Soniox server (works, Ctrl-C stops in 1 s).
  Also the IPv4 fallback when connecting (owner's fix).

- 16.12.2026 — **v1.4.0** the computer's sound is on by default; `--mic-only` turns it off, `--system` insists on it.
  By default a failed start falls back to the microphone and silence is not "incomplete". Run by the owner
  with real sound on macOS 15.7 (works); Linux `parec` not yet run for real. Known: `test_killed_process…` fails on
  macOS (2.1 s of audio in the WAV, expects > 2.5 s), also on v1.3.0.

- 09.12.2026 — **v1.3.0** `TRANSCRIBER_ENV_FILE`: settings from another tool's file only (for nk-work-kit's
  `record-meeting` skill, which runs a pinned tag with `uvx`); Gmail paths relative to it (60 tests). Run end to
  end here through that skill's runner against the fake Soniox server.

- 09.12.2026 — **v1.2.0** `--system`: the computer's sound mixed into the microphone (mic is the clock; Mixer holds
  up to 1 s of system audio). macOS via the Core Audio tap helper (stdout pipe), Linux via parec into a hidden file
  beside the transcript (follows a changed default sink), Windows refused. Tested with a fake tap helper and fake
  pactl/parec (57 tests). **Not yet run with a real tap or parec**: the Swift helper was changed (stdout instead of a
  file) and never compiled here.

- 09.12.2026 — **v1.1.0** `transcribe.sh` launcher (output to the working folder) and email after stopping (Gmail
  OAuth, send-only token in `~/.config/meeting-transcriber`; `--email-setup`, `--email x.txt`, `--no-email`). Email
  runs only after the transcript is closed and outside the event loop; a failure never touches the transcript.
  Tested with a folder standing in for Gmail and a fake HTTP session (44 tests). **Not yet run against real Gmail**
  (sign-in, refresh, delivery) or on macOS.

- 09.12.2026 — **v1.0.0** written and tested with the fake Soniox server and a fake microphone (28 tests: words and
  labels, drop and resend, long outage, offline start, long silence, zero-length tokens, disk full, bad key (in a reply or at the handshake), Soniox
  ending a stream, long files, microphone gap times, crashed WAVs, Ctrl-C, SIGKILL, microphone reopen and muted
  microphone). **Not yet run with real Soniox
  or a real microphone** (no PortAudio or key where it was built). Unverified against Soniox: how much faster than
  real time a backlog may be resent (2x used; `--speed`), and whether `start_ms` counts from each connection's
  first audio (assumed), and whether `final_audio_proc_ms` moves through silence (the code works either way).
  Not run on macOS or Windows.
