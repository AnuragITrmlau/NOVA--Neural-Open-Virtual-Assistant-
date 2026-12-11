#!/usr/bin/env bash
# ==============================================================================
# NOVA Phase 2 Quickstart Bundle — Creates/updates ./nova-prototype with all 5 files
# Run on Linux / WSL: bash nova_quickstart_bundle.sh
# ==============================================================================
set -e
mkdir -p nova-prototype
cd nova-prototype

cat << 'NOVA_EOF_SETUP' > "setup_nova.sh"
#!/usr/bin/env bash
# ==============================================================================
# NOVA (Neural Open Virtual Assistant) — Phase 2 Linux/WSL Setup Script
# Configured for: 8GB RAM Linux Laptop (CPU Only)
# Brain Model: qwen2.5:3b | Vision Fallback: moondream | Memory: nomic-embed-text
# ==============================================================================
set -e

echo "[1/5] Installing free Linux system dependencies..."
sudo apt update
sudo apt install -y python3-venv python3-pip curl git zstd xdotool xclip sqlite3

echo "[2/5] Checking Ollama local AI engine..."
if ! command -v ollama &> /dev/null; then
  curl -fsSL https://ollama.com/install.sh | sh
else
  echo "Ollama already installed: $(ollama --version)"
fi

# Start Ollama in the background if the local API is not responding (helpful on WSL)
if ! curl -s http://localhost:11434 > /dev/null 2>&1; then
  echo "Starting Ollama background server..."
  nohup ollama serve > /tmp/ollama.log 2>&1 &
  sleep 3
fi

echo "[3/5] Pulling CPU-safe free models for 8GB RAM (CPU)..."
export OLLAMA_MAX_LOADED_MODELS=1
ollama pull qwen2.5:3b
ollama pull nomic-embed-text
ollama pull moondream

echo "[4/5] Creating isolated Python virtual environment (.venv)..."
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt

echo "[5/5] Installing Playwright Chromium & system libraries..."
playwright install chromium
sudo .venv/bin/playwright install-deps chromium || true

echo ""
echo "NOVA Phase 2 is ready! Launch with:"
echo "  source .venv/bin/activate && python3 nova_agent.py"

NOVA_EOF_SETUP

cat << 'NOVA_EOF_AGENT' > "nova_agent.py"
"""
NOVA Phase-2 Working Prototype — Live Streaming + Real Browser Auto-Click + OS Tools + Self-Learning Brain
Hardware Profile: 8GB RAM Linux Laptop (CPU Only)
Run: python3 nova_agent.py
"""
import json
import sys
from typing import Dict, List, Optional
import requests
from playwright.sync_api import sync_playwright
from memory_brain import NovaMemoryBrain
from tools_os import free_web_search, inspect_folder, organize_folder_safe, safe_open_linux_app

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
BRAIN_MODEL = "qwen2.5:3b"

SYSTEM_PROMPT = """You are NOVA, a calm, beginner-friendly Linux Desktop AI assistant.
Always explain things in clear, simple everyday English using short numbered steps (1, 2, 3) with zero confusing jargon.
IMPORTANT RULES:
- When live website scan elements are provided, ONLY reference real buttons and regions found in that live scan — never guess outdated locations.
- When the user asks for code or a script, ALWAYS output the complete working code block clearly."""


def extract_live_elements(page, max_elements: int = 45) -> List[Dict[str, str]]:
    """Extracts live visible clickable buttons, links, and inputs with exact indices."""
    return page.evaluate("""(limit) => {
        const nodes = Array.from(document.querySelectorAll('button, a, input, select, [role="button"], [role="menuitem"]'));
        const visible = [];
        for (const el of nodes) {
            const rect = el.getBoundingClientRect();
            if (rect.width < 6 || rect.height < 6) continue;
            const text = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim().replace(/\s+/g, ' ');
            if (!text) continue;
            el.setAttribute('data-nova-id', String(visible.length + 1));
            const zone = rect.top < 110 ? 'Top Bar' : (rect.left < 280 ? 'Left Menu' : 'Main Area');
            visible.push({
                id: String(visible.length + 1),
                tag: el.tagName.toLowerCase(),
                label: text.slice(0, 60),
                zone: zone
            });
            if (visible.length >= limit) break;
        }
        return visible;
    }""", max_elements)


def scan_website_live(url: str) -> List[Dict[str, str]]:
    """Headless fast live DOM scan before explaining steps to the user."""
    print(f"\n[NOVA Live Eye] Scanning live layout of {url} ...")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1200)
        elements = extract_live_elements(page)
        browser.close()
    print(f"[NOVA Live Eye] Found {len(elements)} live interactive elements.")
    return elements


