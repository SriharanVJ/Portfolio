# ##########################
# # GROQ CLOUD LLM ADAPTER #
# ##########################
"""
Groq cloud LLM (separate provider — selected via .env). OpenAI-compatible
chat API served on Groq's LPU hardware — much faster than CPU-bound Ollama,
without Gemini's SDK.

    LLM_PROVIDER=groq
    GROQ_API_KEY=...
    GROQ_MODEL=openai/gpt-oss-120b   # any model id from console.groq.com/docs/models
    GROQ_TEMPERATURE=0.7

Uses the official `groq` SDK, which is synchronous — streaming is bridged
into asyncio the same way as llm_ollama's iter_ollama_stream (see main.py's
generate_answer_stream): run in a worker thread, cancel via a shared Event.

Persona rules arrive as the system message and the RAG context + question as
the user message — the standard shape, same as llm_ollama.
"""
import os
import threading

from groq import Groq


def _groq_env() -> dict:
    """Read GROQ_* config lazily so import order never matters (same pattern
    as llm_ollama/stt_murf/tts_fish: safe to import before load_dotenv())."""
    from dotenv import load_dotenv
    load_dotenv()
    return {
        "api_key": os.getenv("GROQ_API_KEY", ""),
        "model": os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"),
        "temperature": float(os.getenv("GROQ_TEMPERATURE", "0.7")),
    }


def _client(cfg: dict) -> Groq:
    if not cfg["api_key"]:
        raise RuntimeError("Missing GROQ_API_KEY")
    return Groq(api_key=cfg["api_key"])


def ask_groq(system: str, user: str) -> str:
    """Blocking call: persona rules as the system message, context + question
    as the user message. Returns the raw answer text. Raises RuntimeError
    with a human-readable reason on any failure."""
    cfg = _groq_env()
    client = _client(cfg)
    try:
        response = client.chat.completions.create(
            model=cfg["model"],
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=cfg["temperature"],
        )
    except Exception as e:
        raise RuntimeError(f"Groq API error: {e}")
    return (response.choices[0].message.content or "").strip()


def iter_groq_stream(system: str, user: str, cancel_event: threading.Event | None = None):
    """Streaming generator (blocking — run it in a worker thread): yields
    token strings from Groq's chat completion stream, in order.

    Cancellation contract: a worker thread cannot be killed from asyncio, so
    `cancel_event` is checked between chunks and the stream is closed mid-read
    when set — the request to Groq is aborted and the generator exits
    promptly, same as iter_ollama_stream. The voice path uses this so a
    barge-in stops burning tokens instead of leaving the model generating a
    dead answer."""
    cfg = _groq_env()
    client = _client(cfg)
    try:
        stream = client.chat.completions.create(
            model=cfg["model"],
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=cfg["temperature"],
            stream=True,
        )
    except Exception as e:
        raise RuntimeError(f"Groq API error: {e}")

    try:
        for chunk in stream:
            if cancel_event is not None and cancel_event.is_set():
                break
            if not chunk.choices:
                continue
            token = chunk.choices[0].delta.content
            if token:
                yield token
    finally:
        # Closing the stream aborts the HTTP read server-side; without this a
        # cancelled turn would keep the connection and generation alive.
        close = getattr(stream, "close", None)
        if callable(close):
            close()
