# NOVA Engineering Studio — Linux + Ollama Desktop AI Blueprint & Prototype Workbench

An interactive engineering studio and working prototype builder for **NOVA (Neural Open Virtual Assistant)** — a 100% free, open-source, self-learning Linux desktop AI agent powered by local Ollama models on an 8GB–16GB RAM CPU-only laptop. The workspace combines a step-by-step build roadmap, interactive real-time website-scanning and self-learning memory simulators, hardware-matched model planning, a desktop HUD blueprint, downloadable Linux prototype scripts, and a zero-budget monetization playbook, all toggleable between Simple Beginner English and Hinglish.

---

## User Review & Critical Decisions

> [!IMPORTANT]
> The following product and design choices were confirmed during discovery and govern the entire architecture. Please review before approving execution.

- **Confirmed Project Name**: **NOVA (Neural Open Virtual Assistant)** — branded consistently across the studio, Linux installer script, and generated prototype agent.
- **Confirmed Hardware Target**: **8GB–16GB RAM Linux laptop without a dedicated GPU** — defaults all Ollama model recommendations, RAM budgets, and generated setup scripts to CPU-optimized 4-bit quantized models (`qwen2.5:3b` / `qwen2.5:7b`, `moondream`, `nomic-embed-text`), with a live hardware switcher so you can also preview GPU upgrades later.
- **Confirmed Language Mode**: **Simple Beginner English with live Hinglish toggle** — every roadmap step, architectural explanation, simulator walkthrough, and NOVA agent explanation can be switched instantly between clear beginner English and friendly Hinglish.
- **Confirmed Visual Theme**: **Crisp Engineering Studio (light alabaster and indigo)** — clean daylight engineering workbench with hairline borders, generous whitespace, and tabular monospace technical specs.
- **Recommended Persistence Default**: Roadmap progress, custom self-learning memory rules in the simulator, hardware profile selection, and language preference are saved automatically in browser local storage so the studio works offline with zero server cost or login friction.

---

## 1. Overview & Core Concept

- **What It Does**: Turns the vision of a JARVIS-inspired Linux desktop AI into an actionable, beginner-friendly engineering workbench. Instead of a static wall of text, users navigate six structured studio modules:
  1. **Step-by-Step Build Roadmap**: A 6-phase interactive checklist taking a beginner from fresh Linux + Ollama setup to a real-time browser-scanning, desktop-controlling, self-learning AI agent with verification steps and copyable terminal commands.
  2. **Architecture & Real-Time Website Scan Lab**: Interactive system blueprint paired with a live simulator where a mock website intentionally changes its layout/button positions, and users watch NOVA re-scan the live DOM/Accessibility Tree, detect the UI change, update its map, and explain the exact new steps in plain beginner language.
  3. **Free Ollama Models & Linux Stack**: Hardware-aware RAM calculator and complete zero-budget software stack (Ollama, Playwright, PyAutoGUI, `xdotool`, AT-SPI, SQLite, ChromaDB, Faster-Whisper, Piper TTS) tailored for 8GB–16GB CPU-only laptops.
  4. **Self-Learning Brain Designer**: Explains the real engineering path toward high accuracy (99%+ on repeated personal workflows) via Episodic Action Memory, Semantic Preference Retrieval, Correction Overrides, and Nightly Skill Distillation — backed by an interactive playground where users teach NOVA corrections and watch accuracy improve across simulated runs.
  5. **Desktop UI Blueprint & Prototype Code Studio**: Interactive preview of NOVA's floating Linux desktop HUD (Command Bar, Visual Step Guide, Safety Gate) plus complete, ready-to-run Linux Python + Bash prototype files (`setup_nova.sh`, `nova_agent.py`, `memory_brain.py`, `requirements.txt`) that dynamically reflect the user's selected RAM profile and language style, with one-click Copy and Download.
  6. **Zero-Budget Monetization Playbook**: Practical MVP-to-product roadmap detailing open-core tiers, concrete feature limits, launch sequence, and low-cost distribution channels.
- **Target Audience / Persona**: Independent builders, students, and aspiring AI engineers on Linux laptops with zero cloud budget who want clear, jargon-free guidance and real runnable code.
- **Key Value**: Bridges the gap between ambitious sci-fi inspiration and realistic, working local engineering — proving *how* real-time website scanning and self-learning memory actually work while handing over working Linux starter code immediately.

---

## 2. User Experience & Visual Design

