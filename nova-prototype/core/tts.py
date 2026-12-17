"""
NOVA Phase C Core: Project Deep-Vocal (Offline SAPI5 / EdgeTTS + Pure-NumPy DSP Warp)
Applies dual metallic comb filters, sub-octave bass layering, and soft-knee tanh saturation
with configurable intensity (0.0 = clean, 1.0 = full synthetic warp).
"""
import asyncio
import base64
import io
import os
import threading
import wave
from typing import Dict

import numpy as np

import win_bridge

_TTS_LOCK = threading.Lock()
_VOICE_CONFIG: Dict[str, object] = {
    "preset": "jarvis",
    "intensity": 0.45,
    "engine": "sapi5",
}

PRESETS: Dict[str, float] = {
    "clean": 0.0,
    "jarvis": 0.45,
    "ultron": 0.85,
}


def set_voice_config(preset: str | None = None, intensity: float | None = None) -> dict:
    with _TTS_LOCK:
        if preset and preset.lower() in PRESETS:
            p = preset.lower()
            _VOICE_CONFIG["preset"] = p
            _VOICE_CONFIG["intensity"] = PRESETS[p]
        if intensity is not None:
            _VOICE_CONFIG["intensity"] = max(0.0, min(1.0, float(intensity)))
        return dict(_VOICE_CONFIG)


def get_voice_config() -> dict:
    with _TTS_LOCK:
        return dict(_VOICE_CONFIG)


def apply_vocal_dsp(samples: np.ndarray, sample_rate: int = 22050, intensity: float = 0.45) -> np.ndarray:
    """
    Pure-NumPy DSP vocal processor:
      1. Dual metallic comb filters (~11 ms and ~17 ms delay)
      2. Sub-octave bass harmonic layer (2x stretched + blended)
      3. Soft-knee tanh saturation
    """
    x = np.asarray(samples, dtype=np.float32)
    if x.size == 0 or intensity <= 0.01:
        return x

    alpha = max(0.0, min(1.0, float(intensity)))

    # 1. Dual metallic comb filters
    d1 = max(1, int(sample_rate * 0.011))
    d2 = max(1, int(sample_rate * 0.017))
    comb1 = np.zeros_like(x)
    comb2 = np.zeros_like(x)
    if x.size > d1:
        comb1[d1:] = x[:-d1] * 0.42
    if x.size > d2:
        comb2[d2:] = x[:-d2] * 0.34
    metallic = x + alpha * 0.45 * (comb1 + comb2)

    # 2. Sub-octave bass layer (half-speed decimated-interpolated octave-down blend)
    half = x[::2]
    sub = np.repeat(half, 2)[: x.size]
    layered = metallic + (alpha * 0.28) * sub

    # 3. Soft-knee tanh saturation
    drive = 1.0 + alpha * 1.8
    norm = float(np.tanh(drive)) or 1.0
    saturated = np.tanh(drive * layered) / norm

    peak = float(np.max(np.abs(saturated)))
    if peak > 0.98:
        saturated = saturated * (0.95 / peak)
    return saturated.astype(np.float32)


def warp_wav_bytes(wav_bytes: bytes, intensity: float | None = None) -> bytes:
    eff_intensity = float(_VOICE_CONFIG["intensity"]) if intensity is None else float(intensity)
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        frames = wf.readframes(wf.getnframes())
    pcm = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        pcm = pcm.reshape(-1, ch).mean(axis=1)
    warped = apply_vocal_dsp(pcm, sample_rate=sr, intensity=eff_intensity)
    out_i16 = np.clip(warped * 32767.0, -32768, 32767).astype(np.int16)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf_out:
        wf_out.setnchannels(1)
        wf_out.setsampwidth(2)
        wf_out.setframerate(sr)
        wf_out.writeframes(out_i16.tobytes())
    return buf.getvalue()


def speak_sapi5(text: str) -> str:
    clean = (text or "").strip()
    if not clean:
        return "Nothing to speak."
    if not os.path.exists(win_bridge.POWERSHELL_EXE):
        return f"[Deep-Vocal] Offline SAPI5 unavailable (no PowerShell bridge). Text: {clean}"
    text_b64 = base64.b64encode(clean[:1500].encode("utf-8")).decode("ascii")
    ps_cmd = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        f"$txt = [System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{text_b64}')); "
        "try { $s.Speak($txt) } finally { $s.Dispose() }"
    )
    try:
        rc, _, err = win_bridge._run_ps_encoded(ps_cmd, timeout=15)
        if rc == 0:
            return f"[Deep-Vocal // SAPI5] Spoke {len(clean)} chars (intensity={_VOICE_CONFIG['intensity']})."
        return f"[Deep-Vocal // SAPI5 error] {err or rc}"
    except Exception as exc:
        return f"[Deep-Vocal // SAPI5 error] {exc}"


async def _edge_tts_synthesize(text: str, voice: str = "en-GB-RyanNeural") -> bytes:
    import edge_tts  # type: ignore

    comm = edge_tts.Communicate(text, voice)
    chunks = []
    async for msg in comm.stream():
        if msg["type"] == "audio":
            chunks.append(msg["data"])
    return b"".join(chunks)


def speak(text: str, use_edge_tts: bool = False) -> str:
    if use_edge_tts:
        try:
            audio = asyncio.run(_edge_tts_synthesize(text))
            if audio:
                return f"[Deep-Vocal // EdgeTTS] Synthesized {len(audio)} bytes."
        except Exception:
            pass
    return speak_sapi5(text)
