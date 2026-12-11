# ########################
# # VOICE CHATBOT TESTS ####
# ########################
"""Shared fakes + fixtures for the voice chatbot test suite.

The voice pipeline is tested end-to-end through FastAPI's TestClient with
FAKE provider WebSockets (no network, no API keys): the production code paths
(voice_ws.voice_endpoint, stt_murf's relay/hold logic, tts_fish's msgpack
framing) run against fakes the test drives deterministically from the test
thread. main.py's LLM streaming is tested in test_llm_stream.py with stubbed
heavy imports (faiss / sentence_transformers / PyPDF2).
"""
import asyncio
import collections
import sys
import time
from pathlib import Path

import pytest

# chatbot/ on sys.path so tests can import voice_ws, stt_murf, tts_fish, main
CHATBOT_DIR = Path(__file__).resolve().parent.parent
if str(CHATBOT_DIR) not in sys.path:
    sys.path.insert(0, str(CHATBOT_DIR))

import websockets  # noqa: E402


class FakeProviderWS:
    """Fake provider-side WebSocket (murf/whisper/kokoro/fish stand-in).

    - `sent` records everything the backend sent (str for JSON, bytes for
      audio/control payloads).
    - push(item) queues a provider->backend message; MUST run on the portal's
      event loop (use harness.push/close_provider, which hop threads safely).
    - recv()/async-iteration raise websockets.ConnectionClosed once closed,
      matching the real library, so cancellation/teardown paths behave the
      same as with a real provider socket.
    """

    def __init__(self, name=""):
        self.name = name
        self.incoming = collections.deque()
        self.sent = []
        self.closed = False
        self.close_code = None
        self._wake = None  # current waiter event (created inside the loop)

    # ---- test-side helpers (must run on the portal loop) ----
    def _push(self, item):
        self.incoming.append(item)
        if self._wake is not None:
            self._wake.set()

    def close_nowait(self, code=1000):
        self.closed = True
        self.close_code = code
        if self._wake is not None:
            self._wake.set()

    # ---- websockets-client-compatible surface ----
    async def send(self, data):
        if self.closed:
            raise websockets.exceptions.ConnectionClosed(None, None)
        self.sent.append(data)

    async def _wait_msg(self):
        while True:
            if self.incoming:
                return self.incoming.popleft()
            if self.closed:
                raise websockets.exceptions.ConnectionClosed(None, None)
            self._wake = asyncio.Event()
            try:
                await self._wake.wait()
            finally:
                self._wake = None

    async def recv(self):
        return await self._wait_msg()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await self._wait_msg()

    async def close(self, code=1000):
        self.close_nowait(code)


