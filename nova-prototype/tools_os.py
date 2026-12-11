"""
NOVA Phase 3 Safe OS & Web Tools (Files, Organizer, Live Web Search, App Opener)
Every modifying operation pauses for explicit Yes/No user confirmation.
"""
import re
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List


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
    """Strips Hinglish/English conversational fillers so DuckDuckGo returns crisp results."""
    q = re.sub(r"[?!.,\"']", " ", query.strip())
    fillers = (
        r"\b(kon hai|kaun hai|kya hai|ke baare mein|batao|bata|please|tell me about|"
        r"who is|what is|explain|search for|find)\b"
    )
    cleaned = re.sub(fillers, " ", q, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) >= 2 else query.strip()


def inspect_folder(folder_str: str) -> str:
    folder = Path(folder_str).expanduser().resolve()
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


def organize_folder_safe(folder_str: str) -> str:
    """Preview and safely organize files into clean subfolders with user approval."""
    folder = Path(folder_str).expanduser().resolve()
    if not folder.exists() or not folder.is_dir():
        return f"Folder not found: {folder}"

    plan: List[tuple] = []
    for item in folder.iterdir():
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        if ext in PROTECTED_EXTS:
            continue
        for group_name, exts in FILE_GROUPS.items():
            if ext in exts:
                plan.append((item, folder / group_name / item.name))
                break

    if not plan:
        return f"Nothing to organize in {folder} (already clean or protected files only)."

    print(f"\n[Safety Gate] NOVA plans to organize {len(plan)} file(s) in {folder}:")
    for src, dst in plan[:10]:
        print(f"  {src.name}  ->  {dst.parent.name}/{dst.name}")
    if len(plan) > 10:
        print(f"  ... and {len(plan) - 10} more files.")

    confirm = input("Approve moving these files? (y/n): ").strip().lower()
    if confirm != "y":
        return "Cancelled safely — zero files were moved."

    moved = 0
    for src, dst in plan:
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        moved += 1
    return f"Done! Organized {moved} file(s) cleanly."


def free_web_search(query: str, max_results: int = 5) -> str:
    """100% free live internet search using DuckDuckGo with Hinglish query cleanup."""
    clean_q = _clean_search_query(query)
    try:
        from ddgs import DDGS # type: ignore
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


def safe_open_linux_app(app_or_path: str) -> str:
    """Safely opens a Linux folder, URL, or app after checking user confirmation."""
    confirm = input(f"[Safety Gate] Allow NOVA to open '{app_or_path}'? (y/n): ").strip().lower()
    if confirm != "y":
        return "Action cancelled by user."
    subprocess.Popen(["xdg-open", app_or_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Opened {app_or_path} cleanly."