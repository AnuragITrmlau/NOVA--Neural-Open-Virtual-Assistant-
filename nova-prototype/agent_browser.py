import json
import os
import re
import subprocess
import sys
import time
import requests
from playwright.sync_api import sync_playwright
from vision_eye import analyze_screen_fallback

OLLAMA_URL = "http://localhost:11434/api/generate"
MODEL = "qwen2.5:3b"
STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_status.json")

DOM_DISTILLER_JS = """
() => {
  document.querySelectorAll('[data-nova-id]').forEach(el => el.removeAttribute('data-nova-id'));

  const inputEls = Array.from(document.querySelectorAll('input:not([type="hidden"]), textarea, select'));
  const clickEls = Array.from(document.querySelectorAll('button, a[href], [role="button"], [role="link"]'));
  const allElements = [...inputEls, ...clickEls];

  const seen = new Set();
  const visibleItems = [];
  let idCounter = 1;

  for (const el of allElements) {
    if (seen.has(el)) continue;
    seen.add(el);

    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    if (rect.width <= 0 || rect.height <= 0 || style.visibility === 'hidden' || style.display === 'none') {
      continue;
    }

    const tag = el.tagName.toLowerCase();
    const type = el.getAttribute('type') || '';
    const placeholder = el.getAttribute('placeholder') || '';
    const aria = el.getAttribute('aria-label') || '';
    const name = el.getAttribute('name') || '';
    const text = (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 50);

    if (tag === 'a' && !text && !aria) continue;
    if ((tag === 'input' || tag === 'textarea') && !placeholder && !aria && !name) continue;

    el.setAttribute('data-nova-id', idCounter);

    let desc = `[${idCounter}] <${tag}`;
    if (type) desc += ` type="${type}"`;
    if (name) desc += ` name="${name}"`;
    if (placeholder) desc += ` placeholder="${placeholder}"`;
    if (aria) desc += ` aria="${aria}"`;
    desc += `>${text}</${tag}>`;

    visibleItems.push(desc);
    idCounter++;
    if (idCounter > 25) break;
  }
  return visibleItems.join('\\n');
}
"""


def _write_status(state: str, logs: list[str], summary: str = ""):
    try:
        with open(STATUS_FILE, "w", encoding="utf-8") as f:
            json.dump({"state": state, "logs": logs, "summary": summary}, f)
    except Exception:
        pass


def _is_wsl() -> bool:
    return "microsoft" in os.uname().release.lower() if hasattr(os, "uname") else False


def _extract_direct_search_query(goal: str) -> str | None:
    g = goal.strip()
    m = re.match(r"^(?:search(?:\s+for)?|find|look\s+up)\s+['\"]?(.+?)['\"]?$", g, re.IGNORECASE)
    if m and " and " not in g.lower() and " open " not in g.lower():
        return m.group(1).strip()
    return None


def _has_captcha(page) -> bool:
    try:
        url = page.url.lower()
        if "sorry/index" in url or "captcha" in url or "challenge" in url:
            return True
        body_text = (page.inner_text("body") or "").lower()[:1500]
        triggers = ("unusual traffic", "not a robot", "verify you are human", "complete the security check")
        return any(t in body_text for t in triggers)
    except Exception:
        return False


def ask_brain(goal: str, url: str, dom_snapshot: str, history: list) -> dict:
    prompt = f"""You are NOVA's browser automation brain.
Goal: {goal}
Current URL: {url}
History: {json.dumps(history[-3:])}

Elements:
{dom_snapshot}

Rules:
1. Pick exact numeric ID from Elements.
2. For <input>/<textarea>, use action "type" with "text" and "enter": true.
3. Use "click" ONLY on <a> or <button>.
4. If goal is already achieved (e.g. search results are visible), immediately return action "done" with a short "summary".
5. Return ONLY JSON: {{"thought":"...","action":"type|click|scroll|wait|done","id":1,"text":"...","enter":true,"summary":"..."}}
"""
    res = requests.post(
        OLLAMA_URL,
        json={
            "model": MODEL,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "keep_alive": "15m",
            "options": {"temperature": 0.0, "num_ctx": 2048, "num_predict": 120},
        },
        timeout=45,
    )
    return json.loads(res.json()["response"])


