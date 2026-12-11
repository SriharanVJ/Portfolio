# ##########################
# # VOICE CHATBOT WEBSOCKET ##
# ##########################
"""
Voice WebSocket orchestrator.

Browser ──WS /ws/voice──► this backend ──WS──► STT  (Murf cloud OR self-hosted Whisper)
                                   └───WS──► TTS (Fish cloud OR self-hosted Kokoro, 24 kHz PCM16)

STT_PROVIDER env picks the STT service: "whisper" (local /stream/asr, handled
below) or "murf" (cloud, handled in stt_murf.py — see that module for details).
TTS_PROVIDER env picks the TTS service: "kokoro" (local /stream/tts, handled
below) or "fish" (cloud, handled in tts_fish.py — see that module for details).

Flow: mic audio is relayed to the STT provider; a finished turn goes through
RAG + LLM STREAMING (the answer provider yields chunks) → a sentence buffer
sends complete sentences to TTS as they arrive → TTS audio streams back and is
relayed to the browser. Time-to-first-audio is no longer bound to the whole
answer being generated.

Playback lifecycle (distinct states — they were conflated before, which broke
the Murf echo guard during the playback tail):
  tts_generating   True from TTS connect until synthesis output ends.
  playback_active  True from the FIRST audio chunk sent to the browser until
                   the browser reports `playback_done` (real end of playback)
                   or a barge-in. The Murf echo guard keys off THIS.
  answer_active    True from spawn_answer until the turn ends normally.
A cancelled turn cannot poison a newer one: every stage re-checks the
generation counter, and `playback_done` frames carry the generation they
belong to (stale ones are dropped).

Barge-in: once TTS audio starts flowing we send `tts_start` to Whisper (it
enables barge-in detection); when the user interrupts, Whisper emits
`interruption`, we cancel the in-flight answer task, and forward the event so
the browser stops playback. The cancelled task closes its TTS connection,
which aborts synthesis server-side. Murf has no barge-in API — the browser
(Silero VAD + RMS) and the Murf echo-guard relay detect interruptions.

Each answer gets its OWN TTS connection: reusing one connection after a
barge-in would replay stale queued audio and drop the next answer's text
(Kokoro's `clear` only empties its pending-text buffer).
"""
import asyncio
import json
import os
import time
import urllib.parse
import uuid
from collections import deque

from dotenv import load_dotenv
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
import websockets

# .env must be loaded BEFORE importing stt_murf (it reads MURF_* env vars)
load_dotenv()

from stt_murf import (
    open_murf_stt,
    make_murf_relay,
    extend_turn_hold,
    cancel_pending_turn,
    DUPLICATE_TURN_WINDOW,
)
from tts_fish import open_fish_tts, send_fish_sentence, finish_fish_input, parse_fish_message

# STT provider: "whisper" (self-hosted) or "murf" (cloud) — decided in .env only
STT_PROVIDER = os.getenv("STT_PROVIDER", "whisper").strip().lower()
# TTS provider: "kokoro" (self-hosted) or "fish" (cloud) — decided in .env only
TTS_PROVIDER = os.getenv("TTS_PROVIDER", "kokoro").strip().lower()

WHISPER_WS_URL = os.getenv("WHISPER_WS_URL", "ws://localhost:8006/stream/asr")
KOKORO_WS_URL = os.getenv("KOKORO_WS_URL", "ws://localhost:8001/stream/tts")
# Whisper turn tuning (was hard-coded; 2000 ms made rapid back-and-forth feel
# laggy — 800-1200 ms is the sweet spot for conversational turns. Env-tunable
# so the self-hosted path can be retuned without a code change.)
WHISPER_TURN_SILENCE_MS = os.getenv("WHISPER_TURN_SILENCE_MS", "1000")

# TTS streaming knobs
TTS_IDLE_TIMEOUT_SECONDS = float(os.getenv("TTS_IDLE_TIMEOUT_SECONDS", "15"))
TTS_SENTENCE_MAX_CHARS = int(os.getenv("TTS_SENTENCE_MAX_CHARS", "240"))

