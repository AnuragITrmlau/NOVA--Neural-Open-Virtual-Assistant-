---
name: ui-ux-pro-hud
description: Strict dark glassmorphism UI/UX design system, design tokens, WCAG AA+ contrast rules, micro-interactions, and anti-AI-slop standards for single-file HTML/CSS/JS desktop HUD applications.
---

# UI/UX Pro HUD — Single-File Desktop HUD Design System

Use this skill whenever designing, refactoring, or auditing a single-file HTML/CSS/JS desktop HUD (such as `nova_hud.py` launched in Chrome/Edge `--app` mode). Every rule prioritizes **0 ms offline rendering**, **high information density without clutter**, and **WCAG AA+ legibility** on desktop displays.

---

## 1. Strict Design Tokens (`:root`)

Define all colors, radii, elevations, and motion curves in `:root` — never hardcode ad-hoc hex values in component rules:

```css
:root {
  /* Surface Hierarchy (Obsidian Slate) */
  --bg-canvas: #090B10;          /* Deep obsidian base */
  --bg-ambient: radial-gradient(circle at 18% 0%, rgba(56, 189, 248, 0.08), transparent 45%),
                radial-gradient(circle at 88% 12%, rgba(99, 102, 241, 0.07), transparent 40%);
  --glass-surface: rgba(17, 21, 30, 0.78);
  --glass-elevated: rgba(24, 30, 43, 0.86);
  --glass-subtle: rgba(255, 255, 255, 0.04);
  --glass-hover: rgba(255, 255, 255, 0.08);

  /* Hairline Borders & Specular Highlights */
  --border-hairline: rgba(148, 163, 184, 0.16);
  --border-strong: rgba(148, 163, 184, 0.28);
  --specular-top: inset 0 1px 0 rgba(255, 255, 255, 0.07);

  /* Typography & Ink (Verified WCAG AA+ on #090B10 & #11151E) */
  --ink-primary: #F1F5F9;        /* ~16.5:1 contrast */
  --ink-secondary: #94A3B8;      /* ~7.2:1 contrast */
  --ink-muted: #64748B;          /* Decorative / disabled only */

  /* Brand & Semantic Accents */
  --accent-primary: #38BDF8;     /* Cyan-400 (~9.8:1 on dark) */
  --accent-primary-ink: #06131F; /* Dark ink on cyan button (~9.8:1) */
  --accent-primary-hover: #7DD3FC;
  --accent-glow: rgba(56, 189, 248, 0.22);

  --status-ok: #34D399;          /* Emerald-400 (~10.4:1) */
  --status-ok-bg: rgba(16, 185, 129, 0.14);
  --status-warn: #FBBF24;        /* Amber-400 (~11.6:1) */
  --status-danger: #FB7185;      /* Rose-400 (~6.9:1) */
  --status-danger-bg: rgba(244, 63, 94, 0.12);
  --status-danger-border: rgba(251, 113, 133, 0.36);

  /* Radii & Spacing */
  --radius-sm: 6px;
  --radius-md: 10px;
  --radius-lg: 14px;
  --space-xs: 4px;
  --space-sm: 8px;
  --space-md: 12px;
  --space-lg: 16px;

  /* Motion */
  --ease-hud: cubic-bezier(0.22, 1, 0.36, 1);
  --dur-fast: 140ms;
  --dur-med: 220ms;
}
```

---

## 2. Dark Glassmorphism HUD Guidelines

- **Layered Translucent Panels:** Use `--glass-surface` with `backdrop-filter: blur(16px); -webkit-backdrop-filter: blur(16px);` and `1px solid var(--border-hairline)` + `var(--specular-top)`.
- **Compact Window Geometry:** Desktop `--app` windows (e.g. `860x600`) must fit cleanly inside `100vh` (`overflow: hidden` on `body`, `flex: 1; min-height: 0; overflow-y: auto` on the output viewport) with zero page-level scrollbars.
- **Custom Scrollbars:** Style `::-webkit-scrollbar` (`6px` width, transparent track, subtle `rgba(148,163,184,0.22)` thumb) so native white scrollbars never break the dark glass aesthetic.

