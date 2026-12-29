import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import requests
from playwright.sync_api import sync_playwright
from core.llm import OLLAMA_MODEL as MODEL
from vision_eye import analyze_screen_fallback

CDP_PORT = 9222
CDP_URL = f"http://127.0.0.1:{CDP_PORT}"
STATUS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent_status.json")

RISKY_BROWSER_WORDS = (
    "buy",
    "pay",
    "order",
    "delete",
    "submit",
    "checkout",
    "purchase",
    "confirm",
    "remove",
    "transfer",
    "place order",
)

_BRIDGE_LOCK = threading.Lock()
_BRIDGE_PORT: int | None = None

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
    const elId = el.id || '';
    const placeholder = el.getAttribute('placeholder') || '';
    const aria = el.getAttribute('aria-label') || '';
    const name = el.getAttribute('name') || '';
    const labelTxt = (el.labels && el.labels.length
      ? Array.from(el.labels).map(l => l.innerText || l.textContent || '').join(' ')
      : ''
    ).trim().replace(/\\s+/g, ' ').slice(0, 50);
    const text = (el.innerText || el.value || '').trim().replace(/\\s+/g, ' ').slice(0, 50);

    if (tag === 'a' && !text && !aria && !labelTxt) continue;
    if ((tag === 'input' || tag === 'textarea') && !placeholder && !aria && !name && !elId && !labelTxt) continue;

    el.setAttribute('data-nova-id', idCounter);

    let desc = `[${idCounter}] <${tag}`;
    if (elId) desc += ` id="${elId}"`;
    if (type) desc += ` type="${type}"`;
    if (name) desc += ` name="${name}"`;
    if (labelTxt) desc += ` label="${labelTxt}"`;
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


def _get_ollama_generate_url() -> str:
    base = os.environ.get("NOVA_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
    return f"{base}/api/generate"


def _write_status(state: str, logs: list[str], summary: str = ""):
    tmp_path = f"{STATUS_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump({"state": state, "logs": logs, "summary": summary}, f)
        os.replace(tmp_path, STATUS_FILE)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except OSError:
            pass


def _is_wsl() -> bool:
    return "microsoft" in os.uname().release.lower() if hasattr(os, "uname") else False


def _is_tcp_port_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _pipe_sockets(src: socket.socket, dst: socket.socket):
    try:
        while True:
            chunk = src.recv(16384)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass


def _ensure_wsl_ollama_bridge(wsl_ip: str) -> str:
    """
    Returns an HTTP Ollama base URL reachable from the Windows host.
    If WSL2's ollama daemon is bound strictly to 127.0.0.1:11434, starts a lightweight
    in-process TCP forwarder on (wsl_ip, ephemeral_port) -> (127.0.0.1, 11434).
    """
    global _BRIDGE_PORT
    if _is_tcp_port_open(wsl_ip, 11434, timeout=0.35):
        return f"http://{wsl_ip}:11434"

    with _BRIDGE_LOCK:
        if _BRIDGE_PORT and _is_tcp_port_open(wsl_ip, _BRIDGE_PORT, timeout=0.25):
            return f"http://{wsl_ip}:{_BRIDGE_PORT}"

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((wsl_ip, 0))
        srv.listen(16)
        _BRIDGE_PORT = srv.getsockname()[1]

        def _accept_loop():
            while True:
                try:
                    client_sock, _ = srv.accept()
                    upstream = socket.create_connection(("127.0.0.1", 11434), timeout=5.0)
                    threading.Thread(target=_pipe_sockets, args=(client_sock, upstream), daemon=True).start()
                    threading.Thread(target=_pipe_sockets, args=(upstream, client_sock), daemon=True).start()
                except OSError:
                    try:
                        client_sock.close()
                    except Exception:
                        pass

        threading.Thread(target=_accept_loop, daemon=True).start()
        return f"http://{wsl_ip}:{_BRIDGE_PORT}"


def _resolve_wsl_eth0_ip() -> str:
    try:
        out = subprocess.check_output(["hostname", "-I"], text=True, timeout=3).strip()
        for tok in out.split():
            if re.match(r"^\d+\.\d+\.\d+\.\d+$", tok) and not tok.startswith("127."):
                return tok
    except Exception:
        pass
    return "127.0.0.1"


def _resolve_windows_python_cmd() -> list[str]:
    """Locate a Windows Python 3.12/3.13/3.14 executable directly without cmd.exe /c shell parsing."""
    win_user = ""
    whoami_exe = "/mnt/c/Windows/System32/whoami.exe"
    if os.path.exists(whoami_exe):
        try:
            raw_who = subprocess.check_output([whoami_exe], text=True, stderr=subprocess.DEVNULL, timeout=4).strip()
            win_user = raw_who.split("\\")[-1].strip()
        except Exception:
            win_user = ""

    candidates: list[str] = []
    for ver in ("312", "313", "314"):
        if win_user:
            candidates.append(f"/mnt/c/Users/{win_user}/AppData/Local/Programs/Python/Python{ver}/python.exe")
        candidates.append(f"/mnt/c/Python{ver}/python.exe")

    existing = [p for p in candidates if os.path.exists(p)]
    for py_exe in existing:
        site_pkgs = os.path.join(os.path.dirname(py_exe), "Lib", "site-packages", "playwright")
        if os.path.isdir(site_pkgs):
            return [py_exe]
    if existing:
        return [existing[0]]

    py_launcher = "/mnt/c/Windows/py.exe"
    if os.path.exists(py_launcher):
        return [py_launcher, "-3"]

    found = shutil.which("python.exe")
    if found:
        return [found]
    raise RuntimeError("No Windows Python 3.12/3.13/3.14 installation found.")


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


def _has_risky_browser_keyword(label_text: str) -> bool:
    low = (label_text or "").lower()
    return any(re.search(rf"\b{re.escape(word)}\b", low) for word in RISKY_BROWSER_WORDS)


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
        _get_ollama_generate_url(),
        json={
            "model": MODEL,
            "prompt": prompt,
            "format": "json",
            "stream": False,
            "keep_alive": "5m",
            "options": {"temperature": 0.0, "num_ctx": 2048, "num_predict": 120},
        },
        timeout=45,
    )
    res.raise_for_status()
    return json.loads(res.json().get("response", "{}"))


