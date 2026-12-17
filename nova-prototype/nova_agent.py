"""
NOVA Phase-3 Working Prototype — Multi-Step Browser Agent + Auto Live Search + OS Tools + Self-Learning Brain
Hardware Profile: 8GB RAM Linux Laptop (CPU Only)
Run: python3 nova_agent.py
"""
import concurrent.futures
import json
import re
import sys
from datetime import datetime
from typing import Dict, List, Optional
import requests
from playwright.sync_api import sync_playwright
from memory_brain import NovaMemoryBrain
from tools_os import free_web_search, inspect_folder, organize_folder_safe, safe_open_linux_app
from agent_browser import run_multi_step_task
from core.action_loader import match_and_run_action, reload_actions
from core.plugin_loader import reload_plugins
from core.router import execute_shell_command, route_command

OLLAMA_CHAT_URL = "http://localhost:11434/api/chat"
BRAIN_MODEL = "qwen2.5:3b"

SYSTEM_PROMPT = """You are NOVA, a calm, smart Linux Desktop AI assistant.
Reply in the same language style the user uses (simple English or natural Hinglish) using clear, short numbered steps (1, 2, 3) with zero confusing jargon.
IMPORTANT RULES:
- When live website scan elements are provided, ONLY reference real buttons and regions found in that live scan — never guess outdated locations.
- When LIVE WEB SEARCH RESULTS are provided, use them directly to give an accurate, up-to-date answer. Never claim you lack internet access when search results are provided.
- When the user asks for code or a script, ALWAYS output the complete working code block clearly."""


def needs_live_search(query: str) -> bool:
    """Detects if a normal chat prompt needs real-time DuckDuckGo web search."""
    q = query.lower().strip()
    if len(q.split()) < 2:
        return False
    # Coding requests ko web search par mat bhejo
    code_hints = ("write a python", "write code", "fix this error", "traceback", "script for", "function to")
    if any(c in q for c in code_hints):
        return False

    search_triggers = (
        "who is", "kon hai", "kaun hai", "what is the latest", "latest", "news",
        "current", "today", "price of", "weather", "score", "release date",
        "2025", "2026", "update on", "tell me about", "ke baare mein", "kya hai"
    )
    return any(trigger in q for trigger in search_triggers)