---

## 3. Typography Scales & Zero-CDN Offline Rule

- **Zero External Fonts/CDNs:** Never import Google Fonts, unpkg, or cdnjs in offline desktop HUDs. Use native OS stacks:
  - **UI Sans:** `-apple-system, BlinkMacSystemFont, "Segoe UI", "Inter", system-ui, sans-serif`
  - **Monospace / Code / Telemetry:** `"Cascadia Code", "JetBrains Mono", "Fira Code", Consolas, monospace`
- **Strict Type Scale:**
  - **HUD Title:** `14px` (`0.875rem`), weight `700`, `letter-spacing: -0.015em`
  - **Subtitle / Meta:** `11.5px`, weight `500`, `color: var(--ink-secondary)`
  - **Controls / Buttons / Pills:** `12px`, weight `600`, `letter-spacing: 0.01em`
  - **Command Input:** `13.5px`–`14px`, weight `400`, `line-height: 1.4`
  - **Output Stream Viewport:** `13.5px`–`14px`, `line-height: 1.68`, `font-variant-numeric: tabular-nums`

---

## 4. Contrast Ratios (WCAG AA+)

- **Normal Text (`< 18px`):** Minimum **4.5:1** contrast ratio (`--ink-primary` `#F1F5F9` on `--glass-surface` is `>14:1`; `--ink-secondary` `#94A3B8` is `>6.5:1`).
- **Primary Action Buttons:** Never place white `#FFFFFF` text on bright cyan `#38BDF8` (fails AA at ~2.1:1). Always pair `--accent-primary` (`#38BDF8`) backgrounds with dark `--accent-primary-ink` (`#06131F`, `9.8:1` contrast).
- **Focus Accessibility:** Every interactive button, input, and `<select>` must expose a visible `:focus-visible` ring (`outline: 2px solid var(--accent-primary); outline-offset: 2px`).
- **Select Dropdown Options:** Explicitly style `select option { background: #0F1420; color: #F1F5F9; }` so Windows Chromium native `<select>` popups don't render white text on a white background.

---

## 5. Micro-Interaction Rules

- **Hover & Press Feedback:** Buttons transition `background`, `border-color`, and `transform` over `var(--dur-fast) var(--ease-hud)`; `:active:not(:disabled)` applies `transform: translateY(1px)`.
- **Live Recording State:** `.mic-btn.recording` uses `--status-danger-bg`, `--status-danger-border`, and a subtle pulsing ring (`@keyframes novaPulse`) disabled automatically under `@media (prefers-reduced-motion: reduce)`.
- **Audio Level Meter:** Smooth `width` transition (`80ms linear`) with a cyan-to-emerald fill inside a `6px` pill track.
- **Safety Gate Reveal:** Appears inline above the output viewport with rose danger tinting, crisp `Approve` (`--status-ok`) and `Cancel` buttons, and a `180ms` slide-down/fade entrance.

---

## 6. Anti-AI-Slop Rules (Mandatory)

1. **No Purple/Magenta Neon Gradients:** Avoid cliché `#7C3AED -> #EC4899` gradients, glowing rainbow borders, or sci-fi HUD reticles.
2. **No Fake Telemetry or Decorative Badges:** Never add fake CPU/FPS counters, fake waveform SVGs, or meaningless status LEDs that aren't backed by real API state.
3. **No Emoji Clutter:** Avoid sprinkling emojis (`🚀`, `✨`, `🤖`) across headers, buttons, or empty states; use clean typographic labels and minimal inline SVG icons (`14px`–`16px`, `stroke-width="1.8"`).
4. **Preserve Backend & Security Contracts:** Never rename or remove required DOM IDs, `HUD_TOKEN` injection (`__NOVA_HUD_TOKEN__`), `novaFetch()` headers (`X-Nova-Token`), `gate_id` propagation, or streaming `TextDecoder` logic.