# ---- Session protection (public endpoint on the portfolio) ----
WS_MAX_CONCURRENT_SESSIONS = int(os.getenv("WS_MAX_CONCURRENT_SESSIONS", "8"))
WS_CONNECT_RATE_PER_MIN = int(os.getenv("WS_CONNECT_RATE_PER_MIN", "12"))
WS_MAX_SESSION_SECONDS = int(os.getenv("WS_MAX_SESSION_SECONDS", "600"))
# 16 kHz PCM16 mono uplink is ~32 KB/s — 40 MB ≈ 20 minutes of continuous speech
WS_MAX_AUDIO_MB = float(os.getenv("WS_MAX_AUDIO_MB", "40"))
# Origin allow-list for the browser WebSocket (CORS does not apply to WS).
WS_ORIGIN_CHECK = os.getenv("WS_ORIGIN_CHECK", "on").strip().lower() not in ("off", "0", "false")
WS_ALLOWED_ORIGINS = [
    o.strip() for o in os.getenv("WS_ALLOWED_ORIGINS", "").split(",") if o.strip()
] or [
    "http://localhost:8080",
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:3000",
    "http://54.79.126.219:5173",
    "http://54.79.126.219:3000",
    "https://portfolio-gray-xi-48.vercel.app",
    "https://sriharan.vercel.app",
]

# Kokoro voice settings (bm_daniel lives in the "b" lang pipeline)
KOKORO_VOICE = os.getenv("KOKORO_VOICE", "bm_daniel")
KOKORO_LANG_CODE = os.getenv("KOKORO_LANG_CODE", "b")
KOKORO_SPEED = os.getenv("KOKORO_SPEED", "1.0")

router = APIRouter()

# First "turn" of every session: generate_answer (main.py) recognizes this
# sentinel and returns the fixed greeting instead of calling RAG+LLM.
# Must stay in sync with GREETING_PROMPT in main.py.
GREETING_PROMPT = "__greeting__"

# Registered by main.py via set_answer_provider(generate_answer) to avoid a
# circular import. The stream provider (generate_answer_stream) is optional —
# when absent (an app registers only a sync provider) we fall back to
# asyncio.to_thread, which keeps working but cannot be cancelled mid-stream.
_answer_provider = None
_answer_stream_provider = None


def set_answer_provider(fn):
    global _answer_provider
    _answer_provider = fn


def set_answer_stream_provider(fn):
    global _answer_stream_provider
    _answer_stream_provider = fn


# ---- Session admission bookkeeping (single process; per-IP, in-memory) ----
_active_sessions: set = set()
_connect_times: dict = {}


def _admission_check(browser_ws: WebSocket):
    """Returns a rejection reason, or None if the session may start.
    Origin validation + per-IP connection rate + global session cap."""
    if WS_ORIGIN_CHECK:
        origin = browser_ws.headers.get("origin")
        if not origin:
            return "Missing Origin header"
        if origin not in WS_ALLOWED_ORIGINS:
            return "Origin not allowed"
    host = browser_ws.client.host if browser_ws.client else "?"
    now = time.monotonic()
    recent = _connect_times.setdefault(host, deque())
    while recent and now - recent[0] > 60:
        recent.popleft()
    if len(recent) >= WS_CONNECT_RATE_PER_MIN:
        return "Too many connections from your network, please wait a minute"
    if len(_active_sessions) >= WS_MAX_CONCURRENT_SESSIONS:
        return "Assistant is busy right now, please try again shortly"
    recent.append(now)
    return None


def _with_query(url: str, params: dict) -> str:
    """Append query params to a WS URL, preserving any existing ones."""
    joiner = "&" if "?" in url else "?"
    return url + joiner + urllib.parse.urlencode(params)


async def _safe_send_json(ws: WebSocket, payload: dict):
    try:
        await ws.send_json(payload)
    except Exception:
        pass


async def _safe_ws_send(conn, data):
    try:
        await conn.send(data)
    except Exception:
        pass


async def _safe_ws_close(conn):
    try:
        await conn.close()
    except Exception:
        pass


async def _open_kokoro() -> websockets.WebSocketClientProtocol:
    """Open a fresh Kokoro TTS connection and complete its ready handshake."""
    tts_ws = await websockets.connect(
        _with_query(KOKORO_WS_URL, {
            "speed": KOKORO_SPEED,
            "voice": KOKORO_VOICE,
            "lang_code": KOKORO_LANG_CODE,
        }),
        max_size=None,
        open_timeout=15,
    )
    try:
        raw = await asyncio.wait_for(tts_ws.recv(), timeout=10)
        ready = json.loads(raw) if isinstance(raw, str) else {}
        if ready.get("type") != "ready":
            raise RuntimeError("TTS handshake failed")
    except Exception:
        await _safe_ws_close(tts_ws)
        raise
    return tts_ws


# ---------------- Sentence buffering (LLM stream -> TTS) ----------------
# Splits streaming LLM output into complete sentences so TTS can start on the
# first sentence instead of waiting for the whole answer. Punctuation that
# usually does NOT end a sentence (abbreviations, initials, decimals, domain
# names) is protected — a wrong split costs a robotic pause, so be careful.
_PUNCT = ".!?"
_ABBREVIATIONS = {
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "vs", "etc", "approx",
    "inc", "ltd", "co", "corp", "dept", "est", "no", "nos", "fig", "figs",
    "e.g", "i.e", "cf", "al", "ca", "c", "u", "p.s", "rev", "hon", "gen",
}


