"""
NOVA hybrid brain: Gemini REST first (when GEMINI_API_KEY is set), local Ollama otherwise.

Any Gemini failure (offline, rate limit, bad key, retired model) falls back to Ollama and puts Gemini
on a short cooldown so later requests don't wait on it. Provider changes are published on `net.status`.
"""
import json
import os
import threading
import time
from pathlib import Path
from typing import Iterator, List, Optional

import requests

from core.event_bus import NET_STATUS, publish

BASE_DIR = Path(__file__).resolve().parent.parent


def load_env_file(path: Path = BASE_DIR / ".env") -> None:
    """Load KEY=VALUE lines into os.environ. Variables that are already set win."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        if key and value:
            os.environ.setdefault(key, value)


load_env_file()

OLLAMA_BASE_URL = (os.environ.get("NOVA_OLLAMA_URL") or "http://localhost:11434").rstrip("/")
OLLAMA_CHAT_URL = f"{OLLAMA_BASE_URL}/api/chat"
OLLAMA_GEN_URL = f"{OLLAMA_BASE_URL}/api/generate"
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL") or "qwen2.5:7b"
OLLAMA_NUM_CTX = 2048
OLLAMA_GROUNDED_NUM_CTX = 3072
OLLAMA_NUM_THREAD = 4
OLLAMA_KEEP_ALIVE = "5m"

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
GEMINI_MAX_OUTPUT_TOKENS = 2048  # thinking tokens count against this on some models


class LLMUnavailable(RuntimeError):
    """No brain could answer. The message is safe to show to the user."""


class _GeminiError(Exception):
    def __init__(self, reason: str, cooldown: float):
        super().__init__(reason)
        self.cooldown = cooldown


_state_lock = threading.Lock()
_gemini_down_until = 0.0
_gemini_down_reason = ""
_active_provider: Optional[str] = None


def gemini_model() -> str:
    return os.environ.get("GEMINI_MODEL") or "gemini-2.5-flash"


def gemini_configured() -> bool:
    return bool((os.environ.get("GEMINI_API_KEY") or "").strip())


def cloud_context_allowed() -> bool:
    """Whether raw screen, clipboard and file contents may be sent to Gemini (off by default)."""
    return (os.environ.get("NOVA_CLOUD_CONTEXT") or "").strip().lower() in ("1", "true", "yes", "on")


def describe_brain() -> str:
    if gemini_configured():
        return f"Gemini {gemini_model()} (fallback: Ollama {OLLAMA_MODEL})"
    return f"Ollama {OLLAMA_MODEL}"


def _use_gemini(local_only: bool) -> bool:
    if not gemini_configured() or (local_only and not cloud_context_allowed()):
        return False
    with _state_lock:
        return time.monotonic() >= _gemini_down_until


def _set_provider(provider: str, reason: str = "") -> None:
    global _active_provider, _gemini_down_reason
    with _state_lock:
        previous, _active_provider = _active_provider, provider
        if provider == "gemini":
            _gemini_down_reason = ""
    if previous != provider:
        publish(NET_STATUS, {
            "provider": provider,
            "previous": previous,
            "reason": reason,
            "model": gemini_model() if provider == "gemini" else OLLAMA_MODEL,
        })


def _mark_gemini_down(exc: _GeminiError) -> None:
    global _gemini_down_until, _gemini_down_reason
    with _state_lock:
        _gemini_down_until = time.monotonic() + exc.cooldown
        _gemini_down_reason = str(exc)
    print(f"[Brain] Gemini {exc}; using local Ollama for {int(exc.cooldown)}s.", flush=True)


# ---------------------------------------------------------------------------
# Gemini REST
# ---------------------------------------------------------------------------
def _gemini_payload(messages: List[dict], json_mode: bool) -> dict:
    system = "\n\n".join(m["content"] for m in messages if m["role"] == "system")
    turns = [m for m in messages if m["role"] != "system"]
    while turns and turns[0]["role"] == "assistant":  # a conversation must open with a user turn
        turns.pop(0)
    # Sampling and thinking settings are left out: they differ or are rejected across Gemini generations.
    config: dict = {"maxOutputTokens": GEMINI_MAX_OUTPUT_TOKENS}
    if json_mode:
        config["responseMimeType"] = "application/json"
    payload: dict = {
        "contents": [
            {"role": "model" if m["role"] == "assistant" else "user", "parts": [{"text": m["content"]}]}
            for m in turns
        ],
        "generationConfig": config,
    }
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


def _gemini_text(data: dict) -> str:
    candidates = data.get("candidates") or [{}]
    parts = (candidates[0].get("content") or {}).get("parts") or []
    return "".join(p.get("text", "") for p in parts if not p.get("thought"))


def _gemini_post(method: str, payload: dict, stream: bool) -> requests.Response:
    try:
        resp = requests.post(
            f"{GEMINI_BASE_URL}/{gemini_model()}:{method}",
            headers={"x-goog-api-key": os.environ["GEMINI_API_KEY"].strip()},
            json=payload,
            stream=stream,
            timeout=(5, 60),
        )
    except requests.exceptions.RequestException as exc:
        raise _GeminiError(f"is unreachable ({type(exc).__name__})", 30) from None
    if resp.status_code == 200:
        return resp
    status = resp.status_code
    resp.close()
    if status == 429:
        raise _GeminiError("is rate-limited (HTTP 429)", 60)
    if status >= 500:
        raise _GeminiError(f"had a server error (HTTP {status})", 30)
    raise _GeminiError(f"rejected the request (HTTP {status}; check GEMINI_API_KEY and GEMINI_MODEL)", 300)


def _gemini_chat(messages: List[dict], json_mode: bool) -> str:
    resp = _gemini_post("generateContent", _gemini_payload(messages, json_mode), stream=False)
    try:
        text = _gemini_text(resp.json()).strip()
    except (ValueError, requests.exceptions.RequestException):
        text = ""
    if not text:
        raise _GeminiError("returned an empty reply", 0)
    return text


def _gemini_stream(messages: List[dict]) -> Iterator[str]:
    with _gemini_post("streamGenerateContent?alt=sse", _gemini_payload(messages, False), stream=True) as resp:
        try:
            for line in resp.iter_lines():
                if line.startswith(b"data:"):
                    text = _gemini_text(json.loads(line[5:]))
                    if text:
                        yield text
        except (ValueError, requests.exceptions.RequestException) as exc:
            raise _GeminiError(f"stream broke ({type(exc).__name__})", 30) from None


# ---------------------------------------------------------------------------
# Ollama
# ---------------------------------------------------------------------------
def _ollama_post(messages: List[dict], *, stream: bool, json_mode: bool, num_ctx: int, num_predict: int,
                 temperature: float, timeout: float) -> requests.Response:
    payload = {
        "model": OLLAMA_MODEL,
        "messages": messages,
        "stream": stream,
        "keep_alive": OLLAMA_KEEP_ALIVE,
        "options": {
            "num_ctx": num_ctx,
            "num_thread": OLLAMA_NUM_THREAD,
            "num_predict": num_predict,
            "temperature": temperature,
        },
    }
    if json_mode:
        payload["format"] = "json"
    else:
        payload["options"]["repeat_penalty"] = 1.15
    try:
        resp = requests.post(OLLAMA_CHAT_URL, json=payload, stream=stream, timeout=(5, timeout))
    except requests.exceptions.ReadTimeout:
        raise LLMUnavailable(f"Ollama ({OLLAMA_MODEL}) didn't answer within {int(timeout)}s.") from None
    except requests.exceptions.RequestException:
        raise LLMUnavailable(f"Ollama isn't reachable at {OLLAMA_BASE_URL}. Start it with `ollama serve`.") from None
    if resp.status_code == 200:
        return resp
    try:
        detail = str(resp.json().get("error") or "")
    except ValueError:
        detail = ""
    resp.close()
    if resp.status_code == 404:
        raise LLMUnavailable(
            f"Ollama model '{OLLAMA_MODEL}' isn't installed. Run: ollama pull {OLLAMA_MODEL} "
            "(or set OLLAMA_MODEL in .env to one you have)."
        )
    raise LLMUnavailable(f"Ollama error (HTTP {resp.status_code}): {detail[:200] or 'no details'}")


def _explain(exc: LLMUnavailable, local_only: bool) -> LLMUnavailable:
    """Add why Gemini wasn't used, so the message names every fix that would work."""
    if not gemini_configured():
        return LLMUnavailable(f"{exc} Or set GEMINI_API_KEY in .env.")
    if local_only and not cloud_context_allowed():
        return LLMUnavailable(
            f"{exc} Screen, clipboard and file contents stay on this PC by default; "
            "set NOVA_CLOUD_CONTEXT=1 in .env to let Gemini read them."
        )
    with _state_lock:
        reason = _gemini_down_reason
    return LLMUnavailable(f"Gemini {reason}. {exc}" if reason else str(exc))


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def chat(
    messages: List[dict],
    *,
    json_mode: bool = False,
    num_ctx: int = OLLAMA_NUM_CTX,
    num_predict: int = 450,
    temperature: float = 0.3,
    timeout: float = 120,
    local_only: bool = False,
) -> str:
    """Return one complete reply. local_only marks private content that must not leave this PC."""
    if _use_gemini(local_only):
        try:
            text = _gemini_chat(messages, json_mode)
            _set_provider("gemini")
            return text
        except _GeminiError as exc:
            _mark_gemini_down(exc)
    try:
        with _ollama_post(messages, stream=False, json_mode=json_mode, num_ctx=num_ctx, num_predict=num_predict,
                          temperature=temperature, timeout=timeout) as resp:
            text = resp.json().get("message", {}).get("content", "").strip()
    except LLMUnavailable as exc:
        raise _explain(exc, local_only) from None
    if not local_only:
        _set_provider("ollama", _gemini_down_reason)
    return text


def stream_chat(messages: List[dict], *, num_ctx: int = OLLAMA_NUM_CTX, local_only: bool = False) -> Iterator[str]:
    """Yield reply tokens. Falls back to Ollama only if Gemini fails before its first token."""
    if _use_gemini(local_only):
        started = False
        try:
            for token in _gemini_stream(messages):
                started = True
                yield token
            if started:
                _set_provider("gemini")
                return
        except _GeminiError as exc:
            _mark_gemini_down(exc)
            if started:
                raise LLMUnavailable("The reply was cut off because the Gemini connection dropped.") from None
    try:
        with _ollama_post(messages, stream=True, json_mode=False, num_ctx=num_ctx, num_predict=450,
                          temperature=0.3, timeout=120) as resp:
            if not local_only:
                _set_provider("ollama", _gemini_down_reason)
            for line in resp.iter_lines():
                if line:
                    token = json.loads(line).get("message", {}).get("content", "")
                    if token:
                        yield token
    except LLMUnavailable as exc:
        raise _explain(exc, local_only) from None
    except requests.exceptions.RequestException:
        raise LLMUnavailable("The reply was cut off because the Ollama connection dropped.") from None