def highlight_element(page, nova_id: int):
    page.evaluate(f"""
    () => {{
      const el = document.querySelector('[data-nova-id="{nova_id}"]');
      if (el) {{
        el.scrollIntoView({{behavior: 'auto', block: 'center'}});
        el.style.outline = '3px solid #00ffcc';
        el.style.backgroundColor = 'rgba(0, 255, 204, 0.15)';
      }}
    }}
    """)


def _run_local_playwright(start_url: str, goal: str, max_steps: int = 5) -> str:
    logs = []
    history = []

    def add_log(msg: str, state: str = "running", summary: str = ""):
        print(msg, flush=True)
        logs.append(msg)
        _write_status(state, logs, summary)

    add_log(f"Launching Stealth Google Chrome -> {start_url}")

    # Persistent profile on Windows keeps cookies & avoids repeated Google CAPTCHAs
    user_data_dir = r"C:\Temp\nova_chrome_stealth" if os.name == "nt" else os.path.expanduser("~/.nova_chrome_stealth")
    os.makedirs(user_data_dir, exist_ok=True)

    with sync_playwright() as p:
        launch_args = [
            "--window-size=1280,820",
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
        ]
        try:
            context = p.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                channel="chrome",
                headless=False,
                args=launch_args,
                viewport={"width": 1280, "height": 800},
            )
        except Exception:
            context = p.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=False,
                args=launch_args,
                viewport={"width": 1280, "height": 800},
            )

        page = context.pages[0] if context.pages else context.new_page()
        page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")

        page.goto(start_url, wait_until="domcontentloaded", timeout=25000)
        page.wait_for_timeout(600)

        # Check CAPTCHA immediately after load
        if _has_captcha(page):
            add_log("CAPTCHA detected! Please solve it once in Chrome (waiting up to 25s)...", state="captcha")
            for _ in range(25):
                time.sleep(1)
                if not _has_captcha(page):
                    add_log("CAPTCHA cleared! Resuming task...")
                    break

        # Fast-path: direct search without CPU LLM delay
        direct_query = _extract_direct_search_query(goal)
        if direct_query:
            search_selectors = [
                'textarea[name="q"]',
                'input[name="q"]',
                'input[name="search_query"]',
                'input[type="search"]',
                'input[placeholder*="Search" i]',
            ]
            for sel in search_selectors:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible():
                    loc.evaluate("el => { el.style.outline = '3px solid #00ffcc'; el.style.backgroundColor = 'rgba(0, 255, 204, 0.15)'; }")
                    loc.fill(direct_query, timeout=3000)
                    loc.press("Enter")
                    page.wait_for_timeout(1500)

                    if _has_captcha(page):
                        add_log("Google asked for CAPTCHA after search — solve it once in Chrome (saved for future)!", state="captcha")
                        for _ in range(25):
                            time.sleep(1)
                            if not _has_captcha(page):
                                break

                    summary = f"Search completed for '{direct_query}' on {page.url}"
                    add_log(f"Done: {summary}", state="done", summary=summary)
                    # Keep browser open until user closes the Chrome window manually
                    try:
                        page.wait_for_event("close", timeout=0)
                    except Exception:
                        pass
                    return summary

        final_summary = "Completed browser steps."
        for step in range(1, max_steps + 1):
            if _has_captcha(page):
                add_log("CAPTCHA detected! Tick the checkbox in Chrome (waiting up to 25s)...", state="captcha")
                for _ in range(25):
                    time.sleep(1)
                    if not _has_captcha(page):
                        add_log("CAPTCHA cleared! Continuing...")
                        break

            add_log(f"Step {step}/{max_steps}: Reading page elements...")
            dom_snapshot = page.evaluate(DOM_DISTILLER_JS)

            if not dom_snapshot.strip():
                hint = analyze_screen_fallback(page, goal)
                add_log(f"Vision fallback hint: {hint}")
                history.append({"step": step, "action": "vision_fallback", "hint": hint})
                page.wait_for_timeout(1000)
                continue

            decision = ask_brain(goal, page.url, dom_snapshot, history)
            action = decision.get("action")
            add_log(f"Thought: {decision.get('thought', '')} -> Action: {action} (id={decision.get('id')})")

            if action == "done":
                final_summary = decision.get("summary") or "Goal completed."
                break

            if action == "scroll":
                delta = 600 if decision.get("direction", "down") == "down" else -600
                page.mouse.wheel(0, delta)
                page.wait_for_timeout(500)
                history.append({"step": step, "action": "scroll"})
                continue

            if action == "wait":
                page.wait_for_timeout(1000)
                history.append({"step": step, "action": "wait"})
                continue

            nova_id = decision.get("id")
            if nova_id:
                try:
                    locator = page.locator(f'[data-nova-id="{nova_id}"]').first
                    highlight_element(page, nova_id)
                    page.wait_for_timeout(250)

                    tag_name = locator.evaluate("el => el.tagName.toLowerCase()")
                    text_val = str(decision.get("text", "")).strip()

                    if tag_name not in ("input", "textarea") and action == "type":
                        action = "click"
                    if tag_name in ("input", "textarea") and action == "click":
                        action = "type"
                        if not text_val:
                            text_val = goal

                    el_text = (locator.inner_text() or "").lower()
                    if any(word in el_text for word in ["buy", "pay", "order", "delete", "submit", "checkout"]):
                        final_summary = f"Safety Gate paused at '{el_text}' for your manual click."
                        break

                    if action == "click":
                        locator.click(timeout=4000)
                        history.append({"step": step, "action": "click", "id": nova_id, "status": "ok"})
                    elif action == "type":
                        locator.fill(text_val, timeout=4000)
                        if decision.get("enter", True):
                            locator.press("Enter")
                        history.append({"step": step, "action": "type", "id": nova_id, "text": text_val, "status": "ok"})

                    page.wait_for_timeout(900)
                except Exception as e:
                    err_msg = str(e).splitlines()[0]
                    add_log(f"Step {step} retry: {err_msg}")
                    history.append({"step": step, "action": action, "id": nova_id, "error": err_msg})

        add_log(f"Done: {final_summary}", state="done", summary=final_summary)
        # Keep Chrome open until user closes it manually
        try:
            page.wait_for_event("close", timeout=0)
        except Exception:
            pass
        return final_summary


