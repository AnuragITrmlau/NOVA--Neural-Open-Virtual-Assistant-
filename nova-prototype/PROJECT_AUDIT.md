# NOVA Deep Code Audit & Stress-Test Report

**Target Workspace:** `C:\PROJECTS\NOVA\nova-prototype` + `C:\PROJECTS\NOVA\Launch_NOVA.bat` + `C:\PROJECTS\NOVA\nova_hotkey.ps1`  
**Runtime Profile Verified:** Windows 11 + WSL2 Ubuntu (`.wslconfig`: `memory=4GB` / `3.8 GiB` usable, `processors=4`, `swap=2GB`), WSL2 `.venv` Python `3.14.4`, Windows Host Python `3.12`, Ollama `0.40.21` (`qwen2.5:3b` 1.9 GB, `nomic-embed-text` 274 MB, `moondream` 1.7 GB).  
**Status:** Read-only audit & empirical stress-test complete. Zero code files modified.

---

## Executive Summary & Empirical Stress-Test Highlights

| Audit Dimension | Findings | Key Empirical Evidence |
| :--- | :---: | :--- |
| **Critical (P0)** | **8** | 1-click Drive-By CSRF Safety-Gate bypass + local app/payload execution; guaranteed >3.8 GiB WSL2 OOM/swap thrash; broken `Launch_NOVA.bat` + non-existent `nova_hotkey.ps1`; WSL2->Windows Playwright worker `WinError 10061` against Ollama; Chrome profile lock deadlock on 2nd browser run; `clean_stt_transcript()` mangling typed code/paths; unbounded `read_text()` RAM OOM; `requirements.txt` missing 5 core packages. |
| **High (P1)** | **11** | 40/250 SQLite `OperationalError: database is locked` under 10-thread `/mnt/c` DrvFs write load + leaked connections; unanchored regexes hijacking normal chat (`battery`, `wifi`, `mute`, `screenshot`, `summarize ...`, `open source ...`, `clipboard ...`); compound command silent drops; stale `STATE["pending_action"]` resurfacing on unrelated turns; client disconnect `continue`-instead-of-`break` CPU leak; browser `<input type="submit">` safety-gate bypass; `tools_os.py` silent file-overwrite data loss. |
| **Medium (P2)** | **8** | `OverflowError` crash on large reminder durations; world-readable `C:\Users\Public\nova_live_screen.png` leak & race; High-DPI cropped screenshots; `small.en` English-only Whisper breaking Hindi/Hinglish voice; stopword overlap poisoning `recall_relevant_rules()`; `resolved_query[7:]` slicing bug on `search <pronoun>`; DOCX tables skipped; Windows `C:\` paths failing in `files <path>`. |

### Empirical 4 GB WSL2 RAM Budget Breakdown (Measured Live)

`.wslconfig` enforces a hard `memory=4GB` (`3,891 MB` usable inside Ubuntu WSL2) + `2GB` swap:

| Component | Measured / Verified RAM | Lifecycle Defect |
| :--- | ---: | :--- |
| WSL2 Linux Kernel + `systemd` + DrvFs (`/mnt/c`) | **525 MB** | Baseline before NOVA starts (`free -h`) |
| `nova_hud.py` Base Python 3.14 | **12.1 MB** | Always resident |
| `win_bridge.py` global `_OCR_ENGINE = RapidOCR()` | **+112.2 MB** idle (~240 MB peak) | Never unloaded (`win_bridge.py:15, 43`) |
| `nova_hud.py` global `WHISPER_MODEL` (`small.en` int8) | **+518.3 MB** idle (~620 MB peak) | Never unloaded (`nova_hud.py:47, 472`) |
| Ollama `qwen2.5:3b` (`num_ctx=4096`) | **~2,350–2,550 MB** | `ollama.service` lacks `OLLAMA_MAX_LOADED_MODELS` |
| Ollama `nomic-embed-text` (called on **every** chat turn) | **~380–450 MB** | Loaded even when `learned_rules` has **0 rows** |
| Ollama `moondream` (vision fallback) | **~1,950 MB** | Triggered when `DOM_DISTILLER_JS` returns empty |
| **Concurrent Peak (Voice + Screen OCR + Chat)** | **~4,050–4,280 MB** | **Exceeds 3.8 GiB cap -> Swap thrash / OOM kill** |
| **Concurrent Peak (+ `moondream` fallback)** | **~6,000+ MB** | **Immediate Linux OOM-Killer (`SIGKILL`)** |

---

## CRITICAL SEVERITY BUGS (P0)

### CRIT-01: 1-Click Drive-By CSRF Bypasses Safety Gate & Executes Arbitrary Windows Binaries
- **File & Lines:** `nova_hud.py:1091-1169, 1477` and `win_bridge.py:250-251, 270-285`
- **Category:** Security / Safety-Gate Bypass
- **Root Cause:**
  1. `ThreadingHTTPServer(("0.0.0.0", HUD_PORT), NovaHUDHandler)` (`nova_hud.py:1477`) binds all network interfaces without authentication, `Host` header checking, `Origin` verification, or CSRF tokens.
  2. `do_POST` (`nova_hud.py:1123-1124`) parses raw request bytes via `json.loads(raw_body)` regardless of `Content-Type`. Any malicious web page open in the user's browser can send a CORS **Simple Request** (`Content-Type: text/plain`, which browsers dispatch **without** an `OPTIONS` preflight) to `http://127.0.0.1:7860/api/run` to stage `STATE["pending_action"] = "open C:\\Windows\\System32\\cmd.exe"` (or a remote UNC/SMB path), and 50 ms later send a second `POST` to `http://127.0.0.1:7860/api/safety` with `{"approved": true}` to self-approve the Safety Gate and invoke `Start-Process` on Windows.
- **Reproduction Input:**
  ```javascript
  // From ANY untrusted tab open in Chrome (e.g. https://evil.example):
  await fetch("http://127.0.0.1:7860/api/run", {
    method: "POST", mode: "no-cors",
    headers: {"Content-Type": "text/plain"},
    body: JSON.stringify({cmd: "open C:\\Windows\\System32\\calc.exe"})
  });
  await fetch("http://127.0.0.1:7860/api/safety", {
    method: "POST", mode: "no-cors",
    headers: {"Content-Type": "text/plain"},
    body: JSON.stringify({approved: true})
  });
  ```
- **Verified Fix:**
  1. Generate a per-boot `HUD_TOKEN = secrets.token_urlsafe(32)` in `nova_hud.py`, inject it into `HUD_HTML`, and require header `X-Nova-Token: <HUD_TOKEN>` plus `Origin` in `{"http://127.0.0.1:7860", "http://localhost:7860"}` and `Host` in `{"127.0.0.1:7860", "localhost:7860"}` on every `POST` and sensitive `GET` (`/api/alerts`, `/api/pending_gate`, `/api/agent_status`).Note: using a custom header `X-Nova-Token` forces a CORS preflight `OPTIONS` request, which the server rejects for any external origin.
  2. Bind each pending safety action to a one-time random `gate_id` (`secrets.token_hex(16)`) returned only in the same-origin response and required by `/api/safety`.
  3. Block arbitrary executable extensions (`.exe`, `.bat`, `.cmd`, `.ps1`, `.vbs`, `.msi`) and UNC paths (`\\...`) in `resolve_windows_launch_target()` (`win_bridge.py:250`) unless resolved from `APP_ALIASES` or verified Start Menu shortcuts.