def execute_browser_action(url: str, goal: str, brain: NovaMemoryBrain) -> None:
    """
    Phase 2 Real Operator Mode: Opens a real browser window, scans live elements,
    lets Ollama pick the exact element ID, highlights it on screen, asks permission, and clicks it!
    """
    print(f"\n[NOVA Operator] Opening live browser for {url} ...")
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        page = browser.new_page(viewport={"width": 1280, "height": 800})
        page.goto(url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(1500)

        elements = extract_live_elements(page)
        brain.update_site_map(url, elements)
        ui_list = "\n".join(f"[{e['id']}] ({e['zone']}) {e['tag']}: {e['label']}" for e in elements)

        picker_prompt = (
            f"Pick the SINGLE best element ID number to accomplish this goal: '{goal}'.\n"
            f"Reply ONLY with valid JSON: {{"id": "number", "reason": "short plain explanation"}}\n\n"
            f"LIVE ELEMENTS:\n{ui_list}"
        )
        print("[NOVA Brain] Finding the exact live button on screen...")
        resp = requests.post(
            OLLAMA_CHAT_URL,
            json={
                "model": BRAIN_MODEL,
                "stream": False,
                "format": "json",
                "options": {"num_ctx": 4096, "temperature": 0.1},
                "messages": [{"role": "user", "content": picker_prompt}],
            },
            timeout=90,
        )
        resp.raise_for_status()
        choice = json.loads(resp.json()["message"]["content"])
        target_id = str(choice.get("id", ""))
        reason = choice.get("reason", "Matched live element")
        matched = next((e for e in elements if e["id"] == target_id), None)

        if not matched:
            print("[NOVA Operator] Could not confidently match a single element. Keeping browser open for manual view.")
            input("Press Enter to close browser...")
            browser.close()
            return

        # Visually highlight the chosen element in indigo on the live webpage
        page.eval_on_selector(
            f'[data-nova-id="{target_id}"]',
            "el => { el.style.outline = '4px solid #4338CA'; el.scrollIntoView({block: 'center'}); }",
        )
        print(f"\n[Safety Gate] NOVA highlighted [{target_id}] '{matched['label']}' in {matched['zone']}.")
        print(f"  Reason: {reason}")
        confirm = input("Click this button now? (y/n): ").strip().lower()
        if confirm == "y":
            page.click(f'[data-nova-id="{target_id}"]')
            page.wait_for_timeout(2000)
            print(f"[NOVA Operator] Clicked '{matched['label']}'! Current URL: {page.url}")
            input("Press Enter when you are done viewing the browser...")
        else:
            print("[NOVA Operator] Click cancelled safely.")
        browser.close()


def stream_local_ollama(
    user_prompt: str,
    learned_rules: List[Dict],
    live_elements: Optional[List[Dict]] = None,
    web_context: Optional[str] = None,
) -> str:
    """Streams Ollama tokens live to the terminal so replies feel fast and responsive."""
    context_parts = []
    if learned_rules:
        rules_text = "\n".join(f"- {r['rule']}" for r in learned_rules)
        context_parts.append(f"USER'S LEARNED PREFERENCES (follow unless writing full code):\n{rules_text}")
    if live_elements is not None:
        ui_lines = "\n".join(f"- [{e['zone']}] {e['tag']}: {e['label']}" for e in live_elements)
        context_parts.append(f"REAL-TIME LIVE WEBSITE ELEMENTS (VERIFIED RIGHT NOW):\n{ui_lines}")
    if web_context:
        context_parts.append(f"LIVE WEB SEARCH RESULTS:\n{web_context}")

    full_user_msg = "\n\n".join(context_parts + [f"USER REQUEST: {user_prompt}"])

    payload = {
        "model": BRAIN_MODEL,
        "stream": True,
        "options": {"num_ctx": 4096, "temperature": 0.25},
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": full_user_msg},
        ],
    }

    print("\nNOVA > ", end="", flush=True)
    full_reply = []
    with requests.post(OLLAMA_CHAT_URL, json=payload, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        for line in resp.iter_lines():
            if not line:
                continue
            chunk = json.loads(line.decode("utf-8"))
            token = chunk.get("message", {}).get("content", "")
            if token:
                sys.stdout.write(token)
                sys.stdout.flush()
                full_reply.append(token)
    print()
    return "".join(full_reply)


def main() -> None:
    brain = NovaMemoryBrain()
    print("==================================================================")
    print(f" NOVA Phase 2 Active | Local Model: {BRAIN_MODEL} (Live Streaming)")
    print(" Commands:")
    print("   scan <https://url> <question>  -> Live-scan website & explain")
    print("   do <https://url> <goal>        -> Open browser, highlight & click")
    print("   search <topic>                 -> Free live DuckDuckGo search")
    print("   files <folder>                 -> Inspect folder contents")
    print("   organize <folder>              -> Safely organize folder files")
    print("   open <path_or_url>             -> Open with safety gate")
    print("   teach <rule>                   -> Teach NOVA permanently")
    print("   memory / forget <id>           -> View or remove saved rules")
    print("   quit                           -> Exit")
    print("==================================================================")

    last_prompt = ""
    while True:
        try:
            raw = input("\nYou > ").strip()
        except (KeyboardInterrupt, EOFError):
            break
        if not raw:
            continue
        if raw.lower() in {"quit", "exit"}:
            break

        if raw.lower() == "memory":
            saved = brain.list_rules()
            if not saved:
                print("[NOVA Brain] No saved rules yet.")
            for r in saved:
                print(f"  #{r['id']} ({r['category']}, hits={r['hits']}): {r['rule']}")
            continue

        if raw.lower().startswith("forget "):
            try:
                rid = int(raw.split(" ", 1)[1].strip())
                ok = brain.forget_rule(rid)
                print(f"[NOVA Brain] Rule #{rid} removed." if ok else f"[NOVA Brain] Rule #{rid} not found.")
            except ValueError:
                print("Usage: forget <rule_id>")
            continue

        if raw.lower().startswith("teach "):
            rule = raw[6:].strip()
            brain.remember_correction(last_prompt or "general preference", rule)
            print("[NOVA Brain] Saved permanently! I will apply this rule automatically.")
            continue

        if raw.lower().startswith("files "):
            print(inspect_folder(raw[6:].strip()))
            continue

        if raw.lower().startswith("organize "):
            print(organize_folder_safe(raw[9:].strip()))
            continue

        if raw.lower().startswith("open "):
            print("[NOVA OS]", safe_open_linux_app(raw[5:].strip()))
            continue

        if raw.lower().startswith("do "):
            parts = raw.split(" ", 2)
            if len(parts) < 3:
                print("Usage: do https://github.com click Sign up")
                continue
            try:
                execute_browser_action(parts[1], parts[2], brain)
            except Exception as exc:
                print(f"[NOVA Operator Error] {exc}")
            continue

        live_ui = None
        web_results = None
        question = raw

        if raw.lower().startswith("search "):
            query = raw[7:].strip()
            print(f"[NOVA Search] Searching live web for '{query}'...")
            web_results = free_web_search(query)
            question = f"Answer clearly using these live search results: {query}"
        elif raw.lower().startswith("scan "):
            parts = raw.split(" ", 2)
            if len(parts) < 3:
                print("Usage: scan https://example.com How do I find settings?")
                continue
            url, question = parts[1], parts[2]
            live_ui = scan_website_live(url)
            prev_ui = brain.update_site_map(url, live_ui)
            if prev_ui and prev_ui != live_ui:
                print("[NOVA Live Eye] Website UI change detected! Updated local map automatically.")

        last_prompt = question
        rules = brain.recall_relevant_rules(question)
        if rules:
            print(f"[NOVA Brain] Applying {len(rules)} learned memory rule(s)...")

        try:
            stream_local_ollama(question, rules, live_ui, web_results)
        except requests.exceptions.ConnectionError:
            print("\n[Error] Ollama is not running. Start it with: nohup ollama serve &")


if __name__ == "__main__":
    main()

NOVA_EOF_AGENT

cat << 'NOVA_EOF_TOOLS' > "tools_os.py"
"""
NOVA Phase 2 Safe OS & Web Tools (Files, Organizer, Live Web Search, App Opener)
Every modifying operation pauses for explicit Yes/No user confirmation.
"""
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
    """100% free live internet search using DuckDuckGo (no API key needed)."""
    try:
        from ddgs import DDGS
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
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

NOVA_EOF_TOOLS

cat << 'NOVA_EOF_MEMORY' > "memory_brain.py"
"""
NOVA Self-Learning Local Brain (SQLite + Local Ollama Embeddings)
Stores verified website UI maps, user preferences, and high-priority corrections.
Zero cloud cost — runs 100% offline on Linux / WSL.
"""
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional
import requests

OLLAMA_URL = "http://localhost:11434"
EMBED_MODEL = "nomic-embed-text"
DB_PATH = Path("nova_brain.db")
EXPORT_PATH = Path("training_data.jsonl")


def cosine_similarity(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(y * y for y in b))
    return dot / (mag_a * mag_b) if mag_a and mag_b else 0.0


class NovaMemoryBrain:
    def __init__(self, db_path: Path = DB_PATH):
        self.conn = sqlite3.connect(db_path)
        self._init_tables()

    def _init_tables(self) -> None:
        cur = self.conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS learned_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trigger_text TEXT NOT NULL,
                learned_rule TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'correction',
                embedding_json TEXT,
                times_applied INTEGER DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS site_maps (
                url TEXT PRIMARY KEY,
                elements_json TEXT NOT NULL,
                scanned_at TEXT NOT NULL
            )
        """)
        self.conn.commit()

    def _embed(self, text: str) -> List[float]:
        try:
            resp = requests.post(
                f"{OLLAMA_URL}/api/embeddings",
                json={"model": EMBED_MODEL, "prompt": text},
                timeout=20,
            )
            resp.raise_for_status()
            return resp.json().get("embedding", [])
        except Exception:
            return []

    def remember_correction(self, trigger: str, correction: str, category: str = "correction") -> None:
        """Save a permanent user correction and log it for future LoRA distillation."""
        now = datetime.now(timezone.utc).isoformat()
        vec = self._embed(f"{trigger} {correction}")
        self.conn.execute(
            "INSERT INTO learned_rules (trigger_text, learned_rule, category, embedding_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (trigger.strip(), correction.strip(), category, json.dumps(vec), now),
        )
        self.conn.commit()

        sample = {
            "instruction": trigger.strip(),
            "preferred_behavior": correction.strip(),
            "recorded_at": now,
        }
        with EXPORT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample, ensure_ascii=False) + "\n")

    def list_rules(self) -> List[Dict]:
        rows = self.conn.execute(
            "SELECT id, trigger_text, learned_rule, category, times_applied FROM learned_rules ORDER BY id DESC"
        ).fetchall()
        return [
            {"id": r[0], "trigger": r[1], "rule": r[2], "category": r[3], "hits": r[4]}
            for r in rows
        ]

    def forget_rule(self, rule_id: int) -> bool:
        cur = self.conn.execute("DELETE FROM learned_rules WHERE id = ?", (rule_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def recall_relevant_rules(self, user_query: str, top_k: int = 3) -> List[Dict]:
        """Find the closest learned preferences/corrections for the current user request."""
        query_vec = self._embed(user_query)
        rows = self.conn.execute(
            "SELECT id, trigger_text, learned_rule, category, embedding_json, times_applied FROM learned_rules"
        ).fetchall()

        scored = []
        query_words = set(user_query.lower().split())
        for row in rows:
            rule_id, trigger, rule, cat, emb_json, applied = row
            score = 0.0
            if query_vec and emb_json:
                score = cosine_similarity(query_vec, json.loads(emb_json))
            overlap = len(query_words & set(f"{trigger} {rule}".lower().split()))
            score = max(score, min(0.95, overlap * 0.25))
            if score >= 0.45:
                scored.append((score, {"id": rule_id, "trigger": trigger, "rule": rule, "category": cat}))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_matches = [item[1] for item in scored[:top_k]]
        for match in top_matches:
            self.conn.execute(
                "UPDATE learned_rules SET times_applied = times_applied + 1 WHERE id = ?",
                (match["id"],),
            )
        self.conn.commit()
        return top_matches

    def update_site_map(self, url: str, elements: List[Dict]) -> Optional[List[Dict]]:
        """Compare live scanned elements against previous snapshot and update cache."""
        row = self.conn.execute("SELECT elements_json FROM site_maps WHERE url = ?", (url,)).fetchone()
        previous = json.loads(row[0]) if row else None
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "INSERT OR REPLACE INTO site_maps (url, elements_json, scanned_at) VALUES (?, ?, ?)",
            (url, json.dumps(elements, ensure_ascii=False), now),
        )
        self.conn.commit()
        return previous

NOVA_EOF_MEMORY

cat << 'NOVA_EOF_REQS' > "requirements.txt"
# 100% Free & Open-Source Dependencies for NOVA Phase 2
requests>=2.32.0
playwright>=1.49.0
pyautogui>=0.9.54
pillow>=10.4.0
ddgs>=9.0.0

NOVA_EOF_REQS

chmod +x setup_nova.sh
echo ""
echo "Updated ./nova-prototype with all 5 Phase-2 files!"
echo "If already set up, run: cd nova-prototype && source .venv/bin/activate && pip install -r requirements.txt && python3 nova_agent.py"
echo "For fresh install, run: cd nova-prototype && ./setup_nova.sh"
