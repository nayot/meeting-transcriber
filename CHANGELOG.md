# Changelog

Versions follow semantic versioning; the version is set only in `pyproject.toml`.

## 1.5.0 — 19 Dec 2026
- **Space pauses** the recording and Space again resumes it. While paused nothing goes to the `.wav` or to Soniox
  (for an off-the-record part of a meeting). The transcript gets `--- paused ---` / `--- resumed ---` lines with the
  true times, and the end line says how long it was paused in all. On pausing, Soniox is asked to finish the words
  already heard, so they do not wait for the resume. Ctrl-C still stops, also while paused.

## 1.4.1 — 18 Dec 2026
- macOS: recording with the computer's sound (the default) no longer hangs at the start when nothing is playing.
  The Core Audio tap waited for some app to play sound, and while it waited the microphone could not start either
  (and Ctrl-C did not stop it). The tap now starts at once. A capture that sends no audio within 3 s is given up,
  and the microphone alone is recorded, with a warning.
- Connecting to Soniox also tries IPv4 after 0.25 s, for networks whose IPv6 does not work (phone hotspots).

## 1.4.0 — 16 Dec 2026
- The computer's sound is now recorded **by default**, mixed with the microphone. New `--mic-only` (`-m`) records the
  microphone alone.
- If the computer's sound cannot be recorded (Windows, an older Mac, no `swiftc` or `parec`), the microphone alone is
  recorded, with a warning and a line at the top of the transcript. A computer that stays silent (a meeting in the
  room) is only a hint on screen; the transcript is not marked incomplete.
- `--system` (`-s`) still works and now means "required": nothing is recorded without it, and silence to the end
  marks the transcript incomplete, as before.

## 1.3.0 — 9 Dec 2026
- `TRANSCRIBER_ENV_FILE=<file>`: read the settings from that file only (another tool's settings file, e.g.
  nk-work-kit's), not from `./.env` or the app's `.env`; a missing file is reported. Only the app's own settings
  are taken from it (`SONIOX_*`, `TRANSCRIBER_*`, `GMAIL_*`, `OUTPUT_DIR`, `EMAIL_TO`), not the other tool's
  passwords. Relative `GMAIL_CLIENT` / `GMAIL_TOKEN` paths are then relative to the file's folder. Real
  environment variables still win. Without it, nothing changes.

## 1.2.0 — 9 Dec 2026
- `--system` (`-s`): also record what the computer plays (an online meeting in headphones) and mix it with the
  microphone, so both sides are transcribed and in the `.wav`. Adapted from nayot/meetingRecorder.
  - macOS 14.2+: a Core Audio process tap; `transcriber/mac_tap.swift` is built once with `swiftc` into
    `~/.cache/meeting-transcriber` and streams to the app through a pipe, so it ends with the app.
  - Linux: the default output's monitor through `parec` (into a file, read as it grows); a new output (headphones
    plugged in) is followed.
  - Windows: not supported yet.
- The microphone stays the clock: a failing capture never stops or delays the recording. A failure is written in the
  transcript and the capture restarted every few seconds; the end line and the email say how long the computer's
  sound was missing, and the `.wav` is kept. Silence from the computer for the whole meeting (on a Mac: no
  permission) is noted the same way. If the capture cannot start, nothing is recorded and the reason is shown.
- No new Python dependency (mixing and resampling in plain Python). New on macOS for `--system`: `swiftc`.

## 1.1.0 — 9 Dec 2026
- `transcribe.sh`: run the app from any folder (macOS, Linux). Link it into a working folder and the transcript
  (and the `.wav`) land in that folder.
- Email: with `EMAIL_TO` in `.env`, the transcript is emailed through Gmail when you stop (text in the body and as
  an attachment; "incomplete" in the subject and at the top when it may be). `--email-setup` signs in once (OAuth,
  send only; the sign-in stays in `~/.config/meeting-transcriber`, outside the repo). The recipient is shown at the
  start, and a sign-in that is missing is reported at the start too. A failed email never touches the transcript and
  says how to send it later: `--email x.txt`; it is retried only when no connection was made, so it is not sent twice. `--no-email` skips it once.
- With `--wav`, an incomplete transcript now also says "Not complete: …" in its end lines.
- New dependencies: `google-auth-oauthlib`, `requests` (used only for email).

## 1.0.0 — 9 Dec 2026
First release, built from the live-captions Soniox engine.
- `transcribe`: microphone (or `--file x.wav`) → Soniox real-time (`stt-rt-v6`), Thai and English in one stream,
  each written as spoken (no translation) → `transcripts/<name>.txt` with wall-clock time, time into the recording
  and a TH / EN label per line. `--speakers` labels speakers (S1, S2...).
- Written as it goes: each finished word is flushed to the file at once and synced to disk every 2 s and at each
  line end, so a crash or a closed terminal loses nothing already heard.
- Fail-safe: audio goes to disk before the network; a dropped connection reconnects and resends the audio Soniox had
  not finished (up to 10 min); a longer outage is marked in the transcript; a bad key or no credit stops the
  transcription loudly but not the recording; Ctrl-C waits for Soniox's last words; the microphone is reopened if
  it disappears (later lines keep their true times) and a microphone that gives only silence is reported; no
  internet at the start is reported at once; Soniox ending a stream by itself is a reconnect; a transcript that
  cannot be written stops the transcription loudly. A safety copy of the audio is kept whenever the transcript may be incomplete.
- `--wav` keeps the recording; `--repair x.wav` fixes a WAV left by a crash; `--list-devices`, `--device`.
