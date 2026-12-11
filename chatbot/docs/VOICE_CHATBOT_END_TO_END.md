# Voice Chatbot — Full End-to-End Working

This document describes the **complete** flow of the portfolio voice chatbot: every hop,
every protocol message, every audio format, VAD, turn detection, barge-in, cancellation,
timing instrumentation and error path. Files covered:

| File | Role |
|---|---|
| `src/components/Chatbot/Chatbot.tsx` | Browser: mic capture, Silero VAD, barge-in, playback queue, avatar |
| `chatbot/main.py` | FastAPI app: RAG knowledge, persona prompt, LLM answer, `/chat`, `/health` |
| `chatbot/voice_ws.py` | `/ws/voice` orchestrator: relays, turn handling, barge-in, TTS streaming |
| `chatbot/stt_murf.py` | Murf cloud STT adapter (production STT) |
| `chatbot/tts_fish.py` | Fish Audio cloud TTS adapter (production TTS) |
| `chatbot/llm_ollama.py` | Ollama local LLM adapter (alternative to Gemini) |
| `chatbot/uploaded_file/sriharan_resume.md` | The bot's entire knowledge base |

---

## 1. System at a glance

```
                        BROWSER (Vercel: sriharan.vercel.app)
  ┌─────────────────────────────────────────────────────────────────────┐
  │  Chatbot.tsx                                                        │
  │                                                                     │
  │  Mic ──getUserMedia(AEC/NS/AGC)──► 16 kHz PCM16 ──┐                 │
  │  Silero VAD (neural) ── speech_start / barge-in ──┤                 │
  │  RMS energy detector (fallback barge-in)          │ binary frames   │
  │                                                   ▼                 │
  │            WebSocket /ws/voice  ◄── 24 kHz PCM16 audio (TTS) ──┐    │
  │            (JSON control both ways)                            │    │
  │  Playback: gapless AudioBuffer queue ──► analyser ──► avatar    │    │
  └──────────────────────────────┬─────────────────────────────────┼────┘
                                 │ WSS
                                 ▼
                 BACKEND (instabox VM, uvicorn :8000)
  ┌─────────────────────────────────────────────────────────────────────┐
  │  voice_ws.py  — the orchestrator                                    │
  │   ├── browser_to_stt()   mic frames + control frames ──► STT        │
  │   ├── whisper_to_browser() / make_murf_relay()  ◄── STT events      │
  │   │        turn_end / final ──► spawn_answer(text)                  │
  │   │                                                                  │
  │   ├── run_answer():                                                 │
  │   │     1. generate_answer()  ──► main.py: RAG + Gemini/Ollama      │
  │   │     2. fresh TTS WebSocket per answer                           │
  │   │     3. relay PCM audio ──► browser                              │
  │   │                                                                  │
  │   └── trigger_barge_in(): cancel answer, cut playback               │
  └──────┬──────────────────────────────┬───────────────────────────────┘
         │ WSS                          │ WSS
         ▼                              ▼
   STT PROVIDER                   TTS PROVIDER
   ├─ murf  (cloud, prod)         ├─ fish  (cloud, prod)
   └─ whisper (self-hosted)        └─ kokoro (self-hosted)
```

Provider selection is **env-only** (`.env` on the VM):

| Slot | Production value | Alternatives |
|---|---|---|
| `STT_PROVIDER` | `murf` | `whisper` (self-hosted `/stream/asr`) |
| `LLM_PROVIDER` | `gemini` | `ollama` (local, experimental — too slow on CPU) |
| `TTS_PROVIDER` | `fish` | `kokoro` (self-hosted `/stream/tts`) |

**Audio formats (both directions, fixed):**
- Browser → backend (mic): **16 kHz, 16-bit signed LE, mono PCM**, raw binary WS frames
- Backend → browser (TTS): **24 kHz, 16-bit signed LE, mono PCM**, raw binary WS frames

---

## 2. Session lifecycle — what happens when, in order

### 2.1 User opens the widget (`toggleOpen` → `startSession`)

1. Status → `connecting`. Error state cleared, `closingRef = false`.
2. **Mic permission first**: `getUserMedia({ channelCount: 1, sampleRate: 16000,
   echoCancellation: true, noiseSuppression: true, autoGainControl: true })`.
   - `echoCancellation` is not just hygiene — it strips the bot's own TTS out of the
     capture so the STT never transcribes the bot's voice (first layer of echo defense).
   - Denied → error card "Microphone Access Needed", session aborts.
3. **Playback AudioContext** at exactly 24 kHz (Kokoro/Fish native rate; fallback:
   default-rate context, browser resamples on playback).
