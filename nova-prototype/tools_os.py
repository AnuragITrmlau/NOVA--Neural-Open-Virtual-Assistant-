"""
NOVA Phase 3 Safe OS & Web Tools (Files, Organizer, Live Web Search, App Opener)
Every modifying operation pauses for explicit Yes/No user confirmation.
"""
import re
import shutil
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Dict, List, Tuple

import requests

from file_rag import normalize_to_wsl_path


FILE_GROUPS: Dict[str, set] = {
    "Documents": {".pdf", ".docx", ".doc", ".txt", ".md", ".csv", ".xlsx", ".pptx"},
    "Images": {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"},
    "Videos": {".mp4", ".mkv", ".mov", ".webm"},
    "Audio": {".mp3", ".wav", ".ogg", ".m4a"},
    "Archives": {".zip", ".tar", ".gz", ".rar", ".7z"},
    "Code": {".py", ".js", ".ts", ".html", ".css", ".json", ".sh"},
}

PROTECTED_EXTS = {".deb", ".appimage", ".exe", ".msi"}


def _clean_search_query(query: str) -> str:
    """Strips Hinglish/English conversational fillers while preserving internal dots (e.g. Next.js, Python 3.14)."""
    q = re.sub(r"[?!,\"']|(?<!\w)\.|(\.)(?!\w)", " ", query.strip())
    fillers = (
        r"\b(kon hai|kaun hai|kya hai|ke baare mein|batao|bata|please|tell me about|"
        r"who is|what is|explain|search for|find)\b"
    )
    cleaned = re.sub(fillers, " ", q, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) >= 2 else query.strip()


def inspect_folder(folder_str: str) -> str:
    folder = normalize_to_wsl_path(folder_str)
    if not folder.exists() or not folder.is_dir():
        return f"Folder not found: {folder}"
    items = sorted(folder.iterdir(), key=lambda p: p.stat().st_size if p.is_file() else 0, reverse=True)
    lines = [f"Folder: {folder} ({len(items)} items)"]
    for item in items[:15]:
        if item.is_dir():
            lines.append(f"  [DIR]  {item.name}/")
        else:
            size_kb = item.stat().st_size / 1024
            lines.append(f"  [FILE] {item.name} ({size_kb:.1f} KB)")
    if len(items) > 15:
        lines.append(f"  ... and {len(items) - 15} more items.")
    return "\n".join(lines)


def _collision_safe_dest(dst: Path, reserved: set[Path]) -> Path:
    """Append _1, _2, ... before file suffix if destination exists or is already planned."""
    candidate = dst
    counter = 1
    while candidate.exists() or candidate in reserved:
        candidate = dst.with_name(f"{dst.stem}_{counter}{dst.suffix}")
        counter += 1
    reserved.add(candidate)
    return candidate


def plan_folder_organization(folder_str: str) -> Tuple[Path, List[Tuple[Path, Path]], str]:
    """Build a non-destructive move plan without blocking on stdin."""
    folder = normalize_to_wsl_path(folder_str)
    if not folder.exists() or not folder.is_dir():
        return folder, [], f"Folder not found: {folder}"

    plan: List[Tuple[Path, Path]] = []
    reserved_dests: set[Path] = set()
    for item in sorted(folder.iterdir(), key=lambda p: p.name.lower()):
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        if ext in PROTECTED_EXTS:
            continue
        for group_name, exts in FILE_GROUPS.items():
            if ext in exts:
                raw_dst = folder / group_name / item.name
                safe_dst = _collision_safe_dest(raw_dst, reserved_dests)
                plan.append((item, safe_dst))
                break

    if not plan:
        return folder, [], f"Nothing to organize in {folder} (already clean or protected files only)."

    preview_lines = [f"NOVA plans to organize {len(plan)} file(s) in {folder}:"]
    for src, dst in plan[:10]:
        preview_lines.append(f"  {src.name}  ->  {dst.parent.name}/{dst.name}")
    if len(plan) > 10:
        preview_lines.append(f"  ... and {len(plan) - 10} more files.")
    return folder, plan, "\n".join(preview_lines)


def execute_folder_organization(plan: List[Tuple[Path, Path]]) -> str:
    """Execute a previously approved move plan with collision re-verification."""
    if not plan:
        return "Nothing to organize."
    moved = 0
    reserved_now: set[Path] = set()
    for src, dst in plan:
        src_p = Path(src)
        if not src_p.exists() or not src_p.is_file():
            continue
        final_dst = _collision_safe_dest(Path(dst), reserved_now)
        final_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_p), str(final_dst))
        moved += 1
    return f"Done! Organized {moved} file(s) cleanly with zero overwrites."