### Key User Flows
1. **First Arrival (Roadmap & Studio Overview)**: Users land in the Crisp Engineering Studio with a calm alabaster canvas, a 260px left workspace sidebar, a clean top breadcrumb bar with a single primary action ("Download Prototype Kit"), and an immediate toolbar to toggle **Simple English / Hinglish** and **8GB CPU / 16GB CPU / GPU** hardware targets.
2. **Exploring & Checking Off the Roadmap**: Users expand each of the 6 build phases, read beginner explanations, copy Linux commands, and check off completed milestones as the overall build progress indicator updates smoothly.
3. **Testing Real-Time Website Understanding**: In the **Live Scan Lab**, users select a target web app (e.g., Video Studio, Mail Settings, Code Repository), click **"Trigger Website UI Update"** to mutate the mock website's buttons and menus, then click **"Run NOVA Live Scan"** to watch the real-time DOM inspection trace, diff detection, and plain-language beginner guide update immediately.
4. **Teaching the Self-Learning Brain**: In the **Self-Learning Brain** workspace, users execute a task, enter a correction (or pick a quick correction), see NOVA store the verified override rule in its persistent memory table, and observe how re-running the task uses the learned preference and improves task accuracy.
5. **Generating & Downloading Linux Prototype Code**: In the **Prototype Code Studio**, users browse the runnable bash installer and Python agent files (automatically parameterized with their chosen Ollama model and English/Hinglish system prompt), copy individual files, or download the complete starter files directly to run on their Linux machine.

### Visual Identity & Theme
- **Aesthetic Direction**: **Crisp Engineering Studio** — modeled after modern architectural blueprints and high-craft developer workbenches. Calm, uncluttered, strictly utilitarian, with zero neon glow, zero fake telemetry tickers, and zero badge clutter.
- **Color Palette & Mood** (60-30-10 discipline):
  - *60% Neutral Canvas*: Warm alabaster page surface (`--background: #F8F8FA`) and pure crisp white primary workspace panels (`--surface: #FFFFFF`).
  - *30% Structural Surfaces*: Soft cool slate sidebar (`--surface-subtle: #F1F2F6`), 1px hairline borders (`--border: #E2E4EC`), deep ink primary typography (`--ink-primary: #111827`), and quiet slate secondary labels (`--ink-muted: #4B5563`).
  - *10% Accent Budget*: Focused engineering indigo (`--primary: #4338CA`, hover `#3730A3`) strictly reserved for primary actions, active sidebar navigation, focused controls, and active blueprint nodes.
  - *Semantic Data States*: Emerald (`#15803D`) for verified/nominal checks, Amber (`#B45309`) for RAM warnings or UI changes detected, and Crimson (`#B91C1C`) for safety gates or memory overflows — always paired with explicit text labels.
- **Typography & Hierarchy**:
  - *Display & Section Headings*: `Plus Jakarta Sans` (SemiBold 600 / Bold 700), balanced headlines (`text-wrap: balance`), tight tracking.
  - *Body Prose & Explanations*: `DM Sans` (Regular 400 / Medium 500) at 14px–16px with comfortable 1.6 line height for effortless beginner reading in both English and Hinglish.
  - *Technical Specs, RAM Budgets & Code*: `JetBrains Mono` with strict `tabular-nums` alignment across all memory calculators, benchmark tables, and step indices.
- **Component Styling & Layout**:
  - Full 1440px desktop workspace layout: fixed `260px` left sidebar navigation (collapsing cleanly into a responsive drawer on narrow screens) + sticky single-row top bar (`Breadcrumb` on left, single primary `Download Prototype` CTA on right) + generous main viewport with a subtle inline workspace toolbar for Language (`English | Hinglish`) and Hardware Tier (`8GB CPU | 16GB CPU | GPU`).
  - Single-elevation flat surfaces with `1px solid` hairline borders — never nesting cards inside cards, no thick left accent stripes, and unboxed clean metadata separated by subtle middots (`·`) instead of pill badges.

### Interactive Feedback & Motion
- Smooth, snappy transitions (`150ms–200ms`, compositor-only `opacity`/`transform`) when switching workspace modules, toggling English/Hinglish copy, mutating the simulated website layout, or opening the safety confirmation preview.
- Clear copy confirmation toasts (`Copied to clipboard`), live DOM scan step progression during the Website Re-Scan simulation, and explicit empty/populated states for user-added memory rules.

---

## 3. Key Product Decisions & Trade-Offs