def wait_until(pred, timeout=3.0, step=0.02, msg=""):
    """Poll `pred` from the test thread until it is truthy (portal runs async
    work concurrently) or the deadline passes."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(step)
    raise AssertionError(f"condition not met within {timeout}s: {msg or pred}")


class SessionHarness:
    """Fakes for STT + TTS, a controllable answer provider, and thread-safe
    helpers to drive the portal loop. A NEW fake is created per provider
    connect (voice_ws opens a fresh TTS socket per answer, and the
    concurrent-sessions test opens two STT sessions)."""

    def __init__(self, monkeypatch, stt="murf", tts="fish"):
        import voice_ws

        self.voice_ws = voice_ws
        self.stt_kind = stt
        self.tts_kind = tts
        self.stt_conns = []   # one FakeProviderWS per STT connect
        self.tts_conns = []   # one FakeProviderWS per TTS connect
        self.loop = None      # portal loop, captured on first provider connect
        self.provider_calls = []            # user_text seen by the answer provider
        self.provider_mode = "instant"      # "instant" | "hang" (stuck LLM)
        self.answer_text = "He is a Python developer. He builds voice AI. Want details?"
        self.greeting_text = "Hey there! I am his assistant. Ask me anything."

        captured = self

        async def fake_stt_connect(**kwargs):
            captured.loop = asyncio.get_running_loop()
            ws = FakeProviderWS(f"stt{len(captured.stt_conns)}")
            captured.stt_conns.append(ws)
            return ws

        async def fake_tts_connect():
            ws = FakeProviderWS(f"tts{len(captured.tts_conns)}")
            captured.tts_conns.append(ws)
            return ws

        monkeypatch.setattr(voice_ws, "STT_PROVIDER", stt)
        monkeypatch.setattr(voice_ws, "TTS_PROVIDER", tts)
        if stt == "murf":
            monkeypatch.setattr(voice_ws, "open_murf_stt", fake_stt_connect)
        else:  # whisper: patched at the websockets module level
            monkeypatch.setattr(
                voice_ws.websockets, "connect", lambda url, **kw: fake_stt_connect()
            )
        if tts == "fish":
            monkeypatch.setattr(voice_ws, "open_fish_tts", fake_tts_connect)
        else:
            monkeypatch.setattr(voice_ws, "_open_kokoro", fake_tts_connect)

        # session-protection defaults would block TestClient connections
        monkeypatch.setattr(voice_ws, "WS_ORIGIN_CHECK", False)
        monkeypatch.setattr(voice_ws, "WS_MAX_CONCURRENT_SESSIONS", 50)
        monkeypatch.setattr(voice_ws, "WS_CONNECT_RATE_PER_MIN", 10000)
        monkeypatch.setattr(voice_ws, "WS_MAX_SESSION_SECONDS", 3600)

        async def answer_stream(user_text, timings):
            captured.provider_calls.append(user_text)
            if timings is not None:
                timings.update(rag=0.01, llm=0.02, llm_ttft=0.005)
            if user_text == voice_ws.GREETING_PROMPT:
                text = captured.greeting_text
            else:
                text = captured.answer_text
            if captured.provider_mode == "hang":
                await asyncio.sleep(3600)  # simulate a stuck LLM
            yield text

        def answer_sync(user_text, timings=None):
            captured.provider_calls.append(user_text)
            if timings is not None:
                timings.update(rag=0.01, llm=0.02)
            return (
                captured.greeting_text
                if user_text == voice_ws.GREETING_PROMPT
                else captured.answer_text
            )

        voice_ws.set_answer_provider(answer_sync)
        voice_ws.set_answer_stream_provider(answer_stream)

    # ---- fakes ----
    @property
    def stt(self):
        return self.stt_conns[-1]

    @property
    def tts(self):
        return self.tts_conns[-1]

    # ---- cross-thread helpers ----
    def push(self, fake, item):
        """Queue a provider->backend message from the test thread."""
        assert self.loop is not None, "session not started yet"
        self.loop.call_soon_threadsafe(fake._push, item)

    def close_provider(self, fake, code=1000):
        assert self.loop is not None, "session not started yet"
        self.loop.call_soon_threadsafe(fake.close_nowait, code)

    def send_audio(self, fake=None, seconds=0.5):
        """Push Fish/Kokoro audio into the TTS fake; returns the PCM bytes."""
        import msgpack

        fake = fake or self.tts
        pcm = b"\x00\x00" * int(24000 * seconds)
        if self.tts_kind == "fish":
            self.push(fake, msgpack.packb({"event": "audio", "audio": pcm}))
        else:  # kokoro sends raw PCM bytes
            self.push(fake, pcm)
        return pcm

    def finish_tts(self, fake=None):
        fake = fake or self.tts
        if self.tts_kind == "fish":
            import msgpack

            self.push(fake, msgpack.packb({"event": "finish", "reason": "stop"}))
        else:
            self.push(fake, b'{"type": "complete"}')


@pytest.fixture()
def voice_ws_module():
    import voice_ws

    yield voice_ws
    # restore registered providers so tests don't leak into each other
    voice_ws.set_answer_provider(None)
    voice_ws.set_answer_stream_provider(None)


@pytest.fixture()
def harness(monkeypatch, voice_ws_module):
    """Production-shaped session: Murf STT + Fish TTS."""
    return SessionHarness(monkeypatch, stt="murf", tts="fish")


@pytest.fixture()
def whisper_harness(monkeypatch, voice_ws_module):
    """Alternative session: self-hosted Whisper STT + Kokoro TTS."""
    return SessionHarness(monkeypatch, stt="whisper", tts="kokoro")