def highlight_element(page, nova_id: int):
    safe_id = str(int(nova_id))
    page.evaluate(
        """(idStr) => {
          const el = document.querySelector(`[data-nova-id="${idStr}"]`);
          if (el) {
            el.scrollIntoView({behavior: 'auto', block: 'center'});
            el.style.outline = '3px solid #00ffcc';
            el.style.backgroundColor = 'rgba(0, 255, 204, 0.15)';
          }
        }""",
        safe_id,
    )


def _get_composite_element_label(locator) -> str:
    return locator.evaluate(
        """el => [
            el.innerText,
            el.value,
            el.getAttribute('aria-label'),
            el.getAttribute('title'),
            el.getAttribute('name'),
            el.id,
            el.labels ? Array.from(el.labels).map(l => l.innerText || l.textContent || '').join(' ') : ''
        ].filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim().toLowerCase()"""
    )


def _get_enclosing_form_submit_label(locator) -> str:
    return locator.evaluate(
        """el => {
            const form = el.closest('form');
            if (!form) return '';
            const btns = Array.from(form.querySelectorAll('button[type="submit"], input[type="submit"], input[type="button"], button:not([type])'));
            return btns.map(b => [
                b.innerText,
                b.value,
                b.getAttribute('aria-label'),
                b.getAttribute('title'),
                b.getAttribute('name'),
                b.id
            ].filter(Boolean).join(' ')).join(' ').replace(/\\s+/g, ' ').trim().toLowerCase();
        }"""
    )