4. Playback **analyser** (`fftSize 512`) created → drives avatar glow while speaking.
5. **60 fps rAF loop** starts: reads RMS of mic analyser and playback analyser, writes
   CSS variables `--mic-lvl` / `--tts-lvl` directly on the avatar element (no React
   re-render per frame; fast attack `×5`, slow release `×0.85`).
6. `new WebSocket(VOICE_WS_URL)` with `binaryType = 'arraybuffer'`.
   `VOICE_WS_URL = VITE_FASTAPI_URL` with `http→ws` + `/ws/voice`.
   (`VITE_*` is baked at Vercel build time — changing the backend URL requires a
   Vercel env change + redeploy.)

### 2.2 Backend accepts (`voice_endpoint` in voice_ws.py)

1. `accept()`; if no answer provider registered (main.py failed to import) → error + close.
2. Connects the **STT WebSocket**:
   - **Murf**: `wss://in.api.murf.ai/v1/transcription/stream-input?api_key=…&model=
     finch_indic_1.0&language=en&bvc=true` (bvc strips background voices — second
     layer of echo defense). Murf sends nothing on connect → backend immediately
     sends `{"type":"ready"}` to the browser.
   - **Whisper**: `ws://localhost:8006/stream/asr` with tuning params:
     `use_vad=true, vad_threshold=0.5, buffer_duration_ms=1500, turn_silence_ms=2000,
     turn_threshold=0.70, max_turn_duration_ms=10000, enable_speech_start=true,
     enable_partial=true`. Whisper emits `ready` itself, which is forwarded.
3. Starts `browser_to_stt()` relay task.
4. **Fires the session-opening greeting**: `spawn_answer("__greeting__")` — once per
   session. `generate_answer` short-circuits the sentinel to the fixed `GREETING`
   constant (main.py) *without touching RAG or the LLM*, then it flows through the
   normal TTS path — barge-in guards included, so the user can interrupt the greeting.
5. Starts the STT→browser relay task (`make_murf_relay()` or `whisper_to_browser()`).
6. Supervises both relays (`asyncio.wait(FIRST_EXCEPTION)`); any relay death cancels
   the other and reports "Voice relay failed".

Result: the **AI speaks first** ("Hey there! I'm Sriharan's AI assistant…"), while the
mic is already streaming — listening never pauses.

---

## 3. The mic path (browser → STT), frame by frame

`startMic()` builds the capture graph:

```
getUserMedia stream ─► MediaStreamSource ─┬─► micAnalyser (avatar only)
                                          └─► ScriptProcessor(4096, 1, 1)
                                                 │  onaudioprocess (~256 ms frames)
                                                 ├─ barge-in RMS check (see §6)
                                                 ├─ resample to 16 kHz if needed
                                                 ├─ Float32 → Int16 (clamp, ×0x8000/×0x7FFF)
                                                 └─ ws.send(int16.buffer)  ← binary frame
Silero VAD (@ricky0123/vad-web, Silero 6.3 weights) ── onSpeechStart ──► speech_start / barge-in
```

Details that matter:

- The `AudioContext` is requested at 16 kHz; if the browser ignores it, frames are
  **linearly resampled** (`ratio = 16000 / ctx.sampleRate`, interpolation between
  neighbouring samples) before Int16 conversion.
- Int16 scaling: `s < 0 ? s * 0x8000 : s * 0x7FFF` after clamping to [-1, 1].
- The ScriptProcessor's output is routed through a **zero-gain node** to destination
  (the node only fires when connected to a destination — zero gain mutes the echo).
- On the backend, `browser_to_stt()` forwards every binary frame verbatim to the STT
  socket — the orchestrator never inspects audio bytes.

### 3.1 Silero VAD (client-side neural speech detection)

Loaded via **dynamic import** (keeps the ONNX runtime out of the initial page bundle;
model + wasm served from `/public/vad`). Config:

| Param | Value | Meaning |
|---|---|---|
| `model` | `v6` | Silero 6.3 weights, served as `/vad/silero_vad_v6.onnx` |
| `positiveSpeechThreshold` | 0.6 | speech probability to start a speech segment |
| `negativeSpeechThreshold` | 0.4 | to end it |
| `minSpeechMs` | 250 | ignore coughs/clicks |
| `redemptionMs` | 700 | silence allowed inside speech |
| `preSpeechPadMs` | 300 | keep the start of the first word |
| `pauseStream` | no-op | **critical**: the lib's default pause would stop the *shared* mic tracks and mute the STT feed |