- **Decision 1: Hybrid DOM + Accessibility Tree First, Vision Second (for Real-Time Website Understanding)**
  - *Chosen Approach*: Teach and implement a **DOM + Accessibility Tree first** scanning pipeline (using Playwright on web pages and Linux AT-SPI on native desktop apps), invoking a lightweight vision model (`moondream`) only when a UI element lacks text/accessibility labels (such as canvas icons or custom buttons).
  - *Why*: On an 8GB–16GB CPU-only laptop, taking full screenshots and running a Vision LLM on every single click takes 15–30 seconds and stalls the machine. Reading the live DOM/Accessibility Tree takes under 150 milliseconds, gives exact live button coordinates, and detects website UI changes reliably before guiding the user.
  - *Alternatives Considered*: Pure screenshot-based vision automation (too slow on CPU-only hardware and prone to misclicking when layouts shift).

- **Decision 2: Practical Self-Learning via Structured Memory + Correction Replay (Not Continuous Weight Training)**
  - *Chosen Approach*: Design NOVA's self-evolving brain around **three zero-GPU local loops** (Episodic Workflow Memory in SQLite, Semantic Preference Embeddings via `nomic-embed-text` + ChromaDB, and Deterministic User-Correction Overrides) plus optional periodic JSONL export for free cloud LoRA fine-tuning.
  - *Why*: Continuously retraining LLM weights on a CPU-only laptop is physically impossible and causes catastrophic forgetting. Combining verified local memory, live UI verification, and correction overrides realistically drives accuracy on repeated user workflows toward 99%+ with instant zero-cost learning.
  - *Alternatives Considered*: Local real-time gradient descent fine-tuning (impossible on 8GB–16GB CPU laptops).

- **Decision 3: Deterministic Local Interactive Studio + Real Downloadable Linux Code**
  - *Chosen Approach*: Build the web studio as a self-contained, zero-latency client-side application backed by `localStorage`, while generating genuine, complete, copy-and-run Linux Python + Bash prototype scripts for the user's real machine.
  - *Why*: Aligns 100% with the user's zero-budget, local-first Ollama vision — no API keys, no paywalls, instant feedback in the browser, and real runnable artifacts for their Linux terminal.
  - *Alternatives Considered*: Hosting a cloud LLM wrapper inside the web app (contradicts the 100% free local Ollama Linux architecture).

---

## 4. Technical Architecture & Data Strategy *(Technical Reference)*

### Architecture & Component Diagram

```
┌──────────────────────────────────────────────────────────────────────────────┐
│                     NOVA Engineering Studio (Browser SPA)                    │
│                                                                              │
│  ┌──────────────────────────┐    ┌────────────────────────────────────────┐  │
│  │   Persistent App State   │    │          Workspace Shell               │  │
│  │      (localStorage)      │    │  ┌──────────────┐  ┌────────────────┐  │  │
│  │                          │    │  │ Left Sidebar │  │ Top Breadcrumb │  │  │
│  │ • Language (EN/Hinglish) │───▶│  │ (6 Modules)  │  │ + Download CTA │  │  │
│  │ • Hardware Profile       │    │  └──────────────┘  └────────────────┘  │  │
│  │ • Roadmap Checkmarks     │    │  ┌──────────────────────────────────┐  │  │
│  │ • Learned Memory Rules   │    │  │ Inline Toolbar: EN/Hinglish + HW │  │  │
│  │ • Accuracy Run History   │    │  └──────────────────────────────────┘  │  │
│  └──────────────────────────┘    │                    │                   │  │
│                                  │                    ▼                   │  │
│  ┌─────────────────────────────────────────────────────────────────────┐  │  │
│  │                    Active Studio Module Viewport                    │  │  │
│  │                                                                     │  │  │
│  │  [1. Build Roadmap]     [2. Architecture & Live Website Scan Lab]   │  │  │
│  │  • 6-Phase Checklist    • Interactive 6-Layer System Blueprint      │  │  │
│  │  • Copyable CLI Steps   • Mock Website with Live UI Mutation Engine │  │  │
│  │                         • DOM Diff Inspector + Plain Step Explainer │  │  │
│  │                                                                     │  │  │
│  │  [3. Models & Stack]    [4. Self-Learning Brain Playground]         │  │  │
│  │  • Live RAM Budget Bar  • Episodic / Semantic / Correction Engine   │  │  │
│  │  • Ollama Pull Matrix   • Add Corrections + Run Task Verification   │  │  │
│  │  • Free Linux Libraries • Interactive Accuracy Progression Chart    │  │  │
│  │                                                                     │  │  │
│  │  [5. UI & Prototype]    [6. Zero-Budget Monetization Playbook]      │  │  │
│  │  • Interactive HUD Mock • Open-Core Tiers & Feature Limit Matrix    │  │  │
│  │  • Dynamic Code Viewer  • 4-Stage Launch Milestones ($0 -> Revenue) │  │  │
│  │  • Copy / File Download                                             │  │  │
│  └─────────────────────────────────────────────────────────────────────┘  │  │
└──────────────────────────────────────────────────────────────────────────────┘
```

