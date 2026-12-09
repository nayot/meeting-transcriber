# Changelog

Versions follow semantic versioning; the version is set only in `pyproject.toml`.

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
