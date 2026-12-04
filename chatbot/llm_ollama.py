# ##########################
# # OLLAMA LOCAL LLM ADAPTER #
# ##########################
"""
Ollama local LLM (separate provider — selected via .env). The open-source
counterpart of the cloud Gemini path in main.py.

    LLM_PROVIDER=ollama          # "ollama" (local, this module) | "gemini" (cloud/paid)
    OLLAMA_URL=http://localhost:11434
    OLLAMA_MODEL=qwen2.5:3b      # any tag from `ollama list`
    OLLAMA_TEMPERATURE=0.7
    OLLAMA_KEEP_ALIVE=30m        # keep the weights in VRAM between questions

Uses Ollama's native /api/chat with stream=false — the voice path wants the
full answer text before it starts TTS, so there is nothing to stream here.
Latency is dominated by model load + generation, both local: keep_alive keeps
the model resident in VRAM so the next question skips the multi-second cold
load (trade-off: the VRAM stays occupied next to Kokoro).

Persona rules arrive as the system message and the RAG context + question as
the user message — the standard shape for instruct models like qwen2.5.
"""
import os
import json
import threading

import requests


def _ollama_env() -> dict:
    """Read OLLAMA_* config lazily so import order never matters (same
    pattern as stt_murf/tts_fish: safe to import before load_dotenv())."""
    from dotenv import load_dotenv
    load_dotenv()
    return {
        "url": os.getenv("OLLAMA_URL", "http://localhost:11434").rstrip("/"),
        "model": os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        "temperature": float(os.getenv("OLLAMA_TEMPERATURE", "0.7")),
        "keep_alive": os.getenv("OLLAMA_KEEP_ALIVE", "30m"),
    }


def ask_ollama(system: str, user: str) -> str:
    """Blocking call: persona rules as the system message, context + question
    as the user message. Returns the raw answer text. Raises RuntimeError
    with a human-readable reason on any failure."""
    tokens: list = []
    for token in iter_ollama_stream(system, user):
        tokens.append(token)
    return "".join(tokens)


def iter_ollama_stream(system: str, user: str, cancel_event: threading.Event | None = None):
    """Streaming generator (blocking — run it in a worker thread): yields
    token strings from Ollama's /api/chat with stream=True, in order.

    Cancellation contract: a worker thread cannot be killed from asyncio, so
    `cancel_event` is checked between chunks and the HTTP response is closed
    mid-read when set — the request to Ollama is aborted and the generator
    exits promptly. The voice path uses this so a barge-in stops burning
    tokens instead of leaving the model generating a dead answer.

    Same failure mapping as ask_ollama (RuntimeError with human-readable text).
    """
    cfg = _ollama_env()
    payload = {
        "model": cfg["model"],
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ],
        "stream": True,
        "keep_alive": cfg["keep_alive"],
        "options": {"temperature": cfg["temperature"]},
    }
    try:
        response = requests.post(
            f"{cfg['url']}/api/chat", json=payload, stream=True, timeout=(5, 120)
        )
    except requests.exceptions.ConnectionError:
        raise RuntimeError(
            f"Ollama unreachable at {cfg['url']} — is it running? (`ollama serve`)"
        )
    except requests.exceptions.Timeout:
        raise RuntimeError("Ollama timed out connecting (is the model loaded?)")
    try:
        response.raise_for_status()
    except requests.exceptions.HTTPError as e:
        detail = ""
        try:
            detail = response.json().get("error", "")
        except Exception:
            pass
        response.close()
        raise RuntimeError(f"Ollama API error: {e} {detail}".strip())

    try:
        for line in response.iter_lines():
            if cancel_event is not None and cancel_event.is_set():
                break
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError:
                continue
            if data.get("error"):
                raise RuntimeError(f"Ollama API error: {data['error']}")
            token = (data.get("message") or {}).get("content", "")
            if token:
                yield token
            if data.get("done"):
                break
    finally:
        # Closing the response aborts the HTTP read server-side; without this
        # a cancelled turn would keep the socket and generation alive.
        response.close()