def organize_folder_safe(folder_str: str) -> str:
    """CLI wrapper: preview and safely organize files into clean subfolders with user approval."""
    _, plan, preview = plan_folder_organization(folder_str)
    if not plan:
        return preview

    print(f"\n[Safety Gate] {preview}")
    confirm = input("Approve moving these files? (y/n): ").strip().lower()
    if confirm != "y":
        return "Cancelled safely — zero files were moved."

    return execute_folder_organization(plan)


def free_web_search(query: str, max_results: int = 5) -> str:
    """100% free live internet search using DuckDuckGo with Hinglish query cleanup."""
    clean_q = _clean_search_query(query)
    try:
        from ddgs import DDGS  # type: ignore
        with DDGS() as ddgs:
            results = list(ddgs.text(clean_q, region="in-en", max_results=max_results))
            if not results and clean_q != query.strip():
                results = list(ddgs.text(query.strip(), max_results=max_results))
        if not results:
            return "No live search results found."
        lines = []
        for idx, r in enumerate(results, 1):
            lines.append(f"{idx}. {r.get('title', '')} — {r.get('body', '')} ({r.get('href', '')})")
        return "\n".join(lines)
    except Exception as exc:
        return f"Search unavailable ({exc}). Run: pip install ddgs"


# WMO weather interpretation codes used by Open-Meteo
_WMO_CONDITIONS = {
    0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "light freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "light freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains",
    80: "light rain showers", 81: "rain showers", 82: "violent rain showers",
    85: "light snow showers", 86: "heavy snow showers",
    95: "thunderstorm", 96: "thunderstorm with light hail", 99: "thunderstorm with heavy hail",
}


def lookup_weather(city: str, lang: str = "en") -> Tuple[bool, str]:
    """Current conditions for a city from Open-Meteo (free, no key). Returns (ok, text)."""
    name = (city or "").strip()
    if not name:
        return False, "Which city?" if lang != "hinglish" else "Kis city ka weather chahiye?"
    try:
        geo = requests.get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": name, "count": 1, "language": "en", "format": "json"},
            timeout=8,
        )
        geo.raise_for_status()
        places = geo.json().get("results") or []
        if not places:
            return False, f"Couldn't find a place called '{name}'."
        place = places[0]
        res = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,apparent_temperature,relative_humidity_2m,wind_speed_10m,weather_code",
                "timezone": "auto",
            },
            timeout=8,
        )
        res.raise_for_status()
        now = res.json()["current"]
        temp, feels = round(now["temperature_2m"], 1), round(now["apparent_temperature"], 1)
        humidity, wind = round(now["relative_humidity_2m"]), round(now["wind_speed_10m"])
        condition = _WMO_CONDITIONS.get(now["weather_code"], "unknown conditions")
        as_of = str(now["time"])[-5:]
    except requests.exceptions.RequestException as exc:
        return False, f"Weather service unavailable ({type(exc).__name__})."
    except (KeyError, TypeError, ValueError):
        return False, "The weather service returned an unexpected response."

    # The region is always shown so a same-named city elsewhere is easy to spot.
    region = ", ".join(dict.fromkeys(p for p in (place.get("admin1"), place.get("country")) if p))
    where = f"{place.get('name', name)} ({region})" if region else place.get("name", name)
    where = unicodedata.normalize("NFKD", where).encode("ascii", "ignore").decode()  # Virār -> Virar
    if lang == "hinglish":
        return True, (
            f"{where} me abhi {temp}°C hai, feels like {feels}°C. {condition.capitalize()}, "
            f"humidity {humidity}%, hawa {wind} km/h. ({as_of} local time)"
        )
    return True, (
        f"{where}: {temp}°C, feels like {feels}°C. {condition.capitalize()}, "
        f"humidity {humidity}%, wind {wind} km/h. (as of {as_of} local time)"
    )


def get_weather(city: str, lang: str = "en") -> str:
    """Current weather for a city as one readable line."""
    return lookup_weather(city, lang)[1]


def safe_open_linux_app(app_or_path: str) -> str:
    """Safely opens a folder, URL, or app after checking user confirmation (cross-platform Windows + Linux)."""
    if sys.platform == "win32":
        from win_bridge import launch_resolved_target, resolve_windows_launch_target

        resolved, label = resolve_windows_launch_target(app_or_path)
        if label.startswith("BLOCKED:"):
            return f"Blocked by security policy: {label.split(':', 1)[-1]}"
        if not resolved or label.startswith("NOT_FOUND:"):
            return f"Target not found: {app_or_path}"
        confirm = input(f"[Safety Gate] Allow NOVA to launch {label}? (y/n): ").strip().lower()
        if confirm != "y":
            return "Action cancelled by user."
        return launch_resolved_target(resolved, label)

    confirm = input(f"[Safety Gate] Allow NOVA to open '{app_or_path}'? (y/n): ").strip().lower()
    if confirm != "y":
        return "Action cancelled by user."
    subprocess.Popen(["xdg-open", app_or_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Opened {app_or_path} cleanly."