def split_sentence(buf: str):
    """Return (sentence, remainder) when buf starts with a complete sentence,
    else (None, buf). A boundary is punctuation followed by whitespace; the
    final partial sentence is flushed by flush_sentence() at stream end."""
    for i, ch in enumerate(buf):
        if ch == "\n":
            return buf[:i].strip(), buf[i + 1:].lstrip()
        if ch not in _PUNCT:
            continue
        nxt = buf[i + 1] if i + 1 < len(buf) else ""
        if nxt and not nxt.isspace():
            # no whitespace after the punctuation — e.g. "3.5", "example.com",
            # the first dot of "..." — never a boundary
            continue
        if ch == ".":
            # decimal like "3.5" (needs digit on both sides)
            if i > 0 and buf[i - 1].isdigit() and nxt.isdigit():
                continue
            # single-letter initials like "J. Doe"
            if i > 0 and buf[i - 1].isalpha():
                j = i - 1
                while j >= 0 and (buf[j].isalpha() or buf[j] in "'-"):
                    j -= 1
                word = buf[j + 1:i]
                if len(word) == 1 and word.isupper():
                    continue
            # abbreviations like "Dr." / "e.g."
            j = i - 1
            while j >= 0 and (buf[j].isalpha() or buf[j] in "'."):
                j -= 1
            word = buf[j + 1:i].lower()
            if word in _ABBREVIATIONS:
                continue
        if i + 1 < len(buf):
            return buf[:i + 1].strip(), buf[i + 1:].lstrip()
        break
    return None, buf


def force_flush(buf: str):
    """Safety valve: a pathological run-on (no sentence boundary for a long
    while) flushes at the nearest word boundary so TTS still starts."""
    if len(buf) <= TTS_SENTENCE_MAX_CHARS:
        return None, buf
    cut = buf.rfind(" ", 0, TTS_SENTENCE_MAX_CHARS)
    if cut <= 0:
        # no space yet (mid-token): extend to the next space rather than
        # splitting a word; if there is none at all, keep waiting
        cut = buf.find(" ", TTS_SENTENCE_MAX_CHARS)
        if cut <= 0:
            return None, buf
    return buf[:cut].strip(), buf[cut:].lstrip()