`onSpeechStart` does two things:
1. Sends `{"type":"speech_start"}` to the backend (Murf path: extends a pending
   end-of-turn hold — see §5.2 — so continued speech merges into one question).
2. If the bot is speaking (`speakingRef`) → **barge-in** (see §6), after the arm-delay
   and cooldown gates.

If Silero fails to load (old browser, blocked assets), the **RMS fallback** in
`onaudioprocess` remains — the system degrades, never dies.

---

## 4. Turn detection — how the bot knows you stopped talking

### 4.1 Murf path (production)

Murf's **server-side VAD** finalizes a turn when the caller pauses. Partials
(`{"type":"partial","transcript":…}`) arrive while speaking — each is the **whole turn
so far** (replace, don't append) — and are forwarded to the browser for the live
transcript UI (only while the bot is *not* speaking, so the UI doesn't churn over the
answer bubble).

A `final` is not answered immediately — it goes through the **end-of-turn hold**
(`stt_murf.py`):

1. The final's transcript is appended to `held_texts` and `_schedule_turn()` arms a timer.
2. If the joined transcript **ends on a continuer word** (`and, but, so, because, um,
   what, how, tell, about, to, of, …` — word-based because Murf streaming finals carry
   no punctuation), the turn is "unfinished" → hold **1.2 s** (`TURN_HOLD_SECONDS`)
   waiting for the user to continue. Otherwise it fires immediately (0 s).
3. While held, a client `speech_start` (Silero VAD) **extends the hold** — the follow-up
   final merges into the same question, so *"What are his… skills"* spoken with a pause
   becomes one turn, not two.
4. On fire: the joined text goes to `spawn_answer()`. Deliberately conservative: a false
   "finished" costs an early answer (recoverable by barge-in); a false "unfinished"
   costs 1.2 s of latency.
5. `cancel_pending_turn()` drops a held turn on barge-in / disconnect.

Murf's endpointing latency (last partial → final) is recorded to `state["stt_final_s"]`
and the hold wait to `state["stt_hold_s"]` — both surface in the `[TIMING]` log (§8).

### 4.2 Whisper path (self-hosted)

Whisper does its own VAD/turn detection and emits events; `whisper_to_browser()` handles:

| Event | Handling |
|---|---|
| `partial` | forwarded to browser |
| `segment_completed` | transcript appended to `user_text_buffer` |
| `turn_end` | fires `spawn_answer(user_text_buffer)` and clears the buffer (turn_end carries no text) |
| `speech_start` | forwarded to browser |
| `interruption` | server-side barge-in → `trigger_barge_in()` + `tts_end` back to Whisper |
| `ready` | forwarded to browser |

---

## 5. Answering a turn — `spawn_answer` → `run_answer`

`spawn_answer(text)`:
1. **Cancels any in-flight answer task** (barge-in or new turn superseding an old one).
2. `state["gen"] += 1` — the **generation counter**. Every stage of the answer captures
   `my_gen` at start and re-checks before side effects; a stale answer (user interrupted
   while Gemini was thinking) is dropped, never spoken.
3. `state["turn_no"] += 1`, sends `{"type":"thinking"}` to the browser (UI → "Thinking…").
4. Launches `run_answer(text, turn_no)`.

`run_answer` stages (each named for the `[TIMING] cancelled-during` log):

### Stage 1 — `answer (rag+llm)` — `generate_answer_stream()` in main.py

**Streaming** (no longer `asyncio.to_thread` of a blocking call): the answer provider is an
async generator that yields text chunks in order as the LLM produces them; `run_answer`'s
producer buffers them into sentences (`split_sentence`) and feeds TTS sentence by sentence,
so time-to-first-audio is no longer bound to the whole answer.

1. **Greeting short-circuit**: `"__greeting__"` → fixed `GREETING` string, no RAG, no LLM.
2. **RAG retrieval**: the knowledge file (`FILE_PATH`, now
   `uploaded_file/sriharan_resume.md`, read as-is because it ends in `.md`) is chunked
   (1000 chars / 100 overlap → 5 chunks), embedded with
   `paraphrase-MiniLM-L3-v2` (CPU), indexed in FAISS `IndexFlatL2`. The query is embedded
   and **k=5 chunks retrieved — i.e. the whole file** (~1k tokens) goes into every
   prompt. (The original k=1 retrieved one wrong 1000-char slice per question and was
   the root cause of hallucinated answers.)
3. **Persona prompt**: a long system prompt defines "Sri" — third-person AI assistant on
   the portfolio; voice-first style rules (1–3 sentences, <40 words, no markdown/emojis/
   URLs, spell out emails, one question max); STT-error tolerance ("fast a p i" →
   FastAPI); topic boundaries (decline off-topic, no private data, no promises); honest
   "I don't have that detail" fallback; never mention the resume/context.
4. **LLM call** (streaming): Gemini uses the SDK's **async** API
   (`client.aio.models.generate_content_stream`, model per `GEMINI_MODEL`) inside
   `asyncio.timeout(LLM_TIMEOUT_SECONDS)` — an asyncio cancellation genuinely aborts the
   HTTP stream. Ollama bridges its blocking generator (`iter_ollama_stream`, thread) into
   asyncio via a queue + `threading.Event` cancel_event: a cancelled task cannot kill the
   thread, so the event aborts its HTTP read and the generation counter discards anything
   stale. `/chat` (HTTP) keeps the non-streaming `generate_answer()`.
5. `normalize_text_case()`: all-caps replies → sentence case.
6. Per-stage seconds (`rag`, `llm`) are written into the `timings` dict for logging.

Back in `run_answer`: if `state["gen"] != my_gen` → **"answer stale, dropping"** (user
interrupted during Gemini). Chunks are buffered by `split_sentence()` and sent to TTS
sentence by sentence (decimals / initials / abbreviations / domains protected — see
`split_sentence` in voice_ws.py); the final partial sentence is flushed at stream end.
An empty LLM answer fails the turn immediately instead of hanging until the TTS idle
timeout. The full text still reaches the browser as `{"type":"response",…}` for the chat
transcript UI.

### Stage 2 — `tts connect`

A **fresh TTS WebSocket per answer** — never reused. (After a barge-in, a reused Kokoro
connection would replay stale queued audio and drop the next answer's text; Kokoro's
`clear` only empties its pending-text buffer.)

- **Fish (production)**: `wss://api.fish.audio/v1/tts/live`, auth via WS-upgrade header
  `Authorization: Bearer <FISH_API_KEY>` + `model: s2.1-pro`. Then a **MessagePack**
  `{"event":"start","request":{ text:"", format:"pcm", sample_rate:24000,
  chunk_length:200, latency:"balanced", normalize:true, reference_id? }}`.
  `chunk_length:200` and `latency:"balanced"` minimize time-to-first-audio;
  `normalize:true` expands numbers/dates so they're spoken correctly.
- **Kokoro (self-hosted)**: `ws://localhost:8001/stream/tts?speed=1.0&voice=bm_daniel&lang_code=b`,
  then waits for its `{"type":"ready"}` handshake.

Connect failure → `{"type":"error","message":"TTS service unreachable…"}`, answer aborted.

### Stage 3 — `tts synth` + audio relay

- Playback lifecycle opens (voice_ws.py state dict): `tts_generating=True` at TTS connect;
  on the **first audio chunk sent** `playback_active=True` + `state["audio_gen"]=gen` and
  `state["answer"]` accumulates the spoken text (Murf's echo-guard reference).
  `answer_active` spans spawn→turn end. On the **Whisper path** the backend also sends
  `{"type":"tts_start"}` to Whisper to arm its server-side barge-in detection (Murf
  needs no arming — its relay watches for itself).
- Text is pushed:
  - Fish: msgpack `{"event":"text","text":…}` → `{"event":"flush"}` (force synthesis of
    the buffer) → `{"event":"stop"}` (end of input; **"stop", not "close"**).
  - Kokoro: `{"type":"text","content":…}` → `{"type":"done"}`; Kokoro synthesizes
    per sentence automatically.
- The relay loop (`async for message in tts_ws`) forwards:
  - Fish msgpack `audio` events → raw PCM bytes → `ws.send_bytes()` to the browser.
  - Kokoro binary frames → same.
  - `finish` (Fish, reason `stop`/`error`) or `complete` (Kokoro) → break.
- **On first audio chunk**: `{"type":"speaking","gen":N}` to the browser (UI → "Speaking…
  (interrupt anytime)"), first-audio latency recorded, and the
  `[TIMING] turn #N … voice in X.XXs` line is printed. The browser echoes that `gen`
  back in its `playback_done` so stale playback-end frames from an interrupted turn are
  dropped instead of closing a newer turn's barge-in window.
- After the stream ends: `[TIMING] audio done: X.XXs streaming, Y.Ys of speech`
  (speech seconds = `audio_bytes / (2 × 24000)`).
- `finally`: `state["tts_generating"]=False`, TTS socket closed. `playback_active` stays
  True — synthesis-end ≠ playback-end — until the browser reports `playback_done`
  (or a barge-in clears it). The Murf echo guard keys off `playback_active`, NOT
  `tts_generating`.

---

## 6. Barge-in (interruption) — the full story

The user can interrupt **at any time**, including during the greeting and the tail of
playback. There are **four detectors**, two client-side and two server-side:

### Detector 1 — Silero VAD in the browser (primary)

`onSpeechStart` fires while `speakingRef` is true (bot audio streaming/playing) and both
gates pass:
- `now - bargeArmAt > 700 ms` (`BARGE_ARM_DELAY_MS` — lets browser **AEC converge**
  after playback starts, so the bot never interrupts itself with its own voice), and
- `now - lastBargeAt > 800 ms` (`BARGE_COOLDOWN_MS` — one interrupt per utterance).

Then: `stopPlayback()` immediately (audio cut client-side, zero round-trip latency),
status → `listening`, and `{"type":"interrupt"}` sent to the backend.

### Detector 2 — RMS energy fallback in the browser

In every `onaudioprocess` frame while `speakingRef`: RMS computed over the raw input;
speech energy accumulates a run (`bargeRunMs`) while `rms > 0.04` (`BARGE_RMS` — above
AEC residue, calibrated post-AGC); any quieter frame resets it. The same two gates apply,
plus **300 ms sustained speech** (`BARGE_SPEECH_MS`). Same action as Detector 1.
(Fires on any loud sustained sound — that's why Silero is primary.)

### Detector 3 — Whisper's `interruption` event (server-side, Whisper path only)

While barge-in mode is armed (`tts_start` … `tts_end`), Whisper's own VAD detects the
user talking over the answer and emits `interruption` → `trigger_barge_in()`.

### Detector 4 — Murf echo-guard (server-side, Murf path)

Murf has **no barge-in API**. Its relay treats any partial/final arriving while
`state["speaking"]` as *suspect* and applies the echo test `_is_user_barge_in()`:
normalize (lowercase, strip non-alphanumerics) and check the transcript is **not a
substring of the spoken answer**. Combined with browser AEC and Murf's `bvc=true`
background-voice cleanup, this is the third echo-defense layer. A real user question →
`trigger_barge_in()`; if it was already a `final`, it is **also answered immediately**
(`spawn_answer(text)`) — the interrupt becomes the next turn in one hop.

### `trigger_barge_in()` — what an interrupt actually does (backend)

1. `state["gen"] += 1` — every in-flight stage of the old answer is now stale.
2. `state["speaking"]=False`, `state["answer"]=""` — echo guard off.
3. `state["ignore_finals_until"] = now + 1.0 s` — **grace window**: transcripts still
   in flight from pre-interrupt audio are echo-tinged; Murf finals landing inside the
   window are dropped (the user's ongoing speech produces a fresh final right after).
4. `cancel_pending_turn(state)` — a held (unfinished) turn is dropped.
5. `answer_task.cancel()` → inside `run_answer`, `CancelledError`:
   - `[TIMING] turn #N cancelled after X.XXs (during <stage>)` is logged,
   - Kokoro: send `{"type":"clear"}` (drop its pending-text buffer) then close;
     Fish: no cancel event exists — **closing the socket aborts synthesis server-side**,
   - `finally` cleans up the TTS connection.
6. `{"type":"interruption"}` → browser: `stopPlayback()`, status → `listening`.

The browser-side `interrupt` control frame routes to the same `trigger_barge_in()`
(Whisper additionally gets the frame forwarded; it is **never** forwarded to Murf, which
rejects unknown text frames).

### End of playback (the quiet close)

When the last queued chunk finishes, `maybePlaybackDone()` fires (with staleness token
+ a ≤30 ms early-`onended` re-check timer) and sends `{"type":"playback_done"}`.
Backend: `state["speaking"]=False` and (Whisper path) `tts_end` → barge-in window
closes only when the user has *actually* heard the last word — interruptions during the
tail cut the audio instead of becoming a new question.

---

## 7. Browser playback path (24 kHz PCM16 → speakers)

`playChunk(Int16Array)` per binary WS message:

1. Int16 → Float32 (`/32768`), `createBuffer(1, len, 24000)`.
2. Source → **playback analyser** → destination (avatar tracks the bot's voice).
3. **Gapless scheduling**: each chunk is `start(nextStart)`-ed on the AudioContext
   clock; `nextStart += buffer.duration`; `lastEnd = nextStart`. If the schedule has
   fallen behind real time (`nextStart < now + 0.05`), it resyncs to `now + 0.05`
   (drops latency rather than accumulating it).
4. `onended` removes the source from `playingSources` and probes
   `maybePlaybackDone()` (only when the queue is empty does `playback_done` fire).

`stopPlayback()` (barge-in / session end): bumps the **playback token** (invalidates any
pending done-timers), clears the done-timer, `stop()`s every source, zeroes the schedule.

The **first audio frame** of a turn also sets `speakingRef = true` and
`bargeArmAtRef = performance.now()` — arming the client barge-in gates (§6).

---

## 8. Latency instrumentation (`[TIMING]` logs)

Every answer logs (stdout, `flush=True` because nohup-redirected stdout is
block-buffered):

```
[VOICE] turn #N: '<question>'
[TIMING] turn #N '<question>': voice in X.XXs = rag R.RRs, llm L.LLs, tts_conn T.TTs, tts_first F.FFs (stt S.SSs, hold H.HHs before this)
[TIMING] turn #N audio done: X.XXs streaming, Y.Ys of speech
[TIMING] turn #N cancelled after X.XXs (during <stage>)     ← on barge-in
```

- `voice in` = server decided the turn was over → **first audio byte** reached the
  browser. Add `stt` (Murf's last-partial→final endpointing) + `hold` (end-of-turn
  hold wait) for the full **stop-talking → hearing-the-answer** time.
- The greeting logs `turn #1 'greeting'` with `stt - , hold -` (no STT data).
- Murf path also logs each `partial:` / `final -> turn:` / `final in barge-in grace,
  dropped` / `speech continues, extending turn hold` / `final during TTS → barge_in=…`.

---

## 9. Wire protocols — complete message reference

### 9.1 Browser ↔ backend (`/ws/voice`)

| Direction | Message | Meaning |
|---|---|---|
| → backend | *binary frames* | mic audio, 16 kHz PCM16 mono |
| → backend | `{"type":"playback_done"}` | browser audio queue actually drained |
| → backend | `{"type":"interrupt"}` | client-side barge-in fired (audio already cut) |
| → backend | `{"type":"speech_start"}` | client Silero VAD heard speech start (extends Murf turn hold; ignored on Whisper) |
| → backend | `{"type":"reset"}` | forwarded to Whisper only |
| ← browser | `{"type":"ready"}` | STT connected — UI → "Listening… speak now" |
| ← browser | `{"type":"partial","text"}` | live transcript while user speaks |
| ← browser | `{"type":"speech_start"}` | (Whisper path) user started talking |
| ← browser | `{"type":"thinking"}` | turn accepted, RAG+LLM running |
| ← browser | `{"type":"response","text","question"}` | full answer text (transcript UI) |
| ← browser | `{"type":"speaking"}` | first TTS audio chunk is out |
| ← browser | `{"type":"interruption"}` | barge-in confirmed server-side → cut playback |
| ← browser | `{"type":"error","message"}` | any failure (STT/TTS unreachable, answer failed, relay died) |
| ← browser | *binary frames* | TTS audio, 24 kHz PCM16 mono |

There is deliberately **no `speaking_done`** from the server: synthesis-end ≠
playback-end; the browser reports `playback_done` itself (§6).

### 9.2 Backend ↔ Murf STT

In: binary 16 kHz PCM16 frames (Murf's default format — no AudioConfig message needed;
browser's ~256 ms frames are accepted, partials just lag slightly). KeepAlive is
unnecessary — the mic streams continuously (Murf closes idle connections with 4008).
Out: `partial` (whole-turn-so-far, replace) / `final` (server VAD committed the turn) /
`Error` / `QuotaWarning`. Close codes: 4001 bad key, 4002 bad config, 4004 concurrency
(free tier: 5), 4005 out of credits, 4008 idle. On close, the browser gets
"Speech-to-text service disconnected".

### 9.3 Backend ↔ Whisper STT

In: binary frames + control `{"type":"tts_start"}` (arm barge-in) / `tts_end` (disarm) /
`interrupt` / `reset` (forwarded from the browser). Out: `ready`, `partial`,
`segment_completed`, `turn_end`, `speech_start`, `interruption`.

### 9.4 Backend ↔ Kokoro TTS

In: `{"type":"text","content":…}` then `{"type":"done"}`; on cancel `{"type":"clear"}`
then close. Out: `ready` handshake, binary PCM frames, `{"type":"complete"}`.
Per-sentence synthesis is automatic.

### 9.5 Backend ↔ Fish TTS

MessagePack throughout. In (client): `start` (config) → `text` → `flush` → `stop`.
Out (server): `audio` events (raw PCM in the msgpack `audio` field) → one `finish`
(`reason`: `stop` | `error`) → socket closes. No cancel event — closing the socket
aborts synthesis server-side.

### 9.6 Browser UI status machine

`idle → connecting → listening ⇄ thinking → speaking → listening → …`
(`listening ⇄ …` cycle repeats per turn; `error` is terminal until the widget is
reopened). Labels: Offline / Connecting… / Listening… speak now / Thinking… /
Speaking… (interrupt anytime) / Error.

---

## 10. Non-voice & auxiliary endpoints (main.py)

- **`POST /chat`** — text path (used by non-voice clients): `generate_answer()` with
  up to **3 retries** (exponential backoff 1 s/2 s; missing-Gemini/FAISS → 503, not
  retried). Optionally synthesizes via the old HTTP Kokoro `/tts` (`TTS_URL`,
  voice `bm_daniel`, 5 s timeout, non-blocking — returns `audio_url` + `mouth_cues`).
- **`GET /health`** — `{status, gemini_ready, rag_ready}`.
- **CORS**: localhost dev origins, the VM origin, `https://portfolio-gray-xi-48.vercel.app`,
  `https://sriharan.vercel.app` (exact, no trailing slash).
- **Startup**: Gemini client (only when `LLM_PROVIDER=gemini`), MiniLM-L3-v2 embedder
  on CPU (GPU is scarce next to Whisper+Kokoro on the 6 GB laptop GPU), FAISS index
  built from `FILE_PATH`.

## 11. Session teardown

- **User closes the widget** → `stopSession()`: `closingRef = true` (suppresses the
  onclose error card), rAF cancelled, WS closed, mic + VAD destroyed, playback stopped,
  playback AudioContext closed, status → `idle`.
- **Backend** (`WebSocketDisconnect` / finally): `cancel_pending_turn()`,
  `answer_task.cancel()`, STT socket closed, browser socket closed. Any still-running
  TTS socket dies with the cancelled task's `finally`.

## 12. Error paths (all become `{"type":"error"}` + UI card)

| Failure | Behavior |
|---|---|
| Mic permission denied | Browser card; WS never opens |
| WS connect/onclose/onerror | "Could not reach the voice backend…" / "connection was closed" |
| Answer provider unregistered | Error frame + immediate close |
| STT connect failure | "STT service unreachable: …" + close |
| Murf closes session (4001/4004/4005/4008) | "Speech-to-text service disconnected" |
| Gemini/answer exception | "Answer failed: …" (turn aborted; session lives) |
| TTS connect failure | "TTS service unreachable: …" (session lives) |
| Relay task crash | "Voice relay failed", other relay cancelled |
| Fish `finish: error` | logged (turn ends early), no retry |

## 13. Environment variables (backend `.env`)

| Var | Purpose | Production value |
|---|---|---|
| `STT_PROVIDER` | `murf` \| `whisper` | `murf` |
| `MURF_API_KEY` / `MURF_STT_URL` / `MURF_STT_MODEL` / `MURF_STT_LANGUAGE` | Murf STT | key / `wss://in.api.murf.ai/...` / `finch_indic_1.0` / `en` |
| `WHISPER_WS_URL` | self-hosted ASR | `ws://localhost:8006/stream/asr` |
| `LLM_PROVIDER` | `gemini` \| `ollama` | `gemini` |
| `GEMINI_API_KEY` | Gemini | set |
| `OLLAMA_URL` / `OLLAMA_MODEL` / `OLLAMA_TEMPERATURE` / `OLLAMA_KEEP_ALIVE` | Ollama | `http://localhost:11434` / `qwen2.5:3b` / `0.7` / `30m` |
| `TTS_PROVIDER` | `fish` \| `kokoro` | `fish` |
| `FISH_API_KEY` / `FISH_TTS_WS_URL` / `FISH_TTS_MODEL` / `FISH_TTS_REFERENCE_ID` / `FISH_TTS_LATENCY` / `FISH_TTS_SAMPLE_RATE` | Fish TTS | key / `wss://api.fish.audio/v1/tts/live` / `s2.1-pro` / – / `balanced` / `24000` |
| `KOKORO_WS_URL` / `KOKORO_VOICE` / `KOKORO_LANG_CODE` / `KOKORO_SPEED` | Kokoro TTS | `ws://localhost:8001/stream/tts` / `bm_daniel` / `b` / `1.0` |
| `FILE_PATH` | knowledge file (.md read as-is; .pdf via PyPDF2) | `uploaded_file/sriharan_resume.md` |
| `GEMINI_MODEL` / `LLM_TIMEOUT_SECONDS` | Gemini model + per-request/stream timeout | `gemini-3.1-flash-lite` / `30` |
| `TTS_IDLE_TIMEOUT_SECONDS` | TTS relay stall timeout (no message for this long → turn fails) | `15` |
| `TTS_SENTENCE_MAX_CHARS` | force-flush threshold for run-on LLM output | `240` |
| `WHISPER_TURN_SILENCE_MS` | Whisper turn_silence_ms (was hard-coded 2000) | `1000` |
| `MURF_TURN_HOLD_SECONDS` / `MURF_DUPLICATE_TURN_WINDOW` | end-of-turn hold / duplicate-final window (stt_murf.py) | `1.2` / `2.5` |
| `WS_ORIGIN_CHECK` / `WS_ALLOWED_ORIGINS` | browser WS origin allow-list (CORS does not apply to WS) | `on` / main.py CORS list |
| `WS_MAX_CONCURRENT_SESSIONS` / `WS_CONNECT_RATE_PER_MIN` / `WS_MAX_SESSION_SECONDS` / `WS_MAX_AUDIO_MB` | session protection (origin+rate+cap+duration+audio-byte limits) | `8` / `12` / `600` / `40` |
| `TTS_URL` | HTTP Kokoro for `/chat` audio URLs | – |
| `PORT` / `FASTAPI_PORT` | uvicorn port | 8000 |

Frontend: `VITE_FASTAPI_URL` (baked at Vercel build time; the VM's instabox subdomain is
ephemeral — if the VM restarts, the URL changes and Vercel must be updated + redeployed).

## 14. Tuning knobs cheat-sheet

| Knob | Where | Current |
|---|---|---|
| Barge-in sensitivity (RMS) | `BARGE_RMS` Chatbot.tsx | 0.04 |
| Sustained speech to fire | `BARGE_SPEECH_MS` | 300 ms |
| AEC convergence delay | `BARGE_ARM_DELAY_MS` | 700 ms |
| One-interrupt-per-utterance | `BARGE_COOLDOWN_MS` | 800 ms |
| Silero thresholds | `positive/negativeSpeechThreshold` | 0.6 / 0.4 |
| End-of-turn hold | `MURF_TURN_HOLD_SECONDS` stt_murf.py | 1.2 s |
| Continuer word list | `_CONTINUERS` stt_murf.py | ~50 words |
| Duplicate-final window | `MURF_DUPLICATE_TURN_WINDOW` | 2.5 s |
| Post-barge-in final grace | `ignore_finals_until` voice_ws.py | 1.0 s |
| Whisper turn silence | `WHISPER_TURN_SILENCE_MS` voice_ws.py | 1000 ms (was 2000) |
| Mic frame size | `VITE_MIC_FRAME_MS` Chatbot.tsx (AudioWorklet `frameSamples = 16·ms`) | 40 ms = 640 samples |
| TTS relay stall timeout | `TTS_IDLE_TIMEOUT_SECONDS` | 15 s |
| Sentence force-flush | `TTS_SENTENCE_MAX_CHARS` | 240 chars |
| LLM timeout / model | `LLM_TIMEOUT_SECONDS` / `GEMINI_MODEL` | 30 s / gemini-3.1-flash-lite |
| Session caps | `WS_MAX_*`, `WS_CONNECT_RATE_PER_MIN`, `WS_ORIGIN_CHECK` | 8 sess / 12 conn/min / 600 s / 40 MB |
| RAG breadth | `k` in `retrieve_context` call, main.py | 5 (= all chunks) |
| Knowledge content | `chatbot/uploaded_file/sriharan_resume.md` | full resume |

## 15. Deployment

- **Frontend**: Vercel (`sriharan.vercel.app`), CLI-deployed (`vercel --prod` from the
  local `main` checkout; then verify the alias serves the new bundle — reclaim with
  `npx vercel alias <url> sriharan.vercel.app` if stale).
- **Backend**: instabox VM `sample`, repo at `~/Chatbot/Portfolio`, served by
  `~/venv/bin/uvicorn main:app --host 0.0.0.0 --port 8000` under nohup (log:
  `~/chatbot.log`). Deploy = git bundle → `instabox push` → `git fetch + merge --ff-only`
  → restart uvicorn (`pkill -f 'venv/bin/[u]vicorn'` — the bracket trick is mandatory,
  plain `pkill -f uvicorn` kills the exec wrapper itself and leaves the bot DOWN) →
  `curl localhost:8000/health`.
- **To change what the bot knows**: edit `sriharan_resume.md` → commit → bundle-deploy →
  restart. The greeting is the `GREETING` constant in main.py (same deploy path).