def _run_local_playwright(start_url: str, goal: str, max_steps: int = 5, keep_open: bool = False) -> str:
    logs: list[str] = []
    history: list[dict] = []

    def add_log(msg: str, state: str = "running", summary: str = ""):
        print(msg, flush=True)
        logs.append(msg)
        _write_status(state, logs, summary)

    add_log(f"Launching Stealth Google Chrome -> {start_url}")

    user_data_dir = r"C:\Temp\nova_chrome_stealth" if os.name == "nt" else os.path.expanduser("~/.nova_chrome_stealth")
    os.makedirs(user_data_dir, exist_ok=True)

    try:
        with sync_playwright() as p:
            attached_over_cdp = False
            context = None
            try:
                if _is_tcp_port_open("127.0.0.1", CDP_PORT):
                    try:
                        browser = p.chromium.connect_over_cdp(CDP_URL)
                        context = browser.contexts[0] if browser.contexts else browser.new_context(
                            viewport={"width": 1280, "height": 800}
                        )
                        page = context.new_page()
                        attached_over_cdp = True
                        add_log(f"Attached to existing Stealth Chrome via CDP (port {CDP_PORT}) in a new tab.")
                    except Exception:
                        attached_over_cdp = False

                if not attached_over_cdp:
                    launch_args = [
                        f"--remote-debugging-port={CDP_PORT}",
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
                        fallback_dir = f"{user_data_dir}_{os.getpid()}"
                        os.makedirs(fallback_dir, exist_ok=True)
                        try:
                            context = p.chromium.launch_persistent_context(
                                user_data_dir=fallback_dir,
                                channel="chrome",
                                headless=False,
                                args=[a for a in launch_args if not a.startswith("--remote-debugging-port")],
                                viewport={"width": 1280, "height": 800},
                            )
                        except Exception:
                            context = p.chromium.launch_persistent_context(
                                user_data_dir=fallback_dir,
                                headless=False,
                                args=[a for a in launch_args if not a.startswith("--remote-debugging-port")],
                                viewport={"width": 1280, "height": 800},
                            )
                    page = context.pages[0] if context.pages else context.new_page()

                page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
                page.goto(start_url, wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(600)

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
                            if keep_open and not attached_over_cdp:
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

                    raw_nova_id = decision.get("id")
                    if raw_nova_id is not None:
                        try:
                            nova_id = int(str(raw_nova_id).strip())
                        except (TypeError, ValueError):
                            history.append({"step": step, "action": action, "error": f"Invalid non-integer id: {raw_nova_id!r}"})
                            continue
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

                            el_label = _get_composite_element_label(locator)
                            if action == "click" and _has_risky_browser_keyword(el_label):
                                final_summary = f"Safety Gate paused at '{el_label[:80]}' for your manual click."
                                break

                            if action == "click":
                                locator.click(timeout=4000)
                                history.append({"step": step, "action": "click", "id": nova_id, "status": "ok"})
                            elif action == "type":
                                locator.fill(text_val, timeout=4000)
                                if decision.get("enter", True):
                                    form_submit_label = _get_enclosing_form_submit_label(locator)
                                    if _has_risky_browser_keyword(el_label) or _has_risky_browser_keyword(form_submit_label):
                                        gate_target = (form_submit_label or el_label)[:80]
                                        final_summary = f"Safety Gate paused before submitting '{gate_target}' for your manual review."
                                        break
                                    locator.press("Enter")
                                history.append({"step": step, "action": "type", "id": nova_id, "text": text_val, "status": "ok"})

                            page.wait_for_timeout(900)
                        except Exception as e:
                            err_msg = str(e).splitlines()[0]
                            add_log(f"Step {step} retry: {err_msg}")
                            history.append({"step": step, "action": action, "id": nova_id, "error": err_msg})

                add_log(f"Done: {final_summary}", state="done", summary=final_summary)
                if keep_open and not attached_over_cdp:
                    try:
                        page.wait_for_event("close", timeout=0)
                    except Exception:
                        pass
                return final_summary
            finally:
                if context is not None and not attached_over_cdp:
                    try:
                        context.close()
                    except Exception:
                        pass
    except Exception as exc:
        err_summary = f"Browser task failed: {str(exc).splitlines()[0]}"
        add_log(err_summary, state="done", summary=err_summary)
        return err_summary


def run_multi_step_task(start_url: str, goal: str, max_steps: int = 5) -> str:
    _write_status("running", [f"Starting browser agent on {start_url} for: {goal}"], "")
    if _is_wsl():
        try:
            win_script = subprocess.check_output(["wslpath", "-w", os.path.abspath(__file__)], text=True).strip()
            wsl_ip = _resolve_wsl_eth0_ip()
            ollama_url = _ensure_wsl_ollama_bridge(wsl_ip)
            win_py_cmd = _resolve_windows_python_cmd()

            worker_env = os.environ.copy()
            worker_env["NOVA_OLLAMA_URL"] = ollama_url
            existing_wslenv = worker_env.get("WSLENV", "")
            worker_env["WSLENV"] = f"{existing_wslenv}:NOVA_OLLAMA_URL" if existing_wslenv else "NOVA_OLLAMA_URL"

            cmd = [
                *win_py_cmd,
                win_script,
                "--worker",
                start_url,
                goal,
                str(max_steps),
                "--ollama-url",
                ollama_url,
            ]
            subprocess.Popen(cmd, env=worker_env)
            return f"Launched Stealth Chrome for: {goal}"
        except Exception as exc:
            err_summary = f"Failed to launch Windows browser worker: {exc}"
            _write_status("done", [err_summary], summary=err_summary)
            return err_summary

    return _run_local_playwright(start_url, goal, max_steps)


if __name__ == "__main__":
    if len(sys.argv) >= 4 and sys.argv[1] == "--worker":
        url_arg = sys.argv[2]
        goal_arg = sys.argv[3]
        steps_arg = 5
        idx = 4
        if idx < len(sys.argv) and not sys.argv[idx].startswith("--"):
            steps_arg = int(sys.argv[idx])
            idx += 1
        while idx + 1 < len(sys.argv):
            if sys.argv[idx] == "--ollama-url":
                os.environ["NOVA_OLLAMA_URL"] = sys.argv[idx + 1]
                idx += 2
            else:
                idx += 1
        _run_local_playwright(url_arg, goal_arg, steps_arg, keep_open=True)
    else:
        run_multi_step_task("https://www.google.com", "Search for 'Python 3.13'")
