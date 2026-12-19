"""A stand-in for Soniox's real-time WebSocket, for tests (no account, no billing).

Test audio encodes time: every sample of 100 ms chunk number k has the value k, so the server knows which part of
the recording each chunk is, also after a reconnect resends earlier audio. Words come from a script in absolute
milliseconds and are sent as final tokens (times relative to the connection, as Soniox does) once the audio up to
their end has arrived. On the end-of-stream frame (an empty text frame) the remaining words follow, then
{"finished": true}.
"""
from __future__ import annotations

import array
import asyncio
import json
import wave
from pathlib import Path

CHUNK_MS = 100
RATE = 16000

SCRIPT = [  # (text, language, start_ms, end_ms); "<end>" = endpoint (a pause)
    ("สวัสดี", "th", 200, 600), ("ครับ", "th", 600, 900), (" ทุก", "th", 900, 1100), ("คน", "th", 1100, 1300),
    ("<end>", "", 1300, 1400),
    ("Let's", "en", 1500, 1800), (" start", "en", 1800, 2100), (" the", "en", 2100, 2300), (" meeting.", "en", 2300, 2700),
    ("<end>", "", 2700, 2800),
    ("วันนี้", "th", 3000, 3400), ("เรา", "th", 3400, 3600), ("คุย", "th", 3600, 3900), ("เรื่อง", "th", 3900, 4200),
    (" data", "en", 4200, 4500), (" center", "en", 4500, 4900), ("<end>", "", 4900, 5000),
]


def write_test_wav(path: Path, seconds: float) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        for k in range(int(seconds * 1000 / CHUNK_MS)):
            w.writeframes(array.array("h", [k] * (RATE * CHUNK_MS // 1000)).tobytes())


class FakeSoniox:
    def __init__(self, script=SCRIPT, drops: dict[int, int] | None = None, error: tuple[int, int, str] | None = None,
                 hold_tail_ms: int = 0, freeze_in_silence: bool = False, port: int = 0,
                 end_stream_at_ms: int | None = None) -> None:
        """drops: {connection number: absolute ms} = close that connection abruptly once audio reaches that time.
        error: (connection number, code, type) = answer that connection with an error frame.
        hold_tail_ms: words ending after this time are only sent after the end-of-stream frame.
        freeze_in_silence: the progress mark stops at the end of the last word (the docs do not say that Soniox
        moves it through silence), also in the "finished" frame.
        port: listen on this port (0 = any free one).
        end_stream_at_ms: the first connection ends itself with {"finished": true} once audio reaches this time
        (as a server-side limit would)."""
        self.script, self.drops, self.error, self.hold_tail_ms = script, drops or {}, error, hold_tail_ms
        self.freeze = freeze_in_silence
        self.end_stream_at_ms = end_stream_at_ms
        self.configs: list[dict] = []
        self.first_chunk: list[int] = []      # absolute chunk number of the first audio on each connection
        self.emitted: list[str] = []
        self.keepalives = 0
        self.finalizes = 0
        self.chunks: set[int] = set()         # every chunk number received, on any connection
        self.port = port
        self._server = None

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"

    async def __aenter__(self):
        from websockets.asyncio.server import serve
        self._server = await serve(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _handle(self, ws):
        n = len(self.configs)
        cfg = json.loads(await ws.recv())
        auth = ws.request.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not auth[7:].strip():      # as live-captions sends it to Soniox
            await ws.send(json.dumps({"tokens": [], "error_code": 401, "error_type": "unauthenticated",
                                      "error_message": "no key"}))
            await ws.close()
            return
        self.configs.append(cfg)
        self.first_chunk.append(-1)
        if self.error and self.error[0] == n:
            await ws.send(json.dumps({"tokens": [], "error_code": self.error[1], "error_type": self.error[2],
                                      "error_message": "made-up error"}))
            await ws.close()
            return
        start_abs = None
        received = 0                              # absolute ms of audio received
        sent = set()
        async for frame in ws:
            if isinstance(frame, str):
                if frame == "":
                    done = await self._emit(ws, start_abs or 0, received, sent, final=True)
                    await ws.send(json.dumps({"tokens": [], "final_audio_proc_ms": done,
                                              "total_audio_proc_ms": received - (start_abs or 0), "finished": True}))
                    await ws.close()
                    return
                kind = json.loads(frame).get("type")
                if kind == "keepalive":
                    self.keepalives += 1
                elif kind == "finalize":
                    self.finalizes += 1
                continue
            a = array.array("h")
            a.frombytes(frame)
            k = a[0]
            self.chunks.add(k)
            if start_abs is None:
                start_abs = k * CHUNK_MS
                self.first_chunk[n] = k
            received = (k + 1) * CHUNK_MS
            if n in self.drops and received >= self.drops[n]:
                ws.transport.abort()               # like a network failure: no close frame
                return
            await self._emit(ws, start_abs, received, sent)
            if n == 0 and self.end_stream_at_ms is not None and received >= self.end_stream_at_ms:
                await ws.send(json.dumps({"tokens": [], "finished": True}))
                await ws.close()
                return

    async def _emit(self, ws, start_abs: int, received: int, sent: set, final: bool = False) -> int:
        tokens = []
        for i, (text, lang, s, e) in enumerate(self.script):
            if i in sent or s < start_abs or e > received:
                continue
            if not final and self.hold_tail_ms and e > self.hold_tail_ms:
                continue
            sent.add(i)
            tok = {"text": text, "is_final": True, "start_ms": s - start_abs, "end_ms": e - start_abs}
            if lang:
                tok["language"] = lang
            tokens.append(tok)
            self.emitted.append(text)
        # Words not yet final (held, or still being spoken) keep the progress mark at their start.
        held = [s for i, (_, _, s, e) in enumerate(self.script) if i not in sent and start_abs <= s < received]
        done = (min(held) if held else received) - start_abs   # audio turned into final words (silence included)
        if self.freeze:
            ends = [e for i, (_, _, _, e) in enumerate(self.script) if i in sent and e >= start_abs]
            done = min(done, max(ends, default=start_abs) - start_abs)
        await ws.send(json.dumps({"tokens": tokens, "final_audio_proc_ms": done, "total_audio_proc_ms": received - start_abs}))
        return done
