"""
NOVA Phase C Action: Voice Matrix (Project Deep-Vocal)
Configures offline SAPI5 / EdgeTTS + DSP vocal warp presets and synthesizes speech.
"""
import re

from core import tts

TOOL_NAME = "voice_matrix"
DESCRIPTION = "Configure Project Deep-Vocal TTS presets (clean, jarvis, ultron), DSP intensity, or speak text."

PATTERNS = [
    re.compile(
        r"^\s*(?:voice\s+matrix|deep\s+vocal|vocal\s+warp|voice\s+preset|dsp\s+intensity|set\s+voice)\b",
        re.IGNORECASE,
    ),
]


def run(args: str) -> str:
    text = (args or "").strip()
    low = text.lower()

    m_int = re.search(r"(?:intensity|warp)\s*(?:to|=)?\s*([01](?:\.\d+)?)", low)
    if m_int:
        cfg = tts.set_voice_config(intensity=float(m_int.group(1)))
        return f"[Voice Matrix] DSP intensity updated -> {cfg['intensity']} (preset={cfg['preset']})."

    for preset in ("clean", "jarvis", "ultron"):
        if re.search(rf"\b{preset}\b", low):
            cfg = tts.set_voice_config(preset=preset)
            return f"[Voice Matrix] Switched preset -> '{cfg['preset']}' (DSP intensity={cfg['intensity']})."

    m_say = re.match(r"^(?:voice\s+matrix|deep\s+vocal)\s+(?:speak|say)\s+(.+)$", text, re.IGNORECASE)
    if m_say:
        return tts.speak(m_say.group(1).strip())

    cfg = tts.get_voice_config()
    return f"[Voice Matrix] Active preset='{cfg['preset']}' | DSP intensity={cfg['intensity']} | Engine={cfg['engine']}."