@router.websocket("/ws/voice")
async def voice_endpoint(browser_ws: WebSocket):
    # ---- Admission: origin + rate limit + session cap (before accepting) ----
    reason = _admission_check(browser_ws)
    if reason is not None:
        await browser_ws.close(code=1008)
        print(f"[VOICE] connection rejected: {reason}")
        return

    await browser_ws.accept()
    sid = uuid.uuid4().hex[:8]
    _active_sessions.add(sid)
    session_started = time.monotonic()
    watchdog_task = None

    if _answer_provider is None:
        await _safe_send_json(browser_ws, {"type": "error", "message": "Answer provider not registered"})
        await browser_ws.close()
        _active_sessions.discard(sid)
        return

    stt_ws = None  # the active STT connection — Murf or Whisper, per STT_PROVIDER
    answer_task = None
    # Generation counter: bumped on every interruption / new answer so stale
    # LLM/TTS work is discarded instead of being spoken after a barge-in.
    # Lifecycle states (see module docstring): tts_generating covers synthesis,
    # playback_active covers "browser has (or is about to hear) audio" — the
    # Murf echo guard uses playback_active, NOT tts_generating, because
    # synthesis finishing does not mean the browser finished playing.
    # ignore_finals_until is a short grace window after a barge-in during
    # which finals from pre-interrupt audio are dropped.
    # turn_timer/held_texts belong to stt_murf's end-of-turn hold (Murf path
    # only; Whisper turns use segment buffering below).
    state = {
        "gen": 0,
        "tts_generating": False,
        "playback_active": False,
        "answer_active": False,
        "audio_gen": -1,          # gen whose audio the browser is playing
        "answer": "",             # text spoken so far (echo guard reference)
        "ignore_finals_until": 0.0,
        "turn_timer": None,
        "held_texts": [],
        "last_spawned_turn": ("", 0.0),
        # Latency bookkeeping (read by run_answer for the [TIMING] log line):
        # turn_no numbers each answer of the session; stt_final_s/hold_s are
        # recorded by stt_murf while the user was speaking (None = no STT data,
        # e.g. the opening greeting); cancel_requested_at is set by
        # trigger_barge_in so run_answer can log real cancellation latency
        "turn_no": 0,
        "stt_final_s": None,
        "stt_hold_s": None,
        "cancel_requested_at": None,
    }

    try:
        # ---- Connect to the STT service ----
        try:
            if STT_PROVIDER == "murf":
                stt_ws = await open_murf_stt()
            else:
                stt_ws = await websockets.connect(
                    _with_query(WHISPER_WS_URL, {
                        "use_vad": "true",
                        "vad_threshold": "0.5",
                        "buffer_duration_ms": "1500",
                        "turn_silence_ms": WHISPER_TURN_SILENCE_MS,
                        "turn_threshold": "0.70",
                        "max_turn_duration_ms": "10000",
                        "enable_speech_start": "true",
                        "enable_partial": "true",
                    }),
                    max_size=None,
                    open_timeout=15,
                )
            print(f"[VOICE] sess {sid} STT provider: {STT_PROVIDER}, TTS provider: {TTS_PROVIDER}")
        except Exception as e:
            print(f"[VOICE] STT connect failed: {type(e).__name__}: {e}")
            await _safe_send_json(browser_ws, {
                "type": "error",
                "message": "Speech-to-text service is unreachable. Please try again later.",
            })
            await browser_ws.close()
            return

        # Murf sends nothing on connect; Whisper sends `ready` from its event
        # stream below. The browser needs `ready` either way to start listening.
        if STT_PROVIDER == "murf":
            await _safe_send_json(browser_ws, {"type": "ready"})

        # ---- Session duration watchdog ----
        async def _time_limit():
            await asyncio.sleep(WS_MAX_SESSION_SECONDS)
            print(f"[VOICE] sess {sid} time limit ({WS_MAX_SESSION_SECONDS}s) reached, closing")
            await _safe_send_json(browser_ws, {
                "type": "error",
                "message": "Session time limit reached — please reopen the assistant.",
            })
            try:
                await browser_ws.close()
            except Exception:
                pass

        watchdog_task = asyncio.ensure_future(_time_limit())

        # ---- Answer a finished user turn: LLM streaming → sentences → TTS ----
        async def run_answer(user_text: str, turn_no: int):
            nonlocal answer_task
            my_gen = state["gen"]
            tts_ws = None
            tts_start_sent = False
            first_audio_s = None
            t_first_audio = None
            audio_bytes_total = 0
            producer_task = None
            relay_task = None
            tts_ready = asyncio.Event()
            # Stage stopwatch: everything the user waits for between the server
            # deciding the turn is over and the first word of audio reaching them.
            t_turn = time.perf_counter()
            stage = "answer"
            timings: dict = {}  # filled by the provider: rag / llm_ttft / llm
            # The Murf echo guard compares incoming transcripts against the
            # text actually spoken this turn — start from a clean slate so a
            # previous turn's words can never mask (or trigger) a barge-in
            state["answer"] = ""
            # STT-side numbers recorded by stt_murf while this turn was spoken:
            # stt_final_s = Murf's endpointing (last partial -> final), hold_s =
            # how long the end-of-turn hold sat waiting for a continuation
            stt_final_s = state.get("stt_final_s")
            hold_s = state.get("stt_hold_s")
            q = "greeting" if user_text == GREETING_PROMPT else f"'{user_text[:50]}'"

            def _fmt(v):
                return f"{v:.2f}s" if isinstance(v, (int, float)) else "-"

            def print_first_voice():
                e2e = time.perf_counter() - t_turn
                print(
                    f"[TIMING] sess {sid} turn #{turn_no} {q}: voice in {e2e:.2f}s = "
                    f"rag {_fmt(timings.get('rag'))}, llm {_fmt(timings.get('llm'))} "
                    f"(ttft {_fmt(timings.get('llm_ttft'))}), "
                    f"tts_conn {_fmt(tts_conn_s)}, tts_first {_fmt(first_audio_s)} "
                    f"(stt {_fmt(stt_final_s)}, hold {_fmt(hold_s)} before this)",
                    flush=True,
                )

            print(f"[VOICE] sess {sid} turn #{turn_no}: {q}", flush=True)

            async def connect_tts():
                t_conn = time.perf_counter()
                if TTS_PROVIDER == "fish":
                    ws = await open_fish_tts()
                else:
                    ws = await _open_kokoro()
                return ws, time.perf_counter() - t_conn

            async def _send_sentence(ws, sentence: str):
                """Push one complete sentence; order is guaranteed by the
                producer. Fish gets text+flush, Kokoro just text."""
                if TTS_PROVIDER == "fish":
                    await send_fish_sentence(ws, sentence)
                else:
                    await ws.send(json.dumps({"type": "text", "content": sentence}))

            async def _finish_input(ws):
                if TTS_PROVIDER == "fish":
                    await finish_fish_input(ws)
                else:
                    await ws.send(json.dumps({"type": "done"}))

            # ---- Producer: LLM stream -> sentence buffer -> TTS text ----
            async def produce():
                nonlocal tts_ws, stage
                buf = ""
                connected = False
                if _answer_stream_provider is not None:
                    stream = _answer_stream_provider(user_text, timings)
                else:
                    # Fallback: sync provider (cannot be cancelled mid-call —
                    # the to_thread thread runs to completion; the generation
                    # counter still discards its result if stale).
                    async def _sync_stream():
                        answer = await asyncio.to_thread(_answer_provider, user_text, timings)
                        yield answer
                    stream = _sync_stream()

                async for chunk in stream:
                    if state["gen"] != my_gen:
                        return
                    buf += chunk
                    while True:
                        sentence, rest = split_sentence(buf)
                        if sentence is None:
                            sentence, rest = force_flush(buf)
                            if sentence is None:
                                break
                        buf = rest
                        # Record what is being spoken: the Murf echo guard
                        # needs the running transcript to tell echo from user
                        state["answer"] += sentence + " "
                        if not connected:
                            stage = "tts connect"
                            await tts_ready.wait()
                            if state["gen"] != my_gen:
                                return
                            connected = True
                        await _send_sentence(tts_ws, sentence)
                if state["gen"] != my_gen:
                    return
                rest = buf.strip()
                if rest:
                    if not connected:
                        await tts_ready.wait()
                        if state["gen"] != my_gen:
                            return
                    state["answer"] += rest + " "
                    await _send_sentence(tts_ws, rest)
                if state["gen"] != my_gen:
                    return
                if tts_ws is None:
                    # LLM produced nothing: fail the turn now instead of
                    # hanging until the TTS idle timeout
                    raise RuntimeError("LLM returned an empty answer")
                await _finish_input(tts_ws)

            # ---- Consumer: relay TTS audio to the browser ----
            async def relay_audio():
                nonlocal first_audio_s, t_first_audio, audio_bytes_total, stage
                speaking_sent = False
                while True:
                    if state["gen"] != my_gen:
                        return
                    try:
                        message = await asyncio.wait_for(
                            tts_ws.recv(), timeout=TTS_IDLE_TIMEOUT_SECONDS
                        )
                    except asyncio.TimeoutError:
                        raise RuntimeError(
                            f"TTS stream stalled (no message for {TTS_IDLE_TIMEOUT_SECONDS:.0f}s)"
                        )
                    except websockets.ConnectionClosed:
                        if not speaking_sent:
                            raise RuntimeError("TTS connection closed before any audio arrived")
                        print(f"[VOICE] sess {sid} turn #{turn_no}: TTS closed mid-stream (turn truncated)")
                        return
                    if TTS_PROVIDER == "fish":
                        etype, payload = parse_fish_message(message)
                        if etype == "audio" and payload:
                            if not speaking_sent:
                                speaking_sent = True
                                await _safe_send_json(browser_ws, {"type": "speaking", "gen": my_gen})
                                first_audio_s = time.perf_counter() - t_text_sent
                                t_first_audio = time.perf_counter()
                                # First audio chunk SENT -> the browser is about
                                # to hear the bot (barge-in window open until
                                # playback_done / barge-in)
                                state["playback_active"] = True
                                state["audio_gen"] = my_gen
                                print_first_voice()
                            if state["gen"] != my_gen:
                                return
                            audio_bytes_total += len(payload)
                            await browser_ws.send_bytes(payload)
                        elif etype == "finish":
                            if payload and payload != "stop":
                                print(f"[VOICE][FISH] finish reason: {payload}")
                            return
                    elif isinstance(message, bytes):
                        if not speaking_sent:
                            speaking_sent = True
                            await _safe_send_json(browser_ws, {"type": "speaking", "gen": my_gen})
                            first_audio_s = time.perf_counter() - t_text_sent
                            t_first_audio = time.perf_counter()
                            state["playback_active"] = True
                            state["audio_gen"] = my_gen
                            print_first_voice()
                        if state["gen"] != my_gen:
                            return
                        audio_bytes_total += len(message)
                        await browser_ws.send_bytes(message)
                    else:
                        msg = json.loads(message)
                        if msg.get("type") == "complete":
                            return

            try:
                # RAG + LLM start immediately; TTS connects in parallel so the
                # socket handshake hides inside the first-token wait
                tts_conn_task = asyncio.ensure_future(connect_tts())
                producer_task = asyncio.ensure_future(produce())
                t_text_sent = time.perf_counter()

                stage = "tts connect"
                try:
                    tts_ws, tts_conn_s = await asyncio.wait_for(tts_conn_task, timeout=20)
                except asyncio.TimeoutError:
                    raise RuntimeError("TTS service connection timed out")
                except Exception as e:
                    await _safe_send_json(browser_ws, {
                        "type": "error",
                        "message": "Text-to-speech service is unreachable. Please try again later.",
                    })
                    print(f"[VOICE] TTS connect failed: {type(e).__name__}: {e}")
                    producer_task.cancel()
                    return

                # TTS synthesis starts now
                state["tts_generating"] = True
                tts_ready.set()
                # Arm Whisper barge-in detection BEFORE the first text goes out
                # (Murf needs no arming — its relay watches for barge-ins itself)
                if STT_PROVIDER == "whisper":
                    await _safe_ws_send(stt_ws, json.dumps({"type": "tts_start"}))
                    tts_start_sent = True

                relay_task = asyncio.ensure_future(relay_audio())

                # Wait for the turn to finish: producer first (then keep
                # relaying audio), or relay first (provider finished/failed)
                done, pending = await asyncio.wait(
                    {producer_task, relay_task}, return_when=asyncio.FIRST_COMPLETED
                )
                if producer_task in done:
                    if not producer_task.cancelled() and producer_task.exception() is not None:
                        relay_task.cancel()
                        await asyncio.gather(relay_task, return_exceptions=True)
                        raise producer_task.exception()
                    # Input stream done; audio may still be streaming — the
                    # relay ends on Fish `finish` / Kokoro `complete`
                    await relay_task
                else:
                    # Relay ended first: finish/complete, provider failure or
                    # a stalled TTS stream. Stop feeding the provider.
                    producer_task.cancel()
                    await asyncio.gather(producer_task, return_exceptions=True)
                    if not relay_task.cancelled() and relay_task.exception() is not None:
                        raise relay_task.exception()

                if state["gen"] != my_gen:
                    print(f"[VOICE] sess {sid} turn #{turn_no}: stale after stream, dropping tail")
                    return

                if first_audio_s is not None:
                    stream_s = time.perf_counter() - t_first_audio
                    speech_s = audio_bytes_total / (2 * 24000)  # 16-bit mono PCM bytes -> seconds
                    print(
                        f"[TIMING] sess {sid} turn #{turn_no} audio done: {stream_s:.2f}s streaming, "
                        f"{speech_s:.1f}s of speech",
                        flush=True,
                    )
                else:
                    raise RuntimeError("TTS produced no audio for this turn")

                # NOTE: no speaking_done here — synthesis ended, but the
                # browser may still be playing queued audio for seconds. The
                # browser sends `playback_done` when playback truly ends, and
                # that is what closes the barge-in window (playback_active).
            except asyncio.CancelledError:
                # Barge-in (or newer turn): abort synthesis server-side.
                # Fish has no cancel event — closing the socket stops it;
                # Kokoro needs `clear` to drop its pending-text buffer.
                t_cancel = state.get("cancel_requested_at")
                extra = ""
                if t_cancel is not None:
                    extra = f", cancel->ack {1000 * (time.perf_counter() - t_cancel):.0f}ms"
                print(
                    f"[TIMING] sess {sid} turn #{turn_no} cancelled after "
                    f"{time.perf_counter() - t_turn:.2f}s (during {stage}){extra}",
                    flush=True,
                )
                for t in (producer_task, relay_task):
                    if t is not None and not t.done():
                        t.cancel()
                await asyncio.gather(
                    *(t for t in (producer_task, relay_task) if t is not None),
                    return_exceptions=True,
                )
                if tts_ws is not None:
                    if TTS_PROVIDER != "fish":
                        await _safe_ws_send(tts_ws, json.dumps({"type": "clear"}))
                    await _safe_ws_close(tts_ws)
                    tts_ws = None
                if tts_start_sent and STT_PROVIDER == "whisper" and stt_ws is not None:
                    # Disarm Whisper: this generation never spoke / was cut
                    await _safe_ws_send(stt_ws, json.dumps({"type": "tts_end"}))
                raise
            except Exception as e:
                stage_now = stage
                print(f"[VOICE] sess {sid} turn #{turn_no} failed during {stage_now}: {type(e).__name__}: {e}")
                if state["gen"] == my_gen:
                    # Sanitized message: provider internals stay in the logs
                    await _safe_send_json(browser_ws, {
                        "type": "error",
                        "message": "Something went wrong while generating the answer. Please try again.",
                    })
                    if first_audio_s is None:
                        # TTS failed before its first audio chunk: the browser
                        # never heard anything — close the whole turn cleanly
                        state["playback_active"] = False
                        state["answer"] = ""
                        state["answer_active"] = False
                        if tts_start_sent and STT_PROVIDER == "whisper" and stt_ws is not None:
                            await _safe_ws_send(stt_ws, json.dumps({"type": "tts_end"}))
                    # else: audio was already flowing — leave playback_active
                    # alone so the echo guard protects the partial playback tail
                    # until the browser's playback_done arrives.
            finally:
                # Synthesis ended — but the barge-in window (playback_active)
                # stays open until the browser reports playback_done.
                state["tts_generating"] = False
                if tts_ws is not None:
                    await _safe_ws_close(tts_ws)

        def _log_answer_failure(task):
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                print(f"[VOICE] sess {sid} answer task crashed: {type(exc).__name__}: {exc}")

        def spawn_answer(user_text: str):
            nonlocal answer_task
            # Same question right after the last answer = Murf re-delivery /
            # duplicated turn_end, not a new request
            last_text, last_at = state.get("last_spawned_turn") or ("", 0.0)
            now = time.monotonic()
            if user_text == last_text and now - last_at < DUPLICATE_TURN_WINDOW:
                print(f"[VOICE] sess {sid} duplicate spawn dropped: '{user_text[:50]}'")
                return
            if answer_task is not None and not answer_task.done():
                answer_task.cancel()
            state["gen"] += 1
            state["turn_no"] += 1
            state["answer_active"] = True
            state["last_spawned_turn"] = (user_text, now)
            asyncio.ensure_future(_safe_send_json(browser_ws, {"type": "thinking"}))
            answer_task = asyncio.ensure_future(run_answer(user_text, state["turn_no"]))
            answer_task.add_done_callback(_log_answer_failure)

        # Shared by the browser's client-side VAD interrupt, Whisper's
        # `interruption` event and Murf's speech-during-TTS detection: stop the
        # in-flight answer and tell the browser to cut playback
        def trigger_barge_in():
            nonlocal answer_task
            print(f"[VOICE] sess {sid} barge-in triggered")
            state["gen"] += 1
            state["tts_generating"] = False
            state["playback_active"] = False
            state["answer_active"] = False
            state["answer"] = ""
            state["cancel_requested_at"] = time.perf_counter()
            # Transcripts still in flight from before the cut are echo-tinged
            # audio the user talked over — give Murf ~1s to flush them, then
            # fresh finals carry the actual barge-in question again
            state["ignore_finals_until"] = time.monotonic() + 1.0
            cancel_pending_turn(state)
            if answer_task is not None and not answer_task.done():
                answer_task.cancel()
            asyncio.ensure_future(_safe_send_json(browser_ws, {"type": "interruption"}))

        # ---- Whisper → browser (STT events + interruption handling) ----
        async def whisper_to_browser():
            user_text_buffer = ""

            async for message in stt_ws:
                if not isinstance(message, str):
                    continue
                try:
                    event = json.loads(message)
                except json.JSONDecodeError:
                    continue

                etype = event.get("type")

                if etype == "partial":
                    await _safe_send_json(browser_ws, {"type": "partial", "text": event.get("text", "")})

                elif etype == "segment_completed":
                    text = (event.get("text") or "").strip()
                    if text:
                        user_text_buffer = f"{user_text_buffer} {text}".strip()

                elif etype == "turn_end":
                    # turn_end carries no text; the transcript accumulated from segments is the question
                    if user_text_buffer:
                        spawn_answer(user_text_buffer)
                        user_text_buffer = ""

                elif etype == "speech_start":
                    await _safe_send_json(browser_ws, {"type": "speech_start"})

                elif etype == "interruption":
                    trigger_barge_in()
                    # TTS playback ended -> tell Whisper to disable barge-in mode
                    await _safe_ws_send(stt_ws, json.dumps({"type": "tts_end"}))
                    user_text_buffer = ""

                elif etype == "ready":
                    await _safe_send_json(browser_ws, {"type": "ready"})

                # ping / status / complete / interrupt_ack: nothing to do

        # ---- browser → STT (mic audio + control messages) ----
        async def browser_to_stt():
            audio_bytes = 0
            max_audio_bytes = int(WS_MAX_AUDIO_MB * 1_000_000)
            while True:
                try:
                    msg = await browser_ws.receive()
                except (WebSocketDisconnect, RuntimeError):
                    return
                if msg.get("type") == "websocket.disconnect":
                    return
                if "bytes" in msg and msg["bytes"] is not None:
                    audio_bytes += len(msg["bytes"])
                    if audio_bytes > max_audio_bytes:
                        print(f"[VOICE] sess {sid} audio limit ({WS_MAX_AUDIO_MB} MB) reached, closing")
                        await _safe_send_json(browser_ws, {
                            "type": "error",
                            "message": "Session audio limit reached — please reopen the assistant.",
                        })
                        try:
                            await browser_ws.close()
                        except Exception:
                            pass
                        return
                    await _safe_ws_send(stt_ws, msg["bytes"])
                # reset/interrupt control frames are Whisper-only; Murf rejects
                # unknown text frames, so never forward them there
                elif "text" in msg and msg["text"] is not None:
                    if len(msg["text"]) > 4096:
                        continue
                    try:
                        data = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        continue
                    ctype = data.get("type")
                    if ctype == "playback_done":
                        # The browser's audio queue actually drained. The
                        # barge-in window (playback_active) stays open through
                        # the whole playback so interruptions during the tail
                        # cut the audio instead of becoming a new question.
                        # Stale guard: a playback_done for an older generation
                        # (echo frame carries `gen`) must not close a newer
                        # turn's window; duplicates are idempotent no-ops.
                        gen = data.get("gen")
                        if (
                            isinstance(gen, int)
                            and state.get("audio_gen", -1) >= 0
                            and gen != state.get("audio_gen")
                        ):
                            print(f"[VOICE] sess {sid} stale playback_done (gen {gen} != {state['audio_gen']}), dropped")
                            continue
                        if not state.get("playback_active"):
                            continue
                        state["playback_active"] = False
                        state["answer"] = ""
                        if not state.get("tts_generating"):
                            state["answer_active"] = False
                        playback_ms = data.get("playback_ms")
                        if isinstance(playback_ms, (int, float)):
                            print(
                                f"[TIMING] sess {sid} playback done: {playback_ms:.0f} ms of browser playback",
                                flush=True,
                            )
                        if STT_PROVIDER == "whisper":
                            await _safe_ws_send(stt_ws, json.dumps({"type": "tts_end"}))
                    elif ctype == "interrupt":
                        # Client-side barge-in: the browser VAD heard the user
                        # talking over the playback and already cut the audio.
                        # Cancel the answer here; keep streaming mic audio to
                        # Murf so its next final carries the new question.
                        # (`interrupt` is a local control frame — never
                        # forwarded to Murf, which rejects unknown text frames.)
                        trigger_barge_in()
                        if STT_PROVIDER == "whisper":
                            await _safe_ws_send(stt_ws, msg["text"])
                    elif ctype == "speech_start":
                        # Client Silero VAD: the user started talking again.
                        # On the Murf path this extends a pending unfinished-
                        # turn hold so continuing speech merges into one
                        # question (the follow-up final lands before it
                        # fires). Whisper handles turns itself — ignore.
                        if STT_PROVIDER == "murf":
                            extend_turn_hold(state)
                    elif ctype == "reset" and STT_PROVIDER == "whisper":
                        await _safe_ws_send(stt_ws, msg["text"])
                    # unknown control types: ignored

        relay_to_stt = asyncio.ensure_future(browser_to_stt())
        # Session-opening greeting (the persona prompt's first message): sent
        # as a canned "turn" — the answer stream short-circuits __greeting__ to
        # the fixed line, so it flows through the normal TTS path (barge-in
        # guards included) without touching RAG. Once per session.
        spawn_answer(GREETING_PROMPT)
        if STT_PROVIDER == "murf":
            relay_to_browser = asyncio.ensure_future(
                make_murf_relay(stt_ws, browser_ws, state, spawn_answer, trigger_barge_in)()
            )
        else:
            relay_to_browser = asyncio.ensure_future(whisper_to_browser())
        # FIRST_COMPLETED: when either side finishes (browser gone, or STT
        # closed), tear the session down immediately. The old FIRST_EXCEPTION
        # wait left a browser disconnect holding the STT slot until the
        # provider's idle timeout evicted it.
        done, pending = await asyncio.wait(
            {relay_to_stt, relay_to_browser}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            if not task.cancelled() and task.exception() is not None:
                print(f"[VOICE] sess {sid} relay error: {task.exception()}")
                await _safe_send_json(browser_ws, {"type": "error", "message": "Voice relay failed"})

    except WebSocketDisconnect:
        pass
    except Exception as e:
        print(f"[VOICE] sess {sid} connection error: {e}")
    finally:
        cancel_pending_turn(state)
        if answer_task is not None and not answer_task.done():
            answer_task.cancel()
            await asyncio.gather(answer_task, return_exceptions=True)
        if stt_ws is not None:
            await _safe_ws_close(stt_ws)
        if watchdog_task is not None:
            watchdog_task.cancel()
            await asyncio.gather(watchdog_task, return_exceptions=True)
        _active_sessions.discard(sid)
        try:
            await browser_ws.close()
        except Exception:
            pass
        print(
            f"[VOICE] sess {sid} closed after {time.monotonic() - session_started:.1f}s "
            f"({len(_active_sessions)} active)",
            flush=True,
        )
