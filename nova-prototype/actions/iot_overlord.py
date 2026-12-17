"""
NOVA Phase C Action: Project Genesis (IoT Overlord)
Home Assistant REST webhook sync with lighting presets: crimson, cyan, amber, stealth, daylight.
Gracefully reports unconfigured status if HA URL/token are not set.
"""
import os
import re
from typing import Dict, Optional, Tuple
from urllib.parse import urlparse

import requests

TOOL_NAME = "iot_overlord"
DESCRIPTION = "Home Assistant REST light/scene sync (crimson, cyan, amber, stealth, daylight presets)."

PATTERNS = [
    re.compile(
        r"\b(?:iot\s+overlord|home\s+assistant|smart\s+lights?|room\s+lights?|lights?\s+(?:to\s+)?(?:crimson|cyan|amber|stealth|daylight|off|on)|"
        r"scene\s+(?:crimson|cyan|amber|stealth|daylight)|(?:crimson|cyan|amber|stealth|daylight)\s+(?:lights?|scene|lighting))\b",
        re.IGNORECASE,
    ),
]

LIGHT_PRESETS: Dict[str, dict] = {
    "crimson": {"service": "turn_on", "rgb_color": [220, 20, 60], "brightness": 180},
    "cyan": {"service": "turn_on", "rgb_color": [0, 240, 255], "brightness": 200},
    "amber": {"service": "turn_on", "rgb_color": [245, 158, 11], "brightness": 190},
    "stealth": {"service": "turn_on", "rgb_color": [30, 60, 110], "brightness": 35},
    "daylight": {"service": "turn_on", "color_temp_kelvin": 5600, "brightness": 255},
    "off": {"service": "turn_off"},
}


def _get_ha_config() -> Tuple[Optional[str], Optional[str], str]:
    ha_url = (os.environ.get("NOVA_HA_URL") or os.environ.get("HA_URL") or "").strip().rstrip("/")
    ha_token = (os.environ.get("NOVA_HA_TOKEN") or os.environ.get("HA_TOKEN") or "").strip()
    entity_id = (os.environ.get("NOVA_HA_LIGHT_ENTITY") or "light.all").strip()
    return (ha_url or None), (ha_token or None), entity_id


def _detect_preset(text: str) -> str:
    low = (text or "").lower()
    for name in LIGHT_PRESETS:
        if re.search(rf"\b{name}\b", low):
            return name
    return "cyan"


def run(args: str) -> str:
    preset_name = _detect_preset(args)
    preset = LIGHT_PRESETS[preset_name]
    ha_url, ha_token, entity_id = _get_ha_config()

    if not ha_url or not ha_token:
        return (
            f"[IoT Overlord // Unconfigured] Preset '{preset_name}' selected, "
            "but Home Assistant is not configured. Set NOVA_HA_URL and NOVA_HA_TOKEN environment variables."
        )

    parsed_url = urlparse(ha_url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        return "[IoT Overlord] Invalid NOVA_HA_URL: only http:// or https:// Home Assistant URLs are permitted."

    if not re.match(r"^[a-z0-9_]+\.[a-z0-9_]+$", entity_id, re.IGNORECASE):
        return f"[IoT Overlord] Invalid NOVA_HA_LIGHT_ENTITY '{entity_id}'."

    service = preset["service"]
    endpoint = f"{parsed_url.scheme}://{parsed_url.netloc}{parsed_url.path.rstrip('/')}/api/services/light/{service}"
    payload = {"entity_id": entity_id}
    for k, v in preset.items():
        if k != "service":
            payload[k] = v

    try:
        resp = requests.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {ha_token}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=6,
            allow_redirects=False,
        )
        if 300 <= resp.status_code < 400:
            return f"[IoT Overlord] Refused HTTP redirect ({resp.status_code}) from Home Assistant endpoint to protect Bearer token."
        resp.raise_for_status()
        return f"[IoT Overlord] Synced Home Assistant '{entity_id}' -> preset '{preset_name}' (HTTP {resp.status_code})."
    except Exception as exc:
        safe_err = str(exc).replace(ha_token, "[REDACTED]")
        return f"[IoT Overlord] Home Assistant request failed for '{preset_name}': {safe_err}"