### Target Linux + Ollama NOVA Agent Architecture (Documented & Generated)

```
  User (Text / Faster-Whisper Voice)
               │
               ▼
┌─────────────────────────────────┐      ┌─────────────────────────────────┐
│  NOVA Desktop HUD (PyQt6/GTK4)  │◀────▶│  Beginner Explainer Formatter   │
│  Command Bar + Safety Gate      │      │  (Simple English / Hinglish)    │
└──────────────┬──────────────────┘      └─────────────────────────────────┘
               │
               ▼
┌─────────────────────────────────┐      ┌─────────────────────────────────┐
│  Local Ollama Orchestrator      │◀────▶│  Self-Learning Memory Brain     │
│  qwen2.5:3b / 7b (Tool Calling) │      │  • SQLite (Verified Click Maps) │
└──────┬──────────────────┬───────┘      │  • ChromaDB + nomic-embed-text  │
       │                  │              │  • User Correction Overrides    │
       ▼                  ▼              └─────────────────────────────────┘
┌──────────────┐  ┌──────────────────────────────┐
│ Live Web Eye │  │ Linux OS Controller          │
│ Playwright   │  │ xdotool / AT-SPI / PyAutoGUI │
│ Live DOM Map │  │ File Ops + App Launcher      │
│ + moondream  │  │ (With Safety Confirmation)   │
└──────────────┘  └──────────────────────────────┘
```

### Data Model & State
- **Studio Preferences**: Active module (`roadmap | architecture | stack | brain | prototype | monetization`), active language (`en | hinglish`), selected hardware profile (`cpu8 | cpu16 | gpu8 | gpu16`).
- **Roadmap Progress**: Map of step IDs to boolean completion flags, driving live phase completion counts and overall readiness percentage.
- **Website Scan Simulator State**: Selected demo site (`studio | mail | repo`), current UI version (`v1` original layout vs. `v2` post-update shifted layout), scan execution state (`idle | scanning | verified`), live DOM element diff table (element name, old location vs. new live location, status), and generated beginner step-by-step instructions.
- **Self-Learning Brain State**: Array of learned memory rules (ID, trigger/task context, learned rule/correction, category: `preference | correction | selector`, confidence score, times applied), plus simulated evaluation history tracking accuracy improvement across user feedback cycles.
- **Prototype Code Generator**: Pure template synthesizer taking `(hardwareProfile, language)` and outputting customized, runnable Linux files (`setup_nova.sh`, `nova_agent.py`, `memory_brain.py`, `requirements.txt`) with individual copy and blob file download support.

### Interactive Component & State Mapping
- **Language & Hardware Toolbar**: Clicking `Simple English` / `Hinglish` updates all instructional text, simulator outputs, and generated Python agent system prompts immediately; changing hardware tier recalculates the RAM budget bar, warns if a model exceeds free memory, and updates the Ollama model tags inside the generated `setup_nova.sh` and `nova_agent.py`.
- **Roadmap Checklist**: Clicking any step checkbox toggles completion and persists to `localStorage`; phase filter tabs (`All | Pending | Completed`) filter steps live; inline command copy buttons copy shell snippets with instant visual confirmation.
- **Website Re-Scan Simulator**: Clicking **"Simulate Website Update"** shifts button locations and labels in the interactive mock web canvas and marks cached selectors stale; clicking **"Run NOVA Live Scan"** steps through live DOM extraction, updates the element diff table, and renders updated beginner instructions tailored to the new layout.
- **Self-Learning Brain Playground**: Users can select a test task, run NOVA before correction, submit a custom correction via a validated form (or load a preset correction), delete or reset rules, and re-run the task to verify the learned override is applied and reflected in the accuracy progression visualization.
- **Desktop HUD Previewer & Prototype Code Studio**: Mode selector switches the interactive Linux HUD mockup between `Command Bar`, `Live Guided Overlay`, and `Safety Confirmation`; file tabs switch between the 4 generated prototype files with `Copy File`, `Download File`, and `Download All Script Bundle` actions.