def extract_live_elements(page, max_elements: int = 45) -> List[Dict[str, str]]:
    """Extracts live visible clickable buttons, links, and inputs with exact indices."""
    return page.evaluate(r"""(limit) => {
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


_LIVE_TIME_RE = re.compile(
    r"^(?:(?:hey\s+nova|nova|please|can\s+you|tell\s+me)\s+)*"
    r"(?:"
    r"(?:what(?:'s|s|\s+is)\s+(?:the\s+)?(?:current\s+)?(?:local\s+)?(?:time|date)(?:\s+(?:now|today|right\s+now))?)"
    r"|(?:what\s+time\s+is\s+it(?:\s+now|\s+right\s+now)?)"
    r"|(?:what\s+day\s+is\s+(?:it|today))"
    r"|(?:(?:current|local)\s+(?:time|date)(?:\s+now)?)"
    r"|(?:(?:time|date)\s+(?:now|today))"
    r"|(?:today(?:'s|s)?\s+date)"
    r"|(?:abhi\s+(?:kya\s+)?time\s+hai|kitne\s+baje\s+hai|aaj\s+(?:kya\s+|ki\s+)?(?:date|tarikh)\s*(?:kya\s*)?hai)"
    r")$",
    re.IGNORECASE,
)


def _get_live_datetime_answer(text: str) -> Optional[str]:
    if not _LIVE_TIME_RE.match(text.strip().rstrip(".!?")):
        return None
    now = datetime.now()
    return f"Current local date & time: {now.strftime('%A, %B %d, %Y — %I:%M:%S %p')}"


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

    now_str = datetime.now().strftime("%A, %B %d, %Y %I:%M %p")
    payload = {
        "model": BRAIN_MODEL,
        "stream": True,
        "options": {"num_ctx": 4096, "temperature": 0.25},
        "messages": [
            {"role": "system", "content": f"{SYSTEM_PROMPT}\nCurrent local date & time: {now_str}"},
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


_BROWSER_TRIGGER_RE = re.compile(
    r"\b(?:go\s+to|browse(?:\s+to)?|visit|navigate\s+to|click\s+on|fill\s+form\s+on)\b",
    re.IGNORECASE,
)


def _parse_browser_intent(text: str):
    """Return (url, goal) for natural-language browser phrases, else (None, None)."""
    # Explicit http/https URL + a browser verb
    m = re.search(r"https?://\S+", text)
    if m and _BROWSER_TRIGGER_RE.search(text):
        return m.group(0).rstrip(".,;"), text
    # "go to X.tld" / "browse X.tld" without explicit scheme
    m2 = re.search(
        r"\b(?:go\s+to|browse(?:\s+to)?|visit|navigate\s+to)\s+((?:www\.)?[\w-]+\.[\w.]{2,}(?:/\S*)?)",
        text,
        re.IGNORECASE,
    )
    if m2:
        url = m2.group(1).rstrip(".,;")
        if not url.startswith(("http://", "https://")):
            url = "https://" + url
        return url, text
    return None, None


def _run_browser_safe(url: str, goal: str, timeout: int = 120) -> str:
    """run_multi_step_task with an outer wall-clock timeout and clean error string."""
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
        fut = ex.submit(run_multi_step_task, url, goal)
        try:
            return fut.result(timeout=timeout)
        except concurrent.futures.TimeoutError:
            return f"Browser task timed out after {timeout}s."
        except Exception as exc:
            return f"Browser error: {str(exc).splitlines()[0]}"


def main() -> None:
    brain = NovaMemoryBrain()
    loaded_actions = reload_actions()
    loaded_plugins = reload_plugins()
    print("==================================================================")
    print(f" NOVA Phase 3 Active | Local Model: {BRAIN_MODEL} (Multi-Step + Auto-Search)")
    print(f" Loaded Actions: {', '.join(loaded_actions.keys()) or 'none'} | Plugins: {len(loaded_plugins)}")
    print(" Commands:")
    print("   scan <https://url> <question>  -> Live-scan website & explain")
    print("   do <https://url> <goal>        -> Multi-step browser automation")
    print("   search <topic>                 -> Force live DuckDuckGo search")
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
                print("Usage: do https://duckduckgo.com Search for Linux kernel latest release")
                continue
            url_arg = parts[1]
            if not url_arg.startswith(("http://", "https://")):
                url_arg = "https://" + url_arg
            try:
                run_multi_step_task(url_arg, parts[2])
            except Exception as exc:
                print(f"[NOVA Operator Error] {exc}")
            continue

        if raw.lower().startswith("scan "):
            parts = raw.split(" ", 2)
            if len(parts) < 3:
                print("Usage: scan https://example.com How do I find settings?")
                continue
            url, question = parts[1], parts[2]
            live_ui = scan_website_live(url)
            prev_ui = brain.update_site_map(url, live_ui)
            if prev_ui and prev_ui != live_ui:
                print("[NOVA Live Eye] Website UI change detected! Updated local map automatically.")
            rules = brain.recall_relevant_rules(question)
            try:
                stream_local_ollama(question, rules, live_ui, None)
            except requests.exceptions.ConnectionError:
                print("\n[Error] Ollama is not running. Start it with: nohup ollama serve &")
            continue

        if raw.lower() in {"reload actions", "reload plugins"}:
            acts = reload_actions()
            plgs = reload_plugins()
            print(f"[NOVA Loader] Reloaded {len(acts)} action(s) and {len(plgs)} plugin(s).")
            continue

        routed = route_command(raw, brain=brain, execute_llm=False)
        routed_data = routed.get("data") or {}

        if routed.get("source") == "browser" and routed_data.get("gate"):
            gate = routed_data["gate"]
            print(f"[NOVA Browser] Starting task on {gate['url']} ...")
            result = _run_browser_safe(gate["url"], gate["goal"])
            print(f"[NOVA Browser] Done: {result}")
            continue

        if routed.get("requires_approval") and routed_data.get("gate") and not routed_data.get("messages"):
            gate = routed_data["gate"]
            confirm = input(f"[Safety Gate] {gate['message']} (y/n): ").strip().lower()
            if confirm != "y":
                print("Cancelled safely.")
            elif gate.get("kind") == "open":
                from win_bridge import launch_resolved_target
                print(launch_resolved_target(gate["resolved_target"], gate["label"]))
            elif gate.get("kind") == "organize":
                from tools_os import execute_folder_organization
                from pathlib import Path
                print(execute_folder_organization([(Path(s), Path(d)) for s, d in gate["plan"]]))
            elif gate.get("kind") == "run_shell":
                _, out = execute_shell_command(gate.get("shell", "bash"), gate.get("command", ""))
                print(out)
            continue

        messages = routed_data.get("messages")
        if not messages:
            print(f"\nNOVA ({routed.get('source', 'core')}) > {routed.get('text', '')}")
            continue

        last_prompt = raw
        try:
            payload = {
                "model": BRAIN_MODEL,
                "stream": True,
                "options": {"num_ctx": int(routed_data.get("num_ctx") or 2048), "temperature": 0.25},
                "messages": messages,
            }
            print("\nNOVA > ", end="", flush=True)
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
            print()
        except requests.exceptions.ConnectionError:
            print("\n[Error] Ollama is not running. Start it with: nohup ollama serve &")


if __name__ == "__main__":
    main()