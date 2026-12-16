"""
NOVA Vision Fallback (moondream via local Ollama)
Invoked ONLY when live DOM / AT-SPI scan finds 0 labeled interactive elements.
"""
import base64
import os
import requests

VISION_MODEL = "moondream"


def _get_ollama_generate_url() -> str:
    base = os.environ.get("NOVA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    return f"{base}/api/generate"


def analyze_screen_fallback(page, goal: str) -> str:
    """Takes a lightweight screenshot and asks local moondream what is on screen."""
    print("[NOVA Vision Fallback] DOM had 0 labeled elements. Invoking local moondream...")
    png_bytes = page.screenshot(type="jpeg", quality=70)
    b64_img = base64.b64encode(png_bytes).decode("utf-8")

    prompt = (
        f"You are NOVA's vision eye. The user wants to: '{goal}'. "
        "Describe the main visible buttons or areas on this screen and where to click in 2 short sentences."
    )
    resp = requests.post(
        _get_ollama_generate_url(),
        json={
            "model": VISION_MODEL,
            "prompt": prompt,
            "images": [b64_img],
            "stream": False,
            "keep_alive": "1m",
            "options": {"temperature": 0.1},
        },
        timeout=90,
    )
    resp.raise_for_status()
    return resp.json().get("response", "").strip()