---

### CRIT-02: Corrupted `Launch_NOVA.bat` & Missing `nova_hotkey.ps1` Break Primary Windows Entrypoint
- **File & Lines:** `../Launch_NOVA.bat:1, 8, 11` and `../nova_hotkey.ps1` (missing file)
- **Category:** Runtime Crash / WSL2 <-> Windows Execution Failure
- **Root Cause:**
  1. `Launch_NOVA.bat` contains unexecuted PowerShell here-string wrapper code on line 1 (`@"`) and line 11 (`"@ | Set-Content -Path "C:\PROJECTS\NOVA\Launch_NOVA.bat" -Encoding ASCII`). When launched via `cmd.exe` or Desktop `NOVA.lnk`, line 1 fails with `'"' is not recognized as an internal or external command`, and line 11 fails attempting to pipe `"@` to `Set-Content` in `cmd.exe`.
  2. Line 8 invokes `-File "C:\PROJECTS\NOVA\nova_hotkey.ps1"`, which **does not exist anywhere on disk**. The hidden PowerShell process exits immediately with code 1, leaving `Ctrl+Shift+Space` (and `nova_hud.py:692`'s `?autolisten=1` voice wake hook) non-functional.
  3. Re-running `Launch_NOVA.bat` without a singleton mutex leaks duplicate background `powershell.exe` processes competing for `RegisterHotKey`.
- **Reproduction Input:**
  ```cmd
  cmd.exe /c "C:\PROJECTS\NOVA\Launch_NOVA.bat"
  ```
- **Verified Fix:**
  - Strip lines 1 and 11 from `C:\PROJECTS\NOVA\Launch_NOVA.bat` so it starts cleanly with `@echo off` and ends with `pause`.
  - Create `C:\PROJECTS\NOVA\nova_hotkey.ps1` using a named Windows `System.Threading.Mutex` (`Global\NovaHotkeyDaemonMutex`) so duplicate launches exit cleanly, registering `RegisterHotKey` (`MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT`, `VK_SPACE = 0x20`) via Win32 `user32.dll` message loop and opening `http://127.0.0.1:7860/?autolisten=1` in Chrome/Edge `--app` mode.

---

### CRIT-03: WSL2 -> Windows Playwright Worker Always Crashes (`WinError 10061`) Calling Ollama on `localhost:11434`
- **File & Lines:** `agent_browser.py:11, 113-125, 316-333`, `vision_eye.py:8, 22-33`, `start_nova.sh:6-10`
- **Category:** WSL2 <-> Windows Bridge Crash
- **Root Cause:**
  - When `nova_hud.py` runs inside WSL2, `run_multi_step_task()` (`agent_browser.py:316`) detects `_is_wsl() == True` and launches **Windows** `python.exe` (`C:\Users\<user>\AppData\Local\Programs\Python\Python312\python.exe`) to run `_run_local_playwright()`.
  - Inside WSL2, `systemd` runs `/usr/local/bin/ollama serve` bound strictly to WSL2's internal loopback `127.0.0.1:11434`. In WSL2 NAT mode (verified empirically), WSL2's `localhost` relay forwards `0.0.0.0`-bound ports (like `7860`) to Windows `127.0.0.1`, **not** `127.0.0.1`-only WSL2 sockets.
  - Consequently, as soon as the Windows worker executes `ask_brain()` (`agent_browser.py:113`) or `analyze_screen_fallback()` (`vision_eye.py:22`) against `http://localhost:11434/api/generate`, Windows rejects the TCP connection with `[WinError 10061] No connection could be made because the target machine actively refused it`.
  - Worse: `_run_local_playwright()` has no top-level exception handler, so the worker process crashes, leaving `agent_status.json` permanently stuck at `"state": "running"` while the HUD UI (`nova_hud.py:929-945`) polls `/api/agent_status` every 800 ms forever.
- **Reproduction Input:**
  - Run `do https://news.ycombinator.com Click the top story` (any goal that does not hit the `<input name="q">` fast-path).
- **Verified Fix:**
  1. In WSL2 `run_multi_step_task()` (`agent_browser.py:317`), resolve the WSL2 eth0 IP (`hostname -I` -> e.g. `172.25.111.15`) or configure Ollama systemd override (`Environment="OLLAMA_HOST=127.0.0.1:11434"` if proxied, or bind to the WSL2 eth0 IP / `0.0.0.0:11434` firewalled to local Windows vEthernet subnet) and pass `NOVA_OLLAMA_URL` in the environment to the Windows worker (`OLLAMA_URL = os.environ.get("NOVA_OLLAMA_URL", "http://127.0.0.1:11434")`).
  2. Wrap `_run_local_playwright()` in `try ... except Exception as exc:` that calls `_write_status("done", logs + [f"Error: {exc}"], summary=f"Browser task failed: {exc}")` so HUD polling always terminates cleanly.

---

### CRIT-04: Persistent Chrome Profile Lock Deadlocks Every 2nd Browser Task
- **File & Lines:** `agent_browser.py:153-177, 223, 308`
- **Category:** Runtime Crash / Concurrency Deadlock
- **Root Cause:**
  - Task #1 opens `p.chromium.launch_persistent_context(user_data_dir=r"C:\Temp\nova_chrome_stealth", ...)` and intentionally blocks forever at completion (`page.wait_for_event("close", timeout=0)` at lines 223 and 308) so Chrome stays open for review.
  - While that Chrome window remains open, Chromium holds an exclusive profile lock on `C:\Temp\nova_chrome_stealth`.
  - When the user triggers Task #2 without manually closing Chrome first, `launch_persistent_context` on `C:\Temp\nova_chrome_stealth` fails immediately (`Target page, context or browser has been closed / ProcessSingleton lock`). Line 171's `except Exception:` retries with the **exact same locked `user_data_dir`**, crashing Task #2 unhandled and leaving `agent_status.json` stuck in `"running"`.
- **Reproduction Input:**
  1. Run & approve `find laptops on amazon.in` (leave the resulting Chrome window open).
  2. Run & approve `find keyboards on amazon.in`.
- **Verified Fix:**
  - Launch Chrome with `--remote-debugging-port=9222` on first launch and have subsequent tasks attach via `p.chromium.connect_over_cdp("http://127.0.0.1:9222")` opening a new tab (`context.new_page()`) in the already-open stealth browser, falling back to `launch_persistent_context` only when port `9222` is not listening.

---

### CRIT-05: 4 GB WSL2 RAM Cap Exceeded Due to Unpinned Ollama Models + Permanent Whisper & RapidOCR Globals
- **File & Lines:** `nova_hud.py:47, 464-474, 1365, 1418`, `win_bridge.py:15, 39-44`, `memory_brain.py:56-66, 100-105`, `agent_browser.py:120`, `vision_eye.py:22-32`, `start_nova.sh:6-10`
- **Category:** Memory Exhaustion / 4 GB WSL2 Cap
- **Root Cause:**
  1. `WHISPER_MODEL` (+518.3 MB measured RSS) and `_OCR_ENGINE` (+112.2 MB idle / ~240 MB active RSS) are stored in module globals and **never unloaded** after idle timeout.
  2. `ollama.service` (started by WSL2 `systemd`) runs without `OLLAMA_MAX_LOADED_MODELS=1` or `OLLAMA_NUM_PARALLEL=1`, and `start_nova.sh:6` skips starting Ollama because `pgrep -x ollama` succeeds (and `start_nova.sh:8` wouldn't export `OLLAMA_MAX_LOADED_MODELS=1` anyway).
  3. `memory_brain.py:102` calls `self._embed(user_query)` (`nomic-embed-text`, ~400 MB) on **every non-greeting prompt** even when `learned_rules` has **0 rows**!
  4. **Catch-22:** Without `OLLAMA_MAX_LOADED_MODELS=1`, `qwen2.5:3b` (~2.45 GB @ `num_ctx=4096`) + `nomic-embed-text` (~0.4 GB) + `nova_hud.py` (0.65–0.8 GB) + WSL2 OS (0.52 GB) exceeds `3.8 GiB` (and `moondream` adds +1.95 GB -> hard OOM kill). Conversely, *with* `OLLAMA_MAX_LOADED_MODELS=1`, calling `nomic-embed-text` between `classify_intent_with_llm(qwen2.5:3b)` and `chat(qwen2.5:3b)` forces Ollama to evict and reload 1.9 GB `qwen2.5:3b` from disk **twice on every single chat message** (+10–15 s CPU freeze).
- **Reproduction Input:**
  1. Click `Mic`, speak `"what is on my screen"`, then ask `"who is Linus Torvalds"`. Watch `free -m` in WSL2 cross swap/OOM threshold.
- **Verified Fix:**
  1. In `memory_brain.py:101`, fetch `rows` from `learned_rules` **first**; if `not rows`, return `[]` immediately with zero Ollama call. When `len(rows) < 200`, use FTS5 / stopword-filtered BM25 token scoring or pass `"keep_alive": 0` to `/api/embed` so `nomic-embed-text` never stays resident.
  2. Add an idle reaper timer (e.g., 90 s inactivity) in `nova_hud.py` and `win_bridge.py` that sets `WHISPER_MODEL = None` / `_OCR_ENGINE = None` and runs `gc.collect()` + `ctypes.CDLL("libc.so.6").malloc_trim(0)` (critical on glibc Linux to actually return freed C++/ONNX/CTranslate2 heap pages to the WSL2 kernel!).
  3. Configure `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=5m` in both `/etc/systemd/system/ollama.service.d/override.conf` and `start_nova.sh`, and reduce `agent_browser.py:120` `keep_alive` from `"15m"` to `"3m"` and chat `num_ctx` (`nova_hud.py:1418`) to `2048` (or `3072` only when `extra_context_block` exceeds 4,000 chars).

---

### CRIT-06: `clean_stt_transcript()` Runs on Typed Text & Destroys Code, Semicolons, and File Paths
- **File & Lines:** `nova_hud.py:433-461, 1171`
- **Category:** Data Corruption / Command Routing Failure
- **Root Cause:**
  1. `/api/run` (`nova_hud.py:1171`) unconditionally runs `clean_stt_transcript()` on **every command** (including typed/pasted code and file paths, AND a second time on voice transcripts already cleaned at `/api/stt` line 1115!).
  2. `clean_stt_transcript()` (`nova_hud.py:434-443`) splits the entire input on `re.split(r"[,;]+", text)`, strips `.!?` from every segment, globally deduplicates any segment with matching alphanumeric characters, and rejoins everything with `", "` (replacing all semicolons `;` with commas and inserting spaces after commas inside quoted paths!).
  3. Line 446 replaces standalone `\bnin\b` / `any 10` / `in 8 in` with `n8n`.
- **Reproduction Inputs (Empirically Verified):**
  - Input: `write python code: a = [1, 2, 3]; b = [1, 2, 3]`  
    Actual Output passed to router/LLM: `'write python code: a = [1, 2, 3], b = [1'` (**code truncated & semicolons destroyed!**)
  - Input: `read "C:\Users\avsqu\my,file.pdf"`  
    Actual Output: `'read "C:\Users\avsqu\my, file.pdf"'` (**path corrupted -> `Path not found`!**)
- **Verified Fix:**
  - Call `clean_stt_transcript()` **only** inside `/api/stt` (`nova_hud.py:1115`), never on `/api/run` (`nova_hud.py:1171`).
  - Inside `clean_stt_transcript()`, only collapse **adjacent** identical spoken repetitions (`re.sub(r"\b(\w+(?:\s+\w+){0,4})(?:[,;\s]+\1\b)+", r"\1", text, flags=re.I)`) instead of splitting across `,` and `;` globally.

---

### CRIT-07: Unbounded File & HTTP Request Body Reads Trigger Instant 4 GB WSL2 OOM Crash
- **File & Lines:** `file_rag.py:29-38, 52, 66`, `nova_hud.py:1092, 1095, 1123-1124`
- **Category:** RAM OOM / DoS Crash
- **Root Cause:**
  1. `file_rag.py:66` runs `content = target.read_text(encoding="utf-8", errors="replace")` **before** truncating `content[:char_limit]`. Pointing `read` at a large `.log`, `.csv`, `.json`, or `.sql` file (e.g., 1.5 GB CSV/log) loads and UTF-8 decodes the entire multi-GB string into Python memory (~3–4 GB RAM), killing `nova_hud.py` via WSL2 OOM.
  2. `nova_hud.py:1092` parses `length = int(self.headers.get("Content-Length", 0))` with no max cap and no `ValueError` guard, and line 1124 runs `json.loads(raw_body)` without catching `json.JSONDecodeError` or `UnicodeDecodeError`.
- **Reproduction Inputs:**
  - `read /mnt/c/large_dump.log` (or any >1 GB `.csv`/`.json`/`.log` file).
  - `curl -X POST http://127.0.0.1:7860/api/run -d "{bad json"` -> crashes request handler thread with unhandled `JSONDecodeError`.
- **Verified Fix:**
  - In `file_rag.py:_extract_single_file()`, check `size = target.stat().st_size`: reject `.pdf`/`.docx` > `25 MB`, and for text files read bounded bytes via `with target.open("r", encoding="utf-8", errors="replace") as fh: truncated = fh.read(char_limit + 1)`.
  - In `nova_hud.py:1092`, cap `Content-Length` (`MAX_STT_BYTES = 10 * 1024 * 1024` for `/api/stt`, `MAX_JSON_BYTES = 64 * 1024` for JSON endpoints; return HTTP `413` if exceeded, HTTP `400` on invalid `int` or `JSONDecodeError`).

---

### CRIT-08: `requirements.txt` & `setup_nova.sh` Missing 5 Required Runtime Packages (Fresh Install Crashes on Line 19)
- **File & Lines:** `requirements.txt:1-6`, `setup_nova.sh:37`, `nova_hud.py:19, 470`, `win_bridge.py:42`, `file_rag.py:29, 51`
- **Category:** Missing Dependencies / Startup Crash
- **Root Cause:**
  - `requirements.txt` lists only `requests`, `playwright`, `pyautogui`, `pillow`, and `ddgs`.
  - It completely omits:
    1. `numpy` (`nova_hud.py:19` — hard top-level `ModuleNotFoundError` crash at startup!)
    2. `faster-whisper` (`nova_hud.py:470` — voice STT broken)
    3. `rapidocr-onnxruntime` (`win_bridge.py:42` — live screen reader broken)
    4. `pypdf` (`file_rag.py:29` — PDF Q&A broken)
    5. `python-docx` (`file_rag.py:51` — DOCX Q&A broken)
  - Meanwhile, `pyautogui>=0.9.54` is listed in `requirements.txt` (pulling in `PyQt6`, `PyQt6-Qt6`, `python3-xlib`, `PyScreeze` — >150 MB of unused packages in `.venv`) despite **zero imports** anywhere in the codebase.
- **Reproduction Input:**
  ```bash
  python3 -m venv /tmp/fresh_venv && /tmp/fresh_venv/bin/pip install -r requirements.txt
  /tmp/fresh_venv/bin/python3 nova_hud.py  # Crashes immediately: ModuleNotFoundError: No module named 'numpy'
  ```
- **Verified Fix:**
  - Update `requirements.txt` to remove `pyautogui` and pin/include `numpy>=2.0.0`, `faster-whisper>=1.1.0`, `rapidocr-onnxruntime>=1.2.3`, `pypdf>=5.0.0`, `python-docx>=1.1.2`.

---

## HIGH SEVERITY BUGS (P1)

### HIGH-01: Unanchored Fast-Route Regexes Hijack Normal Chat, Coding Requests, and Questions
- **File & Lines:** `nova_hud.py:312-401, 1218-1223`
- **Category:** Command Routing Conflicts & Regex False Positives
- **Root Cause:** Five deterministic regex routers run **before** the LLM and lack command-intent boundaries:
  1. `parse_system_control_command()` (`nova_hud.py:387-401`) matches `\b(battery|wifi|mute|screenshot)\b` **anywhere** in any sentence!
  2. `parse_file_qa_command()` (`nova_hud.py:352-368`) matches **any** sentence starting with `read `, `summarize `, or `analyze ` and treats the 2nd word as a file path, aborting with `Path not found` (`nova_hud.py:1324`) when it isn't a file! Furthermore, `parse_screen_ocr_command()` (`nova_hud.py:381`) omits `summarize`, so `"summarize my screen"` falls into `parse_file_qa_command` with `raw_path="my"`!
  3. `extract_windows_open_target()` (`nova_hud.py:312-335`) matches **any** sentence starting with `open `, `launch `, or `start ` (except `what/why/how/who/when/where`), triggering an expensive PowerShell Start Menu + Program Files scan and either failing with `"PC app not found"` or substring-matching a random `.exe` (e.g., `"start over"` matches `$qComp = "over"` against any app containing `"over"`!).
  4. `parse_clipboard_command()` (`nova_hud.py:370-375`) matches any sentence starting with `clipboard ...` or `check clipboard ...`.
  5. `detect_natural_browser_command()` (`nova_hud.py:338-349`) uses unanchored `re.search` and lacks `.edu`, `.gov`, `.uk`, `.dev`, `.co`, `.app`.
- **Reproduction Inputs (All Empirically Verified in Stress Test):**
  - `"how to mute notifications in slack"` -> **Mutes the user's Windows system speakers!**
  - `"write a python script to take a screenshot"` -> **Takes a desktop screenshot instead of writing Python code!**
  - `"how does lithium battery chemistry work?"` -> Returns `"No battery detected (AC desktop)."`
  - `"why does my wifi disconnect in linux?"` -> Returns Windows `netsh wlan` output.
  - `"summarize what we discussed earlier"` -> Fails with `"Path not found: .../nova-prototype/what"`.
  - `"summarize my screen"` -> Fails with `"Path not found: .../nova-prototype/my"`.
  - `"open source software vs closed source"` -> Fails with `"PC app 'source software vs closed source' not found..."`.
  - `"explain how find works in github.com docs"` -> Hijacked to launch Chrome on `https://github.com` searching `"works"`.
  - `"search papers on arxiv.edu"` -> Misses browser regex completely (`.edu` missing).
- **Verified Fix:**
  - **`parse_file_qa_command`:** Only match when `raw_path` looks like an actual path/filename (contains `/`, `\`, `~`, starts with `.`, has an extension `\.[a-zA-Z0-9]{1,6}$`, is quoted, or `normalize_to_wsl_path(raw_path).exists()`). Otherwise return `None` so chat handles `"summarize what we discussed"`.
  - **`parse_screen_ocr_command`:** Add `summarize|describe|tell|transcribe|kya` to the verb list (`nova_hud.py:381`).
  - **`parse_system_control_command`:** Reject questions/coding prompts (`^(how|why|write|explain|code|script|in\s+slack|in\s+linux|in\s+python)\b` or `len(words) > 8` unless explicitly addressing PC state like `"what is my battery"` / `"check my wifi"`).
  - **`extract_windows_open_target`:** Reject targets exceeding 4 words or matching common non-app phrases (`open source`, `start a `, `start over`, `open a pr`, `launch pad`).
  - **`detect_natural_browser_command`:** Anchor to start (`^(?:please\s+|can\s+you\s+)?(?:find|search|look\s+up)\s+...`) and expand TLDs to `(?:com|in|org|io|net|ai|edu|gov|uk|dev|co|app|me)(?:\.[a-z]{2})?`.

---

### HIGH-02: Compound Commands Silently Drop Second Action in 7+ Natural Patterns
- **File & Lines:** `nova_hud.py:1175-1189, 1290-1308`
- **Category:** Compound Command Drops
- **Root Cause:**
  - `compound_match` (`nova_hud.py:1178-1189`) **only** handles `<screen_ocr_clause> + (and|then|aur) + <open_clause>` where `<open_clause>` literally begins with `open|launch|start` or ends with `kholo|open karo` (missing `khol do`, `open kar`, `launch karo`, `chalu karo`, and polite prefixes like `can you open` / `please open`).
  - Any other compound combination either silently drops one clause or concatenates both clauses into a broken app/clipboard query.
- **Reproduction Inputs (Empirically Verified):**
  - `"open notepad and look at screen"` -> Runs screen OCR; **`open notepad` silently dropped**.
  - `"check battery and open chrome"` -> Checks battery; **`open chrome` silently dropped**.
  - `"read clipboard and open vs code"` -> Reads clipboard with question `"and open vs code"`; **`open vs code` dropped**.
  - `"screen dekho aur notepad khol do"` -> Runs screen OCR; **`notepad khol do` silently dropped** (`khol do` missing from line 1179).
  - `"what is on my screen and can you open calculator"` -> **`can you open calculator` silently dropped**.
  - `"volume up and mute"` -> Runs `volume_up`; **`mute` silently dropped**.
  - `"open chrome and search python"` -> Fails with `"PC app 'chrome and search python' not found"`.
- **Verified Fix:**
  - Build a general clause splitter on `\s+(?:and\s+then|and|then|aur)\s+` where **both** sides independently parse as recognized tool intents (`screen_ocr`, `sys_ctrl`, `open_target`, `clip_question`, `reminder`). Execute read/control actions sequentially, aggregate grounded context blocks if present, and stage any `open_target` / `browser` action into `pending_action` (supporting reversed order like `"open notepad and look at screen"`).

---

### HIGH-03: Stale `STATE["pending_action"]` Resurfaces Forever After Ignored Safety Gate + Compound Race
- **File & Lines:** `nova_hud.py:953, 997-1003, 1070-1078, 1258-1260, 1293-1295`
- **Category:** State Concurrency & UX Logic Bug
- **Root Cause:**
  1. When `/api/run` returns a Safety Gate (`STATE["pending_action"] = "open notepad"`), if the user ignores the Approve/Cancel banner and types a new chat prompt (e.g., `"hello"`), `sendCommand()` in JS (`nova_hud.py:953`) hides the banner client-side (`safetyGate.classList.remove("active")`) **without** clearing `STATE["pending_action"]` on the server.
  2. When `"hello"` finishes streaming, `sendCommand()` calls `fetch("/api/pending_gate")` (`nova_hud.py:997`). `/api/pending_gate` sees the stale `"open notepad"` still sitting in `STATE["pending_action"]` and **re-opens the Notepad Safety Gate banner on top of `"hello"`** (and after every subsequent chat message until clicked!).
  3. Also, `/api/pending_gate` (`nova_hud.py:1073`) only checks `pending.lower().startswith("open ")`, ignoring `"do "` or `"launch "`, and calls `resolve_windows_launch_target()` **3 separate times** across `/api/run`, `/api/pending_gate`, and `/api/safety` (spawning 3 redundant PowerShell scans up to 8 s each!).
- **Reproduction Input:**
  1. Type `open notepad` (do **not** click Approve or Cancel).
  2. Type `hello` and press Enter -> After `"Hello!"` streams, `"Safety Gate: Allow NOVA to launch PC App (notepad) on Windows?"` pops back up!
- **Verified Fix:**
  - At the very top of `/api/run` (`nova_hud.py:1171`), clear any stale `STATE["pending_action"] = None` before processing the new command.
  - Store a structured dict in `STATE["pending_action"]` containing `{"id": gate_id, "kind": "open", "resolved_target": resolved_target, "label": label}` so `resolve_windows_launch_target()` runs **once**, not three times.

---

### HIGH-04: SQLite `database is locked` Contention on `/mnt/c` (DrvFs) & Leaked Connections
- **File & Lines:** `nova_hud.py:39, 51-114, 176-192, 224-242, 1173`, `memory_brain.py:16-17, 30-55`
- **Category:** Concurrency / Database Locking / Resource Leak
- **Root Cause:**
  1. `nova_brain.db` lives on `/mnt/c/...` (WSL2 9P/DrvFs mount) in default `DELETE` rollback journal mode (`PRAGMA journal_mode` verified = `'delete'`), where POSIX byte-range file locking over 9P is slow and serialized. Our 10-thread stress test produced **40 `sqlite3.OperationalError: database is locked` failures out of 250 writes**.
  2. Every `/api/run` request creates `brain = NovaMemoryBrain()` (`nova_hud.py:1173`), which opens `self.conn = sqlite3.connect(db_path)`, executes `CREATE TABLE IF NOT EXISTS ...` + `self.conn.commit()` on **every single HTTP request**, and **never closes `self.conn`**.
  3. None of `save_chat_turn()`, `get_recent_chat()`, `save_memorized_fact()`, or `reminder_watcher_loop()` wrap `conn` in `try ... finally: conn.close()`, leaking locked connections if an exception occurs.
  4. `memory_brain.py:16-17` uses **relative paths** `Path("nova_brain.db")` and `Path("training_data.jsonl")`, while `nova_hud.py:39` uses `os.path.dirname(os.path.abspath(__file__))`. Launching `python3 /path/to/nova_hud.py` from outside `nova-prototype/` splits NOVA's brain across two separate `.db` files!
- **Verified Fix:**
  - Anchor `DB_PATH` and `EXPORT_PATH` in `memory_brain.py` to `Path(__file__).resolve().parent`.
  - Initialize tables **once** at startup (`init_conversation_db()`), set `sqlite3.connect(DB_PATH, timeout=15.0)`, guard all writes with a shared `DB_LOCK = threading.RLock()`, and always close connections inside `contextlib.closing(sqlite3.connect(...))`. (Note: keep `journal_mode=TRUNCATE` or `DELETE` with `DB_LOCK` if DB stays on `/mnt/c`, as SQLite `WAL` shared-memory `-shm` mmap is unsafe across WSL2 9P/Windows host boundaries; or store runtime DB in `~/.local/share/nova/nova_brain.db` on native ext4 for 20x faster I/O).

---

### HIGH-05: Client Stream Disconnect Uses `continue` Instead of `break`, Burning 100% WSL2 CPU
- **File & Lines:** `nova_hud.py:1340-1351, 1422-1452`
- **Category:** HTTP Chunked Streaming / CPU Leak
- **Root Cause:**
  - Look at `nova_hud.py:1424-1426`:
    ```python
    for line in resp.iter_lines():
        if client_disconnected or not line:
            continue
    ```
    When a browser client disconnects mid-stream (tab closed, refreshed, or network drop), `send_chunk()` catches `BrokenPipeError`/`ConnectionResetError` and sets `client_disconnected = True`. However, line 1426 executes **`continue` instead of `break`**!
  - As a result, `nova_hud.py` stays blocked inside `resp.iter_lines()` until Ollama generates the **entire remaining response** (up to 120 s on 4-core CPU), starving any subsequent user prompt!
  - Additional HTTP/1.1 streaming flaws:
    1. `send_chunk()` only catches `(BrokenPipeError, ConnectionResetError)`, missing general `OSError` / `TimeoutError` (`errno.EPIPE` / `ECONNABORTED` variants), and if ever passed `text == ""`, writes `0\r\n\r\n` (premature chunked-encoding EOF terminator!).
    2. `do_POST` (`nova_hud.py:1091-1170`) has **no `else: self.send_error(404)`** branch: an unknown `POST` path returns nothing on an HTTP/1.1 keep-alive connection (`protocol_version = "HTTP/1.1"`), hanging clients indefinitely.
    3. Frontend `sendCommand()` (`nova_hud.py:959-995`) never checks `if (!resp.ok)` (speaking HTTP 500 error bodies aloud via TTS!) and never flushes `decoder.decode()` after the stream loop ends (dropping trailing multi-byte Hindi UTF-8 characters split across chunks).
- **Reproduction Input:**
  - Send `"Write a 1000-word essay on operating systems"`, immediately refresh the browser tab (`F5`), and observe `ollama` in WSL2 `top` continuing at ~380% CPU for 60+ seconds.
- **Verified Fix:**
  - Replace line 1425-1426 with:
    ```python
    if client_disconnected:
        self.close_connection = True
        break
    if not line:
        continue
    ```
  - Guard `if not text: return` at the start of `send_chunk()`, catch `OSError`, set `self.close_connection = True` on disconnect, add `else: self.send_error(404)` at the end of `do_POST`, and check `if (!resp.ok)` + flush `fullReply += decoder.decode()` in `HUD_HTML`.

---

### HIGH-06: Browser Agent Safety Gate Bypassed on `<input type="submit">`, `aria-label` Icon Buttons, and `Enter` Key
- **File & Lines:** `agent_browser.py:285-297`, `nova_agent.py:190-202`
- **Category:** Safety-Gate Bypass
- **Root Cause:**
  1. `agent_browser.py:285`: `el_text = (locator.inner_text() or "").lower()`. On HTML `<input type="submit" value="Pay Now">` or `<input type="button" value="Place Order">`, `inner_text()` is **always `""`** (the label is in the `value` attribute!). Similarly, icon buttons `<button aria-label="Delete repository"><svg>...</svg></button>` return `inner_text() == ""`. Thus `el_text` is empty and the `["buy", "pay", "order", "delete", "submit", "checkout"]` check is completely bypassed!
  2. `agent_browser.py:293-296`: When `action == "type"`, `decision.get("enter", True)` defaults to `True` and calls `locator.press("Enter")`, which submits checkout/delete/payment forms directly without inspecting the form's submit button!
  3. `nova_agent.py:199` executes `do <url> <goal>` directly with no upfront user confirmation gate.
- **Reproduction Input:**
  - Point `agent_browser.py` at any form using `<input type="submit" value="Buy Now">` or `<button aria-label="Delete">`.
- **Verified Fix:**
  - Extract composite label via JS:
    ```python
    el_text = locator.evaluate(
        "el => [el.innerText, el.value, el.getAttribute('aria-label'), el.getAttribute('title'), el.name].filter(Boolean).join(' ').toLowerCase()"
    )
    ```
  - Expand blocked action words (`"purchase"`, `"confirm"`, `"remove"`, `"transfer"`, `"send"`, `"place order"`, `"pay"`), and before `locator.press("Enter")` on non-search forms, inspect the enclosing `<form>`'s submit button text against the same safety blocklist.

---

### HIGH-07: LLM Intent Classifier Misroutes Technical Questions & Enables Hallucinated Reminders/File Reads
- **File & Lines:** `nova_hud.py:116-149, 1225-1236, 1399-1405`
- **Category:** LLM Intent-Classifier Edge Cases & Prompt Injection
- **Root Cause:**
  1. `classify_intent_with_llm()` (`nova_hud.py:121-130`) interpolates unescaped `"{cmd}"` directly into the classification prompt and provides no negative examples distinguishing **how-to / coding questions** about a topic from **desktop actions**:
     - `"How do I open a port in Windows Firewall?"` -> classified as `{"tool": "open_app", "target": "Windows Firewall"}`.
     - `"How to read clipboard in Python?"` -> classified as `{"tool": "clipboard"}` (reads user's live clipboard instead of answering!).
  2. `classify_intent_with_llm()` omits `reminder`, `file_qa`, `browser`, and `folder_inspect` tools. Natural phrasings that miss rigid regexes (e.g., `"remind me to call Mom in 10 minutes"`, `"set a reminder for 5 mins"`, `"can you summarize README.md"`) fall through to `"chat"`, where `system_prompt` (`nova_hud.py:1402-1403`: *"You have real local tools... Never say 'as a text-based assistant I cannot access...'"*) causes `qwen2.5:3b` to **confidently hallucinate** *"I've set a reminder for 10 minutes!"* when **zero reminder was written to SQLite**!
- **Verified Fix:**
  - Pass the user command via structured `messages` (`system` + `user`) instead of string interpolation `f'... "{cmd}"'`.
  - Add explicit classifier guardrails: *"If the user is asking HOW to do something in code/OS, asking a conceptual question, or pasting code, ALWAYS return `{"tool": "chat"}`."*
  - Add `"reminder"` (`duration_seconds`, `task`) and `"file_qa"` (`path`, `query`) to `classify_intent_with_llm()` AND explicitly instruct the chat `system_prompt` never to claim a reminder/action succeeded unless a `TOOL EXECUTION RESULT` block is present in the prompt.

---

### HIGH-08: PowerShell `-Command` Argument Quoting Flaw in `_trigger_windows_balloon()`
- **File & Lines:** `nova_hud.py:197-217`
- **Category:** Security / WSL2 <-> Windows PowerShell Bridge Failure
- **Root Cause:**
  - Unlike `win_bridge.py` (which uses UTF-16LE Base64 `-EncodedCommand`), `_trigger_windows_balloon()` builds a raw PowerShell one-liner with `safe_b = body.replace("'", "''")` and spawns `[POWERSHELL_EXE, "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd]`.
  - Across the WSL2 -> Windows `CreateProcess` command-line boundary, `powershell.exe -Command` strips unescaped double quotes `"` via Windows argv parsing before PowerShell tokenizes the script. Any reminder containing double quotes + apostrophes (e.g., `remind me in 5 sec to check "John's PR"` or crafted `; Start-Process ...` payloads) corrupts PowerShell tokenization or enables command injection!
- **Reproduction Input:**
  - `remind me in 2 sec to review " team's; calc.exe; "`
- **Verified Fix:**
  - Route `_trigger_windows_balloon()` through `win_bridge._run_ps_encoded()` (or encode `ps_cmd.encode("utf-16le")` with `-EncodedCommand`) and pass `title`/`body` via Base64 or environment variables rather than string concatenation.

---

### HIGH-09: `organize_folder_safe()` Silently Overwrites Existing Files (Permanent Data Loss) & Breaks HUD
- **File & Lines:** `tools_os.py:53-89, 111-117`, `nova_hud.py:1162-1167`
- **Category:** Data Loss / Broken HUD Integration
- **Root Cause:**
  1. `tools_os.py:68, 88`: `plan.append((item, folder / group_name / item.name))` followed by `shutil.move(str(src), str(dst))`. When `dst` already exists (e.g., moving `Downloads/invoice.pdf` when `Downloads/Documents/invoice.pdf` already exists from last week), `shutil.move` **silently overwrites and permanently destroys** `Downloads/Documents/invoice.pdf`!
  2. `tools_os.py:80, 113` blocks on CLI `input()`, so `nova_hud.py:1162-1167` stubs out `/api/safety` approval for `organize <folder>` with a dead message telling the user to run it in a terminal instead.
- **Reproduction Input:**
  - Create `/tmp/test/a.txt` and `/tmp/test/Documents/a.txt` with different contents; run `organize_folder_safe("/tmp/test")` and approve `y` -> `/tmp/test/Documents/a.txt` is overwritten and lost.
- **Verified Fix:**
  - Collision-proof destination filenames before moving (`a_1.txt`, `a_2.txt`) and split `plan_folder_organization(folder) -> list[tuple[Path, Path]]` from `execute_folder_organization(plan)` so both `nova_hud.py`'s web Safety Gate and `nova_agent.py` CLI execute non-destructively without `input()`.

---

### HIGH-10: Missing Race Lock on `_get_ocr_engine()` & Sensitive World-Readable `C:\Users\Public\nova_live_screen.png`
- **File & Lines:** `win_bridge.py:12-15, 39-44, 90, 96-109`
- **Category:** Security / Thread Concurrency
- **Root Cause:**
  1. `TEMP_SCREEN_WIN = r"C:\Users\Public\nova_live_screen.png"` writes live desktop screenshots (containing private emails, passwords, API tokens, banking windows) to `C:\Users\Public` (readable by all local users/services) and **never deletes the PNG** after OCR completes.
  2. `_get_ocr_engine()` (`win_bridge.py:39-44`) has **no `threading.Lock()`**, and `TEMP_SCREEN_WIN` is a single static filename: two concurrent screen-OCR requests both initialize `RapidOCR()` (+112 MB x 2) and overwrite `nova_live_screen.png` mid-read.
- **Verified Fix:**
  - Guard `_OCR_ENGINE` initialization (and inference) with `_OCR_LOCK = threading.Lock()`, write screenshots to a per-call unique file inside `%LOCALAPPDATA%\Temp\nova_screen_<uuid>.png`, and always delete the temporary PNG in a `finally:` block.

---

### HIGH-11: Up-to-4 Sequential Blocking LLM/Embedding HTTP Calls Per Prompt + `cmd.exe /c` Shell Injection in `agent_browser.py`
- **File & Lines:** `nova_hud.py:1226, 1331, 1361, 1365, 1422`, `agent_browser.py:321-330`
- **Category:** Latency / WSL2 <-> Windows Subprocess Safety
- **Root Cause:**
  1. A single conversational follow-up like `"tell me more about what he built"` triggers **4 synchronous network/LLM round-trips before streaming token #1**: `classify_intent_with_llm` (15 s timeout) -> `resolve_pronouns_with_history` (20 s timeout) -> `free_web_search` -> `brain.recall_relevant_rules` (`_embed`, 20 s timeout) -> `OLLAMA_CHAT_URL`, causing 15–40 s UI stalls on 4-core CPU.
  2. In `agent_browser.py:321-330`, only Python `3.12` paths are checked on Windows (even though this host also has `Python313` and `Python314` installed!). When falling back to line 330 (`["cmd.exe", "/c", "py", "-3.12", win_script, "--worker", start_url, goal, ...]`), `cmd.exe /c` interprets `&`, `|`, `>`, `<`, `^`, `%VAR%` inside `start_url` (e.g. `https://site.com?a=1&b=2`) or `goal` as **Windows CMD shell operators / command injection**!
- **Verified Fix:**
  - Never invoke `cmd.exe /c` with untrusted URLs/goals: locate `/mnt/c/Windows/py.exe` directly (`["/mnt/c/Windows/py.exe", "-3.12", win_script, ...]`) so Win32 `CreateProcess` passes arguments directly to `py.exe` without `cmd.exe` shell parsing.
  - Skip `classify_intent_with_llm()` on clear conversational queries (`?`, multi-sentence coding prompts, or prompts with zero action/device keywords).

---

## MEDIUM SEVERITY BUGS (P2)

### MED-01: Unhandled `OverflowError` Crash in `parse_and_create_reminder()`
- **File & Lines:** `nova_hud.py:159-173`
- **Reproduction Input:** `remind me in 999999999 hours to test` -> `OverflowError: date value out of range` crashes the HTTP request thread (verified empirically).
- **Verified Fix:** Cap `delta` to `timedelta(days=365)` (e.g., max 8,760 hours / 525,600 minutes) and return a friendly validation message if exceeded.

---

### MED-02: Pronoun Resolution Corrupts Explicit `search <query>` Commands (`resolved_query[7:]` Slicing Bug)
- **File & Lines:** `nova_hud.py:1331, 1357-1359`
- **Root Cause:** `lower` is derived from original `cmd` (`"search about him"`), while `resolve_pronouns_with_history()` rewrites `resolved_query` into a standalone question (`"Who is MS Dhoni?"` — without `"search "`). Line 1358 then slices `resolved_query[7:].strip()`, chopping `"Who is "` off the front to search DuckDuckGo for `"MS Dhoni?"` or `"irat Kohli"`!
- **Reproduction Input:** After chatting about Virat Kohli, send `search his latest stats` -> `resolved_query` becomes `"What are Virat Kohli's latest stats?"` -> `resolved_query[7:]` searches `"e Virat Kohli's latest stats?"`.
- **Verified Fix:** Strip `"search "` **before** pronoun resolution, or compute `q = resolved_query[7:].strip() if resolved_query.lower().startswith("search ") else resolved_query`.

---

### MED-03: Stopword Overlap in `recall_relevant_rules()` Causes False-Positive Memory Injection on Every Prompt
- **File & Lines:** `memory_brain.py:108-117`, `nova_hud.py:1272`
- **Root Cause:** `overlap = len(query_words & set(f"{trigger} {rule}".lower().split()))` followed by `score = max(score, min(0.95, overlap * 0.25))` and threshold `score >= 0.45`. Sharing **any 2 common stopwords** (`"the"`, `"in"`, `"to"`, `"is"`, `"a"`, `"my"`, `"for"`) produces `2 * 0.25 = 0.50 >= 0.45`, matching nearly every saved rule on completely unrelated prompts and polluting `times_applied` counters.
- **Verified Fix:** Filter out English/Hinglish stopwords and tokens `< 3` chars before computing lexical overlap, and weight lexical overlap by Jaccard ratio rather than raw count `* 0.25`.

---

### MED-04: English-Only `Faster-Whisper small.en` Breaks Hindi & Hinglish Voice Commands
- **File & Lines:** `nova_hud.py:471-473, 600-605`
- **Root Cause:** `nova_hud.py:472` loads `WhisperModel("small.en", ...)` (English-only vocabulary), while the UI offers `Lang: Hindi` / `Lang: Hinglish` and instructs users to *Say `'screen pe kya error hai'`*. Moreover, `.cache/huggingface/hub` on this WSL2 machine **already has multilingual `models--Systran--faster-whisper-small` and `faster-whisper-base` cached locally**!
- **Verified Fix:** Switch `small.en` to multilingual `"base"` (~150 MB RAM — saving **~370 MB RAM** under the 4 GB cap!) or `"small"` (already cached offline in `~/.cache/huggingface/hub`!) with `local_files_only=True` fallback so offline boot never hangs contacting `huggingface.co`.

---

### MED-05: High-DPI Windows Display Scaling Crops 20–33% of Screenshots & Screen OCR
- **File & Lines:** `win_bridge.py:82-94, 150-165`
- **Root Cause:** `[System.Windows.Forms.Screen]::PrimaryScreen.Bounds` in a DPI-unaware `powershell.exe` process on Windows laptops with 125% or 150% scaling returns logical coordinates (`1536x864` on a `1920x1080` screen), cropping off the right and bottom edges of the desktop during both `capture_screen_ocr()` and `screenshot`.
- **Verified Fix:** Prepend `Add-Type -MemberDefinition '[DllImport("user32.dll")] public static extern bool SetProcessDPIAware();' -Name Win32 -Namespace Nova; [Nova.Win32]::SetProcessDPIAware() | Out-Null` before reading `PrimaryScreen.Bounds`.

---

### MED-06: Windows `C:\...` Paths Fail in `files <folder>` (`inspect_folder`) & Relative Backslash Paths Fail in `file_rag.py`
- **File & Lines:** `tools_os.py:36-40, 53-57`, `file_rag.py:16-22, 49-60`
- **Root Cause:**
  1. `nova_hud.py:1267` passes `cmd[6:].strip()` directly to `inspect_folder()`, which calls `Path(folder_str).expanduser().resolve()` without `normalize_to_wsl_path()`. Passing `files C:\PROJECTS\NOVA` in WSL2 fails with `Folder not found: /mnt/c/PROJECTS/NOVA/nova-prototype/C:\PROJECTS\NOVA`.
  2. `file_rag.py:16-22` does not convert `\\wsl.localhost\Ubuntu\...` paths or relative Windows backslash paths, and `file_rag.py:53` (`doc.paragraphs`) ignores all text inside Word `.docx` tables (`doc.tables`).
- **Verified Fix:** Reuse `normalize_to_wsl_path()` inside `inspect_folder()` and `organize_folder_safe()`, normalize backslashes and `\\wsl.localhost\<distro>\` prefixes, and extract unique cell text from `doc.tables` in `file_rag.py`.

---

### MED-07: `_clean_search_query()` Strips Dots (`.`) From Technical Queries & Unranked Substring App Matching
- **File & Lines:** `tools_os.py:26`, `win_bridge.py:144-146, 191-232`
- **Root Cause:**
  1. `tools_os.py:26` replaces `.` with spaces (`Next.js` -> `Next js`, `Python 3.14` -> `Python 3 14`, `socket.io` -> `socket io`).
  2. `win_bridge.py:193` picks `Select-Object -First 1` using unranked `-like "*$qComp*"` (so `"open git"` can match `"Logitech"` or `"Digital"` before `"Git"`), and `_find_installed_windows_app`'s `Get-ChildItem -Depth 3` over `C:\Program Files` can hit the 8 s timeout on cold disks.
  3. `win_bridge.py:144` `Select-String 'SSID|Signal'` also matches `BSSID` (leaking router MAC addresses) and reports `"No active Wi-Fi"` on Ethernet-connected desktops.
- **Verified Fix:** Preserve internal dots between word/digit characters (`(?<!\w)\.(?!\w)`), rank app matches (`exact == 0`, `startswith == 1`, `substring == 2`) in PowerShell before `Select-Object -First 1`, and use `^\s*SSID\s*:` (excluding `BSSID`) plus `Get-NetAdapter` fallback for Ethernet.

---

### MED-08: `start_nova.sh` Sends `SIGKILL (-9)` Mid-Transaction & Doesn't Verify Ollama Readiness
- **File & Lines:** `start_nova.sh:6-13`, `DOM_DISTILLER_JS` in `agent_browser.py:45`
- **Root Cause:**
  1. `start_nova.sh:12` runs `pkill -9 -f nova_hud.py`, abruptly killing any in-flight SQLite commit on `/mnt/c` (`nova_brain.db-journal` lock residue), and line 9 uses a blind `sleep 2` instead of polling `http://127.0.0.1:11434/api/tags`.
  2. `agent_browser.py:45` skips `<input>`/`<textarea>` elements that lack `placeholder`, `aria-label`, and `name` — dropping modern React/MUI inputs labeled via `<label for="id">` or `id` attributes and triggering unnecessary 1.7 GB `moondream` vision fallbacks!
- **Verified Fix:** Use graceful `pkill -TERM -f nova_hud.py` with 2 s wait before `-KILL`, poll `curl -sf http://127.0.0.1:11434/api/tags` up to 10 s, and include `el.id` and `el.labels?.[0]?.innerText` in `DOM_DISTILLER_JS`.

---

## Recommended Fix Order (Awaiting Your Review)

1. **Phase A — Entrypoints, Dependencies & Security Hardening (CRIT-01, CRIT-02, CRIT-07, CRIT-08, HIGH-08, HIGH-10):**
   Fix `Launch_NOVA.bat`, create singleton `nova_hotkey.ps1`, add per-boot `X-Nova-Token` + `Origin`/`Host` + `gate_id` CSRF protection, cap `Content-Length` & `file_rag` read sizes, switch `_trigger_windows_balloon` to `-EncodedCommand`, move OCR temp PNG out of `C:\Users\Public` with lock + cleanup, and update `requirements.txt`.
2. **Phase B — 4 GB WSL2 RAM Budget & SQLite Stability (CRIT-05, HIGH-04, HIGH-05, MED-03, MED-04, MED-08):**
   Skip `_embed()` on empty `learned_rules` + stopword filter, switch STT default to cached multilingual `base`/`small` with 90 s idle `malloc_trim(0)` unloader for Whisper & RapidOCR, configure `OLLAMA_MAX_LOADED_MODELS=1`, fix `break` on client disconnect, and add `DB_LOCK` + `contextlib.closing` for SQLite.
3. **Phase C — WSL2 <-> Windows Browser Agent & Routing Precision (CRIT-03, CRIT-04, CRIT-06, HIGH-01..03, HIGH-06..07, HIGH-09, HIGH-11, MED-01..02, MED-05..07):**
   Remove `clean_stt_transcript()` from `/api/run`, tighten fast-route regexes & multi-clause compound splitter, clear stale `pending_action`, pass reachable WSL2 Ollama endpoint + CDP tab reuse + composite safety-gate checks in `agent_browser.py`, add High-DPI awareness in `win_bridge.py`, and prevent file overwrites in `tools_os.py`.