def run_multi_step_task(start_url: str, goal: str, max_steps: int = 5) -> str:
    _write_status("running", [f"Starting browser agent on {start_url} for: {goal}"], "")
    if _is_wsl():
        win_script = subprocess.check_output(["wslpath", "-w", os.path.abspath(__file__)]).decode().strip()
        win_user = subprocess.check_output(
            ["cmd.exe", "/c", "echo %USERNAME%"], stderr=subprocess.DEVNULL
        ).decode().strip()
        win_py_candidates = [
            f"/mnt/c/Users/{win_user}/AppData/Local/Programs/Python/Python312/python.exe",
            "/mnt/c/Python312/python.exe",
        ]
        win_py = next((p for p in win_py_candidates if os.path.exists(p)), None)

        if win_py:
            cmd = [win_py, win_script, "--worker", start_url, goal, str(max_steps)]
        else:
            cmd = ["cmd.exe", "/c", "py", "-3.12", win_script, "--worker", start_url, goal, str(max_steps)]

        subprocess.Popen(cmd)
        return f"Launched Stealth Chrome for: {goal}"

    return _run_local_playwright(start_url, goal, max_steps)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
        _run_local_playwright(sys.argv[2], sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else 5)
    else:
        run_multi_step_task("https://www.google.com", "Search for 'Python 3.13'")