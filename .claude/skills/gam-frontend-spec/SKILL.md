---
name: gam-frontend-spec
description: Front-end design spec and acceptance workflow for Google AI Manager's UI (scripts/monitor_ui.html). Use before adding or changing any page, card, button, colour, icon, spacing or animation in the dashboard, and when asked to beautify, restyle or review the UI.
---

# Google AI Manager front-end spec

The rules live in `DESIGN.md` at the repo root (shared with Antigravity and other agents). This skill is the workflow around it.

## Before writing code

1. Read `DESIGN.md` in full. Its numbers are binding: type scale 12/14/16/18/24/32, every spacing a multiple of 4px, radius 8/12/16/24 or fully round, one accent colour, no gradients, no emoji icons, one easing curve.
2. Reuse what is already in `scripts/monitor_ui.html`:
   - colours, fonts, `--ease` and `--radius` are CSS variables on `:root` (dark) and `:root[data-theme="light"]`; never hard-code a hex colour in a component;
   - the "DESIGN spec layer" block at the end of `<style>` holds the shared surface, button, pill, input and motion rules;
   - icons are inline SVGs (24px frame, 1.5px stroke, `currentColor`): `.ic` for 24px, `.ic-sm` for 16px; `OV_ICON` in the script holds the overview set. Draw new icons in the same style.
3. Do not add a second box inside a card, an explanatory subtitle under a heading, a gradient, a glow, or a hover-only control for anything that stops billing (stop / force-kill stay visible).

## While writing

- This is one static HTML file served by `scripts/colab_gpu_monitor.py` and shown in the desktop app's WebView2: no build step and no external resources at all. Fonts (Geist / Geist Mono variable woff2) and images are bundled in `scripts/static/` and served from `/static/` (flat file names matching `STATIC_RE` in `colab_gpu_monitor.py`; add a new extension there and in `STATIC_TYPES` if needed).
- Prefer changing a token or the spec layer over adding one-off rules.

## Acceptance (do not skip)

1. `python scripts/design_lint.py` must report 0 problems.
2. Check `http://127.0.0.1:8765/api/health` shows `"has_active_hold": false`, then start the read-only backend on 8766 (AGENTS.md §4) in the background.
3. Open `http://127.0.0.1:8766/` in the built-in browser at about 1280px wide. Visit every page you touched with `switchView('<view>')` (overview, accounts, colab, sessions, stats, benefits, selfcheck, settings), in light and dark (`toggleTheme()`; toggle back afterwards). Look for misalignment, wrapping, overflow, overlap and stray borders in the screenshots, not in the code. Read the console for errors.
4. Stop the test backend with `POST http://127.0.0.1:8766/api/shutdown`.
5. Screenshots contain account names: never commit or upload them. Then follow the repo's normal flow (tests, secret scan, commit).
