# meeting-transcriber

A command-line meeting transcriber for **Thai and English**. It listens to the microphone and
to what the computer plays (an online call in headphones), sends the audio to
[Soniox](https://soniox.com) real-time speech-to-text, and writes each language as it was spoken (no translation)
into a `.txt` file with time stamps, **word by word as it is heard**. If the program, the laptop or the network
fails, what was already heard is on disk, and the audio is kept so the rest can be transcribed later.

Built from the Soniox engine of [live-captions](https://github.com/nayot/live-captions).

```
Meeting transcript (meeting-20261209-140512)
Started: 09.12.2026 14:05:12
Soniox stt-rt-v6, languages th,en
Audio: safety copy meeting-20261209-140512.wav, deleted after a clean finish

[14:05:15 | 00:00:03] TH: สวัสดีครับทุกคน วันนี้เราคุยเรื่อง data center
[14:05:21 | 00:00:09] EN: Let's start with the schedule.
[14:07:40 | 00:02:28] --- connection to Soniox lost (ConnectionClosedError); reconnecting, audio is kept ---
[14:07:42 | 00:02:30] --- reconnected; resending the last 3 s of audio ---
...

Ended: 09.12.2026 14:55:01  (00:49:49 of audio, 212 lines, 1 reconnection)
```

Each line has the clock time, the time into the recording (matches the `.wav`) and the language most of its
letters are in (`TH` / `EN`; Thai sentences keep their English terms).

## Install

Needs [uv](https://docs.astral.sh/uv/) and a Soniox API key.

```
git clone https://github.com/nayot/meeting-transcriber.git
cd meeting-transcriber
cp .env.example .env          # put your SONIOX_API_KEY in it
uv sync
```

macOS and Windows: nothing else (the audio library comes with `sounddevice`). Linux: `sudo apt install libportaudio2`.
The first run on macOS asks for microphone permission for the terminal.

## Use

```
uv run transcribe                       # microphone + computer sound → transcripts/meeting-YYYYMMDD-HHMMSS.txt; Ctrl-C to stop
uv run transcribe --wav                 # ... and keep the recording (.wav, about 115 MB per hour)
uv run transcribe --mic-only            # the microphone alone (a meeting in the room); short: -m
uv run transcribe -n board-meeting      # choose the file name
uv run transcribe --speakers            # label speakers S1, S2, ... (new line when the speaker changes)
uv run transcribe --list-devices        # the inputs; then --device 3 or --device "USB"
uv run transcribe --terms terms.txt     # names and terms to recognise, one per line
uv run transcribe --file talk.wav       # transcribe a recording (16-bit WAV)
uv run transcribe --repair x.wav        # fix a WAV left by a crash (makes the last seconds playable)
uv run transcribe --no-email            # this time, don't email the transcript (see Email)
uv run transcribe --email x.txt         # email a transcript (again)
```

### From your own working folder (macOS, Linux)

Link the launcher into the folder where you keep meeting notes; the transcript (and the `.wav`) then land there:

```
cd ~/Meetings
ln -s ~/github/meeting-transcriber/transcribe.sh transcribe
./transcribe --wav                      # same options as above
```

Settings come from the app's `.env` (a `.env` in the working folder is read first and wins). On Windows, use
`uv run --project <app folder> transcribe -o .` instead.

Another tool can keep the settings in its own file: with `TRANSCRIBER_ENV_FILE=<file>` only that file is read (not
the working folder's or the app's `.env`). Only the app's own settings are taken from it (`SONIOX_*`,
`TRANSCRIBER_*`, `GMAIL_*`, `OUTPUT_DIR`, `EMAIL_TO`), and relative `GMAIL_CLIENT` / `GMAIL_TOKEN` paths are then
relative to its folder. Real environment variables still win. The `record-meeting` skill of
[nk-work-kit](https://github.com/nayot/nk-work-kit) runs the app this way.

Press **Space** to pause, for a part of the meeting that must not be recorded: nothing is written to the `.wav`
or sent to Soniox until you press Space again. The transcript gets a "paused" and a "resumed" line, the times after
it stay true to the clock, and the end line gives the total time paused. (Live recording in a terminal only.)

Press **Ctrl-C** once to stop: it waits a few seconds for the last words, writes the end line and tidies up.
Press it twice to quit at once (nothing already written is lost).

### The computer's sound (on by default; `--mic-only` leaves it out)

On Zoom, Google Meet or Teams with headphones, the microphone hears only you. So the app also records
what the computer plays and mixes it with the microphone: both sides are transcribed (and are in the `.wav`).

| Option | The computer's sound |
|---|---|
| (none) | recorded if possible; if it cannot start, a warning, and the microphone alone is recorded |
| `--mic-only` (`-m`) | not recorded: for a meeting in the room, or a call through speakers |
| `--system` (`-s`) | required: without it nothing is recorded, and a computer silent to the end marks the transcript incomplete |

| Computer | How | Needs |
|---|---|---|
| macOS 14.2 or later | a Core Audio tap of all the sound the Mac plays; follows whatever output you use (headphones, AirPods, speakers) | Xcode command line tools (`xcode-select --install`) for `swiftc`: a small helper is built once into `~/.cache/meeting-transcriber` (up to a minute). The first time, macOS asks to let your terminal app record system audio; if you said no, allow it under **System Settings > Privacy & Security > Screen & System Audio Recording** and restart the terminal. |
| Linux | the monitor of the default sound output (PulseAudio or PipeWire), recorded with `parec`; follows a new output (headphones plugged in) by itself | `sudo apt install pulseaudio-utils` |
| Windows | not yet | route the call through VB-Cable and record that with `--mic-only --device` (the call only, not your microphone) |

Use it with **headphones**: through speakers the microphone hears the call as well, so the other side would be in the
mix twice, a moment apart (use `--mic-only` then). On a Mac older than 14.2, use BlackHole with a Multi-Output Device and
`--mic-only --device BlackHole` instead (that records the call only). While the microphone is gone (see below), the
computer's sound of that time is lost too.

## Email

With `EMAIL_TO=you@example.org` in `.env` (several: comma-separated), the transcript is emailed through your Gmail
when you stop: the text in the body and the `.txt` attached. The recipient is shown when recording starts. Set up
once:

1. In [Google Cloud console](https://console.cloud.google.com/): a project with the **Gmail API** enabled, an OAuth
   consent screen (Internal for a Workspace account; for a personal account, set it to "In production", otherwise
   the sign-in expires after 7 days), and an OAuth client of type **Desktop app**. Download its JSON.
2. Save it as `~/.config/meeting-transcriber/credentials.json` (Windows: `%APPDATA%\meeting-transcriber\`), or set
   `GMAIL_CLIENT=<path>` in `.env`. An OAuth Desktop client you already use for Gmail works too.
3. `uv run transcribe --email-setup` (or `./transcribe --email-setup`): sign in in the browser. It asks only to
   **send** mail. The sign-in is kept in `~/.config/meeting-transcriber/gmail-token.json` (`GMAIL_TOKEN` to move it).

If the email fails (no network, sign-in expired), the transcript is untouched and the end of the run prints the
command that sends it later: `transcribe --email <file>`. It retries only when no connection to Gmail was
made; if Gmail does not answer, it says the email may have gone out (check Sent) rather than risk sending twice. If the transcript may be incomplete, the subject says
"(incomplete)" and the reason is at the top of the email.

## What it does when things go wrong

| Problem | What happens |
|---|---|
| The program crashes, is killed or the terminal is closed | Every finished word is already in the `.txt` (written and flushed word by word, synced to disk every 2 s). The audio stays as `.wav`; `--repair` fixes its last seconds. No email goes out; `--email <file>` sends it (marked incomplete). |
| The network or Soniox drops | It reconnects by itself and resends the audio Soniox had not finished, so no words are lost. Up to 10 minutes of outage are covered; a longer one is marked in the transcript and the `.wav` is kept. |
| No internet when you start | Said at once; recording goes on and the audio is sent when Soniox can be reached (up to 10 minutes of it). With `--file`, it gives up after 2 minutes. |
| Soniox ends the stream by itself (a time limit) | It reconnects and carries on. |
| A long quiet stretch (a break) | Nothing special: it is not taken for an outage. |
| Bad key, no credit, bad request | Transcription stops with a loud message and a line in the transcript, but **recording goes on**; the `.wav` is kept for later (`--file`). |
| The microphone disappears (unplugged, taken by another app) | It is reported, written in the transcript, and reopened every few seconds; the missing time is silence in the `.wav`, and later lines keep their true times. |
| No sound at all from the start (muted; on a Mac, no microphone permission for the terminal) | A warning after 5 seconds. |
| The computer's sound cannot be recorded at the start | A warning, and the microphone alone is recorded (the top of the transcript says so). With `--system`: nothing is recorded, and it says why. |
| The computer's sound stops (the helper fails) | Written in the transcript; the microphone goes on, and the capture is restarted every few seconds. The end line says how long the computer's sound was missing, the email is marked incomplete, and the `.wav` is kept. |
| Only silence from the computer for 30 seconds | A hint on screen (nothing playing yet, or on a Mac no permission to record system audio), and again at the end if it stayed silent. With `--system` the hint is also in the transcript, and if it stays silent to the end, the transcript is marked incomplete and the `.wav` is kept. |
| The disk is full | The `.wav` cannot grow: a warning, transcription goes on. The `.txt` cannot grow: transcription stops with a loud message (everything written so far stays). |
| The email cannot be sent | Said at the end with the command to send it later; the transcript is not touched. A Gmail sign-in that is missing is reported when recording starts. |
| `--file` on a `.wav` left by a crash | All of it is read, also the part its header does not count yet (the file is not changed). |

Without `--wav`, the audio is still written to a safety copy while recording. It is deleted after a clean finish and
**kept** whenever the transcript may be incomplete (the end line says why). To finish such a meeting:
`uv run transcribe --file transcripts/meeting-....wav`.

## Privacy and cost

Audio is sent to Soniox for transcription. Transcripts and recordings stay in `transcripts/` (or your working
folder) on your computer (not committed: see `.gitignore`). With `EMAIL_TO` set, the transcript also goes by email
to that address through your Gmail account. Soniox bills per hour of streamed audio for the model in `.env`.

## Development

```
uv run pytest -q     # a fake Soniox server and a test WAV: no account, no microphone, no billing
```

The computer's sound is tested with stand-ins: `tests/fake_tap.py` speaks the macOS helper's protocol and
`tests/fake_pulse.py` plays `pactl` and `parec`.

MIT License, © 2026 Nayot Kurukitkoson.
